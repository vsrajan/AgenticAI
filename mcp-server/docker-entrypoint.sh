#!/bin/sh
# Container entry point: stage the parquet data, then become the server.
#
# Staging used to be an initContainer running the az cli. Under a
# service mesh the sidecar proxy is not running while initContainers
# execute, so an initContainer that needs the network can hang -- this
# runs in the main container instead and depends on nothing the
# platform may or may not provide.
#
# Two phases on purpose, not one Python process: a staging failure
# exits here with its own message and a non-zero code, so "could not
# fetch the data" stays distinguishable from "the server crashed".
# With staging unconfigured, stage-parquet logs that and exits 0, so
# local runs and the CSV path are unaffected.
set -e

uv run --no-sync stage-parquet

# exec, so the server becomes PID 1 and receives SIGTERM directly --
# without it the shell would hold PID 1 and swallow the signal, and
# the pod would wait out its full termination grace period on every
# rollout.
exec uv run --no-sync mcp-docs-server
