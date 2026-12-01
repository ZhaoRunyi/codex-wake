#!/usr/bin/env bash
# Read the recipient's remote tip. The watcher supplies a timeout.
set -euo pipefail

if [[ $# != 1 ]]; then
    echo "Usage: probe.sh RELAY_CHECKOUT" >&2
    exit 2
fi

repo=$1
agent=$(git -C "$repo" config --local --get relay.agent)
if [[ ! "$agent" =~ ^[a-z][a-z0-9-]*$ ]]; then
    echo "Set relay.agent in this checkout to its roster ID." >&2
    exit 2
fi

ref="refs/heads/notify/$agent"
seen=$(git -C "$repo" rev-parse --verify "refs/relay/seen/$agent")
remote=$(GIT_TERMINAL_PROMPT=0 git -C "$repo" ls-remote --exit-code --refs origin "$ref")
read -r tip reported_ref <<< "$remote"
if [[ "$reported_ref" != "$ref" || -z "$tip" ]]; then
    echo "Missing remote notification ref." >&2
    exit 2
fi

if [[ "$tip" == "$seen" ]]; then
    echo WAITING
else
    echo READY
fi
