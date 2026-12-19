#!/usr/bin/env python3
"""Media send strategy for the v2 driver.

Measured 2026-12-18 (upload-only probe, see media-probe-results.jsonl
and DESIGN.md): thresholds below are set from those measurements.
Strategy per file:
  direct    upload as-is through the iLink CDN
  compress  re-encode video to a target size, then direct-upload;
            original follows via temporary link if the user wants it
  link      skip CDN, hand over a temporary download link (e.g. via a
            short-lived tunnel) and say when it expires

Never silently degrade: when compressing, the reply must say so and
offer the original.
"""
import json
import os
import subprocess

# Measured 2026-12-18 (upload-only): 1.66/2.43/6.64/21.6MB all got
# CDN 200 via local curl when throughput held (0.56-2.14MB/s, <=10.3s);
# the one 500 took 32.9s at ~202KB/s with all bytes sent. So the CDN
# failure is an upload-duration window (~30s), not a size cap.
# Some remote egress points cannot reach the CDN at all (connect timeout).
DIRECT_MAX_BYTES = 25 * 1024 * 1024     # 21.6MB proven; headroom cap
COMPRESS_TARGET_BYTES = 6 * 1024 * 1024  # aim when re-encoding
UPLOAD_SPEED_LIMIT_BPS = 256 * 1024     # abort curl below this...
UPLOAD_SPEED_TIME_S = 10                # ...sustained this long
UPLOAD_MAX_S = 25                       # stay inside the CDN window
UPLOAD_RETRIES = 1                      # fresh getuploadurl, upload-only
                                        # retry is safe: nothing delivered
                                        # until sendmessage, which is
                                        # never retried blindly
MIN_VIDEO_BITRATE_KBPS = 400            # below this, prefer link
AUDIO_BITRATE_KBPS = 64


def probe_media(path):
    """ffprobe duration/resolution; returns dict (duration may be None)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-show_entries", "stream=width,height",
             "-of", "json", path],
            capture_output=True, text=True, timeout=30)
        d = json.loads(out.stdout or "{}")
        dur = float(d.get("format", {}).get("duration") or 0) or None
        stream = (d.get("streams") or [{}])[0]
        return {"duration_s": dur, "width": stream.get("width"),
                "height": stream.get("height"),
                "bytes": os.path.getsize(path)}
    except Exception:
        return {"duration_s": None, "width": None, "height": None,
                "bytes": os.path.getsize(path)}


def decide(path, kind="video"):
    """Return (strategy, detail_dict)."""
    size = os.path.getsize(path)
    if kind != "video":
        return ("direct" if size <= DIRECT_MAX_BYTES else "link",
                {"bytes": size})
    info = probe_media(path)
    if size <= DIRECT_MAX_BYTES:
        return "direct", {**info}
    dur = info["duration_s"]
    if not dur:
        return "link", {**info, "reason": "unknown duration"}
    total_kbps = COMPRESS_TARGET_BYTES * 8 / dur / 1000
    video_kbps = total_kbps - AUDIO_BITRATE_KBPS
    if video_kbps < MIN_VIDEO_BITRATE_KBPS:
        return "link", {**info, "video_kbps": round(video_kbps),
                        "reason": "compress would destroy quality"}
    return "compress", {**info, "video_kbps": round(video_kbps),
                        "target_bytes": COMPRESS_TARGET_BYTES}


def compress_to_target(src, dst, target_bytes=COMPRESS_TARGET_BYTES):
    """Two-pass-free single encode sized to target; returns dst size."""
    info = probe_media(src)
    dur = info["duration_s"]
    if not dur:
        raise ValueError("cannot compress: unknown duration")
    total_kbps = target_bytes * 8 / dur / 1000
    video_kbps = max(MIN_VIDEO_BITRATE_KBPS,
                     int(total_kbps - AUDIO_BITRATE_KBPS))
    # Cap resolution at 720p for chat delivery; keep aspect.
    vf = "scale='min(1280,iw)':-2"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src,
           "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
           "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k",
           "-bufsize", f"{video_kbps * 2}k",
           "-c:a", "aac", "-b:a", f"{AUDIO_BITRATE_KBPS}k",
           "-movflags", "+faststart", dst]
    subprocess.run(cmd, check=True, timeout=600)
    return os.path.getsize(dst)
