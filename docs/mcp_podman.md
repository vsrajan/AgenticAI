# Containerizing the MCP server -- podman on one host

Branch `mcp-aks`. The step between "it works as two processes on two
hosts" and "deploy it to AKS": build the image, run it under podman on
the MCP host, and drive it from the agent on the other host. Same
transport, same auth, same staging code as the cluster -- minus the
cluster.

Written against podman 5.6.0, rootless, on a RHEL host with SELinux
enforcing. Those three facts drive most of the traps below.

## Contents

1. [What this rehearses, and what it cannot](#1-what-this-rehearses-and-what-it-cannot)
2. [Pre-flight: the build context](#2-pre-flight-the-build-context)
3. [Build the image](#3-build-the-image)
4. [Inspect it before running it](#4-inspect-it-before-running-it)
5. [The container env file](#5-the-container-env-file)
6. [Run it](#6-run-it)
7. [Verify from the MCP host](#7-verify-from-the-mcp-host)
8. [Verify from the agent host](#8-verify-from-the-agent-host)
9. [The three behaviours worth proving](#9-the-three-behaviours-worth-proving)
10. [Teardown](#10-teardown)
11. [Troubleshooting](#11-troubleshooting)

## 1. What this rehearses, and what it cannot

Rehearses faithfully: the image build against the internal registry and
mirror, the entry point's two phases, staging from real Azure Storage
with real credentials, the auth gate, streamable-http across a network,
and the staging marker across a container restart.

Does **not** rehearse: workload identity (podman has no federated
token, so this uses the service principal), TLS (the Istio gateway
terminates it in AKS, there is none here), the mesh, and emptyDir
semantics -- a podman volume outlives the container, while an emptyDir
dies with the pod. That last difference is why section 9 asks you to
delete the volume once, deliberately.

## 2. Pre-flight: the build context

The Dockerfile copies four things, and two of them catch people out:

```
pyproject.toml uv.lock     <- must agree; the build runs uv sync --frozen
src/
docs/                      <- MUST EXIST, even if it only holds the JSONs
docker-entrypoint.sh
```

```bash
cd /projects/agnes-mcp
ls pyproject.toml uv.lock docker-entrypoint.sh
ls docs/            # expect request_config.json and quality_criteria.json
ls src/mcp_docs_server/parquet_staging.py
```

**If `docs/` is missing the build fails at `COPY docs/`.** It is also
where `get_request_attributes` and `get_quality_criteria` read from, so
an empty one would build but break the request flow.

What is deliberately NOT in the image, per `.dockerignore`: `.env`
(never bake config), `mcp-data` (gigabytes, staged at runtime),
`*.duckdb` (a cache, rebuilt), and `tests`. So the image contains no
data and no credentials -- both arrive at run time, exactly as in the
cluster.

`check_staging.py` is not copied either. Inside the container,
`stage-parquet` is the equivalent and it is what the entry point runs.

## 3. Build the image

```bash
cd /projects/agnes-mcp

podman build \
  --build-arg BASE_IMAGE=<registry>/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://<mirror>/simple \
  --build-arg PYTHON_VERSION=3.12 \
  -t mcp-server:local .
```

Drop `PIP_INDEX_URL` if PyPI is reachable, and drop `BASE_IMAGE` to
take the Dockerfile's default -- which is an internal-registry
placeholder, so on a host with Docker Hub access you want
`--build-arg BASE_IMAGE=python:3.12-slim` instead.

Whatever base you pass must carry Python 3.12: `UV_PYTHON_DOWNLOADS=never`
forbids fetching another, deliberately, so a mismatch fails loudly at
build rather than quietly at run.

**If the build dies at the first `uv sync --frozen`**, the lockfile is
the cause -- it records exact artifact URLs, so one generated outside
your network points at `files.pythonhosted.org`. Regenerate it inside:

```bash
uv lock && podman build ... .
```

## 4. Inspect it before running it

Three checks that cost seconds and save a confusing run:

```bash
# runs as a non-root numeric uid, and the entry point is the script
podman inspect mcp-server:local \
  --format '{{.Config.User}} | {{.Config.Entrypoint}} | {{.Config.ExposedPorts}}'
# -> 1000:1000 | [./docker-entrypoint.sh] | map[8000/tcp:{}]

# the staging module and both console scripts are present
podman run --rm mcp-server:local uv run --no-sync python -c \
  "import mcp_docs_server.parquet_staging; print('staging module ok')"

# no data and no .env were baked in
podman run --rm --entrypoint sh mcp-server:local -c \
  "ls -a /app | tr '\n' ' '; echo; ls /app/docs"
```

## 5. The container env file

**Do not reuse `/projects/agnes-mcp/.env`.** It carries host paths that
do not exist inside the container, and pointing `MCP_PARQUET_STAGE_DEST`
at `/projects/...` inside the container would stage into the image's
writable layer where nothing else can see it.

Write a separate file. Note it is NOT in the build context, so it
cannot be baked in by accident:

```bash
cat > /projects/agnes-mcp/container.env <<'EOF'
# -- transport: the container must bind the pod/container interface --
MCP_TRANSPORT=streamable-http
MCP_HOST=0.0.0.0
MCP_PORT=8000
MCP_STATELESS_HTTP=true

# -- auth: same token the agent sends --
MCP_AUTH=static
MCP_AUTH_TOKENS=agnes:<token>

# -- container paths, matching the chart --
MCP_DOCS_DIR=/app/docs
MCP_DATA_SOURCE=parquet
MCP_DB_PATH=/duckdb/mcp_data.duckdb
MCP_PARQUET_SOURCES=Resources=/data/export/Resource.parquet,Entitlements=/data/export/Entitlement.parquet

# -- staging --
MCP_PARQUET_STAGE_ACCOUNT=<account>
MCP_PARQUET_STAGE_CONTAINER=<container>
MCP_PARQUET_STAGE_PREFIX=export
MCP_PARQUET_STAGE_DEST=/data
MCP_PARQUET_STAGE_WORKERS=8

# -- credentials: service principal, because podman has no federated
#    token. In AKS these three become AZURE_CLIENT_ID,
#    AZURE_TENANT_ID and AZURE_FEDERATED_TOKEN_FILE, injected by the
#    workload identity webhook -- no secret at all.
AZURE_TENANT_ID=<tenant>
AZURE_CLIENT_ID=<client>
AZURE_CLIENT_SECRET=<secret>
EOF
chmod 600 /projects/agnes-mcp/container.env
```

`MCP_PARQUET_SOURCES` must match your export's actual folder names,
case included -- `Entitlement.parquet` is not `entitlement.parquet`,
and the chart's default uses the lowercase spelling.

## 6. Run it

Two volumes, mirroring the chart's two emptyDirs: `/data` for the
staged export, `/duckdb` for the derived cache. Named volumes, not bind
mounts, for the reason in the next paragraph.

```bash
podman volume create mcp-data
podman volume create mcp-duckdb

podman run -d --name mcp \
  --env-file /projects/agnes-mcp/container.env \
  -p 8000:8000 \
  -v mcp-data:/data:U \
  -v mcp-duckdb:/duckdb:U \
  mcp-server:local

podman logs -f mcp
```

**The `:U` is not optional.** The image runs as `USER 1000:1000` and
does not create `/data` or `/duckdb`, so podman creates the volume
mountpoints owned by root and the container cannot write to them --
staging fails with a permission error. `:U` tells podman to chown the
volume to the container's effective user.

This is a podman-specific concern and **not** something to "fix" for
AKS: kubelet creates an emptyDir world-writable, so the cluster is
unaffected. If you would rather remove the divergence, one line in the
Dockerfile (`RUN mkdir -p /data /duckdb && chown 1000:1000 /data /duckdb`
while still root) makes `:U` unnecessary and changes nothing for AKS.

Open the port -- firewalld will drop it otherwise:

```bash
sudo firewall-cmd --add-port=8000/tcp        # --permanent once it works
```

### If you would rather not re-stage from Azure

Bind-mount the data you already staged, read-only, and leave the
staging variables out of the env file so `stage-parquet` logs that it is
not configured and skips:

```bash
podman run -d --name mcp \
  --env-file /projects/agnes-mcp/container.env.nostaging \
  -p 8000:8000 \
  -v /projects/agnes-mcp/mcp-data:/data:ro,Z \
  -v mcp-duckdb:/duckdb:U \
  mcp-server:local
```

The `Z` relabels for SELinux; without it the container gets permission
denied on a host path even as root. Faster, but it skips the part most
likely to break in the cluster, so do the staging version at least
once.

## 7. Verify from the MCP host

The startup log is the test. Expect, in this order:

```
mcp_docs_server.staging: Listing blobs in <account>/<container> prefix='export'
mcp_docs_server.staging: Staging 2 files (15.3 MiB) into /data with 8 workers
mcp_docs_server.staging: Staged 2 files, 15.3 MiB -- marker written
mcp_docs_server: Docs directory: /app/docs
mcp_docs_server: Transport: streamable-http (host=0.0.0.0, port=8000, stateless=True)
mcp_docs_server.auth: MCP auth: static bearer tokens for 1 agent(s): agnes
mcp_docs_server: Loaded parquet Resources: N rows from /data/export/Resource.parquet/*.parquet
mcp_docs_server: Loaded parquet Entitlements: N rows from ...
```

Both phases in one stream, staging first. Then the auth gate:

```bash
BODY='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
H='-H Content-Type:application/json -H Accept:application/json,text/event-stream'

curl -sS -o /dev/null -w 'no token:    %{http_code}\n' -X POST localhost:8000/mcp $H -d "$BODY"
curl -sS -o /dev/null -w 'valid token: %{http_code}\n' -X POST localhost:8000/mcp $H \
  -H "Authorization: Bearer <token>" -d "$BODY"
# -> 401 then 200
```

And confirm the data landed where you think:

```bash
podman exec mcp sh -c 'find /data -type f | head; ls -la /duckdb'
```

## 8. Verify from the agent host

Nothing changes on the agent except the URL -- it was already talking
streamable-http to a process on that host, and now it talks to a
container on the same host.

```bash
# agent-client/.env on the OTHER host
MCP_TRANSPORT=streamable-http
MCP_SERVER_URL=http://<mcp-host>:8000/mcp
MCP_SERVER_TOKEN=<token>
```

```bash
cd agent-client
uv run agent-api
```

The startup log is again the test:

```
MCP server=mcp transport=streamable_http url=http://<mcp-host>:8000/mcp auth=bearer
Loaded 12 MCP tools
Agent API ready (12 tools)
```

Check `auth=bearer` before anything else -- `auth=off` means
`MCP_SERVER_TOKEN` never reached the process, and the token value is
never logged.

Then the web client:

```bash
xdg-open "file://$PWD/webclient_api.html?token=<AGENT_API_TOKEN>&base=http://127.0.0.1:8080"
```

Work through the six questions in
[mcp-aks.md section 15](mcp-aks.md#15-what-to-ask-and-what-each-answer-proves).
Question 4, the GPN lookup, is the one that exercises the staged
parquet end to end.

While a turn runs, watch the audit trail:

```bash
podman logs -f mcp | grep 'caller='
# filter_dataset caller=agnes took=25ms
```

## 9. The three behaviours worth proving

Each of these is a cluster behaviour you can only see by causing it.

**Restart: the marker must hold.** This is the regression the marker
protocol exists to prevent -- without it every restart re-pulls the
whole export.

```bash
podman restart mcp
podman logs mcp --tail 20 | head -3
# -> "Staged copy is current ... nothing to download"
```

**Cold start: time it.** The chart's `startupProbe` allows
`failureThreshold x periodSeconds` = 30 x 10s = 300s, and that budget
was sized when the probe only had to cover ingest. It now covers the
download too. A podman volume persists where an emptyDir would not, so
delete it to get a true cold start:

```bash
podman stop mcp && podman rm mcp
podman volume rm mcp-data && podman volume create mcp-data

podman run -d --name mcpcold \
  --env-file /projects/agnes-mcp/container.env \
  -v mcp-data:/data:U -v mcp-duckdb:/duckdb:U \
  mcp-server:local

start=$(date +%s)
until podman logs mcpcold 2>&1 | grep -q 'Loaded parquet'; do sleep 2; done
echo "data ready in $(( $(date +%s) - start ))s"

podman stop mcpcold && podman rm mcpcold
```

If that approaches 300s against your real export, raise
`mcp.startupProbe.failureThreshold` before deploying -- a probe that
expires mid-staging restarts the container, which starts the download
again from nothing.

**A changed export must not leave the old generation behind.** Spark
part files usually carry a uuid, so a re-export writes new names and
the old ones would survive -- DuckDB then globs both and reports
duplicated rows with no error. `stage()` removes files absent from the
new inventory. To see it, re-export (or rename a blob) and watch for:

```
Removing stale staged file /data/export/Resource.parquet/part-...
```

## 10. Teardown

```bash
podman stop mcp && podman rm mcp
podman volume rm mcp-data mcp-duckdb
podman rmi mcp-server:local
```

The volumes are the only state; nothing was written to the host except
whatever you bind-mounted read-only.

## 11. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Build fails at `COPY docs/` | no `docs/` in the build context | create it with the two JSONs (section 2) |
| Build fails at first `uv sync --frozen` | `uv.lock` points at unreachable URLs | `uv lock` inside the network |
| Build fails: no interpreter for Python 3.12 | the base image carries a different version | pass a matching `BASE_IMAGE` and `PYTHON_VERSION` |
| Staging: permission denied writing `/data` | volume owned by root, container runs as uid 1000 | add `:U` to the volume (section 6) |
| Bind mount reads as empty or permission denied | SELinux label | add `:Z` (writable) or `:ro,Z` (read-only) |
| `Parquet staging not configured -- skipping` then no data | the staging vars are not in the env file podman was given | `podman exec mcp printenv \| grep STAGE` |
| `No blobs to stage under ...` | prefix does not match the export | check against `az storage blob list` |
| `No parquet files match ... skipping` | `MCP_PARQUET_SOURCES` disagrees with the staged paths | usually `Entitlement` vs `entitlement` |
| Container runs, curl from the host hangs | `MCP_HOST` is 127.0.0.1 inside the container | set `MCP_HOST=0.0.0.0` |
| curl works locally, agent host cannot connect | firewalld | `firewall-cmd --add-port=8000/tcp` |
| Agent: `auth=off` in the startup line | `MCP_SERVER_TOKEN` unset on the agent host | it is the agent's `.env`, not the container's |
| Agent: 401 with a token you believe is right | mismatch with `MCP_AUTH_TOKENS` | `podman exec mcp printenv MCP_AUTH_TOKENS` |
| `podman logs` shows nothing | the container exited | `podman logs mcp` still works after exit; `podman ps -a` for the status |

One honest note on the whole rig: there is no TLS here, so the bearer
token crosses between your two hosts in cleartext. Acceptable for a
closed validation rig, and the one difference from AKS worth keeping in
mind -- there the Istio gateway terminates TLS, which is why the
cluster can afford the same static-token design.
