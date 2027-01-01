"""Select one GCC patch for an explicit, GitHub-only Staging run."""

import os
from pathlib import Path
import re
import sys


def select_patch(env, patches):
    if (
        env.get("GITHUB_REPOSITORY") != "riseproject-dev/gcc-precommit-ci"
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or env.get("GITHUB_WORKFLOW") != "Staging"
        or env.get("INCLUDE_GENERIC_PATCH") != "true"
    ):
        raise ValueError("Generic patches require a manual Staging run on RISE main")

    patch_id = env.get("PATCH_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", patch_id):
        raise ValueError("Supply one positive numeric Patchwork ID")
    patch = patches.patch_detail(int(patch_id))
    if (
        patch.get("id") != int(patch_id)
        or (patch.get("project") or {}).get("id") != patches.GCC_PROJECT
        or not (patch.get("diff") or "").strip()
    ):
        raise ValueError(f"Expected a GCC patch with a diff for ID {patch_id}")

    # Reuse the normal series prefix and metadata, without selecting siblings.
    patches.write_patch_files([patch])


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "riscv-gnu-toolchain" / "scripts"))
    import create_patches_files

    select_patch(os.environ, create_patches_files)
