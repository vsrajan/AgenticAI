#!/usr/bin/env python
"""Does this VM reach the parquet export, and can DuckDB read it?

Validates the staging path from OUTSIDE the cluster, before trusting
MCP_PARQUET_STAGE_* in a pod spec. It exercises the SAME code the
container runs -- parquet_staging.stage() and ParquetDataSource -- so a
pass here means the module works, not that a similar script works.

    cd mcp-server
    uv run python check_staging.py                     # access only
    uv run python check_staging.py --download          # + real download
    uv run python check_staging.py --download --twice  # + marker skip
    uv run python check_staging.py --download --duckdb # + load the tables

Credentials and settings go in mcp-server/.env, the same gitignored
file the server reads. Real environment variables override it, so a
one-off can be passed inline. Never pass a secret as a command-line
ARGUMENT -- that is visible in `ps` to every user on the box.

    # mcp-server/.env
    AZURE_TENANT_ID=<tenant-guid>
    AZURE_CLIENT_ID=<application-client-id>
    AZURE_CLIENT_SECRET=<secret>
    MCP_PARQUET_STAGE_ACCOUNT=<storage-account>
    MCP_PARQUET_STAGE_CONTAINER=<container>
    MCP_PARQUET_STAGE_PREFIX=export

There is NO subscription id here, and none is needed: the blob
data plane addresses the account by URL and authorises with the token
plus the role assignment. A subscription is only needed for the `az`
control-plane command that CREATES that role assignment.

A service principal with a secret needs no code change. The container
uses DefaultAzureCredential, whose chain tries EnvironmentCredential
first, so those three variables are picked up exactly where AKS would
instead supply AZURE_FEDERATED_TOKEN_FILE. Same code, different
variables -- which is the point of testing it this way. The secret is
a TEST-ONLY artifact: in the cluster there is no secret at all.

The service principal needs Storage Blob Data Reader on the account
(or the container). Owner/Contributor on the subscription does NOT
grant data-plane access to blobs -- that is the single most common
reason listing fails with 403 while the portal looks fine.
"""

import argparse
import logging
import os
import sys
import tempfile
import textwrap
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

# same .env the server reads (mcp-server/.env, gitignored), so the
# staging variables live in one place rather than being exported by
# hand. Real environment variables win over the file, which is what
# makes a one-off override on the command line work.
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:  # pragma: no cover -- dotenv is a project dependency
    pass

# azure-identity logs a chain failure itself, and python's last-resort
# handler prints it -- which duplicates the message this script already
# surfaces from the exception. Silence the library's own logging and
# keep one copy.
logging.getLogger("azure").setLevel(logging.CRITICAL)

OK = "  ok   "
BAD = "  FAIL "
INFO = "       "


def fail(msg: str, hint: str = "") -> None:
    print(f"{BAD}{msg}")
    if hint:
        # dedent the block as a whole rather than stripping each line, so
        # aligned columns in a hint survive
        for line in textwrap.dedent(hint).strip("\n").splitlines():
            print(f"{INFO}{line}")
    sys.exit(1)


# -- phase 1: what credentials are even present --

def report_credential_mode() -> None:
    tenant = os.environ.get("AZURE_TENANT_ID", "")
    client = os.environ.get("AZURE_CLIENT_ID", "")
    secret = os.environ.get("AZURE_CLIENT_SECRET", "")
    fed = os.environ.get("AZURE_FEDERATED_TOKEN_FILE", "")

    if client and tenant and secret:
        mode = "service principal + secret (EnvironmentCredential)"
    elif client and tenant and fed:
        mode = "workload identity (federated token) -- the in-cluster mode"
    elif client or tenant:
        fail("Azure credential variables are incomplete",
             f"""
             AZURE_TENANT_ID     {'set' if tenant else 'MISSING'}
             AZURE_CLIENT_ID     {'set' if client else 'MISSING'}
             AZURE_CLIENT_SECRET {'set' if secret else 'MISSING'}
             For a service principal all three are required.
             """)
    else:
        mode = ("no explicit variables -- DefaultAzureCredential will try "
                "az cli / managed identity")

    print(f"{OK}credential mode: {mode}")
    # never print the secret, only that one is present and its length
    if secret:
        print(f"{INFO}secret present, {len(secret)} chars (value never logged)")


def acquire_token():
    """Prove the credential works before blaming storage for a 403."""
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import DefaultAzureCredential

    cred = DefaultAzureCredential()
    try:
        token = cred.get_token("https://storage.azure.com/.default")
    except ClientAuthenticationError as exc:
        fail("could not acquire a token for storage.azure.com",
             f"""
             {exc}
             A wrong tenant, an expired secret, or a client id that is the
             OBJECT id rather than the APPLICATION (client) id all land here.
             """)
    print(f"{OK}token acquired for storage.azure.com "
          f"(expires in {int(token.expires_on - time.time())}s)")
    return cred


# -- phase 2: can we see the container and the blobs --

def list_inventory(cred, account: str, container: str, prefix: str):
    from azure.core.exceptions import (ClientAuthenticationError,
                                       HttpResponseError,
                                       ResourceNotFoundError)
    from azure.storage.blob import BlobServiceClient

    url = f"https://{account}.blob.core.windows.net"
    client = BlobServiceClient(url, credential=cred).get_container_client(container)
    print(f"{OK}container client built for {url}/{container}")

    try:
        blobs = list(client.list_blobs(name_starts_with=prefix))
    except ResourceNotFoundError:
        fail(f"container {container!r} not found on account {account!r}",
             "Check MCP_PARQUET_STAGE_CONTAINER, and that the account name "
             "has no https:// or .blob.core.windows.net in it.")
    except ClientAuthenticationError as exc:
        fail(f"authentication rejected by storage: {exc}")
    except HttpResponseError as exc:
        if exc.status_code == 403:
            fail("403 listing blobs -- authenticated but not authorised",
                 """
                 The principal needs the DATA-plane role, which subscription
                 Owner or Contributor does not include:
                   az role assignment create \\
                     --assignee <client-id> \\
                     --role "Storage Blob Data Reader" \\
                     --scope $(az storage account show -g <rg> -n <acct> --query id -o tsv)
                 A new assignment can take a few minutes to take effect.
                 """)
        fail(f"storage returned {exc.status_code}: {exc.message}")

    if not blobs:
        fail(f"no blobs under prefix {prefix!r}",
             f"""
             The container is readable but the prefix matches nothing.
             List what is actually there:
               az storage blob list --account-name {account} -c {container} \\
                 --prefix '' --num-results 20 -o table
             """)

    data = [b for b in blobs if not Path(b.name).name.startswith("_")
            and not b.name.endswith("/")]
    markers = len(blobs) - len(data)

    # the same structural rule stage() uses: a name with other names
    # under it is a directory, not a file. Without this the inventory
    # would count ADLS Gen2 directory placeholders as data files and
    # disagree with what phase 3 actually downloads.
    from mcp_docs_server.parquet_staging import _directory_placeholders

    placeholders = _directory_placeholders({b.name for b in data})
    data = [b for b in data if b.name not in placeholders]

    total = sum(b.size or 0 for b in data)
    print(f"{OK}{len(blobs)} blobs under {prefix!r}: "
          f"{len(data)} data files, {markers} Spark markers skipped")
    if placeholders:
        print(f"{INFO}{len(placeholders)} directory placeholder blob(s) "
              f"skipped, e.g. {sorted(placeholders)[0]!r}")
        print(f"{INFO}(zero-byte blobs naming a directory -- ADLS Gen2 with a "
              "hierarchical namespace makes these)")
    print(f"{INFO}{total / 1048576:.1f} MiB to stage")

    # the shape ParquetDataSource expects: <prefix>/<Dataset>.parquet/part-*
    datasets: dict[str, int] = {}
    for b in data:
        parts = b.name.split("/")
        key = next((p for p in parts if p.endswith(".parquet")), "(flat)")
        datasets[key] = datasets.get(key, 0) + 1
    print(f"{INFO}dataset folders seen:")
    for name, n in sorted(datasets.items()):
        print(f"{INFO}  {name}  ({n} part files)")

    non_parquet = [b.name for b in data if not b.name.endswith(".parquet")]
    if non_parquet:
        print(f"{INFO}note: {len(non_parquet)} staged file(s) are not *.parquet "
              f"and DuckDB's glob will ignore them, e.g. {non_parquet[0]}")
    return data, datasets


# -- phase 3: the real staging function --

def run_stage(account, container, prefix, dest, workers, twice):
    from mcp_docs_server.parquet_staging import MARKER_NAME, stage

    print(f"{INFO}calling parquet_staging.stage() into {dest}")
    n = stage(account, container, prefix, dest, workers=workers)
    print(f"{OK}stage() downloaded {n} files")

    marker = dest / MARKER_NAME
    if not marker.exists():
        fail("no completion marker written",
             "stage() returned without writing the marker, which should be "
             "impossible on success -- report this.")
    print(f"{OK}marker written ({len(marker.read_text())} char digest)")

    on_disk = sorted(p for p in dest.rglob("*.parquet") if p.is_file())
    print(f"{OK}{len(on_disk)} *.parquet files on disk")
    if on_disk:
        print(f"{INFO}first: {on_disk[0].relative_to(dest)} "
              f"({on_disk[0].stat().st_size} bytes)")

    if twice:
        print(f"{INFO}calling stage() again -- this is the container-restart case")
        n2 = stage(account, container, prefix, dest, workers=workers)
        if n2 != 0:
            fail(f"second run downloaded {n2} files, expected 0",
                 "The marker is not being honoured, so every container restart "
                 "would re-pull the whole export.")
        print(f"{OK}second run downloaded 0 files -- marker honoured")
    return on_disk


# -- phase 4: can DuckDB actually read it --

def run_duckdb(dest: Path, datasets: dict[str, int]) -> None:
    import duckdb
    from mcp_docs_server.data_sources import ParquetDataSource

    # same shape as MCP_PARQUET_SOURCES: Name=<dir>, which the source
    # auto-expands to <dir>/*.parquet
    sources = {}
    for folder in datasets:
        if folder == "(flat)":
            continue
        matches = [p for p in dest.rglob(folder) if p.is_dir()]
        if matches:
            sources[folder.replace(".parquet", "")] = str(matches[0])
    if not sources:
        fail("could not map any staged folder to a dataset",
             "Expected <prefix>/<Dataset>.parquet/ directories.")

    print(f"{INFO}loading with ParquetDataSource: {sources}")
    source = ParquetDataSource(sources)
    con = duckdb.connect(":memory:")
    loaded = source.load(con)
    if not loaded:
        fail("ParquetDataSource loaded no tables",
             "The files are on disk but DuckDB matched or kept nothing -- "
             "check the warnings above for empty globs or zero-row tables.")
    print(f"{OK}loaded {len(loaded)} table(s): {', '.join(loaded)}")

    for name in loaded:
        rows = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        cols = [r[0] for r in con.execute(f'DESCRIBE "{name}"').fetchall()]
        print(f"{INFO}{name}: {rows} rows, {len(cols)} columns")
        print(f"{INFO}  {', '.join(cols[:8])}{' ...' if len(cols) > 8 else ''}")
        # the tool contract is string-based: every column must be VARCHAR
        types = {r[1] for r in con.execute(f'DESCRIBE "{name}"').fetchall()}
        if types != {"VARCHAR"}:
            print(f"{INFO}  WARNING non-VARCHAR types present: {types}")

    print(f"{OK}fingerprint: {source.fingerprint()[:16]}... "
          "(changes when a part file is added, removed or rewritten)")

    # the two columns RESOURCE_PROMPT's Strategy 0 depends on
    for name in loaded:
        cols = {r[0] for r in con.execute(f'DESCRIBE "{name}"').fetchall()}
        wanted = {"EMPLOYEEID", "ResourceID", "ResourceName",
                  "ResourceDescription"} & cols
        if wanted:
            print(f"{INFO}{name} carries {sorted(wanted)}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Validate the parquet staging path from outside the cluster.")
    ap.add_argument("--download", action="store_true",
                    help="actually run parquet_staging.stage()")
    ap.add_argument("--twice", action="store_true",
                    help="run stage() twice to prove the marker skip")
    ap.add_argument("--duckdb", action="store_true",
                    help="load the staged files with ParquetDataSource")
    ap.add_argument("--dest", default="",
                    help="download target (default: a temp dir, removed after)")
    args = ap.parse_args()

    account = os.environ.get("MCP_PARQUET_STAGE_ACCOUNT", "").strip()
    container = os.environ.get("MCP_PARQUET_STAGE_CONTAINER", "").strip()
    prefix = os.environ.get("MCP_PARQUET_STAGE_PREFIX", "").strip()
    workers = int(os.environ.get("MCP_PARQUET_STAGE_WORKERS", "8"))
    if not account or not container:
        fail("MCP_PARQUET_STAGE_ACCOUNT and _CONTAINER must both be set",
             """
             Put them in mcp-server/.env (gitignored, the same file the
             server reads). The full set this script uses:

               REQUIRED
                 MCP_PARQUET_STAGE_ACCOUNT     storage account name only,
                                               no https:// and no suffix
                 MCP_PARQUET_STAGE_CONTAINER   blob container
                 AZURE_TENANT_ID               tenant guid
                 AZURE_CLIENT_ID               APPLICATION (client) id of the
                                               app registration, not its
                                               object id
                 AZURE_CLIENT_SECRET           service principal secret

               OPTIONAL
                 MCP_PARQUET_STAGE_PREFIX      path prefix; empty means the
                                               whole container
                 MCP_PARQUET_STAGE_WORKERS     parallel downloads, default 8

             NOT used here: MCP_PARQUET_STAGE_DEST is for the container --
             this script downloads to --dest or a temp directory. No
             subscription id is needed either: the blob data plane
             addresses the account by URL.
             """)

    print(f"account={account} container={container} prefix={prefix!r} "
          f"workers={workers}")
    print("-- phase 1: credentials --")
    report_credential_mode()
    cred = acquire_token()

    print("-- phase 2: inventory --")
    _, datasets = list_inventory(cred, account, container, prefix)

    if not args.download:
        print("\naccess verified. Re-run with --download to fetch the files, "
              "and --duckdb to load them.")
        return 0

    tmp = None
    if args.dest:
        dest = Path(args.dest)
        dest.mkdir(parents=True, exist_ok=True)
    else:
        tmp = tempfile.TemporaryDirectory(prefix="stage-check-")
        dest = Path(tmp.name)

    try:
        print("-- phase 3: staging --")
        run_stage(account, container, prefix, dest, workers, args.twice)
        if args.duckdb:
            print("-- phase 4: duckdb --")
            run_duckdb(dest, datasets)
        print("\nall phases passed. The same MCP_PARQUET_STAGE_* values will "
              "work in the pod, with workload identity replacing the secret.")
    finally:
        if tmp is not None:
            print(f"{INFO}removing {dest}")
            tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
