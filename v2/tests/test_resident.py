"""Resident poller tests with a mock ilink client (no network, no queue)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RESIDENT = os.path.join(HERE, "..", "resident", "resident_poll.py")

MOCK = r'''
import json, os, sys
state = os.environ["MOCK_STATE"]
seq = json.load(open(os.path.join(state, "seq.json")))
idx_file = os.path.join(state, "idx")
idx = int(open(idx_file).read()) if os.path.exists(idx_file) else 0
cmd = sys.argv[1]
with open(os.path.join(state, "calls.log"), "a") as f:
    f.write(cmd + "\n")
if cmd == "poll":
    item = seq[min(idx, len(seq) - 1)]
    open(idx_file, "w").write(str(idx + 1))
    print(item)
elif cmd == "commit":
    sys.stdin.read()
    print("COMMIT_OK")
elif cmd == "typing":
    print("TYPING_OK")
'''

BATCH = json.dumps({"msgs": [{"from_user_id": "owner1", "kind": "text",
                                "text": "hi", "message_id": 1,
                                "context_token": "ctx"}],
                    "commit": {"cursor": "c2", "ids": [1]}})
EMPTY = json.dumps({"msgs": [], "commit": {"cursor": "c1", "ids": []}})


class ResidentTest(unittest.TestCase):
    def run_resident(self, mode, seq, max_seconds=30):
        td = tempfile.mkdtemp()
        data = os.path.join(td, "data"); state = os.path.join(td, "state")
        mock_state = os.path.join(td, "mock")
        for d in (data, state, mock_state):
            os.makedirs(d)
        json.dump({"owner_id": "owner1", "owner_ids": ["owner1"]},
                  open(os.path.join(data, "owner.json"), "w"))
        json.dump(seq, open(os.path.join(mock_state, "seq.json"), "w"))
        mock = os.path.join(td, "mock_ilink.py")
        open(mock, "w").write(MOCK)
        env = dict(os.environ, MOCK_STATE=mock_state)
        r = subprocess.run(
            [sys.executable, RESIDENT, "--mode", mode,
             "--data-dir", data, "--state-dir", state,
             "--client", mock, "--python", sys.executable,
             "--max-seconds", str(max_seconds)],
            capture_output=True, text=True, timeout=60, env=env)
        calls = ""
        p = os.path.join(mock_state, "calls.log")
        if os.path.exists(p):
            calls = open(p).read()
        return r, data, state, calls

    def test_live_queues_commits_and_exits(self):
        r, data, state, calls = self.run_resident("live", [EMPTY, BATCH])
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertIn("NEW_MESSAGES", r.stdout)
        pending = json.load(open(os.path.join(state, "ilink-pending.json")))
        self.assertEqual(len(pending["msgs"]), 1)
        self.assertIn("typing", calls)
        self.assertIn("commit", calls)
        self.assertFalse(os.path.exists(
            os.path.join(state, "ilink-commit-pending.json")))

    def test_shadow_never_consumes(self):
        r, data, state, calls = self.run_resident(
            "shadow", [BATCH], max_seconds=3)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("batch_received", r.stdout)
        self.assertFalse(os.path.exists(
            os.path.join(state, "ilink-pending.json")))
        self.assertNotIn("commit", calls)
        self.assertNotIn("typing", calls)

    def test_live_token_expired_exits_for_rescan(self):
        r, *_ = self.run_resident("live", ["TOKEN_EXPIRED"])
        self.assertEqual(r.returncode, 11)
        self.assertIn("TOKEN_EXPIRED", r.stdout)

    def test_live_pending_exists_exits_immediately(self):
        # Seed pending via a first live run, then a second run must exit
        # 14 without polling (wake the agent instead of double-polling).
        r, data, state, calls = self.run_resident("live", [BATCH])
        self.assertEqual(r.returncode, 10)
        # second run against same dirs
        td_mock = None
        env = dict(os.environ, MOCK_STATE=os.path.dirname(state) + "/mock")
        mock = os.path.join(os.path.dirname(state), "mock_ilink.py")
        r2 = subprocess.run(
            [sys.executable, RESIDENT, "--mode", "live",
             "--data-dir", data, "--state-dir", state,
             "--client", mock, "--python", sys.executable,
             "--max-seconds", "30"],
            capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r2.returncode, 14, r2.stdout + r2.stderr)


if __name__ == "__main__":
    unittest.main()
