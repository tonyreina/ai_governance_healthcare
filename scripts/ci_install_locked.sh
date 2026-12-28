#!/usr/bin/env bash
# Install a package for its tests the way its image is built: exactly its lock (D-109).
#
#   scripts/ci_install_locked.sh server [mcp ...]
#
# Each directory's requirements.txt is the hash-pinned lock its Dockerfile installs.
# CI used to run `pip install -e "<dir>[dev]"`, which resolves the newest release in
# the pyproject range: the tests then ran on packages no image shipped (mcp 2.4 reached
# CI while the image held 2.3.0).
#
# 1. the lock, verified by hash;
# 2. the project itself and its test tools (what the lock satisfies is left alone);
# 3. the lock again, so a test tool that pulled a locked package forward is put back;
# 4. pip check, so a test tool that cannot live with the lock is a failure, not a
#    silent mismatch. Run once per directory: with more than one, the last lock wins
#    a shared package and pip check says if the others cannot accept it.
#
# tests/test_workflows.py checks that CI installs through this script and that the
# steps above are here.
set -euo pipefail

if [ "$#" -eq 0 ]; then
    echo "usage: $0 <dir> [<dir> ...]" >&2
    exit 2
fi

locks=()
projects=()
for dir in "$@"; do
    locks+=(-r "$dir/requirements.txt")
    projects+=(-e "$dir[dev]")
done

pip install --require-hashes --no-deps "${locks[@]}"
pip install "${projects[@]}"
pip install --require-hashes --no-deps "${locks[@]}"
pip check
