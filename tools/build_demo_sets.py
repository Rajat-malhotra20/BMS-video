"""Turns downloaded recordings (fetch_recordings.py) into demo sets for Prod/demo.py.

    python tools/build_demo_sets.py        # every finished bus-day not built yet; safe to re-run

One set = one bus, one day, all 7 cameras over the same minutes:
    OUT/<bus>_<day>/<cam>.ts + <cam>.m3u8  (H.264 720p25, no audio, exact 2 s segments in one file)

The date burned into the picture is left readable on purpose; only the GPS
position on the door cameras (6, 7) is blurred.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from fetch_recordings import BUSES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = os.path.join(ROOT, "tools", "ffmpeg.exe")
IN, OUT = "C:/bms-recordings", "C:/bms-recordings/_sets"
CAMS, FPS, SEG = range(1, 8), 25, 2
MIN_SECONDS = 120
SETS_AT_ONCE = 3  # x4 cameras each = 12 encoders
# <bus>-YYMMDD-HHMMSS-HHMMSS-..p4<cam>...
NAME = re.compile(r"-(\d{6})-(\d{6})-(\d{6})-\d+p4(\d\d)")
GPS_BOX = (0.02, 0.88, 0.36, 0.11)  # x, y, w, h as fractions of the picture


def parts(folder):
    """{cam: [(start, end, path), ...]} from the vendor's file names, in order."""
    out = {}
    for f in sorted(os.listdir(folder)):
        m = NAME.search(f)
        if m:
            ts = [datetime.strptime(m[1] + t, "%y%m%d%H%M%S") for t in (m[2], m[3])]
            out.setdefault(int(m[4]), []).append((*ts, os.path.join(folder, f)))
    return {cam: sorted(p) for cam, p in out.items()}


def window(cams):
    """(start, seconds) every camera has footage for, whole segments only."""
    start = max(p[0][0] for p in cams.values())
    end = min(max(x[1] for x in p) for p in cams.values())
    return start, int((end - start).total_seconds()) // SEG * SEG


def encode(cam, files, start, seconds, dst):
    cmd = [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=black:s=1280x720:r={FPS}:d={seconds}"]
    graph, last = [], "0:v"
    files = [f for f in files if f[1] > start]
    for n, (a, _, path) in enumerate(files, 1):
        offset = (a - start).total_seconds()
        if offset < 0:
            cmd += ["-ss", str(-offset)]
        cmd += ["-i", path]
        # Each file sits at its own time; a gap holds the previous file's last frame.
        graph.append(f"[{n}:v]scale=1280:720,setsar=1,setpts=PTS-STARTPTS+{max(offset, 0)}/TB[v{n}]")
        graph.append(f"[{last}][v{n}]overlay=eof_action=repeat[o{n}]")
        last = f"o{n}"
    if cam in (6, 7):
        x, y, w, h = (int(v * s) // 2 * 2 for v, s in zip(GPS_BOX, (1280, 720, 1280, 720)))
        graph.append(f"[{last}]split[a][b];[b]crop={w}:{h}:{x}:{y},boxblur=12:3[c];[a][c]overlay={x}:{y}[gps]")
        last = "gps"
    graph.append(f"[{last}]format=yuv420p[out]")
    cmd += ["-filter_complex", ";".join(graph), "-map", "[out]", "-an", "-frames:v", str(seconds * FPS), "-r", str(FPS),
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", "550k", "-maxrate", "900k", "-bufsize", "1800k",
            "-g", str(FPS * SEG), "-keyint_min", str(FPS * SEG), "-sc_threshold", "0", "-threads", "3",
            "-f", "hls", "-hls_time", str(SEG), "-hls_playlist_type", "vod", "-hls_flags", "single_file",
            "-hls_segment_filename", f"{dst}/{cam}.ts", f"{dst}/{cam}.m3u8"]
    subprocess.run(cmd, check=True)
    with open(f"{dst}/{cam}.m3u8") as f:
        got = f.read().count("#EXTINF")
    if got != seconds // SEG:
        raise RuntimeError(f"cam {cam}: {got} segments, expected {seconds // SEG}")


def build(bus, day):
    name = f"{bus}_{day}"
    cams = parts(f"{IN}/{bus}/{day}")
    missing = [c for c in CAMS if c not in cams]
    if missing:
        return print(name, "skipped: no footage for cams", missing)
    start, seconds = window(cams)
    if seconds < MIN_SECONDS:
        return print(name, f"skipped: only {seconds} s shared by all cameras")
    tmp = f"{OUT}/.{name}"  # renamed when complete, so a half-built set is never served
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda c: encode(c, cams[c], start, seconds, tmp), CAMS))
    os.replace(tmp, f"{OUT}/{name}")
    mb = sum(os.path.getsize(f"{OUT}/{name}/{f}") for f in os.listdir(f"{OUT}/{name}")) / 1e6
    print(name, f"built: {start:%H:%M:%S} + {seconds} s, {mb:.0f} MB", flush=True)


def main():
    with open(f"{IN}/_state.json") as f:
        done = sorted(k.split("/") for k, v in json.load(f).items() if v.get("files") and k.split("/")[0] in BUSES)
    os.makedirs(OUT, exist_ok=True)

    def attempt(job):
        try:
            build(*job)
            return True
        except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
            print("_".join(job), "FAILED:", str(e)[:300], flush=True)
            return False

    todo = [job for job in done if not os.path.isdir(f"{OUT}/{'_'.join(job)}")]
    with ThreadPoolExecutor(SETS_AT_ONCE) as pool:
        ok = list(pool.map(attempt, todo))
    sys.exit(0 if all(ok) else 1)


if __name__ == "__main__":
    main()
