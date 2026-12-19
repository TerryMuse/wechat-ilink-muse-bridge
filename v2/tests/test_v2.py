import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ack_policy
import context_snapshot
import latency
import media_policy


class TestLatency(unittest.TestCase):
    def test_stamp_and_summarize(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "latency.jsonl")
            latency.stamp("poll_received", "b1", 1, path, now=100.0)
            latency.stamp("wake", "b1", 1, path, now=101.0)
            latency.stamp("claim", "b1", path=path, now=108.0)
            latency.stamp("reply_sent", "b1", path=path, now=120.0)
            latency.stamp("poll_received", "b2", 1, path, now=200.0)
            latency.stamp("warm_hit", "b2", 1, path, now=201.0)
            latency.stamp("claim", "b2", path=path, now=202.0)
            latency.stamp("reply_sent", "b2", path=path, now=207.0)
            s = latency.summarize(latency.load(path))
            self.assertEqual(s["batches"], 2)
            self.assertEqual(s["warm"], 1)
            self.assertEqual(s["cold"], 1)
            self.assertEqual(s["segments"]["receive->reply"]["median_s"], 13.5)
            self.assertEqual(s["segments"]["receive->claim"]["max_s"], 8.0)

    def test_load_skips_garbage(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.jsonl")
            with open(path, "w") as f:
                f.write("not json\n\n{\"ts\": 1, \"event\": \"wake\"}\n")
            self.assertEqual(len(latency.load(path)), 1)


class TestAckPolicy(unittest.TestCase):
    def test_short_chat_no_ack(self):
        self.assertFalse(ack_policy.needs_ack([{"text": "在吗"}]))
        self.assertFalse(ack_policy.needs_ack([{"text": "好的"}]))

    def test_long_task_acks(self):
        self.assertTrue(ack_policy.needs_ack(
            [{"text": "帮我生成一个视频发给我"}]))
        self.assertTrue(ack_policy.needs_ack(
            [{"text": "x" * 200}]))
        self.assertTrue(ack_policy.needs_ack(
            [{"kind": "image", "text": ""}]))

    def test_ack_text_kinds(self):
        self.assertIn("看一下", ack_policy.ack_text([{"kind": "file"}]))
        self.assertIn("处理", ack_policy.ack_text([{"text": "查一下天气"}]))


class TestMediaPolicy(unittest.TestCase):
    def _file(self, d, size):
        p = os.path.join(d, "f.bin")
        with open(p, "wb") as f:
            f.write(b"\0" * size)
        return p

    def test_small_direct(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._file(d, 1024)
            self.assertEqual(media_policy.decide(p, "file")[0], "direct")

    def test_huge_file_link(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._file(d, media_policy.DIRECT_MAX_BYTES + 1)
            self.assertEqual(media_policy.decide(p, "file")[0], "link")

    def test_compress_real_video(self):
        src = os.path.expanduser(
            "~/videos/sample.mp4")
        if not os.path.exists(src):
            self.skipTest("sample video missing")
        with tempfile.TemporaryDirectory() as d:
            dst = os.path.join(d, "out.mp4")
            size = media_policy.compress_to_target(
                src, dst, target_bytes=512 * 1024)
            self.assertGreater(size, 0)
            self.assertLess(size, 900 * 1024)  # near target, slack ok
            info = media_policy.probe_media(dst)
            self.assertIsNotNone(info["duration_s"])


class TestSnapshot(unittest.TestCase):
    def test_build_capped(self):
        with tempfile.TemporaryDirectory() as d:
            mem = os.path.join(d, "MEMORY.md")
            with open(mem, "w") as f:
                f.write("# M\n" + "\n".join(
                    f"- fact {i} " + "x" * 200 for i in range(50)))
            ev = os.path.join(d, "events.jsonl")
            with open(ev, "w") as f:
                f.write(json.dumps(
                    {"ts": "2026-12-18", "content": "hello"}) + "\n")
            text = context_snapshot.build(mem, ev, max_bytes=2000)
            self.assertLessEqual(len(text.encode()), 2100)
            self.assertIn("Shared context", text)


class TestScripts(unittest.TestCase):
    def test_shell_syntax_and_defaults(self):
        base = os.path.join(os.path.dirname(__file__), "..", "scripts")
        for name in ("ilink-watch-v2.sh", "ilink-warm-wait-v2.sh"):
            r = subprocess.run(["bash", "-n", os.path.join(base, name)])
            self.assertEqual(r.returncode, 0, name)
        warm = open(os.path.join(base, "ilink-warm-wait-v2.sh")).read()
        self.assertIn("ILINK_WARM_IDLE:-900", warm)
        self.assertIn("ILINK_WARM_TOTAL:-7200", warm)
        watch = open(os.path.join(base, "ilink-watch-v2.sh")).read()
        self.assertIn("stamp_latency poll_received", watch)
        self.assertIn("stamp_latency wake", watch)


if __name__ == "__main__":
    unittest.main()
