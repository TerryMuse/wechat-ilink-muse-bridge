#!/usr/bin/env python3
"""Resident iLink long-poller (v2).

Why this exists: the Muse hook scheduler does not run the watch script
continuously. Measured 2026-12-18 morning, hook invocations came in
~2-minute bursts separated by 10-28 minute silences, so a WeChat message
could sit un-picked-up for minutes even though getupdates long-poll
itself returns in seconds. Pickup must not depend on hook scheduling.

Wake path (the important part): this process is meant to be launched by
an agent as a *background exec*. It long-polls getupdates continuously;
the moment a batch lands it queues it durably (pending file + typing +
two-phase commit, same semantics as ilink-watch.sh) and then EXITS.
The background-exec completion handoff is what wakes the agent to claim
and reply; the agent then relaunches this poller. A plain systemd
service can do the pickup half but its exit wakes nobody, so systemd
alone is not sufficient (see DESIGN.md section 7).

Modes:
  --mode live    take the shared driver lock (hook yields), queue +
                 commit + typing, exit on first batch / token expiry /
                 prolonged poll failure / max runtime (rearm).
  --mode shadow  observe only: real poll calls (poll is fetch-only, the
                 cursor is NOT advanced without commit), never writes
                 pending, never commits, never lights typing, takes a
                 separate shadow lock so the live hook keeps working.
                 Used to prove continuous pickup during hook silences
                 without consuming real messages.

Exit codes (live): 10 NEW_MESSAGES, 11 TOKEN_EXPIRED, 12 POLL_FAILING,
13 REARM (max runtime reached, relaunch me), 14 PENDING_EXISTS,
2 lock held by another driver, 0 shadow finished / SIGTERM.
"""
import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
DEFAULT_DATA = os.path.join(HOME, "workspace/wechat-ilink/data")
DEFAULT_STATE = os.path.join(HOME, "hooks/state")
DEFAULT_CLIENT = os.path.join(HOME, "workspace/wechat-ilink/bridge/ilink.py")
DEFAULT_PYTHON = os.path.join(
    HOME, "workspace/wechat-ilink/bridge/.venv/bin/python")

stop_requested = False


def _sigterm(_signum, _frame):
    global stop_requested
    stop_requested = True


def atomic_write_json(path, obj):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


class ResidentPoller:
    def __init__(self, args):
        self.mode = args.mode
        self.data_dir = args.data_dir
        self.state_dir = args.state_dir
        self.client = args.client
        self.python = args.python
        self.max_seconds = args.max_seconds
        self.poll_timeout = args.poll_timeout
        self.heartbeat_file = args.heartbeat_file or os.path.join(
            self.state_dir, f"ilink-resident-{self.mode}-heartbeat.json")
        self.log_file = args.log_file
        self.pending_file = os.path.join(self.state_dir, "ilink-pending.json")
        self.commit_pending_file = os.path.join(
            self.state_dir, "ilink-commit-pending.json")
        self.warm_file = os.path.join(self.state_dir, "ilink-warm.json")
        self.cycle = 0
        self.started = time.time()
        self.err_since = 0.0
        self._lock_fh = None

    # -- plumbing ------------------------------------------------------
    def env(self):
        e = dict(os.environ)
        e["ILINK_DATA_DIR"] = self.data_dir
        e["ILINK_HOOK_STATE_DIR"] = self.state_dir
        return e

    def log(self, event, **fields):
        rec = {"ts": round(time.time(), 3), "mode": self.mode,
               "cycle": self.cycle, "event": event, **fields}
        line = json.dumps(rec, ensure_ascii=False)
        print(line, flush=True)
        if self.log_file:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def heartbeat(self, outcome):
        atomic_write_json(self.heartbeat_file, {
            "ts": time.time(), "pid": os.getpid(), "mode": self.mode,
            "cycle": self.cycle, "outcome": outcome,
            "started": self.started,
        })
        if self.mode == "live":
            # Keep the warm marker fresh so the hook script knows a
            # resident worker path is on duty (it also yields on the
            # driver lock; this is belt and braces for older scripts).
            now = int(time.time())
            atomic_write_json(self.warm_file, {
                "since": int(self.started), "activity": now,
                "heartbeat": now, "until": now + 3600,
            })

    def acquire_lock(self):
        name = ("ilink-driver.lock" if self.mode == "live"
                else "ilink-resident-shadow.lock")
        path = os.path.join(self.state_dir, name)
        fh = open(path, "a+")
        # Live cutover: the hook holds the driver lock for each ~19s
        # long-poll and restarts within ~10ms during a burst, so polling
        # with LOCK_NB almost never lands in the gap (measured
        # 2026-12-18 cutover). Queue in the kernel with a blocking flock
        # instead: the waiter is woken on release before the hook's next
        # non-blocking try. SIGALRM bounds the wait at 180s.
        if self.mode == "live":
            def _timeout(signum, frame):
                raise TimeoutError
            old = signal.signal(signal.SIGALRM, _timeout)
            signal.alarm(180)
            try:
                fcntl.flock(fh, fcntl.LOCK_EX)
            except (TimeoutError, InterruptedError):
                fh.close()
                return False
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
        else:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
        self._lock_fh = fh
        return True

    def run_client(self, argv, stdin_text=None, timeout=None):
        return subprocess.run(
            [self.python, self.client, *argv],
            input=stdin_text, capture_output=True, text=True,
            timeout=timeout or self.poll_timeout, env=self.env())

    # -- queue semantics (mirror ilink-watch.sh) -----------------------
    def pending_count(self):
        try:
            with open(self.pending_file, encoding="utf-8") as f:
                return len(json.load(f).get("msgs") or [])
        except Exception:
            return 0

    def flush_commit_pending(self):
        """Retry a previous round's uncommitted payload. False = skip poll."""
        if not os.path.exists(self.commit_pending_file):
            return True
        try:
            with open(self.commit_pending_file, encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            os.replace(self.commit_pending_file,
                       f"{self.commit_pending_file}.corrupt-{int(time.time())}")
            return True
        r = self.run_client(["commit"], json.dumps(payload), timeout=30)
        if r.returncode == 0:
            os.unlink(self.commit_pending_file)
            return True
        self.log("commit_retry_failed")
        return False

    def do_commit(self, commit):
        if not commit:
            return
        atomic_write_json(self.commit_pending_file, commit)
        r = self.run_client(["commit"], json.dumps(commit), timeout=30)
        if r.returncode == 0:
            try:
                os.unlink(self.commit_pending_file)
            except OSError:
                pass
        else:
            self.log("commit_failed_kept_ledger")

    def light_typing(self, sender):
        try:
            with open(os.path.join(self.data_dir, "owner.json"),
                      encoding="utf-8") as f:
                owner = json.load(f).get("owner_id")
        except Exception:
            owner = None
        if owner and sender == owner:
            try:
                self.run_client(["typing", sender, "start"], timeout=15)
            except Exception:
                pass

    # -- main loop -----------------------------------------------------
    def run(self):
        os.makedirs(self.state_dir, exist_ok=True)
        if not self.acquire_lock():
            self.log("lock_held_exit")
            print("LOCK_HELD")
            return 2
        signal.signal(signal.SIGTERM, _sigterm)
        signal.signal(signal.SIGINT, _sigterm)
        self.log("resident_start", max_seconds=self.max_seconds)
        self.heartbeat("start")
        deadline = self.started + self.max_seconds
        backoff = 2.0
        while not stop_requested:
            if time.time() >= deadline:
                self.log("rearm_max_runtime")
                print("REARM")
                return 13 if self.mode == "live" else 0
            if self.mode == "live" and self.pending_count() > 0:
                self.log("pending_exists_exit")
                print("PENDING_EXISTS")
                return 14
            if self.mode == "live" and not self.flush_commit_pending():
                self.heartbeat("commit_retry_pending")
                time.sleep(5)
                continue
            self.cycle += 1
            t0 = time.time()
            self.heartbeat("polling")
            try:
                r = self.run_client(["poll"], timeout=self.poll_timeout)
                out = (r.stdout or "").strip()
            except subprocess.TimeoutExpired:
                out = "POLL_ERROR:resident poll timeout"
            except Exception as e:  # client crash etc.
                out = f"POLL_ERROR:{type(e).__name__}"
            dt = round(time.time() - t0, 3)

            if out.startswith("TOKEN_STALE"):
                self.heartbeat("token_stale")
                self.log("token_stale", poll_secs=dt)
                time.sleep(5)
                continue
            if out.startswith(("NO_TOKEN", "TOKEN_EXPIRED")):
                self.heartbeat("token_expired")
                self.log("token_expired", poll_secs=dt)
                print("TOKEN_EXPIRED")
                return 11 if self.mode == "live" else 0
            try:
                data = json.loads(out)
                msgs = data["msgs"]
                if not isinstance(msgs, list):
                    raise ValueError("msgs not a list")
            except Exception:
                now = time.time()
                if not self.err_since:
                    self.err_since = now
                self.heartbeat("poll_error")
                self.log("poll_error", poll_secs=dt,
                         err_for_secs=round(now - self.err_since),
                         detail=out[:120])
                if self.mode == "live" and now - self.err_since >= 600:
                    print("POLL_FAILING")
                    return 12
                time.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue

            backoff = 2.0
            self.err_since = 0.0
            self.heartbeat("poll_ok")
            if not msgs:
                self.log("poll_empty", poll_secs=dt)
                continue

            # A batch landed.
            self.log("batch_received", poll_secs=dt, count=len(msgs),
                     kinds=[m.get("kind") for m in msgs])
            if self.mode == "shadow":
                # Fetch-only: no commit, so the live driver re-fetches
                # the same batch; nothing is consumed. Avoid a tight
                # re-fetch loop of the same uncommitted batch.
                time.sleep(10)
                continue
            atomic_write_json(self.pending_file, {"msgs": msgs})
            self.light_typing(msgs[0].get("from_user_id"))
            self.do_commit(data.get("commit"))
            # v1.3.3: poll no longer downloads media; entries land with
            # media_status pending and fetch-media patches the batch in
            # place (same as upstream daemon/hook). Run it before the
            # wake so the worker normally reads ready/retry_wait/failed.
            if any(m.get("media_status") in ("pending", "retry_wait")
                   for m in msgs if isinstance(m, dict)):
                try:
                    fr = self.run_client(["fetch-media"], timeout=300)
                    self.log("fetch_media", rc=fr.returncode,
                             detail=(fr.stdout or fr.stderr or "")[:120])
                except Exception as e:
                    self.log("fetch_media_error", detail=type(e).__name__)
            self.heartbeat("batch_queued")
            print("NEW_MESSAGES")
            return 10
        self.log("sigterm_exit")
        print("STOPPED")
        return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=["live", "shadow"], default="live")
    p.add_argument("--data-dir", default=DEFAULT_DATA)
    p.add_argument("--state-dir", default=DEFAULT_STATE)
    p.add_argument("--client", default=DEFAULT_CLIENT)
    p.add_argument("--python", default=DEFAULT_PYTHON)
    p.add_argument("--max-seconds", type=int, default=6 * 3600,
                   help="exit REARM after this long so the agent relaunches")
    p.add_argument("--poll-timeout", type=int, default=120)
    p.add_argument("--heartbeat-file", default=None)
    p.add_argument("--log-file", default=None)
    args = p.parse_args(argv)
    return ResidentPoller(args).run()


if __name__ == "__main__":
    sys.exit(main())
