"""Unit and non-deletion safety tests for scripts/agent-tidy.py."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_tidy():
    path = REPO_ROOT / "scripts/agent-tidy.py"
    loader = importlib.machinery.SourceFileLoader("agent_tidy_mod", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


tidy = load_tidy()
# Keep the developer's own git settings (fsmonitor, hooks, templates) out of the fixtures.
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
REAL_RUN = tidy.run


def _git(cwd: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise AssertionError(f"git {args} failed: {res.stderr}")


class TestAgentTidy(unittest.TestCase):
    def test_dry_run_flags_and_unknown_arguments(self):
        for flag in ("-n", "--dry-run"):
            with mock.patch.object(tidy, "tidy") as step, mock.patch.object(tidy, "alert_low_space"), mock.patch.object(
                tidy, "save_state"
            ) as save:
                tidy.main([flag])
                self.assertTrue(tidy.DRY)
                step.assert_called_once()
                save.assert_not_called()
        tidy.DRY = False
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            tidy.main(["--dryrun"])

    def test_in_place_log_trim_preserves_inode_and_bounded_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "agent.log"
            lines = [f"line {i:05d} " + ("x" * 100) + "\n" for i in range(15_000)]
            lf.write_text("".join(lines), encoding="utf-8")
            orig_inode = lf.stat().st_ino
            self.assertGreater(lf.stat().st_size, 1024 * 1024)

            trimmed = tidy.trim_log_file(lf, max_mb=1, keep_lines=100)
            self.assertTrue(trimmed)
            self.assertEqual(lf.stat().st_ino, orig_inode)
            remaining = lf.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(remaining), 100)
            self.assertTrue(remaining[-1].startswith("line 14999"))

    def test_small_log_not_trimmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "small.log"
            lf.write_text("hello\n", encoding="utf-8")
            self.assertFalse(tidy.trim_log_file(lf, max_mb=1, keep_lines=100))

    def test_holds_work_protects_local_repo_without_remote_indefinitely(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "local-only"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "README.md").write_text("precious local work\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            self.assertTrue(tidy.holds_work(repo))

    def test_holds_work_protects_other_branch_stash_bare_showuntracked_nested_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-b", "main")
            # Bare repository itself must ALWAYS be protected
            self.assertTrue(tidy.holds_work(bare))

            clone = Path(tmp) / "work"
            _git(Path(tmp), "clone", str(bare), str(clone))
            (clone / "a.txt").write_text("v1\n", encoding="utf-8")
            _git(clone, "add", "a.txt")
            _git(clone, "commit", "-m", "v1")
            _git(clone, "push", "-u", "origin", "main")

            # Remote pointing only to local disk path -> protected!
            self.assertTrue(tidy.holds_work(clone))

            # Switch remote URL to a network URL (simulating GitHub) -> now clean & pushed
            _git(clone, "remote", "set-url", "origin", "https://github.com/example/repo.git")
            self.assertFalse(tidy.holds_work(clone))

            # 1. Untracked file even when status.showUntrackedFiles=no -> protected!
            _git(clone, "config", "status.showUntrackedFiles", "no")
            (clone / "draft.txt").write_text("wip\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(clone))
            (clone / "draft.txt").unlink()
            self.assertFalse(tidy.holds_work(clone))

            # 2. Sensitive ignored .env file -> protected!
            (clone / ".gitignore").write_text(".env\nignored_dir/\n", encoding="utf-8")
            _git(clone, "add", ".gitignore")
            _git(clone, "commit", "-m", "ignore")
            _git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertFalse(tidy.holds_work(clone))
            (clone / ".env").write_text("SECRET=1\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(clone))
            (clone / ".env").unlink()
            self.assertFalse(tidy.holds_work(clone))

            # 3. Git stash -> protected!
            (clone / "a.txt").write_text("stashed change\n", encoding="utf-8")
            _git(clone, "stash", "push", "-m", "wip")
            self.assertTrue(tidy.holds_work(clone))
            _git(clone, "stash", "drop")
            self.assertFalse(tidy.holds_work(clone))

            # 4. Unpushed commit on a non-HEAD branch (checkout back to main) -> protected!
            _git(clone, "checkout", "-b", "feature/unpushed")
            (clone / "a.txt").write_text("branch work\n", encoding="utf-8")
            _git(clone, "commit", "-am", "feature commit")
            _git(clone, "checkout", "main")
            self.assertTrue(tidy.holds_work(clone))
            _git(clone, "branch", "-D", "feature/unpushed")
            self.assertFalse(tidy.holds_work(clone))

            # 5. Nested git repo inside ignored directory -> protected!
            nested = clone / "ignored_dir/subrepo"
            nested.mkdir(parents=True)
            _git(nested, "init", "-b", "main")
            self.assertTrue(tidy.holds_work(clone))

    def test_is_safely_deletable_build_dir_requires_gitignored_untracked_and_no_nested_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "proj"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")

            # Untracked build/ NOT in .gitignore -> MUST NOT be deleted
            unignored_build = repo / "build"
            unignored_build.mkdir()
            (unignored_build / "release.sh").write_text("#!/bin/sh\necho release\n", encoding="utf-8")
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, unignored_build))

            # Add build/ and dist/ to .gitignore, still untracked -> safe to delete
            (repo / ".gitignore").write_text("build/\ndist/\n", encoding="utf-8")
            self.assertTrue(tidy.is_safely_deletable_build_dir(repo, unignored_build))

            # Ignored dist/ containing a nested .git repo/worktree (e.g., gh-pages) -> MUST NOT be deleted!
            dist_wt = repo / "dist"
            dist_wt.mkdir()
            _git(dist_wt, "init", "-b", "gh-pages")
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, dist_wt))

            # Force-tracked file inside ignored build/ -> MUST NOT be deleted
            _git(repo, "add", "-f", "build/release.sh")
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, unignored_build))

    def test_inside_handles_symlinks_and_lsof_utf8_escapes(self):
        self.assertEqual(tidy.unescape_lsof_path("/tmp/proj\\xc3\\xa9t/file.txt"), "/tmp/projét/file.txt")
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real_projét"
            real_dir.mkdir()
            open_file = real_dir / "active.lock"
            open_file.write_text("busy", encoding="utf-8")
            symlink_dir = Path(tmp) / "link_proj"
            symlink_dir.symlink_to(real_dir)
            # lsof reports physical path; configured root is symlink -> MUST match!
            self.assertTrue(tidy.inside([os.path.realpath(open_file)], symlink_dir))

    def test_contains_mount_protects_mounted_volumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount_dir = Path(tmp) / "mounted_dmg"
            mount_dir.mkdir()
            with mock.patch.object(tidy.os.path, "ismount", side_effect=lambda p: str(p) == str(mount_dir)):
                self.assertTrue(tidy.contains_mount(mount_dir))
                self.assertTrue(tidy.contains_mount(tmp))

    def test_active_cache_dir_skipped_when_open_or_lsof_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "_npx"
            cdir.mkdir()
            (cdir / "mcp.js").write_text("running", encoding="utf-8")
            for pairs in (None, [("node", os.path.realpath(cdir / "mcp.js"))]):
                with mock.patch.object(tidy, "open_paths", return_value=pairs):
                    tidy._remove_cache_dir_if_idle(cdir, "cache-npx")
                self.assertTrue(cdir.exists())
            with mock.patch.object(tidy, "open_paths", return_value=[]):
                tidy._remove_cache_dir_if_idle(cdir, "cache-npx")
            self.assertFalse(cdir.exists())

    def test_skip_cleaners_covers_pip3(self):
        with mock.patch.object(tidy, "SKIP_CLEANERS", {"pip"}), mock.patch.object(
            tidy.shutil, "which", return_value="/usr/bin/pip3"
        ), mock.patch.object(tidy, "run") as run:
            tidy._prune_with("pip3", "cache", "purge")
            run.assert_not_called()

    def test_build_dir_of_a_repo_nested_in_an_ignored_folder_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, vendor = Path(tmp) / "proj", Path(tmp) / "proj/vendor"
            (vendor / "build").mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            (repo / ".gitignore").write_text("vendor/\n", encoding="utf-8")
            self.assertTrue(tidy.is_safely_deletable_build_dir(repo, vendor / "build"))
            _git(vendor, "init", "-b", "main")
            (vendor / "build/release.sh").write_text("x", encoding="utf-8")
            _git(vendor, "add", "build/release.sh")
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, vendor / "build"))

    def test_env_files_shipped_in_node_modules_do_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "node_modules/pkg"
            package.mkdir(parents=True)
            (package / ".env").write_text("x", encoding="utf-8")
            self.assertFalse(tidy._contains_sensitive_env(tmp))
            self.assertFalse(tidy._contains_sensitive_env(Path(tmp) / "node_modules"))

    def test_tidy_tmp_keeps_env_files_and_git_ignored_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            for name in ("plain", "secrets"):
                (root / name).mkdir()
                (root / name / "note.txt").write_text("x", encoding="utf-8")
            (root / "secrets/.env").write_text("TOKEN=1", encoding="utf-8")
            clone = root / "clone"
            clone.mkdir()
            _git(clone, "init", "-b", "main")
            (clone / ".gitignore").write_text("*.db\nnode_modules/\n__pycache__/\n", encoding="utf-8")
            _git(clone, "add", ".")
            _git(clone, "commit", "-m", "c1")
            _git(clone, "remote", "add", "origin", "https://example.invalid/repo.git")
            _git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
            for regenerable in ("node_modules/pkg", "src/__pycache__"):
                (clone / regenerable).mkdir(parents=True)
                (clone / regenerable / "x").write_text("x", encoding="utf-8")
            self.assertFalse(tidy.holds_work(clone))
            _git(clone, "worktree", "add", "--detach", str(root / "linked"))
            self.assertTrue(tidy.holds_work(clone))
            _git(clone, "worktree", "remove", str(root / "linked"))
            self.assertFalse(tidy.holds_work(clone))
            (clone / "scratch.db").write_text("rows", encoding="utf-8")
            self.assertTrue(tidy.holds_work(clone))

            for name in (".env.local", ".envrc.local", ".env.example"):
                (root / name).write_text("x", encoding="utf-8")
            ages = tidy.Ages(worktree=0, build=0, tmp=-60)
            real_realpath = os.path.realpath
            with mock.patch.object(tidy, "run", side_effect=lambda args, **kw: (1, "") if args[0] in ("getconf", "find") else REAL_RUN(args, **kw)), mock.patch.object(
                tidy.os.path, "realpath", side_effect=lambda p: str(root) if str(p) == "/tmp" else real_realpath(p)
            ), mock.patch.object(tidy, "newest_ctime", return_value=0.0):
                tidy.tidy_tmp([], ages)
            self.assertEqual(sorted(p.name for p in root.iterdir()), [".env.local", ".envrc.local", "clone", "secrets"])

    def test_lsof_failure_returns_none(self):
        with mock.patch.object(tidy, "run", return_value=(1, "")):
            self.assertIsNone(tidy.open_paths())

    def test_checkout_and_worktree_roots_respect_none_sentinel(self):
        with mock.patch.dict(os.environ, {"AGENT_TIDY_CHECKOUTS": "none", "AGENT_TIDY_WORKTREES": "none"}):
            self.assertEqual(tidy.checkout_roots(), [])
            self.assertEqual(tidy.worktree_roots(), [])

    def test_holds_work_protects_raw_git_mixed_remotes_index_flags_and_env(self):
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Mixed network remote + local disk remote: branch pushed ONLY to local must be protected
            local_bare = Path(tmp) / "local.git"
            local_bare.mkdir()
            _git(local_bare, "init", "--bare", "-b", "main")
            repo = Path(tmp) / "mixed"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "c1")
            _git(repo, "remote", "add", "local", str(local_bare))
            _git(repo, "remote", "add", "origin", "https://example.invalid/repo.git")
            _git(repo, "push", "local", "main")
            self.assertTrue(tidy.holds_work(repo))

            # 2. Raw copy of `.git` directory (`cp -r .git /tmp/git-backup`, core.bare=false) -> protected
            git_backup = Path(tmp) / "git-backup"
            shutil.copytree(repo / ".git", git_backup)
            self.assertTrue(tidy.holds_work(git_backup))

            # 3. Ignored `target/.env` and `build/.env.local` -> protected in BOTH holds_work and build dir check
            (repo / ".gitignore").write_text("target/\nbuild/\n", encoding="utf-8")
            _git(repo, "add", ".gitignore")
            _git(repo, "commit", "-m", "ignore")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertFalse(tidy.holds_work(repo))

            (repo / "target").mkdir()
            (repo / "target/.env").write_text("SECRET=1\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(repo))
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, repo / "target"))
            (repo / "target/.env").unlink()

            (repo / "build").mkdir()
            (repo / "build/.env.local").write_text("SECRET=2\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(repo))
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, repo / "build"))
            (repo / "build/.env.local").unlink()
            self.assertFalse(tidy.holds_work(repo))

            # 4. skip-worktree, assume-unchanged, and both combined -> protected
            _git(repo, "update-index", "--skip-worktree", "a.txt")
            self.assertTrue(tidy.holds_work(repo))
            _git(repo, "update-index", "--assume-unchanged", "a.txt")
            self.assertTrue(tidy.holds_work(repo))
            _git(repo, "update-index", "--no-skip-worktree", "a.txt")
            self.assertTrue(tidy.holds_work(repo))
            _git(repo, "update-index", "--no-assume-unchanged", "a.txt")
            self.assertFalse(tidy.holds_work(repo))

            # 5. target/venv/.env.local and build/.envrc -> protected in BOTH holds_work and build dir check
            (repo / "target/venv").mkdir(parents=True, exist_ok=True)
            (repo / "target/venv/.env.local").write_text("TOKEN=1\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(repo))
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, repo / "target"))
            (repo / "target/venv/.env.local").unlink()

            (repo / "build/.envrc").write_text("export FOO=bar\n", encoding="utf-8")
            self.assertTrue(tidy.holds_work(repo))
            self.assertFalse(tidy.is_safely_deletable_build_dir(repo, repo / "build"))
            (repo / "build/.envrc").unlink()
            self.assertFalse(tidy.holds_work(repo))

            # 6. Network fetch URL + local pushurl -> NOT a network backup, must stay protected
            _git(repo, "remote", "set-url", "--push", "origin", str(local_bare))
            self.assertTrue(tidy.holds_work(repo))


if __name__ == "__main__":
    unittest.main()
