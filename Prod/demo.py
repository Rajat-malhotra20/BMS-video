"""Demo feed: a recorded clip (bus DL1PD8643, camera 1, 5 min) looped live.

The frontend falls back to it on an ONLINE bus whose real camera won't open,
so the CCTV screens never show a dead tile for a bus that is actually
running. It is clearly badged "Demo · recorded" there - never passed off as
that bus's live view.

Pipeline, all inside this pod and all on localhost:
    ffmpeg -re -stream_loop -1 demo.mp4  --RTSP-->  MediaMTX path "demo"
    MediaMTX HLS (127.0.0.1:8888)  --proxied by api.py-->  GET /api/demo/...

Only the API port is exposed, so the demo goes through the same token check
as every other route. Disabled (and /api/demo answers 503) when the clip or
either binary is missing - the rest of the API is unaffected.
"""

import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HLS_ORIGIN = "http://127.0.0.1:8888/demo/"
RTSP_URL = "rtsp://127.0.0.1:8554/demo"
RESTART_DELAY = 5

# Filenames MediaMTX serves for a path: index.m3u8, <variant>.m3u8, segments
# and init parts (.mp4 for fmp4). No slashes, no "..", nothing else proxied.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.(m3u8|mp4|m4s|ts)$")
_URI_ATTR = re.compile(r'URI="([^"]+)"')

enabled = False


def _supervise(name: str, cmd: list):
    """Runs cmd forever, restarting it RESTART_DELAY s after any exit."""
    while True:
        print(f"demo: starting {name}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            _, err = proc.communicate()
            tail = (err or "").strip().splitlines()[-3:]
            print(f"demo: {name} exited ({proc.returncode}): {' | '.join(tail)}")
        except OSError as e:
            print(f"demo: {name} failed to start: {e}")
        time.sleep(RESTART_DELAY)


def start(video: str, config: str, mediamtx: str = "mediamtx", ffmpeg: str = "ffmpeg") -> bool:
    global enabled
    mediamtx_bin, ffmpeg_bin = shutil.which(mediamtx), shutil.which(ffmpeg)
    missing = [what for what, ok in (
        (f"clip {video}", os.path.isfile(video)),
        (f"config {config}", os.path.isfile(config)),
        (f"binary {mediamtx}", mediamtx_bin),
        (f"binary {ffmpeg}", ffmpeg_bin),
    ) if not ok]
    if missing:
        print(f"demo: disabled - missing {', '.join(missing)}")
        return False

    threading.Thread(target=_supervise, args=("mediamtx", [mediamtx_bin, config]), daemon=True).start()
    time.sleep(1)  # let MediaMTX bind RTSP before the first publish attempt
    threading.Thread(target=_supervise, args=("ffmpeg", [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-re", "-stream_loop", "-1", "-i", video,
        "-map", "0:v:0", "-c", "copy",   # video only: the clip's audio track is empty
        "-f", "rtsp", "-rtsp_transport", "tcp", RTSP_URL,
    ]), daemon=True).start()
    enabled = True
    print(f"demo: enabled ({video})")
    return True


def _with_token(uri: str, token: str) -> str:
    if not token or uri.startswith("data:"):
        return uri
    return f"{uri}{'&' if '?' in uri else '?'}token={token}"


def rewrite_playlist(text: str, token: str) -> str:
    """Carries ?token= onto every URI in an m3u8. hls.js resolves the variant
    playlist, init part and segments relative to the playlist URL but drops
    its query string, so without this each follow-up request would be 401."""
    if not token:
        return text
    out = []
    for line in text.splitlines():
        if line and not line.startswith("#"):
            line = _with_token(line, token)
        elif "URI=" in line:
            line = _URI_ATTR.sub(lambda m: f'URI="{_with_token(m.group(1), token)}"', line)
        out.append(line)
    return "\n".join(out) + "\n"


class Unavailable(Exception):
    """MediaMTX isn't answering (demo disabled, or still starting)."""


def fetch(name: str, query: dict):
    """(status, content_type, body) for one MediaMTX HLS file. Raises
    ValueError for a name outside the allow-list, Unavailable when MediaMTX
    isn't answering. (Not ConnectionError - api.py reads that as "the
    browser hung up".) `query` (parse_qs output) is forwarded minus our
    token - MediaMTX ties variant/segment requests to ?session=."""
    if not _SAFE_NAME.match(name) or ".." in name:
        raise ValueError(f"bad demo file name {name!r}")
    fwd = urllib.parse.urlencode({k: v for k, v in query.items() if k != "token"}, doseq=True)
    try:
        with urllib.request.urlopen(HLS_ORIGIN + name + (f"?{fwd}" if fwd else ""), timeout=10) as r:
            return r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "text/plain"), e.read()
    except (urllib.error.URLError, OSError) as e:
        raise Unavailable(str(e)) from e
