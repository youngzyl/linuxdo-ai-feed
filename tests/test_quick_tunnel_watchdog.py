"""Tests for scripts/quick_tunnel_watchdog.py (pure detection / rate-limit / config parsing).

Run: python3 -m unittest tests.test_quick_tunnel_watchdog -v
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("quick_tunnel_watchdog", ROOT / "scripts" / "quick_tunnel_watchdog.py")
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

BANNER = (
    "2026-12-08T19:31:00Z INF |  https://old-words-here-test.trycloudflare.com      |\n"
    "2026-12-08T19:31:00Z INF Registered tunnel connection connIndex=0 connection=abc\n"
)


class LogDetection(unittest.TestCase):
    def test_latest_url_is_last_banner(self):
        text = BANNER + "INF |  https://new-words-here-test.trycloudflare.com  |\n"
        self.assertEqual(wd.latest_quick_url(text), "https://new-words-here-test.trycloudflare.com")
        self.assertIsNone(wd.latest_quick_url("nothing here"))

    def test_tunnel_not_found_after_registration_is_dead(self):
        text = BANNER + "ERR Register tunnel error from server side error=\"Unauthorized: Tunnel not found\"\n"
        self.assertTrue(wd.log_says_tunnel_gone(text))

    def test_transient_lost_connection_then_reregister_is_not_dead(self):
        text = (
            BANNER
            + "INF Lost connection with the edge connIndex=0\n"
            + "INF Registered tunnel connection connIndex=0 connection=def\n"
        )
        self.assertFalse(wd.log_says_tunnel_gone(text))

    def test_not_found_then_new_registration_is_not_dead(self):
        text = BANNER + "ERR Unauthorized: Tunnel not found\nINF Registered tunnel connection connIndex=0\n"
        self.assertFalse(wd.log_says_tunnel_gone(text))

    def test_healthy_log(self):
        self.assertFalse(wd.log_says_tunnel_gone(BANNER))


class RateLimit(unittest.TestCase):
    def test_first_restart_allowed(self):
        self.assertTrue(wd.restart_allowed(None, 1000.0, 300))

    def test_within_window_blocked(self):
        self.assertFalse(wd.restart_allowed(1000.0, 1200.0, 300))

    def test_after_window_allowed(self):
        self.assertTrue(wd.restart_allowed(1000.0, 1300.0, 300))


class RuntimeConfig(unittest.TestCase):
    def test_parse_api_and_namespace(self):
        text = 'window.LINUXDO_AI_RUNTIME = {"apiBase": "https://a-b-c-d.trycloudflare.com", "readStateNamespace": "https://example.test:8443/linuxdo-api"};\n'
        self.assertEqual(
            wd.runtime_config_values(text),
            ("https://a-b-c-d.trycloudflare.com", "https://example.test:8443/linuxdo-api"),
        )

    def test_missing_namespace(self):
        self.assertEqual(wd.runtime_config_values('{"apiBase": "https://x.trycloudflare.com"}'),
                         ("https://x.trycloudflare.com", None))


if __name__ == "__main__":
    unittest.main()


def _git(cwd, *args):
    import subprocess
    env = dict(__import__("os").environ, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.test")
    return subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=str(cwd), env=env,
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()


def _cfg(api):
    return ('window.LINUXDO_AI_RUNTIME = {"apiBase": "%s", '
            '"readStateNamespace": "https://ns.example.test/linuxdo-api"};\n' % api)


class StaleRemoteTrackingRef(unittest.TestCase):
    """The clone's fetch refspec is main-only, so origin/gh-pages can go stale."""

    def setUp(self):
        import argparse
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-test-"))
        self.remote = self.tmp / "remote.git"
        self.repo = self.tmp / "repo"
        self.runtime = self.tmp / "runtime"
        self.wt = self.runtime / "gh-pages-wt"
        self.state = self.runtime / "state"
        _git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.tmp / "seed"
        _git(self.tmp, "init", "-q", "-b", "main", str(seed))
        (seed / "README").write_text("x\n")
        _git(seed, "add", "README")
        _git(seed, "commit", "-q", "-m", "main")
        _git(seed, "push", "-q", str(self.remote), "main")
        _git(seed, "checkout", "-q", "--orphan", "gh-pages")
        _git(seed, "rm", "-q", "-rf", ".")
        for name in wd.PAGES_FILES:
            (seed / name).write_text(_cfg("https://base-aaaa.trycloudflare.com") if name == "runtime-config.js" else name)
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", "pages base")
        _git(seed, "push", "-q", str(self.remote), "gh-pages")
        self.base = _git(seed, "rev-parse", "HEAD")
        self.seed = seed
        _git(self.tmp, "clone", "-q", str(self.remote), str(self.repo))
        # reproduce the production config: only main is mapped to a remote-tracking ref
        _git(self.repo, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        _git(self.repo, "fetch", "-q", "origin", "+refs/heads/gh-pages:refs/remotes/origin/gh-pages")
        self.runtime.mkdir()
        args = argparse.Namespace(
            repo=str(self.repo), runtime=str(self.runtime), state_dir=str(self.state),
            pages_worktree=str(self.wt), local_origin="http://127.0.0.1:8792",
            read_state_namespace=None, quiet=True,
        )
        self.wd = wd.Watchdog(args)
        self.wd.ensure_pages_worktree()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _advance_remote_gh_pages(self, api, parent=None):
        if parent:
            _git(self.seed, "checkout", "-q", "--detach", parent)
        else:
            _git(self.seed, "checkout", "-q", "gh-pages")
        (self.seed / "runtime-config.js").write_text(_cfg(api))
        _git(self.seed, "commit", "-q", "-am", "pages " + api)
        sha = _git(self.seed, "rev-parse", "HEAD")
        _git(self.seed, "push", "-q", str(self.remote), "HEAD:refs/heads/gh-pages")
        return sha

    def test_plain_fetch_leaves_tracking_ref_stale_but_helper_updates_it(self):
        new = self._advance_remote_gh_pages("https://remote-bbbb.trycloudflare.com")
        _git(self.repo, "fetch", "-q", "origin", "gh-pages")
        self.assertEqual(_git(self.repo, "rev-parse", "origin/gh-pages"), self.base)  # stale
        self.assertEqual(self.wd.fetch_remote_branch("gh-pages"), new)
        self.assertEqual(_git(self.repo, "rev-parse", "origin/gh-pages"), new)

    def test_published_config_reads_remote_tip_not_stale_ref(self):
        self._advance_remote_gh_pages("https://remote-bbbb.trycloudflare.com")
        api, ns = self.wd.published_config()
        self.assertEqual(api, "https://remote-bbbb.trycloudflare.com")
        self.assertEqual(ns, "https://ns.example.test/linuxdo-api")

    def test_sibling_worktree_is_moved_to_remote_tip_and_no_republish(self):
        # local sibling: watchdog committed on base but its push was rejected
        _git(self.wt, "checkout", "-q", "--detach", self.base)
        (self.wt / "runtime-config.js").write_text(_cfg("https://live-cccc.trycloudflare.com"))
        _git(self.wt, "commit", "-q", "-am", "local sibling")
        sibling = _git(self.wt, "rev-parse", "HEAD")
        # remote sibling with identical tree (what actually got pushed)
        remote = self._advance_remote_gh_pages("https://live-cccc.trycloudflare.com", parent=self.base)
        self.assertNotEqual(sibling, remote)
        self.wd.fetch_remote_branch("gh-pages")
        self.assertEqual(_git(self.wt, "diff", sibling, remote), "")
        # make the tracking ref stale again, as a later plain fetch would leave it
        _git(self.repo, "update-ref", "refs/remotes/origin/gh-pages", self.base)
        # stale tracking ref still at base
        self.assertEqual(_git(self.repo, "rev-parse", "origin/gh-pages"), self.base)

        self.assertIsNone(self.wd.publish("https://live-cccc.trycloudflare.com"))
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), remote)
        self.assertEqual(_git(self.remote, "rev-parse", "gh-pages"), remote)  # nothing pushed

    def test_publish_builds_on_remote_tip_and_updates_tracking_ref(self):
        remote = self._advance_remote_gh_pages("https://remote-bbbb.trycloudflare.com")
        # stub the build: write the five files with the requested apiBase
        def fake_build(api_base, namespace):
            for name in wd.PAGES_FILES:
                (self.wt / name).write_text(_cfg(api_base) if name == "runtime-config.js" else name)
        self.wd._stage_pages_build = fake_build
        pushed = self.wd.publish("https://live-cccc.trycloudflare.com")
        self.assertIsNotNone(pushed)
        self.assertEqual(_git(self.remote, "rev-parse", "gh-pages"), pushed)
        self.assertEqual(_git(self.remote, "rev-parse", "gh-pages^"), remote)
        self.assertEqual(_git(self.repo, "rev-parse", "origin/gh-pages"), pushed)
        shown = _git(self.remote, "show", "gh-pages:runtime-config.js")
        self.assertIn("https://live-cccc.trycloudflare.com", shown)
        self.assertIn("https://ns.example.test/linuxdo-api", shown)
