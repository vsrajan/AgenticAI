"""Tests for parquet_staging -- the staging that replaced the initContainer.

A fake container client stands in for azure-storage-blob: these tests
never touch the network and need no Azure credentials, matching how the
rest of the suite runs in CI.

The logic worth testing is the marker protocol, because it is what
stops a container restart re-downloading gigabytes and what stops a
half-finished download being mistaken for a complete one.
"""

import logging
from pathlib import Path

import pytest

from mcp_docs_server import parquet_staging
from mcp_docs_server.parquet_staging import MARKER_NAME, main, stage


class FakeBlob:
    def __init__(self, name, etag, data):
        self.name = name
        self.etag = f'"{etag}"'
        self.size = len(data)
        self.data = data


class FakeDownload:
    def __init__(self, data):
        self._data = data

    def readinto(self, fh):
        fh.write(self._data)
        return len(self._data)


class FakeContainerClient:
    """Minimal stand-in for ContainerClient, counting calls."""

    def __init__(self, blobs):
        self._blobs = {b.name: b for b in blobs}
        self.list_calls = 0
        self.downloaded: list[str] = []

    def list_blobs(self, name_starts_with=""):
        self.list_calls += 1
        return [b for n, b in sorted(self._blobs.items())
                if n.startswith(name_starts_with or "")]

    def download_blob(self, name):
        self.downloaded.append(name)
        return FakeDownload(self._blobs[name].data)


def _export(n=3):
    """A Spark-shaped export: part files plus the usual markers."""
    blobs = [
        FakeBlob(f"export/Resource.parquet/part-{i:05d}.parquet", f"e{i}", b"x" * (i + 1))
        for i in range(n)
    ]
    blobs.append(FakeBlob("export/Resource.parquet/_SUCCESS", "s", b""))
    blobs.append(FakeBlob("export/Resource.parquet/_committed_123", "c", b""))
    return blobs


# -- downloading --

def test_stages_part_files_and_preserves_layout(tmp_path):
    client = FakeContainerClient(_export())
    count = stage("acct", "cont", "export", tmp_path, client=client)

    assert count == 3
    # is_file() matters: the Spark dataset DIRECTORY is itself named
    # Resource.parquet, so a bare *.parquet glob matches it too
    staged = sorted(p.relative_to(tmp_path).as_posix()
                    for p in tmp_path.rglob("*.parquet") if p.is_file())
    assert staged == [
        "export/Resource.parquet/part-00000.parquet",
        "export/Resource.parquet/part-00001.parquet",
        "export/Resource.parquet/part-00002.parquet",
    ]
    # the blob name becomes the local path, which is what
    # MCP_PARQUET_SOURCES already points at
    assert (tmp_path / "export/Resource.parquet/part-00001.parquet").read_bytes() == b"xx"


def test_skips_spark_markers(tmp_path):
    client = FakeContainerClient(_export())
    stage("acct", "cont", "export", tmp_path, client=client)

    assert not (tmp_path / "export/Resource.parquet/_SUCCESS").exists()
    assert all("_SUCCESS" not in n and "_committed" not in n
               for n in client.downloaded)


def test_prefix_scopes_the_listing(tmp_path):
    blobs = _export() + [FakeBlob("other/thing.parquet", "o", b"y")]
    client = FakeContainerClient(blobs)
    stage("acct", "cont", "export", tmp_path, client=client)

    assert not (tmp_path / "other").exists()


# -- the marker protocol --

def test_second_run_skips_when_inventory_is_unchanged(tmp_path):
    client = FakeContainerClient(_export())
    assert stage("acct", "cont", "export", tmp_path, client=client) == 3

    client.downloaded.clear()
    # this is the container-restart case: the emptyDir still holds the
    # data, so nothing should be fetched again
    assert stage("acct", "cont", "export", tmp_path, client=client) == 0
    assert client.downloaded == []


def test_changed_export_restages(tmp_path):
    client = FakeContainerClient(_export())
    stage("acct", "cont", "export", tmp_path, client=client)

    # same file names, new etags -- a re-export. A bare "marker exists"
    # check would serve the stale copy forever.
    rewritten = FakeContainerClient([
        FakeBlob(f"export/Resource.parquet/part-{i:05d}.parquet", f"NEW{i}", b"zzz")
        for i in range(3)
    ])
    assert stage("acct", "cont", "export", tmp_path, client=rewritten) == 3
    assert (tmp_path / "export/Resource.parquet/part-00000.parquet").read_bytes() == b"zzz"


def test_added_part_file_restages(tmp_path):
    client = FakeContainerClient(_export(2))
    stage("acct", "cont", "export", tmp_path, client=client)

    bigger = FakeContainerClient(_export(4))
    assert stage("acct", "cont", "export", tmp_path, client=bigger) == 4


def test_failed_download_leaves_no_marker(tmp_path):
    class Exploding(FakeContainerClient):
        def download_blob(self, name):
            if name.endswith("part-00002.parquet"):
                raise OSError("connection reset")
            return super().download_blob(name)

    client = Exploding(_export())
    with pytest.raises(OSError):
        stage("acct", "cont", "export", tmp_path, client=client)

    # no marker -> the next start re-stages rather than trusting a
    # half-written tree
    assert not (tmp_path / MARKER_NAME).exists()

    recovered = FakeContainerClient(_export())
    assert stage("acct", "cont", "export", tmp_path, client=recovered) == 3


def test_stale_marker_is_removed_before_downloading(tmp_path):
    (tmp_path / MARKER_NAME).write_text("a digest from some older export")
    client = FakeContainerClient(_export())
    stage("acct", "cont", "export", tmp_path, client=client)

    assert (tmp_path / MARKER_NAME).read_text() != "a digest from some older export"


# -- failure to find anything at all --

def test_empty_prefix_is_an_error_not_a_quiet_success(tmp_path):
    client = FakeContainerClient(_export())
    # a prefix typo must not look like a successful no-op: the server
    # would start with no data and every tool call would come back empty
    with pytest.raises(RuntimeError, match="No blobs to stage"):
        stage("acct", "cont", "wrong-prefix", tmp_path, client=client)


def test_markers_only_is_also_an_error(tmp_path):
    client = FakeContainerClient([FakeBlob("export/_SUCCESS", "s", b"")])
    with pytest.raises(RuntimeError, match="No blobs to stage"):
        stage("acct", "cont", "export", tmp_path, client=client)


# -- main(): the configuration gate --

def test_main_skips_cleanly_when_unconfigured(monkeypatch, caplog):
    for var in ("MCP_PARQUET_STAGE_ACCOUNT", "MCP_PARQUET_STAGE_CONTAINER"):
        monkeypatch.delenv(var, raising=False)

    with caplog.at_level(logging.INFO):
        assert main() == 0
    assert "not configured" in caplog.text


def test_main_skips_when_only_account_is_set(monkeypatch):
    monkeypatch.setenv("MCP_PARQUET_STAGE_ACCOUNT", "acct")
    monkeypatch.delenv("MCP_PARQUET_STAGE_CONTAINER", raising=False)
    assert main() == 0


def test_main_returns_nonzero_on_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_PARQUET_STAGE_ACCOUNT", "acct")
    monkeypatch.setenv("MCP_PARQUET_STAGE_CONTAINER", "cont")
    monkeypatch.setenv("MCP_PARQUET_STAGE_DEST", str(tmp_path))

    def boom(*args, **kwargs):
        raise RuntimeError("no credentials")

    monkeypatch.setattr(parquet_staging, "stage", boom)
    # non-zero is what stops the entry point from starting a server
    # with nothing to serve
    assert main() == 1


def test_main_stages_when_configured(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_PARQUET_STAGE_ACCOUNT", "acct")
    monkeypatch.setenv("MCP_PARQUET_STAGE_CONTAINER", "cont")
    monkeypatch.setenv("MCP_PARQUET_STAGE_PREFIX", "export")
    monkeypatch.setenv("MCP_PARQUET_STAGE_DEST", str(tmp_path / "data"))

    seen = {}

    def record(account, container, prefix, dest, workers=8, client=None):
        seen.update(account=account, container=container, prefix=prefix,
                    dest=dest, workers=workers)
        return 3

    monkeypatch.setattr(parquet_staging, "stage", record)
    assert main() == 0
    assert seen["account"] == "acct"
    assert seen["prefix"] == "export"
    assert seen["dest"] == Path(str(tmp_path / "data"))
    # dest is created before staging runs, so the download has
    # somewhere to land on a fresh emptyDir
    assert (tmp_path / "data").is_dir()
