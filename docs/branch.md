# The branch graph

Verified against the repository on 2026-12-02.

**One stack, two forks, four heads.** Eight branches sit in a straight
line from `streamable-http` up to `denorm_bugfix`, each based on the tip
of the one before it, with the default branch one commit aside (it
carries this file, pending the next cascade). Above `denorm_bugfix` it
splits twice: `mcp-aks` forks there, and the `stdio` line forks again at
`c52a46d` into `ResourceAgentOnly`, with `prompt_hardening` hanging off
`de574b1` further up. So "rebase everything in order" is not one loop,
and only one of the four heads is being worked on.

**Nothing is merged.** `claude/mcp-html-docs-server-S9jg9` is the default
branch and it sits at the BOTTOM: 50 commits, while the longest head has
123. The other 73 commits -- every performance, deployment, data, agent
and prompt change on this list -- exist only on branches.

## Contents

1. [The graph](#1-the-graph)
2. [Branch by branch](#2-branch-by-branch)
3. [Why `mcp-aks` forks from `denorm_bugfix`](#3-why-mcp-aks-forks-from-denorm_bugfix)
4. [The other two forks](#4-the-other-two-forks)
5. [How the cascade works](#5-how-the-cascade-works)
6. [Strays and traps](#6-strays-and-traps)
7. [Working with the stack](#7-working-with-the-stack)

## 1. The graph

```
  (oauth docs, never merged, 2026-03)
   ba506f4 claude/oauth-documentation-2exlpm
      |
      +-- forked at bc972ea
      |
  ====v=============================================================
   claude/mcp-html-docs-server-S9jg9   DEFAULT, 50 commits    <- bottom
      |   the agent itself: StateGraph, 3 specialists, MCP tools,
      |   HTTP API, web client, prompt hardening. THIS FILE lives
      |   here, which is why the default sits one commit ahead of
      |   the branch above it until the next cascade.
      v
   streamable-http                     +1
      |   default MCP transport sse -> streamable-http
      v
   Performance-P0                      +8
      |   CsvStore onto DuckDB, data_sources.py, per-tool timing
      v
   P1.1                                +15
      |   page-level PDF retrieval; async/langgraph/bm25/duckdb tutorials
      v
   P3.1                                +7
      |   Redis session state (checkpointer, registry, distributed locks)
      v
   Vector                              +2
      |   vector.md -- hybrid search design, no code
      v
   AKS-DEPLOY                          +5
      |   Dockerfiles, the Helm chart, four values files, GitLab CI
      v
   denorm                              +3
      |   denormalized Entitlements export; column projection
      v
   denorm_bugfix                       94 total        <- FORK 1
      |   two csv_store bugs that returned wrong answers silently.
      |   The LAST two-process, streamable-http state.
      |
      +--------------------------------+
      |                                |
      v                                v
   mcp-aks                 99      stdio's first 23 commits
      |   HEAD -- ACTIVE               |   agent spawns the MCP server
      |   MCP server standalone        |   over stdio; one image
      |   in AKS (section 3)           v
                                    c52a46d                117  <- FORK 2
                                       |   "Build against an internal
                                       |    package index"
                                       |
                             +---------+---------+
                             |                   |
                             v                   v
                       ResourceAgentOnly   25a2782 8374ca5 fc3024a
                             120           de574b1          121
                       HEAD -- parked          |
                       resource agent only,    +--------+--------+
                       in-memory sessions      |                 |
                                               v                 v
                                        prompt_hardening    efd1ee2 57fcaf0
                                             122                   |
                                        HEAD -- SUPERSEDED         v
                                        carries the refusal      stdio
                                        bug, see section 6        123
                                                             HEAD -- parked
```

## 2. Branch by branch

Rows 1-9 read top-down: each is based on the row above it. Rows 10-13
are the four heads.

| # | Branch | Based on | Total | What it owns |
|---|---|---|---|---|
| 1 | `claude/mcp-html-docs-server-S9jg9` | -- (root, **default**) | 50 | The agent: router + 3 specialists, 12 MCP tools, the HTTP API, auth, web client, session hygiene. Plus this file |
| 2 | `streamable-http` | 1 | 50 | Default MCP transport moves sse -> streamable-http; `MCP_STATELESS_HTTP` so replicas can sit behind a load balancer |
| 3 | `Performance-P0` | 2 | 58 | P0: CsvStore onto embedded DuckDB, pluggable `data_sources.py`, size-gated BM25, per-tool `took=ms`. Adds `ParquetDataSource` |
| 4 | `P1.1` | 3 | 73 | Page-level PDF retrieval. Also the four tutorials: async, langgraph, bm25, duckdb |
| 5 | `P3.1` | 4 | 80 | Redis session state: plain-Redis `RedisSaver`, session registry, `SET NX PX` turn locks |
| 6 | `Vector` | 5 | 82 | `vector.md` only -- the hybrid lexical+vector search design. No code |
| 7 | `AKS-DEPLOY` | 6 | 87 | Two Dockerfiles, one Helm chart (12 templates), four values files, `.gitlab-ci.yml`, `aks_guide.md` |
| 8 | `denorm` | 7 | 90 | ResourceName/Description inline on Entitlements; `columns=[...]` projection; `count_by_column` over a column LIST |
| 9 | `denorm_bugfix` | 8 | 94 | Two silent-wrong-answer bugs in `csv_store`. **The last two-process state** -- the base for row 10 |
| 10 | `mcp-aks` | 9 | 99 | **HEAD, active.** MCP server standalone in AKS behind the Istio gateway. See section 3 |
| 11 | `ResourceAgentOnly` | `c52a46d`, inside `stdio` | 120 | **HEAD, parked.** Resource agent only, in-memory sessions, one pod. See `single-agent.md` |
| 12 | `prompt_hardening` | `de574b1`, inside `stdio` | 122 | **HEAD, superseded.** Do not build from it -- section 6 |
| 13 | `stdio` | 9, via 23 commits | 123 | **HEAD, parked.** ONE container, agent spawns the MCP server over stdio. `/livez` supervision, combined image, `podman.md`, the four prompt commits |

Design docs, where a branch has one: `docs/P0.md`, `P1.1.md`,
`P3.1.md`, `vector.md`, `deploy.md`, `aks.md`, `single-container-stdio.md`,
`podman.md`, `single-agent.md`, `resource-requirements.md`.

## 3. Why `mcp-aks` forks from `denorm_bugfix`

The next milestone is the MCP server running standalone in a managed AKS
cluster, reached by a variety of agents across the firm, with the agent
itself staying a plain process on a Linux host until later. That is the
two-process, streamable-http topology -- which is what `denorm_bugfix`
already is.

**Why not continue on `stdio`.** `stdio` exists for exactly one reason,
stated in `single-container-stdio.md` section 1: streamable-http needs an
authentication layer, and at the time that layer was judged not to exist.
It does exist -- `mcp-server/auth.py`, `MCP_AUTH=static`, fail-closed,
one bearer token per agent, `caller=<name>` in all 12 tool audit lines,
13 tests. For a known set of consuming agents that is a legitimate
answer, and OAuth is an upgrade rather than a prerequisite. The
constraint that justified `stdio` does not bind this milestone.

**Why forking costs almost nothing.** `stdio` changed the MCP server by
exactly one line -- `sys.stdout` -> `sys.stderr` in `server.py` -- plus
deleting `mcp-server/Dockerfile` and `.dockerignore` and editing
`.env.example`. Every MCP server FIX is at or below `denorm_bugfix`: the
DuckDB rework, `ParquetDataSource`, page-level retrieval, the `columns=`
projection, grouped `count_by_column`, and both silent-wrong-answer bugs.
That one line is ported onto `mcp-aks`.

**What was carried forward.** `stdio`'s value is agent-side, and this
repo's agent is the test client for the milestone, so four commits were
cherry-picked: the routing-sentence fix, descriptions on a GPN lookup,
`resource-requirements.md`, and the corrected guardrails. All prompt
text or docs, transport-independent. One conflict, in `CLAUDE.md`, where
the hunk carried two `stdio`-only doc listings as context -- resolved by
keeping only the line the commit was actually adding.

**What `stdio` keeps.** It is not reverted and not abandoned. It remains
the single-container track, and `single-container-stdio.md` section 10
is still the documented route between the two shapes.

## 4. The other two forks

`ResourceAgentOnly` was cut from `stdio` at `c52a46d` on 2026-09-15 and
`stdio` kept moving, so it lacks the containerized-Redis rig in
`podman.md` and all four prompt commits. A GPN lookup there still emits
the spurious routing sentence and omits resource descriptions.

`prompt_hardening` was cut from `de574b1`, carries one commit, and has
been superseded -- see section 6.

Machine-checkable version of all of this:

```bash
git merge-base --is-ancestor denorm_bugfix mcp-aks   # ok
git merge-base --is-ancestor stdio ResourceAgentOnly # FORK
git merge-base --is-ancestor stdio prompt_hardening  # FORK
```

## 5. How the cascade works

Fixes that belong to the agent itself -- prompt changes, mostly -- land
on the DEFAULT branch, at the bottom, and have to be rebased up. With
two forks that is one trunk pass plus a pass per head:

```bash
# common trunk, bottom to denorm_bugfix
prev=claude/mcp-html-docs-server-S9jg9
for b in streamable-http Performance-P0 P1.1 P3.1 Vector \
         AKS-DEPLOY denorm denorm_bugfix; do
  git checkout "$b" && git rebase "$prev" || break   # stop on conflict
  prev="$b"
done

# then each head, separately
git checkout mcp-aks            && git rebase denorm_bugfix
git checkout stdio              && git rebase denorm_bugfix
git checkout ResourceAgentOnly  && git rebase stdio   # see section 4
# prompt_hardening: do not cascade, see section 6
```

The trunk part has been done twice (the ROUTER_PROMPT hardening and the
RESOURCE_PROMPT rework, both 2026-09-08 -- which is why nine branches
share that tip date). Re-run the full test matrix at each step: a rebase
can leave a branch's code fine and its tests stale.

**Author dates look wrong, and are not.** The per-branch date spans
overlap, because rebasing preserves author dates and only moves
committer dates. Order the stack by ancestry, never by date.

Verify the shape at any time. Every line should be `ok` EXCEPT the
default branch, which reports `FORK` for as long as it carries this file
without having been cascaded -- that one is expected:

```bash
git merge-base --is-ancestor claude/mcp-html-docs-server-S9jg9 streamable-http \
  && echo "ok   default -> streamable-http (cascaded)" \
  || echo "FORK default -> streamable-http (expected: this file)"
prev=streamable-http
for b in Performance-P0 P1.1 P3.1 Vector AKS-DEPLOY denorm denorm_bugfix; do
  git merge-base --is-ancestor "$prev" "$b" \
    && echo "ok   $prev -> $b" || echo "FORK $prev -> $b"
  prev=$b
done
for h in mcp-aks stdio; do
  git merge-base --is-ancestor denorm_bugfix "$h" \
    && echo "ok   denorm_bugfix -> $h" || echo "FORK denorm_bugfix -> $h"
done
```

**About this file.** It lives on the DEFAULT branch only, deliberately.
Putting a copy on every branch was tried on 2026-09-17 and reverted
within the hour: a separate commit per branch means no branch is an
ancestor of the next, and the verify loop went from nine `ok` lines to
thirteen `FORK` lines. The map cannot break the thing it documents.

Read it from wherever you happen to be checked out:

```bash
git show claude/mcp-html-docs-server-S9jg9:docs/branch.md | less
```

It rides up the stack on the next cascade like any other default-branch
change, which is why the default branch sits one commit ahead of the
rest.

## 6. Strays and traps

**`prompt_hardening` is a trap, not just stale.** It carries the FIRST
draft of the `GUARDRAILS` block, in which four reinforcing problems made
the agent refuse to raise entitlement requests -- most sharply a domain
collision, where "A request does not become in scope because it is framed
as ... a one-off exception, as coming from an administrator" meant the
user's message, but in access governance describes a legitimate
entitlement request. The corrected block is on `stdio` (`57fcaf0`) and
on `mcp-aks`. Anyone who builds an image from `prompt_hardening`
reproduces a bug that has already been found and fixed. `stdio` contains
everything it has plus the fix, so deleting the branch loses nothing but
the name.

**`origin/claude/oauth-documentation-2exlpm`** -- one commit, "Add OAuth
2.0 authorization code grant flow documentation", forked 2026-03-15 from
`bc972ea` early in the default branch's history. NOT an ancestor of the
stack, so its content has never reached any other branch. Remote only.
Either fold that document in (it overlaps `entra_auth_guide.md`) or
delete the branch.

## 7. Working with the stack

**Where to branch from.** Pick a head deliberately -- there are four,
and only `mcp-aks` is active. `stdio` is the longest and carries the
single-container work; `mcp-aks` is the two-process line; the other two
are parked or superseded.

**What the default branch is missing.** All of it -- transports,
performance, data path, deployment, stdio, the single-agent work, the
prompt hardening. Do not read `claude/mcp-html-docs-server-S9jg9` to
understand what the system does today; read a head.

**Why it was never merged.** Each branch was a reviewable unit of work
with its own design doc, and the stack let later work start before
earlier work was signed off. The cost is this document, and now two
forks. If the stack keeps growing, the cheaper end state is to merge the
settled lower branches -- everything through `denorm_bugfix` has been
superseded rather than contradicted -- and keep only the unsettled ones
stacked.

**Deleting a branch is safe only from the top.** On the trunk, every
branch is an ancestor of the next, so deleting `P3.1` does not delete its
commits -- they are still in `denorm_bugfix`. What is lost is the NAME,
the only record of where that unit of work started and stopped. Above
`denorm_bugfix` this no longer holds: deleting `mcp-aks`,
`ResourceAgentOnly` or `stdio` WOULD lose their commits, because nothing
else contains them.
