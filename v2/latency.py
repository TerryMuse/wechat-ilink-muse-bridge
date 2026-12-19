#!/usr/bin/env python3
"""Latency stamps for the v2 WeChat driver.

Events (one JSON object per line, append-only):
  poll_received  watch script landed a batch in the pending queue
  wake           watch script woke a worker (cold path)
  warm_hit       warm waiter saw the batch (no cold start)
  claim          worker claimed the batch (mv pending -> processing)
  ack_sent       optional fast acknowledgement bubble sent
  reply_sent     final reply bubble(s) sent
  poll_error / token_expired / recovered   alert-loop events

Usage:
  latency.py stamp <event> [--batch <id>] [--count N] [--file PATH]
  latency.py stats [--file PATH] [--days N]
"""
import argparse
import json
import os
import statistics
import sys
import time

DEFAULT_FILE = os.path.expanduser("~/hooks/state/latency.jsonl")


def stamp(event, batch=None, count=None, path=DEFAULT_FILE, now=None):
    rec = {"ts": now if now is not None else time.time(), "event": event}
    if batch:
        rec["batch"] = str(batch)
    if count is not None:
        rec["count"] = int(count)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def load(path=DEFAULT_FILE, since=None):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since is not None and r.get("ts", 0) < since:
                continue
            rows.append(r)
    return rows


def _pct(values, q):
    if not values:
        return None
    values = sorted(values)
    idx = min(len(values) - 1, int(round(q * (len(values) - 1))))
    return values[idx]


def summarize(rows):
    """Pair events per batch and compute segment latencies (seconds)."""
    by_batch = {}
    for r in rows:
        b = r.get("batch")
        if b:
            by_batch.setdefault(b, {})[r["event"]] = r["ts"]
    segments = {
        "receive->claim": [],
        "claim->ack": [],
        "claim->reply": [],
        "receive->reply": [],
    }
    warm = cold = 0
    for ev in by_batch.values():
        if "warm_hit" in ev:
            warm += 1
        elif "wake" in ev:
            cold += 1
        def diff(a, b):
            return ev[b] - ev[a] if a in ev and b in ev else None
        for name, (a, b) in {
            "receive->claim": ("poll_received", "claim"),
            "claim->ack": ("claim", "ack_sent"),
            "claim->reply": ("claim", "reply_sent"),
            "receive->reply": ("poll_received", "reply_sent"),
        }.items():
            d = diff(a, b)
            if d is not None and d >= 0:
                segments[name].append(d)
    out = {"batches": len(by_batch), "warm": warm, "cold": cold,
           "segments": {}}
    for name, vals in segments.items():
        if vals:
            out["segments"][name] = {
                "n": len(vals),
                "median_s": round(statistics.median(vals), 1),
                "p90_s": round(_pct(vals, 0.9), 1),
                "max_s": round(max(vals), 1),
            }
    return out


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stamp")
    s.add_argument("event")
    s.add_argument("--batch")
    s.add_argument("--count", type=int)
    s.add_argument("--file", default=DEFAULT_FILE)
    st = sub.add_parser("stats")
    st.add_argument("--file", default=DEFAULT_FILE)
    st.add_argument("--days", type=float, default=7)
    args = ap.parse_args()
    if args.cmd == "stamp":
        print(json.dumps(stamp(args.event, args.batch, args.count,
                               args.file)))
    else:
        rows = load(args.file, since=time.time() - args.days * 86400)
        print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
