"""Stage Spark parquet exports from Azure Storage onto local disk.

Runs before the MCP server starts, in the SAME container. This replaces
the initContainer that used to do the job with the az cli: under a
service mesh the sidecar proxy is not running while initContainers
execute, so an initContainer that needs the network can hang. Staging
from here depends on nothing the platform may or may not provide.

Configured entirely by environment. With MCP_PARQUET_STAGE_ACCOUNT or
MCP_PARQUET_STAGE_CONTAINER unset it does nothing and exits 0, which is
what local runs, the podman rig and the CSV path all want.

    MCP_PARQUET_STAGE_ACCOUNT    storage account name
    MCP_PARQUET_STAGE_CONTAINER  blob container
    MCP_PARQUET_STAGE_PREFIX     optional path prefix inside the container
    MCP_PARQUET_STAGE_DEST       local destination, default /data
    MCP_PARQUET_STAGE_WORKERS    parallel downloads, default 8

Blobs land at <dest>/<blob name>, so a dataset at export/Resource.parquet
in the container appears at /data/export/Resource.parquet -- the same
layout the az cli produced, which is what MCP_PARQUET_SOURCES already
points at.

Authentication is DefaultAzureCredential, which picks up the workload
identity env vars the AKS webhook injects (AZURE_CLIENT_ID,
AZURE_TENANT_ID, AZURE_FEDERATED_TOKEN_FILE). The pod needs Storage
Blob Data Reader on the account -- the same role the initContainer
needed, unchanged.
"""

import hashlib
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger("mcp_docs_server.staging")

# written only after every file has landed, so a crash mid-download
# leaves no marker and the next start re-stages
MARKER_NAME = ".staging-complete"


def _is_marker(blob_name: str) -> bool:
    """Spark writes _SUCCESS / _committed_* / _started_* beside the parts.

    read_parquet globs *.parquet, so these are never read. Skipping
    them saves requests and keeps the staged tree to just data.
    """
    return Path(blob_name).name.startswith("_")


def _inventory_digest(entries: list[tuple[str, str, int]]) -> str:
    """Hash of name:etag:size over every blob we intend to stage.

    Stored in the marker file. On the next start the inventory is
    listed again and compared: equal means the staged copy is current
    and the download is skipped, different means the export moved and
    everything is fetched again. A bare "marker exists" check would
    silently serve stale data after a re-export.
    """
    parts = [f"{name}:{etag}:{size}" for name, etag, size in sorted(entries)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _read_marker(dest: Path) -> str | None:
    try:
        return (dest / MARKER_NAME).read_text().strip() or None
    except OSError:
        return None


def stage(account: str, container: str, prefix: str, dest: Path,
          workers: int = 8, client=None) -> int:
    """Download every parquet blob under prefix into dest.

    Returns the number of files downloaded -- 0 means the staged copy
    was already current. client is injectable for tests; in production
    it is built from DefaultAzureCredential.
    """
    if client is None:
        # imported here, not at module scope: the "not configured" path
        # in main() must not pay for the azure sdk import, and the
        # tests inject a fake client instead of installing it
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        account_url = f"https://{account}.blob.core.windows.net"
        logger.info("Authenticating to %s with DefaultAzureCredential", account_url)
        service = BlobServiceClient(account_url, credential=DefaultAzureCredential())
        client = service.get_container_client(container)

    logger.info("Listing blobs in %s/%s prefix=%r", account, container, prefix)
    entries: list[tuple[str, str, int]] = []
    skipped_markers = 0
    for blob in client.list_blobs(name_starts_with=prefix):
        if _is_marker(blob.name):
            skipped_markers += 1
            continue
        # etag is quoted by the service; strip for a stable digest
        etag = (blob.etag or "").strip('"')
        entries.append((blob.name, etag, blob.size or 0))

    if not entries:
        raise RuntimeError(
            f"No blobs to stage under {container}/{prefix!r} on account "
            f"{account}. Check MCP_PARQUET_STAGE_PREFIX against the export "
            "layout -- the server has no data to serve without them."
        )

    digest = _inventory_digest(entries)
    if _read_marker(dest) == digest:
        logger.info(
            "Staged copy is current (%d files, %d markers skipped) -- "
            "nothing to download", len(entries), skipped_markers)
        return 0

    # remove the marker FIRST: if this download dies partway, the next
    # start must not find a marker that matches the new inventory
    marker = dest / MARKER_NAME
    marker.unlink(missing_ok=True)

    total_bytes = sum(size for _, _, size in entries)
    logger.info("Staging %d files (%.1f MiB) into %s with %d workers",
                len(entries), total_bytes / 1048576, dest, workers)

    def fetch(entry: tuple[str, str, int]) -> int:
        name, _etag, size = entry
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as fh:
            client.download_blob(name).readinto(fh)
        return size

    with ThreadPoolExecutor(max_workers=workers) as pool:
        written = sum(pool.map(fetch, entries))

    marker.write_text(digest)
    logger.info("Staged %d files, %.1f MiB -- marker written",
                len(entries), written / 1048576)
    return len(entries)


def main() -> int:
    """Entry point for the stage-parquet console script."""
    logging.basicConfig(
        level=os.environ.get("MCP_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)],
    )

    account = os.environ.get("MCP_PARQUET_STAGE_ACCOUNT", "").strip()
    container = os.environ.get("MCP_PARQUET_STAGE_CONTAINER", "").strip()
    if not account or not container:
        logger.info(
            "Parquet staging not configured (MCP_PARQUET_STAGE_ACCOUNT / "
            "_CONTAINER unset) -- skipping")
        return 0

    prefix = os.environ.get("MCP_PARQUET_STAGE_PREFIX", "").strip()
    dest = Path(os.environ.get("MCP_PARQUET_STAGE_DEST", "/data"))
    workers = int(os.environ.get("MCP_PARQUET_STAGE_WORKERS", "8"))

    dest.mkdir(parents=True, exist_ok=True)
    try:
        stage(account, container, prefix, dest, workers)
    except Exception:
        # loud and non-zero: the entry point must not start a server
        # that has no data to serve. The traceback is the only record,
        # so it goes to stderr in full.
        logger.exception("Parquet staging FAILED -- not starting the server")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
