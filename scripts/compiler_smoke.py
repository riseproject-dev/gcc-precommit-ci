"""Advisory compile checks. Keep the full testsuite as the final verdict."""

import json
from pathlib import Path
import subprocess
import sys

MATRIX = Path(__file__).resolve().parents[1] / "configure-scripts/precommit-matrix.json"
LOOP = """void scale(float *x, int n) {
  for (int i = 0; i < n; ++i) x[i] *= 2;
}
"""
FORTRAN = """subroutine scale(x,n)
  integer :: n
  real :: x(n)
  x = 2 * x
end subroutine
"""


def checks(mode, target):
    prefix = "riscv64-unknown-linux-gnu" if mode == "linux" else "riscv64-unknown-elf"
    languages = [("gcc", "c", LOOP), ("g++", "c++", LOOP)]
    if mode == "linux":
        languages.append(("gfortran", "f95", FORTRAN))
    for row in json.loads(MATRIX.read_text()):
        if row["candidate"] != f"gcc-{mode}-{target}-{{sha}}-multilib-sum-files":
            continue
        for compiler, language, source in languages:
            yield [
                f"build/bin/{prefix}-{compiler}",
                "-O3",
                "-S",
                "-march=" + row["arch"],
                "-mabi=" + row["abi"],
                *(["-ffree-form"] if language == "f95" else []),
                "-x",
                language,
                "-",
                "-o",
                "/dev/null",
            ], source


def main(mode, target):
    commands = list(checks(mode, target))
    if not commands:
        raise ValueError("No matching compiler checks")
    failed = 0
    for command, source in commands:
        name = " ".join([command[0], *command[3:5]])
        try:
            subprocess.run(command, input=source, text=True, timeout=10, check=True)
        except (OSError, subprocess.SubprocessError) as err:
            failed += 1
            print(
                f"::warning::Early compile check failed for {name}. DejaGnu will still run."
            )
            print(err)
        else:
            print(f"Compiled with {name}")
    print(
        f"Early checks completed with {failed} failures in {len(commands)} compilations."
    )
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
