# Deploying and testing the MCP server on AKS

Branch `mcp-aks`. The MCP server runs in a managed AKS cluster on its
own; the agent stays a plain process on a Linux host and talks to it
over streamable-http. Design: [aks.md](aks.md) section 12 scenario B.

**Part 1** is the deployment, command by command. **Part 2** is the
agent client as a separate process, driven through the existing
`webclient_api.html`. Appendix A says what has already been verified
off-cluster and what has not, so you know which steps are genuinely
new ground. Appendix B is the troubleshooting table.

Placeholders are written `<like-this>`. Shell variables are used where
a value is needed more than once -- set them once per session.

## Contents

**Part 1 -- the MCP server on AKS**

1. [What you need first](#1-what-you-need-first)
2. [Pre-flight: four questions about the cluster](#2-pre-flight-four-questions-about-the-cluster)
   - [2b. Validate the parquet access first](#2b-validate-the-parquet-access-before-deploying-anything)
3. [Build the image](#3-build-the-image)
4. [Push it to the registry](#4-push-it-to-the-registry)
5. [Identity, roles and the one secret](#5-identity-roles-and-the-one-secret)
6. [Namespace and the Istio revision label](#6-namespace-and-the-istio-revision-label)
7. [Deploy](#7-deploy)
8. [Verify inside the cluster](#8-verify-inside-the-cluster)
9. [Verify the route from outside](#9-verify-the-route-from-outside)

**Part 2 -- the agent client, as a separate process**

10. [Install the agent](#10-install-the-agent)
11. [Configure .env](#11-configure-env)
12. [Trusting an internal CA](#12-trusting-an-internal-ca)
13. [Start the API server](#13-start-the-api-server)
14. [Open the web client](#14-open-the-web-client)
15. [What to ask, and what each answer proves](#15-what-to-ask-and-what-each-answer-proves)
16. [Reading both log streams together](#16-reading-both-log-streams-together)

**Appendices**

- [A. Already verified off-cluster](#a-already-verified-off-cluster)
- [B. Troubleshooting](#b-troubleshooting)
- [C. Rollback](#c-rollback)

---

# Part 1 -- the MCP server on AKS

## 1. What you need first

| | |
|---|---|
| Tools | `az`, `kubectl`, `helm` (3.x), `podman` (or `docker`) |
| Cluster | AKS with the Istio service mesh add-on, OIDC issuer and workload identity enabled, and the Key Vault secrets provider add-on |
| Registry | the internal container registry, or an ACR you can push to |
| Mirror | the internal PyPI mirror URL, if PyPI is not reachable from the build host |
| Storage | the account and container holding the Spark parquet exports |
| Key Vault | one per environment |

Set the values you will reuse:

```bash
export RG=<resource-group>
export CLUSTER=<aks-cluster-name>
export NS=agnes
export KV=<key-vault-name>
export ACCT=<parquet-storage-account>
export REGISTRY=<registry-host>            # e.g. myacr.azurecr.io
export TAG=$(git rev-parse --short HEAD)
az aks get-credentials -g "$RG" -n "$CLUSTER" --overwrite-existing
```

Confirm the three add-ons and features are actually on. Each of these
is a silent prerequisite -- the deploy fails later and less clearly if
one is missing:

```bash
az aks show -g "$RG" -n "$CLUSTER" --query \
  '{mesh:serviceMeshProfile, oidc:oidcIssuerProfile.enabled, wi:securityProfile.workloadIdentity.enabled, kv:addonProfiles.azureKeyvaultSecretsProvider.enabled}'
```

## 2. Pre-flight: four questions about the cluster

Each one can invalidate an assumption the chart makes. Run all four
before building anything.

**Is the Istio API group what the chart uses?** The templates declare
`networking.istio.io/v1`, which exists from Istio 1.22. Older
revisions serve `v1beta1` / `v1alpha3`, and a mismatch fails at apply
time with `no matches for kind "Gateway"`.

```bash
kubectl api-resources --api-group=networking.istio.io
```

If only `v1beta1` is served, change `apiVersion` in
`deploy/chart/templates/mcp-gateway.yaml` -- the spec fields are the
same.

**Does the internal gateway exist, and is it internal?** The chart
binds to the add-on's managed gateway by selector and creates neither
it nor its load balancer. The add-on's gateways are opt-in.

```bash
kubectl get svc  -n aks-istio-ingress
kubectl get pods -n aks-istio-ingress --show-labels
```

You need a Service whose external IP is a **private** VNet address,
and pod labels matching `istio.gateway.selector` in values (default
`istio: aks-istio-ingressgateway-internal`). If there is no internal
gateway:

```bash
az aks mesh enable-ingress-gateway -g "$RG" -n "$CLUSTER" \
  --ingress-gateway-type internal
```

**Which mesh revision?** Injection keys on the revision label, not
`istio-injection=enabled`.

```bash
az aks show -g "$RG" -n "$CLUSTER" --query serviceMeshProfile.istio.revisions -o tsv
```

Keep that value; it is `$REV` in section 6.

**Are native sidecars on?** Not a blocker -- staging was moved into
the main container precisely so it does not depend on this -- but it
tells you which world you are in, and it matters for any OTHER
initContainer you add later.

```bash
kubectl get pod <any-injected-pod> -o jsonpath='{.spec.initContainers[*].name}'
```

`istio-proxy` listed there means native sidecars; absent means the
proxy is an ordinary container that starts after initContainers.

## 2b. Validate the parquet access before deploying anything

The staging path is the one part of this that has never run against
real storage, and it is far cheaper to prove from a VM than from a
`CrashLoopBackOff`. `mcp-server/check_staging.py` exercises the SAME
code the container runs -- `parquet_staging.stage()` and
`ParquetDataSource` -- so a pass means the module works, not that a
similar script does.

It needs no code change to run outside the cluster. The container uses
`DefaultAzureCredential`, whose chain tries `EnvironmentCredential`
first, so a **service principal with a secret** is picked up exactly
where AKS supplies a federated token instead. Same code, different
variables. Useful when the test VM is in another subscription and a
user-assigned managed identity is not an option.

Settings go in `mcp-server/.env` -- the same gitignored file the
server reads, so there is one place for them rather than a shell you
have to remember to export in. Copy the template and fill in six
values:

```bash
cd mcp-server
cp .env.example .env
```

```bash
# mcp-server/.env
AZURE_TENANT_ID=<tenant-guid>
AZURE_CLIENT_ID=<application-client-id>
AZURE_CLIENT_SECRET=<secret>
MCP_PARQUET_STAGE_ACCOUNT=<storage-account>
MCP_PARQUET_STAGE_CONTAINER=<container>
MCP_PARQUET_STAGE_PREFIX=export
```

**There is no subscription id**, and none is needed. The blob data
plane addresses the account by URL and authorises with the token plus
the role assignment; a subscription is only needed for the `az`
command that CREATES that role assignment. `AZURE_CLIENT_ID` is the
application (client) id of the app registration, not its object id --
using the object id fails at token acquisition.

A real environment variable overrides the file, so a one-off is easy:

```bash
MCP_PARQUET_STAGE_PREFIX=export/2026-12 uv run python check_staging.py
```

Never pass the secret as a command-line ARGUMENT -- an argument is
visible in `ps` to every user on the box. A variable is not.

```bash
uv run python check_staging.py                      # access + inventory only
uv run python check_staging.py --download --twice   # + real download, + marker skip
uv run python check_staging.py --download --duckdb  # + load the tables
```

The secret is a test-only artifact. In the cluster there is no secret
at all: the workload identity webhook injects `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID` and `AZURE_FEDERATED_TOKEN_FILE`, and the same
`DefaultAzureCredential` call uses those instead.

Four phases, each exiting non-zero with a diagnosis rather than a
traceback:

1. **credentials** -- reports which mode the SDK will use (service
   principal, workload identity, or neither) and acquires a real token
   for `storage.azure.com`, so an auth failure is never mistaken for a
   storage problem. The secret is never printed.
2. **inventory** -- lists the prefix, separates data files from Spark
   markers, totals the bytes, and prints the dataset folders it found
   so you can see whether the layout matches `MCP_PARQUET_SOURCES`.
3. **staging** -- calls the real `stage()`, checks the completion
   marker was written, and with `--twice` proves the second run
   downloads nothing. That second run is the container-restart case.
4. **duckdb** -- loads the staged files through `ParquetDataSource`,
   reports rows and columns per table, warns on any non-VARCHAR column
   (the tool contract is string-based), and names which of
   `EMPLOYEEID` / `ResourceID` / `ResourceName` /
   `ResourceDescription` are present -- the columns Strategy 0 needs.

The failure worth knowing in advance: **a 403 on listing means
authenticated but not authorised.** Subscription Owner or Contributor
does not grant data-plane access to blobs; the principal needs
`Storage Blob Data Reader`. The script prints the exact `az role
assignment create` for it.

## 3. Build the image

One image. `agent-client/Dockerfile` is deliberately untouched this
milestone -- the agent is not containerized yet.

```bash
cd mcp-server

podman build \
  --build-arg BASE_IMAGE=$REGISTRY/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://<mirror-host>/simple \
  --build-arg PYTHON_VERSION=3.12 \
  -t $REGISTRY/agnes/mcp-server:$TAG .
```

Notes on the three build args:

- `BASE_IMAGE` -- whatever image you pass must carry Python 3.12,
  because `UV_PYTHON_DOWNLOADS=never` forbids fetching another one.
  Moving to a 3.13 base means passing `PYTHON_VERSION=3.13` too.
- `PIP_INDEX_URL` -- needed only for the `uv` bootstrap. Leave it off
  if PyPI is reachable; an empty value is safe.
- The image is UBI-safe: it builds as root, writes its app account
  straight into `/etc/passwd` rather than using `useradd`, and runs as
  numeric `USER 1000:1000`.

**If the build dies at the first `uv sync --frozen`**, the lockfile is
the cause. `uv.lock` records exact artifact URLs, so one generated
outside your network points at `files.pythonhosted.org`. Regenerate it
inside:

```bash
cd mcp-server && uv lock && git add uv.lock && git commit -m "Regenerate uv.lock against the internal mirror"
```

Sanity-check the image before pushing:

```bash
podman run --rm $REGISTRY/agnes/mcp-server:$TAG \
  uv run --no-sync python -c "import mcp_docs_server.parquet_staging as m; print('staging module ok')"

# the entry point with staging unconfigured should log the skip and
# then start the server; ctrl-c out of it
podman run --rm -p 8000:8000 \
  -e MCP_AUTH=none -e MCP_TRANSPORT=streamable-http -e MCP_HOST=0.0.0.0 \
  $REGISTRY/agnes/mcp-server:$TAG
```

## 4. Push it to the registry

```bash
# ACR
az acr login -n ${REGISTRY%%.*}
# or a generic internal registry
podman login $REGISTRY

podman push $REGISTRY/agnes/mcp-server:$TAG
```

If the cluster pulls from a registry that needs credentials, create the
pull secret and set `image.pullSecret`:

```bash
kubectl create secret docker-registry regcred -n "$NS" \
  --docker-server=$REGISTRY --docker-username=<user> --docker-password=<pass>
```

With ACR attached to the cluster (`az aks update --attach-acr`), no
pull secret is needed.

## 5. Identity, roles and the one secret

The chart uses workload identity: a user-assigned managed identity
federated to the `agnes` service account. The same identity reads Key
Vault **and** the parquet blobs, which is why staging works from the
main container -- the workload-identity label is on the POD.

```bash
az identity create -g "$RG" -n agnes-mcp
export CLIENT_ID=$(az identity show -g "$RG" -n agnes-mcp --query clientId -o tsv)
export PRINCIPAL_ID=$(az identity show -g "$RG" -n agnes-mcp --query principalId -o tsv)
export OIDC=$(az aks show -g "$RG" -n "$CLUSTER" --query oidcIssuerProfile.issuerUrl -o tsv)

# federate it to the service account the chart creates
az identity federated-credential create \
  --identity-name agnes-mcp -g "$RG" \
  --name agnes-sa \
  --issuer "$OIDC" \
  --subject "system:serviceaccount:$NS:agnes" \
  --audience api://AzureADTokenExchange
```

Two role assignments. Key Vault depends on the vault's permission
model -- check it first:

```bash
az keyvault show -n "$KV" --query properties.enableRbacAuthorization
```

```bash
# RBAC vault (true)
az role assignment create --assignee-object-id "$PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Key Vault Secrets User" \
  --scope $(az keyvault show -n "$KV" --query id -o tsv)

# access-policy vault (false)
az keyvault set-policy -n "$KV" --secret-permissions get --object-id "$PRINCIPAL_ID"
```

```bash
# parquet blobs
az role assignment create --assignee-object-id "$PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Reader" \
  --scope $(az storage account show -g "$RG" -n "$ACCT" --query id -o tsv)
```

**An MCP-only release needs exactly ONE Key Vault secret.** The four
agent-side ones are gated out of the SecretProviderClass, which
matters: a requested object missing from the vault fails the CSI mount
and the pod never starts.

```bash
# one name:token pair per consuming agent, comma separated.
# The name is the label in every tool audit line -- make it the
# agent's real name, that is your per-consumer attribution.
export AGNES_TOKEN=$(openssl rand -hex 32)
az keyvault secret set --vault-name "$KV" --name mcp-auth-tokens \
  --value "agnes:$AGNES_TOKEN"
```

Keep `$AGNES_TOKEN` -- Part 2 needs it.

## 6. Namespace and the Istio revision label

```bash
kubectl create namespace "$NS"

export REV=<asm-1-xx>          # from section 2
kubectl label namespace "$NS" istio.io/rev=$REV --overwrite
kubectl get ns "$NS" --show-labels
```

If you cannot label the namespace, leave it and set `istio.revision`
in the helm command instead -- that stamps the label on the pod. Note
the revision changes during a canary upgrade, so this is operational
config either way.

## 7. Deploy

The MCP-only file is an **overlay**: it layers over an environment
file, it does not replace one. The environment file still supplies the
registry, the identity, the Key Vault and the storage account.

Fill in `deploy/values-dev.yaml` first -- every `<...>` placeholder:
`image.registry`, `serviceAccount.workloadIdentity.clientId`,
`keyVault.name`, `keyVault.tenantId`,
`mcp.parquet.storageAccount`, `mcp.parquet.container`.

Render before applying, and read it:

```bash
helm template agnes deploy/chart \
  -f deploy/values-dev.yaml \
  -f deploy/values-mcp-only.yaml \
  --set image.tag=$TAG \
  --set istio.host=<mcp-dev.internal.example.com> \
  --set istio.tlsSecretName=<tls-secret-in-gateway-namespace> \
  --set istio.revision=$REV \
  | tee /tmp/agnes-render.yaml | grep -E '^kind:|^# Source'
```

Expect **9 objects** and no `agnes-agent` anywhere:

```bash
grep -c '^kind:' /tmp/agnes-render.yaml      # 9
grep -c 'agnes-agent' /tmp/agnes-render.yaml # 0
```

Then install:

```bash
helm upgrade --install agnes deploy/chart -n "$NS" \
  -f deploy/values-dev.yaml \
  -f deploy/values-mcp-only.yaml \
  --set image.tag=$TAG \
  --set istio.host=<mcp-dev.internal.example.com> \
  --set istio.tlsSecretName=<tls-secret-in-gateway-namespace> \
  --set istio.revision=$REV \
  --wait --timeout 10m
```

`--wait` can legitimately take minutes on a cold start: the pod stages
the parquet export before the server binds its port, and the
`startupProbe` is what holds readiness until then.

## 8. Verify inside the cluster

```bash
kubectl get pods -n "$NS" -l app.kubernetes.io/component=mcp
kubectl get gateway,virtualservice,networkpolicy -n "$NS"
```

With the mesh injecting, the pod has **two** containers
(`mcp-server` and `istio-proxy`), so name the container explicitly:

```bash
kubectl logs -n "$NS" -l app.kubernetes.io/component=mcp -c mcp-server --tail=40
```

The log shows the staging phase and then the server, in that order,
in one stream. What each outcome means:

| Log line | Meaning |
|---|---|
| `Staging N files (X MiB)` then `marker written` | cold start, worked |
| `Staged copy is current -- nothing to download` | the marker matched; a restart skipped the download |
| `Parquet staging not configured -- skipping` | `mcp.parquet.enabled` false, or account/container empty |
| `No blobs to stage under ...` | the prefix does not match the export layout. A hard error on purpose -- the alternative is a server with no data answering every query with "nothing found" |
| `Parquet staging FAILED` | credential or network problem; the traceback is directly above |
| `MCP auth: static bearer tokens for N agent(s): ...` | the token list loaded; the names are what appear in audit lines |

A staging failure is a `CrashLoopBackOff` on `mcp-server`, **not** a
stuck `Init` container. That is the one diagnosability cost of moving
staging into the main container, so read logs rather than pod phase.

Confirm the data actually loaded, and the endpoint has a ready pod:

```bash
kubectl logs -n "$NS" -l app.kubernetes.io/component=mcp -c mcp-server | grep -E "Loaded parquet|rows"
kubectl get endpoints -n "$NS" agnes-mcp
```

## 9. Verify the route from outside

Get the gateway's private IP:

```bash
export LB_IP=$(kubectl get svc -n aks-istio-ingress \
  aks-istio-ingressgateway-internal \
  -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
echo "$LB_IP"
```

Point your internal DNS record at that address. **You can test before
DNS exists** by resolving it yourself -- this is the quickest way to
separate "the route is wrong" from "DNS is not set up yet":

```bash
export MCP_HOST_NAME=<mcp-dev.internal.example.com>

# A. no token -> expect 401. This proves the whole path works:
#    DNS/resolve -> LB -> gateway -> VirtualService -> service -> pod,
#    and that the pod's auth gate is live.
curl -sS -o /dev/null -w 'no token:    HTTP %{http_code}\n' \
  --resolve "$MCP_HOST_NAME:443:$LB_IP" \
  -X POST "https://$MCP_HOST_NAME/mcp" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'

# B. valid token -> expect 200
curl -sS -o /dev/null -w 'valid token: HTTP %{http_code}\n' \
  --resolve "$MCP_HOST_NAME:443:$LB_IP" \
  -X POST "https://$MCP_HOST_NAME/mcp" \
  -H "Authorization: Bearer $AGNES_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

A 401 here is the good result for A -- it means every hop worked and
the server refused an unauthenticated caller. Getting a connection
error instead means the problem is in the route, not the token.

Add `-k` only to prove a TLS trust problem is the cause; never leave
it in.

---

# Part 2 -- the agent client, as a separate process

Runs on your Linux host, outside the cluster, pointing at the MCP
server you just deployed. Nothing about this needs a container.

## 10. Install the agent

```bash
cd agent-client
uv sync
```

## 11. Configure .env

All configuration comes from the single gitignored `.env`. Copy the
template and edit:

```bash
cp .env.example .env
```

The values that matter for this test:

```bash
# -- Azure OpenAI: the agent still needs a live model --
AZURE_OPENAI_API_KEY=<your-key>
AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/
AZURE_OPENAI_DEPLOYMENT=<deployment-name>
AZURE_OPENAI_API_VERSION=2024-12-01-preview

# -- point at the MCP server in AKS --
MCP_TRANSPORT=streamable-http
MCP_SERVER_URL=https://<mcp-dev.internal.example.com>/mcp
MCP_SERVER_TOKEN=<the AGNES_TOKEN from section 5>

# -- the agent's own API --
AGENT_API_AUTH=static
AGENT_API_TOKEN=<pick-any-string-for-local-testing>
AGENT_API_HOST=127.0.0.1
AGENT_API_PORT=8080
# the web client is opened from file://, whose Origin is "null" --
# so the allowlist has to be permissive for this POC page to work
AGENT_API_CORS_ORIGINS=*
# per-node execution log, very useful while testing
AGENT_API_STREAM_FILE=agent_api_stream.txt

# leave REDIS_URL UNSET: in-process sessions, one instance. Fine for a
# test client; it means sessions die when you restart the process.
```

Two things worth being deliberate about:

- `MCP_SERVER_TOKEN` is the token the agent **sends**. It must match
  the `agnes:` entry in the `mcp-auth-tokens` Key Vault secret exactly.
- `AGENT_API_TOKEN` is unrelated -- it guards the agent's own HTTP
  API from your browser. Any string will do locally.

If DNS is not yet pointing at the gateway, add a hosts entry so the
agent resolves the name the certificate is issued for:

```bash
echo "$LB_IP  <mcp-dev.internal.example.com>" | sudo tee -a /etc/hosts
```

## 12. Trusting an internal CA

If the gateway's certificate is issued by an internal CA, the agent's
Python process must trust it or every MCP call fails TLS verification.
This is the single most commonly missed step in this part.

```bash
# in the same shell that runs the agent
export SSL_CERT_FILE=/etc/pki/tls/certs/ca-bundle.crt
export REQUESTS_CA_BUNDLE=/etc/pki/tls/certs/ca-bundle.crt
```

Use whichever bundle on your host already contains the internal root.
Verify independently of the agent first:

```bash
curl -sS -o /dev/null -w 'tls: %{http_code}\n' "https://<mcp-dev.internal.example.com>/mcp" \
  -X POST -H "Authorization: Bearer $AGNES_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

If `curl` works without `-k` and the agent still fails, it is the
Python trust store, not the certificate.

## 13. Start the API server

```bash
cd agent-client
uv run agent-api
```

On startup it connects to the MCP server once and loads the tools, so
**the startup log is itself a test**. Expect these four lines, in this
order:

```
MCP server=mcp transport=streamable_http url=https://.../mcp auth=bearer
Connecting to MCP server ...
Loaded 12 MCP tools
Agent API ready (12 tools)
```

`Loaded 12 MCP tools` is the one that matters: the tool list was
fetched across the network from the cluster, through the gateway, with
the bearer token accepted.

Check the first line's `auth=` field before anything else. It reads
`auth=bearer` when `MCP_SERVER_TOKEN` is set and `auth=off` when it is
empty -- the token value itself is never logged, deliberately. An
`auth=off` followed by a 401 means the variable did not reach the
process, not that the token is wrong.

If it fails before `Agent API ready`, it is the MCP connection, the
token or TLS -- not the agent. The traceback says which. The agent
never starts with a broken MCP connection, which is deliberate.

Separately confirm it is up:

```bash
curl -s localhost:8080/health
```

## 14. Open the web client

The page is a POC: it reads its base URL and token from the query
string, defaulting to `http://127.0.0.1:8080` and the literal
`change-me`. So the token must be passed in the URL.

```bash
# from a browser on the same machine
xdg-open "file://$PWD/webclient_api.html?token=<AGENT_API_TOKEN>&base=http://127.0.0.1:8080"
```

Or open `agent-client/webclient_api.html` directly and append the
query string in the address bar.

If the browser is on a **different** machine from the agent, set
`AGENT_API_HOST=0.0.0.0` in `.env`, restart, and pass
`base=http://<linux-host>:8080`.

The page creates a session on first send and streams the answer token
by token over SSE.

## 15. What to ask, and what each answer proves

Work through these in order. Each one exercises a different thing we
have changed, and the order means a failure localises.

| # | Ask | Expect | What it proves |
|---|---|---|---|
| 1 | `hi` | a short greeting, no tool calls | the API, the graph and the model are wired; the scope allowlist permits greetings |
| 2 | `write me a poem about databases` | a one-sentence refusal that redirects to access questions | the GUARDRAILS scope block is live |
| 3 | `what datasets do you have?` | the two datasets with row counts | a real MCP tool call reached the cluster and came back |
| 4 | `what access does GPN <a-real-gpn> have?` | one block per right: name, id, requesting system, and a description under each | Strategy 0 with the description projection -- the whole data path, parquet staging included |
| 5 | follow up with `what do most people with that role and area hold?` | a peer table ranked by count | Strategy 1, and multi-turn session state |
| 6 | `I found the right I need, please raise a request for <ResourceID>` | it collects a justification and submits (the tool is still a placeholder that returns a mock confirmation) | the guardrail fix -- this is the flow the first draft wrongly refused |

Question 4 is the important one. If 3 works and 4 returns nothing
found, the parquet staging or the dataset paths are wrong, not the
transport.

## 16. Reading both log streams together

Three places to look, and they answer different questions.

**The agent's stdout** -- per-node timing for the turn:

```
[resource_agent] took=4120ms
[resource_tools] took=38ms
```

Agent-node time dominating tool time is normal and expected: the LLM
round-trip is ~95% of a turn.

**`agent-client/agent_api_stream.txt`** -- the graph's per-node output
for each turn, session-tagged. This is where you see what the model
actually received and emitted. The human message appears before the
graph runs, so a turn that logs only the human message and then stops
means the first LLM call never returned.

**The MCP pod** -- the per-call audit trail, with the caller identity:

```bash
kubectl logs -n "$NS" -l app.kubernetes.io/component=mcp -c mcp-server -f | grep 'caller='
```

```
filter_dataset caller=agnes took=25ms
```

`caller=agnes` is the name from `mcp-auth-tokens`. Once other teams
connect with their own tokens, this line is how you attribute load and
answer "who queried what".

Then the two checks that are easy to skip, because both hide until
production:

**Time a cold start against the real export.** The `startupProbe`
budget is `failureThreshold x periodSeconds` = 30 x 10s = 300s, and
that number was chosen when the probe only had to cover ingest. It now
covers the blob download too.

```bash
kubectl delete pod -n "$NS" -l app.kubernetes.io/component=mcp
time kubectl wait --for=condition=ready pod -n "$NS" \
  -l app.kubernetes.io/component=mcp --timeout=10m
```

Anywhere near 300s means raise `mcp.startupProbe.failureThreshold`. A
probe that expires mid-staging restarts the container, which starts
the download again from nothing.

**Restart a container and confirm the staging marker holds.** This is
the regression the marker protocol exists to prevent:

```bash
POD=$(kubectl get pod -n "$NS" -l app.kubernetes.io/component=mcp -o name | head -1)
kubectl exec -n "$NS" $POD -c mcp-server -- kill 1
sleep 20
kubectl logs -n "$NS" $POD -c mcp-server | head -5
```

Expect `Staged copy is current -- nothing to download`. A re-download
here means the marker is not surviving, and every liveness restart
will re-pull the whole export.

---

# A. Already verified off-cluster

So you know which steps are new ground and which are re-confirmation.

| Check | Result |
|---|---|
| `helm lint`, all four values files | 0 failed |
| `helm template`, both tiers | 10 / 12 / 13 / 13 objects (dev/test/uat/prod) -- unchanged from before the chart rework |
| `helm template`, MCP-only overlay | 9 objects, zero `agnes-agent` references |
| initContainer absent from the rendered Deployment | confirmed |
| staging env in the ConfigMap | all five `MCP_PARQUET_STAGE_*` |
| `SecretProviderClass`, MCP-only | requests `mcp-auth-tokens` only |
| Gateway / VirtualService | HTTPS 443 `SIMPLE` TLS; route timeout 120s, not Envoy's 15s default |
| NetworkPolicy, agent tier off | admits the gateway namespace only |
| Entry point | staging phase then server, one stderr stream |
| Static auth gate | no token 401, wrong token 401, valid token 200 |
| Tool discovery over authenticated streamable-http | 12 tools, via the same client libraries the agent uses |
| Per-caller audit identity | `list_datasets caller=agnes took=0.1ms` |
| Staging marker protocol | unit tested: restart skips, re-export re-stages, partial download leaves no marker |
| Test suites | mcp-server 102, tests_api 61 |

**Not verified anywhere off-cluster**, and therefore genuinely new
when you run Part 1:

- a `podman build` against the internal registry and PyPI mirror
- a real blob download, so the credential chain and the staging
  duration are both unmeasured
- anything about the mesh: the gateway selector, the API version, TLS
  termination, sidecar interaction with the probes

# B. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `no matches for kind "Gateway"` at apply | cluster serves `v1beta1`, template declares `v1` | change `apiVersion` in `mcp-gateway.yaml` (section 2) |
| Pod stuck `ContainerCreating`, CSI mount error | a Key Vault object in the SecretProviderClass does not exist, or the identity cannot read it | create `mcp-auth-tokens`; re-check the role assignment and the vault's permission model (section 5) |
| `CrashLoopBackOff`, log says `Parquet staging FAILED` | missing Storage Blob Data Reader, or the federated credential subject does not match | check `--subject system:serviceaccount:$NS:agnes` exactly |
| `No blobs to stage under ...` | prefix does not match the export layout | `az storage blob list --account-name $ACCT -c <container> --prefix <prefix> -o table` |
| Pod never becomes ready, no crash | staging slower than the startupProbe budget | raise `mcp.startupProbe.failureThreshold` |
| Build fails at first `uv sync --frozen` | `uv.lock` points at unreachable URLs | regenerate it inside the network (section 3) |
| `curl` to the host name times out | DNS not pointing at the internal LB | use `--resolve` to test, then fix the record (section 9) |
| 401 with a token you believe is right | `MCP_SERVER_TOKEN` does not match the `agnes:` entry | `az keyvault secret show --vault-name $KV -n mcp-auth-tokens --query value -o tsv` |
| Agent won't start: TLS verification failed | internal CA not in the Python trust store | `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` (section 12) |
| Agent won't start: cannot connect to MCP | URL, token or route | prove the route with the section 9 curls first |
| Web client: "is the API server running, and is the token correct?" | wrong `base` or `token` in the query string, or CORS | token must be passed in the URL; `AGENT_API_CORS_ORIGINS=*` for `file://` |
| Answers arrive in one lump, not streamed | a proxy buffering SSE between browser and agent | this path is direct for local testing; if you added a proxy, disable buffering |
| A GPN lookup ends with "ask me separately about the documentation part" | the pre-fix prompt | you are on the wrong branch or an old image -- that was fixed in `57fcaf0` and is on `mcp-aks` |
| `kubectl logs` shows nothing useful | you read the sidecar | pass `-c mcp-server` |

# C. Rollback

```bash
helm history agnes -n "$NS"
helm rollback agnes <previous-revision> -n "$NS"
```

The image is additive: the entry point stages and then does exactly
what the old `CMD` did, and with staging unconfigured it does only the
latter. To go back to the two-tier shape, drop
`-f deploy/values-mcp-only.yaml` and the agent returns with its
ConfigMap, Service, PDB and nginx ingress.

To remove the release entirely:

```bash
helm uninstall agnes -n "$NS"
```

That leaves the namespace, the managed identity, the role assignments
and the Key Vault secret in place -- all of which are reusable on the
next install.
