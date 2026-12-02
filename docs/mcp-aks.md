# MCP server standalone on AKS -- validation runbook

Branch `mcp-aks`. The MCP server runs in the cluster on its own and
serves agents elsewhere; the test agent stays a plain process on a
Linux host. Design: [aks.md](aks.md) section 12 scenario B.

This is the Phase 4 checklist, split honestly into what has already
been proven and what only the cluster can answer. Everything in
section 1 was run; everything from section 2 needs your infrastructure
and credentials.

## Contents

1. [Already verified off-cluster](#1-already-verified-off-cluster)
2. [Pre-flight: four questions about the cluster](#2-pre-flight-four-questions-about-the-cluster)
3. [Build and push the image](#3-build-and-push-the-image)
4. [Secrets](#4-secrets)
5. [Deploy](#5-deploy)
6. [Verify in the cluster](#6-verify-in-the-cluster)
7. [Verify from the Linux host](#7-verify-from-the-linux-host)
8. [The two checks that are easy to skip](#8-the-two-checks-that-are-easy-to-skip)
9. [Rollback](#9-rollback)

## 1. Already verified off-cluster

| Check | Result |
|---|---|
| `helm lint`, all four values files | 0 failed |
| `helm template`, both tiers, dev/test/uat/prod | 10 / 12 / 13 / 13 objects -- unchanged from before the chart rework |
| `helm template`, MCP-only overlay | 9 objects, zero `agnes-agent` references |
| initContainer gone from the rendered Deployment | confirmed absent |
| staging env rendered into the ConfigMap | all five `MCP_PARQUET_STAGE_*` present |
| `SecretProviderClass` for an MCP-only release | requests `mcp-auth-tokens` only |
| Gateway renders HTTPS/443 with `SIMPLE` TLS | confirmed |
| VirtualService route timeout | `120s`, not Envoy's 15s default |
| NetworkPolicy with the agent tier off | admits the gateway namespace only |
| Entry point: staging phase then server | both phases in one stderr stream |
| Static auth gate | no token 401, wrong token 401, valid token 200 |
| Tool discovery over authenticated streamable-http | 12 tools, via the same client libraries the agent uses |
| Per-caller audit identity | `list_datasets caller=agnes took=0.1ms` |
| Staging marker protocol | unit tested: restart skips, re-export re-stages, partial download leaves no marker |

Not verified anywhere off-cluster, because it needs real credentials
or a container runtime:

- a real `podman build` against the internal registry and PyPI mirror
- a real blob download, so the credential chain and the staging
  duration are both unmeasured
- anything about the mesh

## 2. Pre-flight: four questions about the cluster

Run these before deploying. Each one can invalidate an assumption the
chart makes.

**Is the Istio API group what the chart uses?** The templates declare
`networking.istio.io/v1`. That exists from Istio 1.22; older revisions
serve `v1beta1` and `v1alpha3`. A mismatch fails at apply time with
"no matches for kind".

```bash
kubectl api-resources --api-group=networking.istio.io
```

**Does the internal gateway exist, and is it internal?** The chart
binds by selector to the add-on's managed gateway and creates neither
it nor its load balancer. The add-on's gateways are opt-in.

```bash
az aks show -g <rg> -n <cluster> --query serviceMeshProfile
kubectl get svc -n aks-istio-ingress
kubectl get pods -n aks-istio-ingress --show-labels
```

Confirm the Service has a PRIVATE IP, and that the pod labels match
`istio.gateway.selector` in values (default
`istio: aks-istio-ingressgateway-internal`).

**Which revision, and is the namespace labelled?** Injection keys on
the revision label, not `istio-injection=enabled`.

```bash
kubectl get ns <namespace> --show-labels | grep istio.io/rev
```

Labelled already -> leave `istio.revision` empty. Not labelled -> set
it, which stamps the pod instead.

**Are native sidecars on?** This is the one that can cost a day. If
the proxy runs as an ordinary container rather than a
`restartPolicy: Always` initContainer, network-using initContainers
hang -- which is exactly why staging was moved into the main
container. The move means this no longer blocks us, but it is worth
knowing which world you are in.

```bash
kubectl get pod <any-injected-pod> -o jsonpath='{.spec.initContainers[*].name}'
```

## 3. Build and push the image

One image. `agent-client/Dockerfile` is deliberately untouched this
milestone.

```bash
cd mcp-server
podman build \
  --build-arg BASE_IMAGE=<registry>/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://<mirror>/simple \
  -t <registry>/agnes/mcp-server:$(git rev-parse --short HEAD) .
podman push <registry>/agnes/mcp-server:$(git rev-parse --short HEAD)
```

If the build dies at the first `uv sync --frozen`, the lockfile is the
cause: `uv.lock` records exact artifact URLs, so one generated outside
your network points at `files.pythonhosted.org`. Regenerate it inside:

```bash
cd mcp-server && uv lock && git add uv.lock
```

## 4. Secrets

An MCP-only release needs exactly ONE Key Vault secret, because the
agent-side four are gated out:

```
mcp-auth-tokens    agnes:<token>,<other-agent>:<token>,...
```

One name:token pair per consuming agent. The name is the label that
appears in every tool audit line, so make it the agent's real name --
that is the per-consumer attribution you will want later.

The managed identity bound to the `agnes` service account needs Key
Vault **get** on that secret and **Storage Blob Data Reader** on the
parquet account. Unchanged from the initContainer design: the workload
identity label is on the POD, so the main container receives the same
federated token the initContainer used to.

## 5. Deploy

The overlay layers over an environment file; both are needed.

```bash
helm upgrade --install agnes deploy/chart \
  -f deploy/values-dev.yaml \
  -f deploy/values-mcp-only.yaml \
  --set image.tag=$(git rev-parse --short HEAD) \
  --set istio.host=mcp-dev.internal.example.com \
  --set istio.tlsSecretName=<secret-in-gateway-namespace> \
  --set istio.revision=<asm-1-xx>
```

Render it first if you want to read what goes in:

```bash
helm template agnes deploy/chart -f deploy/values-dev.yaml \
  -f deploy/values-mcp-only.yaml --set image.tag=probe | less
```

## 6. Verify in the cluster

```bash
kubectl get pods -l app.kubernetes.io/component=mcp
kubectl logs <pod> -c mcp-server | head -30
```

The log should show the staging phase and then the server, in that
order, in one stream. What each outcome means:

| Log line | Meaning |
|---|---|
| `Staging N files (X MiB)` then `marker written` | cold start, worked |
| `Staged copy is current -- nothing to download` | the marker matched; a restart skipped the download |
| `Parquet staging not configured -- skipping` | `mcp.parquet.enabled` is false, or the account/container are empty |
| `No blobs to stage under ...` | prefix does not match the export layout. Hard error on purpose: the alternative is a server with no data answering every query with "nothing found" |
| `Parquet staging FAILED` | credential or network problem; the traceback is above it |

A staging failure is a `CrashLoopBackOff` on `mcp-server`, not a stuck
`Init` container -- that is the one diagnosability cost of moving
staging into the main container, so read the logs rather than the pod
phase.

Then the route:

```bash
kubectl get gateway,virtualservice
kubectl describe virtualservice agnes-mcp
```

## 7. Verify from the Linux host

Point the agent at the internal name. No code change -- `stdio` never
removed streamable-http, and this branch defaults to it.

```bash
# agent-client/.env
MCP_TRANSPORT=streamable-http
MCP_SERVER_URL=https://mcp-dev.internal.example.com/mcp
MCP_SERVER_TOKEN=<the agnes token from mcp-auth-tokens>
```

Prove the hops in order, so a failure localises:

```bash
# DNS resolves to the internal LB's private IP
getent hosts mcp-dev.internal.example.com

# the gate rejects an unauthenticated caller
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  https://mcp-dev.internal.example.com/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
# -> 401

# and accepts the real one
# ... same call with -H 'Authorization: Bearer <token>'  -> 200
```

Then a full turn through the agent: a GPN lookup. It should come back
with one block per right, each carrying its description, and no
routing sentence appended.

Confirm the attribution landed:

```bash
kubectl logs <pod> | grep 'caller=' | tail
```

## 8. The two checks that are easy to skip

**Measure the startupProbe budget.** `mcp.startupProbe` is 30 x 10s =
300s, and that window was sized when it only had to cover ingest.
It now covers the blob download too. Time a cold start against a real
export:

```bash
kubectl delete pod -l app.kubernetes.io/component=mcp
kubectl get pods -l app.kubernetes.io/component=mcp -w
```

If it is anywhere near 300s, raise `failureThreshold` -- a probe that
expires mid-staging restarts the container, which starts the download
again from nothing.

**Restart a container and confirm the marker holds.** This is the
regression the marker protocol exists to prevent, and the only way to
see it is to do it:

```bash
kubectl exec <pod> -c mcp-server -- kill 1
kubectl logs <pod> -c mcp-server --previous | tail -5
kubectl logs <pod> -c mcp-server | head -5     # expect "Staged copy is current"
```

A re-download here means the marker is not surviving, and every
liveness restart will re-pull the whole export.

## 9. Rollback

```bash
helm history agnes
helm rollback agnes <previous-revision>
```

The chart is the only thing that changed shape; the image is additive
(the entry point stages and then does exactly what the old CMD did
with staging unconfigured). To go back to the two-tier shape, drop the
`-f deploy/values-mcp-only.yaml` and the agent returns with its
ConfigMap, Service, PDB and ingress.
