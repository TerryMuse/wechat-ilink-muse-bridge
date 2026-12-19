#!/usr/bin/env python3
"""Build the small shared-context snapshot a cold worker reads first.

Cold start cost today: the woken worker re-reads MEMORY.md, recent
daily notes and memory-events before it can reply. This snapshot
pre-digests the parts that matter for a WeChat reply into one capped
file (default ~/hooks/state/shared-context.md, the path the bridge
contract already checks). A cron or the watch script refreshes it;
the worker reads only this when it is fresher than 6 hours.
"""
import argparse
import json
import os
import time

HOME = os.path.expanduser("~")
MAX_BYTES = 6000


def _tail_lines(path, n):
    if not os.path.exists(path):
        return []
    with open(path, errors="ignore") as f:
        return f.read().splitlines()[-n:]


def build(memory_md=os.path.join(HOME, "MEMORY.md"),
          events=os.path.join(HOME, "hooks/state/memory-events.jsonl"),
          max_bytes=MAX_BYTES):
    # Header must carry version:/updated_at: lines: ilink.py health
    # parses updated_at (ISO-8601) for snapshot freshness.
    parts = ["# Shared context snapshot\nversion: 2\nupdated_at: "
             + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n"]
    facts = [l for l in _tail_lines(memory_md, 400)
             if l.startswith("- ")][:25]
    if facts:
        parts.append("## Long-term facts (excerpt)\n" + "\n".join(facts))
    ev = []
    for line in _tail_lines(events, 30):
        try:
            r = json.loads(line)
            ev.append(f"- [{r.get('ts', '')}] {r.get('content', '')}")
        except json.JSONDecodeError:
            continue
    if ev:
        parts.append("## Recent WeChat events\n" + "\n".join(ev[-15:]))
    text = "\n\n".join(parts) + "\n"
    encoded = text.encode()
    if len(encoded) > max_bytes:
        text = encoded[:max_bytes].decode(errors="ignore").rsplit("\n", 1)[0]
        text += "\n(truncated)\n"
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(
        HOME, "hooks/state/shared-context.md"))
    ap.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    args = ap.parse_args()
    text = build(max_bytes=args.max_bytes)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, args.out)
    print(f"snapshot {len(text.encode())} bytes -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
