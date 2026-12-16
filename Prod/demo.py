"""Demo feeds: N recorded clips (demo/1.mp4 ... demo/7.mp4, 10 min of DL1PD8643 cams 1-7), each looped live.

The frontend falls back to them when a bus's real camera has no video, so
the CCTV screens never show a dead tile: camera N's panel plays clip N. They
are clearly badged "Demo · recorded" there - never passed off as that bus's
live view.

Pipeline, all inside this pod and all on localhost, one ffmpeg for all clips
(so every camera shows the same moment of the same 10 minutes):
    ffmpeg -re -stream_loop -1 demo/N.mp4  --RTSP-->  MediaMTX path "demoN"
    MediaMTX HLS (127.0.0.1:8888)  --proxied by api.py-->  GET /api/demo/N/...
(/api/demo/<file> without a number is clip 1, for older frontends.)

Demo sets, when DEMO_SETS_DIR has any (built by tools/build_demo_sets.py: one
set = one bus-day, 7 cameras, same minutes), give each bus its own footage:
    GET /api/demo/bus/<bus>/<cam>/index.m3u8
Only buses listed in buses.txt there. A bus we have footage of gets its own,
the rest are dealt one at random; either way it is always the same set.
    GET /api/demo/order -> {"order": [bus, ...]}
is the order to list those buses in, so that neighbours never show the same
footage. Nothing runs for them: the files are already
cut into segments and the playlist is worked out from the clock, so every
camera of a set shows the same moment and loops forever. For any other bus
that URL plays clip <cam>.

Only the API port is exposed, so the demo goes through the same token check
as every other route. Disabled (and /api/demo answers 503) when a clip or
either binary is missing - the rest of the API is unaffected.
"""

import functools
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from domain import fleet_name

HERE = os.path.dirname(os.path.abspath(__file__))
HLS_ORIGIN = "http://127.0.0.1:8888/demo{}/"
RTSP_URL = "rtsp://127.0.0.1:8554/demo{}"
RESTART_DELAY = 5

# Filenames MediaMTX serves for a path: index.m3u8, <variant>.m3u8, segments
# and init parts (.mp4 for fmp4). No slashes, no "..", nothing else proxied.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.(m3u8|mp4|m4s|ts)$")
_URI_ATTR = re.compile(r'URI="([^"]+)"')

SEG_SECONDS = 2   # tools/build_demo_sets.py cuts exactly this
LIVE_WINDOW = 6   # segments listed in a playlist
GAP = 7           # buses before a set may come up again in the order

sets_dir, sets = "", []  # folder names in sets_dir
_dealt = {}              # bus -> its set, in listing order, for the buses in sets_dir/buses.txt
_own = {}                # bus -> its own sets (folder = <bus>_<day>)

enabled = False
clips = 0  # how many demo clips are looping (paths demo1..demo<clips>)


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


def start(videos: list, config: str, mediamtx: str = "mediamtx", ffmpeg: str = "ffmpeg") -> bool:
    """videos[i] loops into MediaMTX path demo<i+1>."""
    global enabled, clips
    mediamtx_bin, ffmpeg_bin = shutil.which(mediamtx), shutil.which(ffmpeg)
    missing = [what for what, ok in (
        *((f"clip {v}", os.path.isfile(v)) for v in videos),
        ("clips (none configured)", videos),
        (f"config {config}", os.path.isfile(config)),
        (f"binary {mediamtx}", mediamtx_bin),
        (f"binary {ffmpeg}", ffmpeg_bin),
    ) if not ok]
    if missing:
        print(f"demo: disabled - missing {', '.join(missing)}")
        return False

    threading.Thread(target=_supervise, args=("mediamtx", [mediamtx_bin, config]), daemon=True).start()
    time.sleep(1)  # let MediaMTX bind RTSP before the first publish attempt
    # ONE ffmpeg for every clip, so the cameras stay on the same moment: they
    # start together, loop together (the clips are cut to the same length and
    # aligned on the bus clock) and, if anything fails, restart together.
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
    for video in videos:
        cmd += ["-re", "-stream_loop", "-1", "-i", video]
    for n in range(1, len(videos) + 1):
        cmd += ["-map", f"{n - 1}:v:0", "-c", "copy",   # video only, H.264 with 1 s GOPs
                "-f", "rtsp", "-rtsp_transport", "tcp", RTSP_URL.format(n)]
    threading.Thread(target=_supervise, args=("ffmpeg demo", cmd), daemon=True).start()
    clips = len(videos)
    enabled = True
    print(f"demo: enabled ({', '.join(videos)})")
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


def _bus_key(bus: str) -> str:
    return fleet_name(re.sub(r"[^A-Z0-9]", "", bus.upper()))


def load_sets(folder: str) -> int:
    """buses.txt in the folder (one bus per line) says which buses get a set.
    Listing order: 3 buses with their own footage, then the others shuffled,
    with the remaining own-footage buses in the middle. Each takes the least
    used set that none of the GAP buses before it has. A bus not listed keeps
    the built-in clips. Without buses.txt every bus gets a set, by hash."""
    global sets_dir, sets, _dealt, _own
    sets_dir, sets, _dealt, _own = folder, [], {}, {}
    if not os.path.isdir(folder):
        return 0
    sets = sorted(d for d in os.listdir(folder)
                  if not d.startswith(".") and os.path.isfile(os.path.join(folder, d, "1.m3u8")))
    for s in sets:
        _own.setdefault(_bus_key(s.partition("_")[0]), []).append(s)
    listing = os.path.join(folder, "buses.txt")
    if os.path.isfile(listing):
        with open(listing, encoding="utf-8") as f:
            buses = sorted({_bus_key(line) for line in f} - {""})
        rng = random.Random(1)  # fixed seed: same deal after every restart
        rng.shuffle(buses)
        own, rest = [b for b in buses if b in _own], [b for b in buses if b not in _own]
        mid = len(rest) // 2
        used = []
        for b in (own[:3] + rest[:mid] + own[3:] + rest[mid:]) if sets else []:
            _dealt[b] = min(_own.get(b) or sets, key=lambda s: (s in used[-GAP:], used.count(s), rng.random()))
            used.append(_dealt[b])
    print(f"demo: {len(sets)} demo sets for {len(_dealt) or 'any'} buses")
    return len(sets)


def set_for(bus: str):
    """The bus's set, or None when it has none."""
    key = _bus_key(bus)
    if _dealt or not sets:
        return _dealt.get(key)
    mine = _own.get(key) or sets
    return mine[int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") % len(mine)]


@functools.lru_cache(maxsize=None)
def _segments(path: str) -> tuple:
    """((length, offset), ...) of every segment in <cam>.ts, from its <cam>.m3u8."""
    with open(path, encoding="utf-8") as f:
        return tuple((int(n), int(o)) for n, o in re.findall(r"#EXT-X-BYTERANGE:(\d+)@(\d+)", f.read()))


def live_playlist(total: int, now: float) -> str:
    """The LIVE_WINDOW segments "on air" at `now`, looping 0..total-1 forever."""
    last = int(now // SEG_SECONDS)
    first = last - LIVE_WINDOW + 1
    out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{SEG_SECONDS}",
           f"#EXT-X-MEDIA-SEQUENCE:{first}", f"#EXT-X-DISCONTINUITY-SEQUENCE:{(first - 1) // total}"]
    for n in range(first, last + 1):
        if n % total == 0:  # back to the start: timestamps jump
            out.append("#EXT-X-DISCONTINUITY")
        out += [f"#EXTINF:{SEG_SECONDS}.0,", f"{n % total}.ts"]
    return "\n".join(out) + "\n"


def _fetch_set(folder: str, cam: int, file: str):
    base = os.path.join(sets_dir, folder, str(cam))
    segments = _segments(base + ".m3u8")
    if file == "index.m3u8":
        return 200, "application/vnd.apple.mpegurl", live_playlist(len(segments), time.time()).encode()
    m = re.fullmatch(r"(\d{1,6})\.ts", file)
    if not m or int(m[1]) >= len(segments):
        raise ValueError(f"bad demo file name {file!r}")
    length, offset = segments[int(m[1])]
    with open(base + ".ts", "rb") as f:
        f.seek(offset)
        return 200, "video/mp2t", f.read(length)


class Unavailable(Exception):
    """MediaMTX isn't answering (demo disabled, or still starting)."""


def fetch(name: str, query: dict):
    """(status, content_type, body) for one MediaMTX HLS file; `name` is
    "<clip>/<file>" (bare "<file>" = clip 1), or of a bus's demo set,
    "bus/<bus>/<cam>/<file>". Raises ValueError for a name
    outside the allow-list, Unavailable when MediaMTX isn't answering. (Not
    ConnectionError - api.py reads that as "the browser hung up".) `query`
    (parse_qs output) is forwarded minus our token - MediaMTX ties
    variant/segment requests to ?session=."""
    if name == "order":
        return 200, "application/json", json.dumps({"order": list(_dealt)}).encode()
    m = re.fullmatch(r"bus/([^/]+)/(\d{1,2})/([^/]+)", name)
    if m:
        cam = (int(m[2]) - 1) % 7 + 1
        folder = set_for(urllib.parse.unquote(m[1]))
        if folder:
            return _fetch_set(folder, cam, m[3])
        name = f"{cam}/{m[3]}"
    if not enabled:
        raise Unavailable("demo is off")
    clip, _, file = name.rpartition("/")
    clip = clip or "1"
    if not (clip.isdigit() and 1 <= int(clip) <= clips) or not _SAFE_NAME.match(file) or ".." in file:
        raise ValueError(f"bad demo file name {name!r}")
    fwd = urllib.parse.urlencode({k: v for k, v in query.items() if k != "token"}, doseq=True)
    try:
        with urllib.request.urlopen(HLS_ORIGIN.format(int(clip)) + file + (f"?{fwd}" if fwd else ""), timeout=10) as r:
            return r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "text/plain"), e.read()
    except (urllib.error.URLError, OSError) as e:
        raise Unavailable(str(e)) from e
