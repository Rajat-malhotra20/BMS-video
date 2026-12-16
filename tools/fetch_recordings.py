"""Fetches a random 10 min between 12:00 and 14:00 of each bus in BUSES, for its last DAYS recorded days.

    python tools/fetch_recordings.py            # run from the repo root; safe to stop and re-run

Files land in OUT/<bus>/<day>/, outside the repo (OneDrive + git). Chemito's
download task pulls the footage off the bus over 4G, so a bus must be online;
unfinished tasks live on the vendor's side for 7 days and are picked up again
by their id on the next pass or run.

It logs in as media-live5, production's last overflow account, with the
password from VENDOR_CHEMITOAPI_PASSWORD_5. Chemito keeps ONE session per
account, so the key is saved and reused, and a lost session is re-opened at
most every LOGIN_GAP.
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "Prod"))
from vendorclients.chemitoapi import APIError, Client  # noqa: E402

OUT = "C:/bms-recordings"
FROM, TO = "12:00:00", "14:00:00"
BUSES = {"DL1PD8621", "DL1PD8679", "DL1PD8588", "DL1PD8633", "DLPD8611"}
DAYS = 3  # per bus, newest first; a task already created counts, whatever its day
CLIP = timedelta(minutes=10)  # one clip per bus and day, at a random start inside FROM..TO
CAMS = list(range(1, 8))
MIN_FREE_GB = 40
LOGIN_GAP = 5 * 60
POLL = 20
STALL = 60 * 60       # no progress this long: leave the task open, go to the next day
RETRY_PASS = 15 * 60  # wait between passes over what's left (bus offline etc.)
RUN_HOURS = 24
AUTH_CODES = {203, 204, 209, 210}
FFPROBE = os.path.join(ROOT, "tools", "ffprobe.exe")
USER, PASSWORD_ENV = "media-live5", "VENDOR_CHEMITOAPI_PASSWORD_5"
KEY_FILE, STATE_FILE = f"{OUT}/_key_{USER}.txt", f"{OUT}/_state.json"

T0 = time.time()
stop = threading.Event()
_lock, _login_lock = threading.Lock(), threading.Lock()
_last_login = 0.0
state = {}  # "<bus>/<day>" -> {"task": id, "done": bool, "note": str}


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def save(key, **kw):
    with _lock:
        state.setdefault(key, {}).update(kw)
        with open(STATE_FILE + ".tmp", "w") as f:
            json.dump(state, f, indent=1)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)


def login(client, dead_key):
    """New session, unless another thread already replaced dead_key."""
    global _last_login
    with _login_lock:
        if client.key and client.key != dead_key:
            return
        wait = _last_login + LOGIN_GAP - time.time()
        if wait > 0:
            log(f"session lost, logging in again in {wait:.0f}s")
            stop.wait(wait)
        fresh = Client(client.base_url, client.timeout)
        key = fresh.login(USER, os.environ[PASSWORD_ENV])
        _last_login = time.time()
        client.use_key(key)
        with open(KEY_FILE, "w") as f:
            f.write(key)
        log("logged in")


def call(client, fn):
    """fn() with re-login on a dead session and retries on network errors."""
    for attempt in range(6):
        key = client.key
        try:
            return fn()
        except APIError as e:
            if e.code not in AUTH_CODES:
                raise
            login(client, key)
        except (RuntimeError, OSError) as e:
            if attempt == 5:
                raise RuntimeError(str(e)[:200]) from e
            stop.wait(15)
    raise RuntimeError("session kept getting lost")


def playable(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name,width,height", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=120)
    return r.stdout.strip()


def pick_clip(rows, day):
    """(start, end, cams): a random CLIP inside FROM..TO, among the starts (5 min
    grid) where the most cameras recorded at least 90% of it. None = no footage."""
    ts = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S")  # noqa: E731
    first, last = ts(f"{day} {FROM}"), ts(f"{day} {TO}") - CLIP
    options = []
    start = first
    while start <= last:
        end, cams = start + CLIP, []
        for cam in sorted({r["chn"] for r in rows}):
            covered, upto = timedelta(0), start
            for a, b in sorted((ts(r["starttime"]), ts(r["endtime"])) for r in rows if r["chn"] == cam):
                a, b = max(a, upto), min(b, end)
                if b > a:
                    covered, upto = covered + (b - a), b
            if covered >= CLIP * 0.9:
                cams.append(cam)
        options.append((str(start), str(end), cams))
        start += timedelta(minutes=5)
    most = max(len(o[2]) for o in options)
    return random.choice([o for o in options if len(o[2]) == most]) if most else None


def fetch_day(client, bus, terid, day):
    """True when finished with this day (downloaded, or nothing recorded)."""
    key = f"{bus}/{day}"
    task = state.get(key, {}).get("task")
    if not task:
        rows = call(client, lambda: client.record_files(terid, f"{day} {FROM}", f"{day} {TO}", CAMS, 1))
        clip = pick_clip(rows, day)
        if not clip:
            save(key, done=True, note="no full 10 min recorded 12:00-14:00")
            return True
        start, end, cams = clip
        task = call(client, lambda: client.add_download_task(terid, start, end, cams, "demo", 1))
        if not task:
            raise RuntimeError("vendor returned no task id")
        save(key, task=task, start=start, cams=cams)
        log(key, "task", task, start[11:], "cams", cams)

    percent, moved = -1, time.time()
    while not stop.is_set():
        try:
            st = call(client, lambda: client.download_task_state(task, day))  # date = the recording's date
        except APIError as e:
            if e.code != 212:
                raise
            st = {}
        if st.get("state") == 3:
            break
        if st.get("state") == 8:  # seen for days about 2+ weeks back: never starts. Another day takes its place.
            save(key, task=None, done=True, note=f"vendor never started task {task} (state 8)")
            log(key, "vendor won't fetch this day (state 8)")
            return True
        if st.get("percent", 0) != percent:
            percent, moved = st.get("percent", 0), time.time()
        elif time.time() - moved > STALL:
            log(key, f"stuck at {percent}% (state {st.get('state')}), coming back later")
            return False
        stop.wait(POLL)
    if stop.is_set():
        return False

    files = call(client, lambda: client.download_task_files(task))
    if not files:
        raise RuntimeError("task finished with no files")
    folder = f"{OUT}/{bus}/{day}"
    os.makedirs(folder, exist_ok=True)
    total, formats = 0, set()
    for i, f in enumerate(sorted(files, key=lambda f: (f["dir"], f["name"]))):
        # the name comes from the vendor: never let it pick a path
        dst = f"{folder}/{i:02d}_" + re.sub(r"[^A-Za-z0-9_.-]", "_", f["name"])
        if not os.path.exists(dst):
            def get(f=f, dst=dst):
                with client.open_download(f["dir"], f["name"]) as r, open(dst + ".part", "wb") as w:
                    shutil.copyfileobj(r, w, 1 << 20)
                    want = int(r.headers.get("Content-Length") or 0)
                if want and os.path.getsize(dst + ".part") != want:
                    raise RuntimeError("file cut short")
                os.replace(dst + ".part", dst)
            call(client, get)
        total += os.path.getsize(dst)
        formats.add(playable(dst) or f"UNPLAYABLE {f['name']}")
    save(key, done=True, files=len(files), mb=round(total / 1e6, 1), formats=sorted(formats))
    log(key, f"DONE {len(files)} files, {total/1e6:.0f} MB, {sorted(formats)}")
    if all(x.startswith("UNPLAYABLE") for x in formats):
        raise SystemExit("files don't play, not fetching more from this bus")
    return True


def recorded_days(client, terid):
    today = datetime.now().date()
    months = sorted({(today - timedelta(days=n)).replace(day=1) for n in range(0, 75)})
    days = set()
    for m in months:
        rows = call(client, lambda: client._get("/api/v1/basic/record/calendar",
                                                {"terid": terid, "starttime": str(m), "st": 1, "pbt": 0})) or []
        days |= {r["date"] for r in rows}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return sorted((d for d in days if f"{d} {TO}" < now), reverse=True)


def plan(bus, days):
    """Days still to fetch, best first: open tasks, then new days up to DAYS."""
    mine = {k.split("/")[1]: v for k, v in list(state.items()) if k.startswith(bus + "/")}
    tasks = [d for d, v in mine.items() if v.get("task")]
    open_tasks = [d for d in tasks if not mine[d].get("done")]
    new = [d for d in days if d not in tasks and not mine.get(d, {}).get("done")]
    return open_tasks + new[:max(0, DAYS - len(tasks))]


def bus_worker(client, bus, terid):
    while not stop.is_set():
        try:
            days = recorded_days(client, terid)
            failed = 0
            while failed < 3 and not stop.is_set():  # 3 in a row: most likely offline, leave it alone for a while
                todo = plan(bus, days)
                if not todo:
                    log(bus, "ALL DAYS DONE")
                    return
                day = todo[failed % len(todo)]
                try:
                    failed = 0 if fetch_day(client, bus, terid, day) else failed + 1
                except Exception as e:
                    log(f"{bus}/{day}", "failed, coming back later:", e)
                    save(f"{bus}/{day}", note=str(e)[:200])
                    failed += 1
                    stop.wait(30)
        except SystemExit as e:
            log(bus, "STOPPED:", e)
            return
        except Exception as e:
            log(bus, "not reachable:", e)
        stop.wait(RETRY_PASS)


def main():
    if not os.environ.get(PASSWORD_ENV):
        sys.exit(f"set {PASSWORD_ENV} ({USER}'s password) first")
    os.makedirs(OUT, exist_ok=True)
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    with open(os.path.join(ROOT, "prototype/backend/config/vendors.json")) as f:
        client = Client(json.load(f)["chemitoapi"]["baseUrl"], 60)
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE) as f:
            client.use_key(f.read())
    else:
        login(client, "")
    devices = call(client, client.list_devices)
    workers = [threading.Thread(target=bus_worker, args=(client, d.get("carlicence") or d["terid"], d["terid"]), daemon=True)
               for d in devices if d.get("carlicence") in BUSES]
    for w in workers:
        w.start()
    why = "every bus finished"
    while any(w.is_alive() for w in workers):
        if shutil.disk_usage(OUT).free < MIN_FREE_GB * 1e9:
            why = f"less than {MIN_FREE_GB} GB free"
            break
        if time.time() - T0 > RUN_HOURS * 3600:
            why = f"{RUN_HOURS} h limit"
            break
        time.sleep(10)
    stop.set()
    for w in workers:
        w.join(90)
    done = [v for v in state.values() if v.get("files")]
    log(f"END ({why}): {len(done)} bus-days, {sum(v['mb'] for v in done)/1e3:.1f} GB; "
        f"{sum(1 for v in state.values() if not v.get('done'))} started but unfinished")


if __name__ == "__main__":
    main()
