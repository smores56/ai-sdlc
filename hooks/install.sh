#!/bin/sh
# Point a state checkout at the tool's hooks, so one copy gates every estate.
# Usage: install.sh [state-checkout]   (default: the current directory)
set -eu

state=${1:-.}
here=$(cd "$(dirname "$0")" && pwd)
if [ ! -f "$state/flow.toml" ]; then
    echo "install: $state is not a state checkout (no flow.toml)" >&2
    exit 1
fi
git -C "$state" config core.hooksPath "$here"
echo "hooks installed: $state -> $here"
