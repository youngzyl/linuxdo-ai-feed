#!/usr/bin/env python3
"""Local watchdog that keeps the Cloudflare *quick* tunnel and the Pages apiBase in sync.

Quick tunnels (``cloudflared tunnel --url http://127.0.0.1:8792``) are account-less and can be
dropped by Cloudflare. When that happens cloudflared logs ``Unauthorized: Tunnel not found``
and keeps retrying the same dead tunnel; it never asks for a new one. The GitHub Pages reader
then points at a dead ``https://*.trycloudflare.com`` origin.

This process (run it under ``scripts/quick_tunnel_watchdog.sh`` so it is restarted if it
crashes) loops every ``--interval`` seconds and:

1. Finds the cloudflared quick-tunnel process for the local origin and the log file it writes.
2. Decides whether the tunnel is dead:
     * no cloudflared process is running, or
     * its log says ``Tunnel not found`` after the latest ``Registered tunnel connection``, or
     * ``GET <tunnel>/health`` fails on ``--public-fail-threshold`` consecutive checks while the
       local ``http://127.0.0.1:8792/health`` is OK (if local is down the tunnel is not blamed).
3. If dead and the restart rate limit allows (default: at most one restart per 300 s), stops
   that cloudflared, starts a fresh one (which requests a NEW quick tunnel), captures the new
   ``https://*.trycloudflare.com`` URL from its log and waits until public /health answers.
4. Makes sure gh-pages ``runtime-config.js`` carries the live tunnel as ``apiBase`` (keeping the
   published ``readStateNamespace``): builds with ``scripts/build_pages.py`` from ``origin/main``'s
   ``public/`` into a scratch dir, copies the five static files into a gh-pages worktree, commits
   and does a normal (non-force) push. A publish that fails is retried on later loops.
5. Logs every check outcome and every URL swap to ``<state-dir>/watchdog.log`` and keeps its
   state (current URL, last restart, published URL) in ``<state-dir>/state.json``.

It never touches the serve/collector process and never contacts linux.do.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
PAGES_FILES = ("index.html", "app.js", "styles.css", "runtime-config.js", ".nojekyll")
QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
REGISTERED = "Registered tunnel connection"
NOT_FOUND = "Tunnel not found"
NS_RE = re.compile(r'"readStateNamespace"\s*:\s*"([^"]+)"')
API_RE = re.compile(r'"apiBase"\s*:\s*"([^"]+)"')


def now_taipei() -> str:
    return datetime.now(TAIPEI).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- pure helpers


def latest_quick_url(log_text: str) -> str | None:
    """Last quick-tunnel URL printed in a cloudflared log (the banner of the newest tunnel)."""
    found = QUICK_URL_RE.findall(log_text)
    return found[-1] if found else None


def log_says_tunnel_gone(log_text: str) -> bool:
    """True when 'Tunnel not found' appears after the last successful edge registration.

    A transient 'Lost connection with the edge' followed by a new 'Registered tunnel
    connection' is not treated as dead.
    """
    nf = log_text.rfind(NOT_FOUND)
    if nf < 0:
        return False
    reg = log_text.rfind(REGISTERED)
    return nf > reg


def restart_allowed(last_restart_epoch: float | None, now_epoch: float, min_interval_s: float) -> bool:
    if not last_restart_epoch:
        return True
    return (now_epoch - last_restart_epoch) >= min_interval_s


def runtime_config_values(text: str) -> tuple[str | None, str | None]:
    api = API_RE.search(text)
    ns = NS_RE.search(text)
    return (api.group(1) if api else None, ns.group(1) if ns else None)


# --------------------------------------------------------------------------- process helpers


def _proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]


def find_cloudflared(local_origin: str) -> list[int]:
    """PIDs of `cloudflared tunnel ... --url <local_origin>` quick-tunnel processes."""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        args = _proc_cmdline(int(entry.name))
        if not args or Path(args[0]).name != "cloudflared":
            continue
        if "tunnel" not in args or "--url" not in args:
            continue
        idx = args.index("--url")
        if idx + 1 < len(args) and args[idx + 1].rstrip("/") == local_origin.rstrip("/"):
            pids.append(int(entry.name))
    return sorted(pids)


def stdout_log_of(pid: int) -> Path | None:
    try:
        target = os.readlink(f"/proc/{pid}/fd/1")
    except OSError:
        return None
    if target.startswith("/") and Path(target).is_file():
        return Path(target)
    return None


def read_tail(path: Path | None, max_bytes: int = 4_000_000) -> str:
    if path is None:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def http_ok(url: str, timeout: float = 15.0) -> tuple[bool, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "linuxdo-quick-tunnel-watchdog"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(65536).decode("utf-8", "replace")
            if resp.status != 200:
                return False, f"http {resp.status}"
            try:
                status = json.loads(body).get("status")
            except ValueError:
                return False, "http 200 but body is not JSON"
            return (status == "ok"), f"http 200 status={status}"
    except urllib.error.HTTPError as exc:
        return False, f"http {exc.code}"
    except Exception as exc:  # URLError, ssl errors, timeouts
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


# --------------------------------------------------------------------------- watchdog


class Watchdog:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.repo = Path(args.repo)
        self.runtime = Path(args.runtime)
        self.state_dir = Path(args.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "state.json"
        self.log_path = self.state_dir / "watchdog.log"
        self.pages_wt = Path(args.pages_worktree)
        self.local_origin = args.local_origin.rstrip("/")
        self.state = self._load_state()
        self.stop = False

    # -- logging / state
    def log(self, msg: str) -> None:
        line = f"{now_taipei()} {msg}\n"
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
        if not self.args.quiet:
            sys.stderr.write(line)

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_state(self) -> None:
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    # -- git helpers
    def git(self, *argv: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        proc = subprocess.run(
            ["git", *argv], cwd=str(cwd or self.repo), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(argv)} failed ({proc.returncode}): {proc.stderr.strip()[:300]}")
        return proc

    # -- observation
    def observe(self) -> dict:
        pids = find_cloudflared(self.local_origin)
        pid = pids[-1] if pids else None
        log_file = stdout_log_of(pid) if pid else None
        if log_file is None and self.state.get("cloudflared_log"):
            log_file = Path(self.state["cloudflared_log"])
        text = read_tail(log_file)
        url = latest_quick_url(text) or self.state.get("tunnel_url")
        return {
            "pids": pids,
            "pid": pid,
            "log_file": str(log_file) if log_file else None,
            "url": url,
            "log_gone": log_says_tunnel_gone(text) if pid else False,
        }

    # -- cloudflared lifecycle
    def stop_cloudflared(self, pids: list[int]) -> None:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
        deadline = time.time() + 15
        while time.time() < deadline and any(Path(f"/proc/{p}").exists() for p in pids):
            time.sleep(0.5)
        for pid in pids:
            if Path(f"/proc/{pid}").exists():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def start_cloudflared(self) -> tuple[int, Path]:
        stamp = datetime.now(TAIPEI).strftime("%Y%m%dT%H%M%S")
        log_file = self.runtime / "logs" / f"cloudflared.watchdog.{stamp}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        cmd = [self.args.cloudflared, "tunnel", "--url", self.local_origin, "--protocol", "http2", "--no-autoupdate"]
        with open(log_file, "ab") as out, open(os.devnull, "rb") as devnull:
            proc = subprocess.Popen(
                cmd, stdin=devnull, stdout=out, stderr=subprocess.STDOUT,
                cwd=str(self.runtime), start_new_session=True, close_fds=True,
            )
        (self.runtime / "logs" / "cloudflared.pid.watchdog").write_text(f"{proc.pid}\n", encoding="utf-8")
        return proc.pid, log_file

    def wait_for_new_url(self, log_file: Path, old_url: str | None, timeout: float) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline and not self.stop:
            url = latest_quick_url(read_tail(log_file))
            if url and url != old_url:
                return url
            time.sleep(1)
        return None

    def wait_public_ok(self, url: str, timeout: float) -> tuple[bool, str]:
        deadline = time.time() + timeout
        detail = "not checked"
        while time.time() < deadline and not self.stop:
            ok, detail = http_ok(url.rstrip("/") + "/health")
            if ok:
                return True, detail
            time.sleep(5)
        return False, detail

    # -- pages
    def fetch_remote_branch(self, branch: str) -> str:
        """Fetch ``branch`` from origin and force-update refs/remotes/origin/<branch>; return its sha.

        This clone's ``remote.origin.fetch`` is main-only, so a plain ``git fetch origin gh-pages``
        writes FETCH_HEAD but leaves ``refs/remotes/origin/gh-pages`` stale. An explicit refspec
        updates the remote-tracking ref regardless of the configured fetch refspec.
        """
        self.git("fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        return self.git("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}").stdout.strip()

    def ensure_pages_worktree(self) -> None:
        if (self.pages_wt / ".git").exists():
            return
        tip = self.fetch_remote_branch("gh-pages")
        self.git("worktree", "add", "--detach", str(self.pages_wt), tip)

    def sync_pages_worktree(self) -> str:
        """Fetch gh-pages and point the pages worktree at the actual remote tip. Returns that sha.

        A local worktree HEAD that differs from the remote tip (behind, or a sibling left by a
        rejected push) is moved to the remote tip only when it is clean, so uncommitted edits are
        never thrown away silently. Local commits that are not on the remote are dropped from the
        worktree (they stay reachable via the reflog) and are logged with whether their tree was
        identical to the remote tip.
        """
        self.ensure_pages_worktree()
        remote = self.fetch_remote_branch("gh-pages")
        head = self.git("-C", str(self.pages_wt), "rev-parse", "HEAD").stdout.strip()
        if head == remote:
            return remote
        dirty = self.git("-C", str(self.pages_wt), "status", "--porcelain", "--untracked-files=all").stdout.strip()
        if dirty:
            raise RuntimeError(
                f"gh-pages worktree {head[:7]} differs from remote gh-pages {remote[:7]} and has local "
                f"changes; not resetting: {dirty[:200]}"
            )
        local_only = self.git("rev-list", "--count", f"{remote}..{head}").stdout.strip()
        same_tree = self.git("diff", "--quiet", head, remote, check=False).returncode == 0
        self.git("-C", str(self.pages_wt), "checkout", "--quiet", "--detach", remote)
        self.log(f"gh-pages worktree moved {head[:7]} -> remote tip {remote[:7]} "
                 f"(local-only commits={local_only}, identical tree={same_tree})")
        return remote

    def published_config(self) -> tuple[str | None, str | None]:
        self.sync_pages_worktree()
        proc = self.git("show", "refs/remotes/origin/gh-pages:runtime-config.js")
        return runtime_config_values(proc.stdout)

    def _stage_pages_build(self, api_base: str, namespace: str | None) -> None:
        """Build the five static files from origin/main and copy them into the pages worktree."""
        build_out = Path(tempfile.mkdtemp(prefix="linuxdo-pages-watchdog-"))
        src_root = Path(tempfile.mkdtemp(prefix="linuxdo-src-watchdog-"))
        try:
            # build from origin/main's public/ + scripts/build_pages.py, independent of the
            # checked-out branch of the working tree
            archive = subprocess.run(
                ["git", "archive", "refs/remotes/origin/main", "public", "scripts/build_pages.py"],
                cwd=str(self.repo), stdout=subprocess.PIPE, check=True, timeout=60,
            ).stdout
            subprocess.run(["tar", "-x", "-C", str(src_root)], input=archive, check=True, timeout=60)
            shutil.rmtree(build_out)
            cmd = [sys.executable, str(src_root / "scripts" / "build_pages.py"), "--api-base", api_base,
                   "--out", str(build_out), "--quiet"]
            if namespace:
                cmd += ["--read-state-namespace", namespace]
            built = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
            if built.returncode != 0:
                raise RuntimeError(f"build_pages failed: {built.stderr.strip()[:300]}")
            names = sorted(p.name for p in build_out.iterdir())
            if names != sorted(PAGES_FILES):
                raise RuntimeError(f"build output is not the five static files: {names}")
            for name in PAGES_FILES:
                shutil.copyfile(build_out / name, self.pages_wt / name)
        finally:
            shutil.rmtree(build_out, ignore_errors=True)
            shutil.rmtree(src_root, ignore_errors=True)

        entries = sorted(p.name for p in self.pages_wt.iterdir() if p.name != ".git")
        if entries != sorted(PAGES_FILES):
            raise RuntimeError(f"gh-pages worktree has unexpected entries: {entries}")
        new_api, new_ns = runtime_config_values((self.pages_wt / "runtime-config.js").read_text(encoding="utf-8"))
        if new_api != api_base or (namespace and new_ns != namespace):
            raise RuntimeError("generated runtime-config.js does not carry the expected apiBase/namespace")

    def _commit_pages_on(self, base: str) -> str | None:
        """Commit staged pages files on top of ``base``. Returns the new sha, or None if nothing changed."""
        head = self.git("-C", str(self.pages_wt), "rev-parse", "HEAD").stdout.strip()
        if head != base:
            raise RuntimeError(f"gh-pages worktree at {head[:7]}, expected remote tip {base[:7]}")
        self.git("-C", str(self.pages_wt), "add", "--", *PAGES_FILES)
        if self.git("-C", str(self.pages_wt), "diff", "--cached", "--quiet", check=False).returncode == 0:
            return None
        self.git(
            "-C", str(self.pages_wt),
            "-c", "user.name=LinuxDo AI Feed", "-c", "user.email=linuxdo-ai-feed-bot@users.noreply.github.com",
            "commit", "-q", "-m", "chore(pages): repoint apiBase to watchdog-refreshed quick tunnel",
        )
        return self.git("-C", str(self.pages_wt), "rev-parse", "HEAD").stdout.strip()

    def publish(self, api_base: str) -> str | None:
        """Publish api_base to gh-pages on top of the actual remote tip. Returns the pushed sha,
        or None if gh-pages already carries api_base. Never force-pushes."""
        remote_tip = self.sync_pages_worktree()
        self.fetch_remote_branch("main")
        current_api, namespace = runtime_config_values((self.pages_wt / "runtime-config.js").read_text(encoding="utf-8"))
        if namespace is None and self.args.read_state_namespace:
            namespace = self.args.read_state_namespace
        if current_api == api_base:
            return None

        for attempt in (1, 2):
            self._stage_pages_build(api_base, namespace)
            new_sha = self._commit_pages_on(remote_tip)
            if new_sha is None:
                return None
            push = self.git("-C", str(self.pages_wt), "push", "origin", f"{new_sha}:refs/heads/gh-pages", check=False)
            if push.returncode == 0:
                # a push does not update the remote-tracking ref when the fetch refspec omits gh-pages
                self.git("update-ref", "refs/remotes/origin/gh-pages", new_sha)
                return new_sha
            err = push.stderr.strip()
            rejected = "non-fast-forward" in err or "fetch first" in err or "[rejected]" in err
            if attempt == 2 or not rejected:
                raise RuntimeError(f"git push origin {new_sha[:7]}:refs/heads/gh-pages failed ({push.returncode}): {err[:300]}")
            self.log(f"NOTE gh-pages push of {new_sha[:7]} rejected (remote moved); refetching and rebuilding")
            new_tip = self.sync_pages_worktree()
            remote_api, remote_ns = runtime_config_values(
                self.git("show", "refs/remotes/origin/gh-pages:runtime-config.js").stdout)
            if remote_api == api_base:
                return None  # someone else already published this apiBase
            if remote_ns:
                namespace = remote_ns
            remote_tip = new_tip
        return None

    # -- one iteration
    def check_once(self) -> None:
        local_ok, local_detail = http_ok(self.local_origin + "/health", timeout=5)
        obs = self.observe()
        url = obs["url"]
        reasons = []
        if not obs["pids"]:
            reasons.append("cloudflared not running")
        if obs["log_gone"]:
            reasons.append("log: Tunnel not found")
        public_ok, public_detail = (False, "no tunnel url")
        if url:
            public_ok, public_detail = http_ok(url.rstrip("/") + "/health")
        if public_ok:
            self.state["public_fail_count"] = 0
        elif local_ok and obs["pids"]:
            self.state["public_fail_count"] = int(self.state.get("public_fail_count", 0)) + 1
            if self.state["public_fail_count"] >= self.args.public_fail_threshold:
                reasons.append(f"public /health failed {self.state['public_fail_count']}x ({public_detail})")

        if url and url != self.state.get("tunnel_url"):
            self.state["tunnel_url"] = url
        if obs["pid"]:
            self.state["cloudflared_pid"] = obs["pid"]
        if obs["log_file"]:
            self.state["cloudflared_log"] = obs["log_file"]

        if reasons and public_ok:
            # the edge still answers through this tunnel; a stale log marker is not enough
            self.log(f"NOTE ignoring dead signal ({'; '.join(reasons)}): public /health ok via {url}")
            reasons = []
        if reasons and not local_ok:
            self.log(f"WARN tunnel looks dead ({'; '.join(reasons)}) but local {self.local_origin}/health is not ok "
                     f"({local_detail}); not restarting")
            reasons = []

        if reasons:
            now = time.time()
            if not restart_allowed(self.state.get("last_restart_epoch"), now, self.args.min_restart_interval):
                wait = self.args.min_restart_interval - (now - self.state["last_restart_epoch"])
                self.log(f"DEAD ({'; '.join(reasons)}) url={url} but restart rate-limited; {wait:.0f}s left")
            elif self.args.dry_run:
                self.log(f"DRY-RUN would restart cloudflared: {'; '.join(reasons)} url={url}")
            else:
                self.restart(obs, url, reasons)
                url = self.state.get("tunnel_url")
                public_ok = bool(self.state.get("tunnel_public_ok"))
        elif public_ok and self.state.get("last_status") != "ok":
            self.log(f"OK tunnel {url} public /health ok; cloudflared pid={obs['pid']}")
        self.state["last_status"] = "ok" if public_ok else "dead"

        # keep Pages in sync with a live tunnel
        if url and public_ok:
            try:
                published_api, _ = self.published_config()
            except Exception as exc:
                self.log(f"ERROR reading gh-pages runtime-config: {exc}")
                published_api = None
            if published_api != url:
                if self.args.dry_run or self.args.no_publish:
                    self.log(f"DRY-RUN would publish apiBase {published_api} -> {url}")
                else:
                    try:
                        sha = self.publish(url)
                        if sha:
                            self.log(f"PUBLISH gh-pages {sha[:7]} apiBase {published_api} -> {url}")
                        self.state["published_url"] = url
                        if sha:
                            self.state["published_pages_sha"] = sha
                    except Exception as exc:
                        self.log(f"ERROR publishing gh-pages apiBase {url}: {exc}")
            else:
                self.state["published_url"] = url
        self._reap_children()
        self.state["last_check"] = now_taipei()
        self.save_state()

    @staticmethod
    def _reap_children() -> None:
        # cloudflared is started as our child; collect it if it exits so it does not linger as a zombie
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return

    def restart(self, obs: dict, old_url: str | None, reasons: list[str]) -> None:
        self.state["last_restart_epoch"] = time.time()
        self.state["last_restart_at"] = now_taipei()
        self.save_state()
        self.log(f"RESTART begin: {'; '.join(reasons)}; stopping cloudflared pids={obs['pids']} old_url={old_url}")
        self.stop_cloudflared(obs["pids"])
        # anything else still matching (should not happen) is stopped too
        self.stop_cloudflared(find_cloudflared(self.local_origin))
        pid, log_file = self.start_cloudflared()
        self.state["cloudflared_pid"] = pid
        self.state["cloudflared_log"] = str(log_file)
        new_url = self.wait_for_new_url(log_file, old_url, self.args.url_timeout)
        if not new_url:
            self.state["tunnel_public_ok"] = False
            self.log(f"RESTART failed: no new quick-tunnel URL in {log_file} after {self.args.url_timeout}s (pid {pid})")
            return
        ok, detail = self.wait_public_ok(new_url, self.args.public_timeout)
        self.state["tunnel_url"] = new_url
        self.state["tunnel_public_ok"] = ok
        self.state["public_fail_count"] = 0
        self.log(f"SWAP old={old_url} new={new_url} cloudflared_pid={pid} log={log_file} "
                 f"public_health={'ok' if ok else 'FAIL'} ({detail})")

    def run_loop(self) -> None:
        def _stop(signum, _frame):
            self.stop = True
            self.log(f"signal {signum}; exiting")

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        self.log(f"watchdog start pid={os.getpid()} interval={self.args.interval}s "
                 f"min_restart_interval={self.args.min_restart_interval}s "
                 f"public_fail_threshold={self.args.public_fail_threshold}")
        while not self.stop:
            try:
                self.check_once()
            except Exception as exc:  # keep the loop alive
                self.log(f"ERROR check failed: {type(exc).__name__}: {exc}")
            for _ in range(int(self.args.interval)):
                if self.stop:
                    break
                time.sleep(1)
        self.log("watchdog stopped")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="watch the Cloudflare quick tunnel and keep Pages apiBase current")
    p.add_argument("--repo", default="/workspace/linuxdo-ai-feed")
    p.add_argument("--runtime", default="/workspace/linuxdo-ai-feed-runtime")
    p.add_argument("--state-dir", default="/workspace/linuxdo-ai-feed-runtime/tunnel-watchdog")
    p.add_argument("--pages-worktree", default="/workspace/linuxdo-ai-feed-runtime/gh-pages-wt")
    p.add_argument("--local-origin", default="http://127.0.0.1:8792")
    p.add_argument("--cloudflared", default=shutil.which("cloudflared") or "cloudflared")
    p.add_argument("--read-state-namespace", default=None,
                   help="fallback only; by default the namespace already published on gh-pages is kept")
    p.add_argument("--interval", type=float, default=60, help="seconds between checks")
    p.add_argument("--min-restart-interval", type=float, default=300, help="rate limit: seconds between restarts")
    p.add_argument("--public-fail-threshold", type=int, default=2,
                   help="consecutive public /health failures (local ok) before restart")
    p.add_argument("--url-timeout", type=float, default=90)
    p.add_argument("--public-timeout", type=float, default=180)
    p.add_argument("--once", action="store_true", help="run a single check and exit")
    p.add_argument("--dry-run", action="store_true", help="detect and log only; no restart, no publish")
    p.add_argument("--no-publish", action="store_true", help="restart tunnel but never push gh-pages")
    p.add_argument("--quiet", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    lock_dir = Path(args.state_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(lock_dir / "watchdog.lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another quick_tunnel_watchdog is running", file=sys.stderr)
        return 3
    wd = Watchdog(args)
    if args.once:
        wd.check_once()
    else:
        wd.run_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
