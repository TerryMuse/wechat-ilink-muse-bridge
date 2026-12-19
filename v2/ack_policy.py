#!/usr/bin/env python3
"""Decide whether a batch gets a fast acknowledgement bubble.

The ack exists so a long task never looks like a dropped connection:
worker sends one short bubble within seconds of claiming, then the real
reply when done. Short chat never acks (it would just be noise, the
typing indicator already covers it).
"""
import re

LONG_TASK_PATTERNS = [
    r"生成|渲染|做个视频|做视频|剪|转码|压缩|上传|下载|发给我|发我",
    r"查一下|搜一下|研究|核对|对比|分析|整理|写一|做一|搭|部署|安装|领取",
    r"http[s]?://",
]
MEDIA_KINDS = {"image", "video", "file", "voice"}


def needs_ack(messages):
    """messages: list of dicts with optional 'text' and 'kind'."""
    if not messages:
        return False
    for m in messages:
        if (m.get("kind") or "text") in MEDIA_KINDS:
            return True
        text = m.get("text") or ""
        if len(text) >= 120:
            return True
        if any(re.search(p, text) for p in LONG_TASK_PATTERNS):
            return True
    return False


ACK_TEXTS = {
    "media": "收到，我看一下，稍等。",
    "task": "收到，我来处理，好了马上回你。",
    "long": "收到，内容有点长，我看完回你。",
}


def ack_text(messages):
    for m in messages:
        if (m.get("kind") or "text") in MEDIA_KINDS:
            return ACK_TEXTS["media"]
    if any(len(m.get("text") or "") >= 120 for m in messages):
        return ACK_TEXTS["long"]
    return ACK_TEXTS["task"]
