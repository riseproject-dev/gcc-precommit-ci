"""Exercise the hosted checkout and disposable workers with real Git objects."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/source_snapshot.sh"


class SnapshotTests(unittest.TestCase):
    def command(self, cwd, *args, success=True, **env):
        result = subprocess.run(
            args,
            cwd=cwd,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, **env},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout.strip()

    def git(self, *args):
        return self.command(self.host / "gcc", "git", *args)

    def commit(self, content):
        (self.host / "gcc/example").write_text(content)
        self.git("add", "example")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.host = Path(temp.name) / "host"
        self.worker = Path(temp.name) / "worker"
        self.worker.mkdir()
        (self.host / "gcc").mkdir(parents=True)
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "ci@example.org")
        self.git("config", "http.extraheader", "fixture-only")
        self.old = self.commit("old\nline two\nline three\nend\n")
        self.base = self.commit("baseline\nline two\nline three\nend\n")
        self.tip = self.commit("trunk")
        for name in ("binutils", "dejagnu", "gdb", "glibc", "newlib", "qemu"):
            (self.host / name).mkdir()
            (self.host / name / "configure").write_text(name)
        (self.host / "qemu/link").symlink_to("configure")

    def archive(self, tip):
        self.command(self.host, "bash", SCRIPT, "archive", BASELINE=self.base, TIP=tip)
        with zipfile.ZipFile(self.host / "cache.zip") as z:
            self.assertNotIn("gcc/example", z.namelist())
            self.assertNotIn(b"fixture-only", z.read("gcc/.git/config"))
            self.assertNotIn("gcc/.git/objects/info/alternates", z.namelist())
        shutil.copy(self.host / "cache.zip", self.worker)
        self.command(self.worker, "bash", SCRIPT, "restore")
        self.assertFalse((self.worker / "cache.zip").exists())
        self.assertFalse((self.worker / "dependencies.tar.xz").exists())
        for name in ("binutils", "dejagnu", "gdb", "glibc", "newlib", "qemu"):
            self.assertEqual((self.worker / name / "configure").read_text(), name)
        self.assertTrue((self.worker / "qemu/link").is_symlink())
        self.assertEqual((self.worker / "qemu/link").read_text(), "qemu")

    def pack(self, base):
        self.command(self.host, "bash", SCRIPT, "pack", BASE=base)
        shutil.copy(self.host / "applied.pack", self.worker)
        return self.git("rev-parse", "HEAD")

    def checkout(self, base, patched, success=True):
        self.command(
            self.worker,
            "bash",
            SCRIPT,
            "checkout",
            "applied.pack",
            BASE=base,
            PATCHED=patched,
            success=success,
        )
        if success:
            gcc = self.worker / "gcc"
            self.assertEqual(self.command(gcc, "git", "rev-parse", "HEAD"), patched)
            self.assertEqual(self.command(gcc, "git", "status", "--porcelain"), "")

    def test_dependency_fixture_does_not_depend_on_checkout_speed(self):
        path = Path("gcc/testsuite/gcc.dg/cpp")
        cpp = self.host / "gcc" / path
        cpp.mkdir(parents=True)
        (cpp / "_Pragma3.c").write_text('#pragma GCC dependency "mi1c.h"\n')
        (cpp / "mi1c.h").touch()
        self.git("add", str(path))
        self.base = self.commit("fixture")
        self.archive(self.base)
        patched = self.commit("patched")
        self.pack(self.base)

        # Force the header to be checked out a second later on this worker.
        hook = self.worker / "gcc/.git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(
            f"#!/bin/sh\ncd {path}\n"
            "touch -d @1700000000 _Pragma3.c\n"
            "touch -d @1700000001 mi1c.h\n"
        )
        hook.chmod(0o755)
        self.checkout(self.base, patched)
        restored = self.worker / "gcc" / path
        self.assertEqual((restored / "_Pragma3.c").stat().st_mtime, 1700000001)
        self.assertEqual((restored / "mi1c.h").stat().st_mtime, 1700000001)

    def test_baseline_series_keeps_exact_commits_without_full_history(self):
        self.archive(self.tip)
        self.git("checkout", "-q", "--detach", self.base)
        first = self.commit("first")
        patched = self.commit("both")
        self.pack(self.base)
        self.checkout(self.base, patched)
        gcc = self.worker / "gcc"
        self.assertEqual(self.command(gcc, "git", "rev-parse", "HEAD^"), first)
        self.command(gcc, "git", "cat-file", "-e", self.old, success=False)
        self.assertEqual((gcc / "example").read_text(), "both")

    def test_three_way_application_needs_history_only_on_host(self):
        self.archive(self.tip)
        self.git("checkout", "-q", "--detach", self.old)
        self.commit("old\nline two\nline three\nnew end\n")
        self.git("format-patch", "-1", "--full-index", "-o", "..")
        self.git("checkout", "-q", "--detach", self.base)
        mail = next(self.host.glob("*.patch"))
        self.command(self.host / "gcc", "git", "apply", "--check", mail, success=False)
        self.git("am", "--3way", str(mail))
        self.checkout(self.base, self.pack(self.base))
        self.assertEqual(
            (self.worker / "gcc/example").read_text(),
            "baseline\nline two\nline three\nnew end\n",
        )

    def test_build_only_uses_tip_and_rejects_wrong_base(self):
        self.archive(self.tip)
        self.commit("tip only")
        patched = self.pack(self.tip)
        self.checkout(self.base, patched, success=False)
        self.checkout(self.tip, patched)

    def test_same_revisions_and_dropped_empty_patch(self):
        self.archive(self.base)
        self.git("checkout", "-q", "--detach", self.base)
        self.checkout(self.base, self.pack(self.base))

    def test_damaged_pack_or_missing_commit_fails_closed(self):
        self.archive(self.tip)
        self.commit("candidate")
        patched = self.pack(self.tip)
        self.checkout(self.tip, "a" * 40, success=False)
        (self.worker / "applied.pack").write_bytes(b"truncated")
        self.checkout(self.tip, patched, success=False)
