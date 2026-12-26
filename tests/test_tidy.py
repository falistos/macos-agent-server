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
    def test_safe_defaults(self):
        self.assertEqual(tidy.target_cask_dirs(), [])
        self.assertFalse(tidy.ALLOW_DOCKER_BUILDER_PRUNE)
        self.assertFalse(tidy.TRIM_ALL_USER_LOGS)

    def test_auto_discover_homebrew_cli_casks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            caskroom = root / "Caskroom"
            bin_dir.mkdir()
            (caskroom / "codex" / "1.0").mkdir(parents=True)
            (caskroom / "opencode" / "2.0").mkdir(parents=True)
            (caskroom / "gui-only-app" / "1.0").mkdir(parents=True)

            codex_bin = caskroom / "codex" / "1.0" / "codex"
            opencode_bin = caskroom / "opencode" / "2.0" / "opencode"
            codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            opencode_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            (bin_dir / "codex").symlink_to(codex_bin)
            (bin_dir / "opencode").symlink_to(opencode_bin)
            regular = root / "regular"
            regular.write_text("ok", encoding="utf-8")
            (bin_dir / "regular").symlink_to(regular)

            discovered = tidy.target_cask_dirs(setting="auto", bin_dir=bin_dir, caskroom=caskroom)
            self.assertEqual([p.name for p in discovered], ["codex", "opencode"])
            self.assertEqual(tidy.target_cask_dirs(setting="off", bin_dir=bin_dir, caskroom=caskroom), [])
            explicit = tidy.target_cask_dirs(setting="gui-only-app", bin_dir=bin_dir, caskroom=caskroom)
            self.assertEqual([p.name for p in explicit], ["gui-only-app"])

    def test_in_place_log_trim_preserves_inode_and_bounded_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "agent.log"
            lines = [f"line {i:05d} " + ("x" * 100) + "\n" for i in range(15_000)]
            lf.write_text("".join(lines), encoding="utf-8")
            orig_inode = lf.stat().st_ino
            self.assertGreater(lf.stat().st_size, 1024 * 1024)

            trimmed = tidy.trim_log_file(lf, max_mb=1, keep_lines=100, dry=False)
            self.assertTrue(trimmed)
            self.assertEqual(lf.stat().st_ino, orig_inode)
            remaining = lf.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(remaining), 100)
            self.assertTrue(remaining[-1].startswith("line 14999"))

    def test_small_log_not_trimmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "small.log"
            lf.write_text("hello\n", encoding="utf-8")
            self.assertFalse(tidy.trim_log_file(lf, max_mb=1, keep_lines=100, dry=False))

    def test_holds_work_protects_local_repo_without_remote_indefinitely(self):
        # Regression test for P0.2: a local-only repo (no remote) holds unpushed work forever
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
        # Regression test for P0.2 & P0.4: unignored build/ OR ignored dist/ with nested .git must NEVER be deleted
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
        # Regression tests for P0.3 (symlinks) and P0.5 (accented UTF-8 paths in lsof)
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
            # lsof failed (busy=None) -> MUST NOT delete
            tidy._remove_cache_dir_if_idle(cdir, None, "cache-npx")
            self.assertTrue(cdir.exists())
            # Open file inside cache -> MUST NOT delete
            tidy._remove_cache_dir_if_idle(cdir, [os.path.realpath(cdir / "mcp.js")], "cache-npx")
            self.assertTrue(cdir.exists())

    def test_podman_never_invoked_and_docker_opt_in_only(self):
        # Regression test for P0.1: podman is never invoked even when docker_builder_prune=True
        with mock.patch.object(tidy, "ALLOW_DOCKER_BUILDER_PRUNE", True), mock.patch.object(
            tidy, "is_local_docker_context", return_value=False
        ), mock.patch.object(tidy, "run") as mock_run:
            tidy.tidy_container_builder_cache(tidy.CRITICAL, pressure=True)
            mock_run.assert_not_called()

    def test_lsof_failure_returns_none_and_aborts_open_path_steps(self):
        # Regression test for P0.2: failed lsof must never be treated as "nothing open"
        with mock.patch.object(tidy, "run", return_value=(1, "")):
            self.assertIsNone(tidy.open_paths())

    def test_checkout_and_worktree_roots_respect_none_sentinel(self):
        with mock.patch.dict(os.environ, {"AGENT_TIDY_CHECKOUTS": "none", "AGENT_TIDY_WORKTREES": "none"}):
            self.assertEqual(tidy.checkout_roots(), [])
            self.assertEqual(tidy.worktree_roots(), [])

    def test_docker_builder_prune_disabled_by_default_and_never_in_routine(self):
        # Regression test for P0.1: routine pass never invokes docker; opt-in disabled by default
        with mock.patch.object(tidy, "run") as mock_run:
            tidy.tidy_container_builder_cache(tidy.ROUTINE, pressure=False)
            tidy.tidy_container_builder_cache(tidy.PRESSURE, pressure=True)
            mock_run.assert_not_called()

    def test_is_local_docker_context_inspects_real_endpoint(self):
        # Even if a context is named "orbstack", an ssh:// or tcp:// endpoint MUST fail safe
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DOCKER_HOST", None)
            with mock.patch.object(tidy, "run", return_value=(0, "ssh://example.invalid\n")):
                self.assertFalse(tidy.is_local_docker_context())
            with mock.patch.object(tidy, "run", return_value=(0, "tcp://10.0.0.5:2376\n")):
                self.assertFalse(tidy.is_local_docker_context())
            with mock.patch.object(tidy, "run", return_value=(0, "unix:///Users/example/.orbstack/run/docker.sock\n")):
                self.assertTrue(tidy.is_local_docker_context())
            with mock.patch.object(tidy, "run", return_value=(1, "")):
                self.assertFalse(tidy.is_local_docker_context())
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "ssh://example.invalid"}):
            self.assertFalse(tidy.is_local_docker_context())

    def test_v3_git_guards_raw_git_copy_mixed_remotes_skip_worktree_and_target_env(self):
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
