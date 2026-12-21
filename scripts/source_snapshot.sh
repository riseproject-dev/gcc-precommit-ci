#!/usr/bin/env bash
# Run from riscv-gnu-toolchain. Only the hosted apply job needs GCC history.
set -euo pipefail

case "$1" in
    archive)
        # Build a self-contained object store. No worktree, credentials, local
        # alternates or history from the hosted GCC clone go into the ZIP.
        [[ "$BASELINE" =~ ^[0-9a-f]{40}$ && "$TIP" =~ ^[0-9a-f]{40}$ ]]
        tmp=$(mktemp -d "$PWD/.snapshot.XXXXXX")
        trap 'rm -rf -- "$tmp"' EXIT
        git init -q --template= "$tmp/gcc"
        git -C "$tmp/gcc" fetch -q --no-tags --depth=1 --no-recurse-submodules \
            --no-write-fetch-head "$PWD/gcc" \
            "$BASELINE:refs/heads/baseline" "$TIP:refs/heads/tip"

        zip -q -ry "$tmp/cache.zip" binutils dejagnu gdb glibc newlib qemu
        (cd "$tmp" && zip -q -0 -r cache.zip gcc/.git)
        mv -- "$tmp/cache.zip" cache.zip
        echo "Source snapshot: $(stat -c %s cache.zip) bytes"
        ;;
    pack)
        # Include all commits of the applied series, even for a three-way
        # merge that used blobs older than either snapshot. An empty range
        # (all patches already applied) produces a valid empty pack.
        [[ "$BASE" =~ ^[0-9a-f]{40}$ ]]
        git -C gcc merge-base --is-ancestor "$BASE" HEAD
        git -C gcc pack-objects --revs --stdout <<< "$BASE..HEAD" > applied.pack
        ;;
    checkout)
        # The expected object ID comes from the hosted job, not the artifact.
        [[ "$BASE" =~ ^[0-9a-f]{40}$ && "$PATCHED" =~ ^[0-9a-f]{40}$ ]]
        git -C gcc cat-file -e "$BASE^{commit}"
        git -C gcc index-pack --strict --stdin < "$2"
        git -C gcc merge-base --is-ancestor "$BASE" "$PATCHED"
        git -C gcc checkout -q --detach "$PATCHED"
        test "$(git -C gcc rev-parse HEAD)" = "$PATCHED"

        # Git gives files checkout times. When checkout crosses a second,
        # #pragma GCC dependency can diagnose an otherwise identical header.
        cpp=gcc/gcc/testsuite/gcc.dg/cpp
        if [[ -f $cpp/_Pragma3.c && -f $cpp/mi1c.h &&
              $cpp/_Pragma3.c -ot $cpp/mi1c.h &&
              ! -L $cpp/mi1c.h && ! -L $cpp/_Pragma3.c &&
              $(realpath "$cpp") == "$PWD/$cpp" ]]; then
            touch -chm -r "$cpp/mi1c.h" "$cpp/_Pragma3.c"
        fi
        ;;
    *) exit 2 ;;
esac
