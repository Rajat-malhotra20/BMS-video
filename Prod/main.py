"""Entry point. Ported from prototype/backend/main.go, minus the MediaMTX
reverse proxy and vendor-startup complexity that only mattered for the FLV
byte-hub Prod doesn't have (see api.py's module docstring). Every stream
this process serves is a direct vendor URL — Chemito's HTTP-FLV, Sumith's
HLS/embed — handed straight to the frontend, never proxied.

Run:
    cd Prod
    cp config/vendors.json.example config/vendors.json   # fill in real creds
    cp config/buses.json.example config/buses.json        # optional
    python main.py
"""

import os
import threading
import time

import demo
import settings
from api import App, serve
from domain import StreamRequest
from services.stream_service import StreamService
from vendors.chemitoapi_adapter import Adapter as ChemitoAdapter
from vendors.registry import Registry
from vendors.sumithlive_adapter import Adapter as SumithliveAdapter

# How many channels get auto-started per bus at boot, regardless of what the
# vendor's own device-count reports — a DVR's reported channel count is how
# many camera inputs it has wired, not how many it can stream simultaneously.
STARTUP_AUTO_START_CHANNELS_PER_BUS = 4


def env(key: str, fallback: str) -> str:
    return os.environ.get(key, "").strip() or fallback


def run_startup_auto_start(stream: StreamService, buses: dict):
    """Runs once at boot so cams are already live by the time anyone looks.
    Not a recurring poll: Chemito has a small real concurrent-session
    capacity, and re-triggering it for channels nobody's watching burns
    through that budget for nothing."""
    seen = set()

    def start_bus_channels(bus_id, vendor, params, n):
        for cam in range(1, n + 1):
            try:
                stream.start_stream(StreamRequest(bus=bus_id, cam=cam, vendor=vendor, main=True, audio=True, vendor_params=params))
            except Exception as e:
                print(f"startup-auto-start: {bus_id} cam {cam}: {e}")
            time.sleep(2)

    threads = []
    for entry in stream.vendor_roster():
        bus_id = entry.key.removesuffix("_1")
        seen.add(bus_id)
        if entry.vendor == "chemitoapi":
            # Its live URL dies in ~180s and each resolve claims a port slot,
            # so pre-resolving at boot only blocks the first real viewer.
            continue
        n = entry.channels or STARTUP_AUTO_START_CHANNELS_PER_BUS
        n = min(n, STARTUP_AUTO_START_CHANNELS_PER_BUS)
        t = threading.Thread(target=start_bus_channels, args=(bus_id, entry.vendor, entry.vendor_params, n), daemon=True)
        t.start()
        threads.append(t)

    # buses.json is only a fallback, for vendors that can't be listed —
    # anything the roster already found is skipped.
    for bus_id, cfg in buses.items():
        if bus_id in seen or cfg.vendor == "chemitoapi":
            continue
        t = threading.Thread(target=start_bus_channels, args=(bus_id, cfg.vendor, cfg.vendor_params, STARTUP_AUTO_START_CHANNELS_PER_BUS), daemon=True)
        t.start()
        threads.append(t)

    for t in threads:
        t.join()
    print("startup-auto-start: done")


def main():
    addr = env("ADDR", "0.0.0.0")
    port = int(env("PORT", "8080"))
    cors_origin = env("CORS_ALLOWED_ORIGIN", "*")
    api_token = env("API_TOKEN", "")
    vendors_config = env("VENDORS_CONFIG", "config/vendors.json")
    buses_config = env("BUSES_CONFIG", "config/buses.json")

    if not api_token:
        print("WARNING: API_TOKEN is not set - this API is UNAUTHENTICATED. "
              "Anyone who can reach it can view every camera and open vendor sessions. "
              "Set API_TOKEN before exposing it beyond a trusted network.")

    try:
        vendor_accounts = settings.load_vendors(vendors_config)
    except Exception as e:
        print(f"bridge: {e} (no vendor accounts configured)")
        vendor_accounts = {}
    try:
        buses = settings.load_buses(buses_config)
    except Exception as e:
        print(f"bridge: {e} (no buses configured)")
        buses = {}

    chemito_acct = vendor_accounts.get("chemitoapi", settings.VendorAccount())
    sumith_acct = vendor_accounts.get("sumithlive", settings.VendorAccount())

    # More accounts for live cams once the main one's channels are full, in
    # list order. A password left empty comes from VENDOR_CHEMITOAPI_PASSWORD_1,
    # _2, ... by position (media-live1 -> _1 with the usual naming).
    chemito_more = [
        (a.get("username", ""), a.get("password") or os.environ.get(f"VENDOR_CHEMITOAPI_PASSWORD_{n}", ""))
        for n, a in enumerate(chemito_acct.extra.get("liveAccounts", []), start=1)
    ]
    print("chemitoapi: live accounts: " + ", ".join(
        f"{u}{'' if p else ' (NO PASSWORD)'}"
        for u, p in [(chemito_acct.username, chemito_acct.password), *chemito_more]))

    registry = Registry(
        ChemitoAdapter(chemito_acct.base_url, chemito_acct.username, chemito_acct.password, chemito_more),
        SumithliveAdapter(sumith_acct.base_url, sumith_acct.username, sumith_acct.password,
                           default_project_id=sumith_acct.extra.get("projectId", "")),
    )
    stream = StreamService(registry)
    app = App(stream, buses, api_token, cors_origin)

    threading.Thread(target=run_startup_auto_start, args=(stream, buses), daemon=True).start()

    # Looped recorded clips the frontend shows when a bus's real camera has no
    # video - camera N gets clip N (see demo.py). Off unless clips + binaries are present.
    if env("DEMO_ENABLED", "1") != "0":
        demo.load_sets(env("DEMO_SETS_DIR", "demo-sets"))  # per-bus footage, when there is any
        demo.start(
            [v for v in env("DEMO_VIDEOS", "demo/1.mp4,demo/2.mp4,demo/3.mp4,demo/4.mp4,demo/5.mp4,demo/6.mp4,demo/7.mp4").split(",") if v],
            env("DEMO_MEDIAMTX_CONFIG", "demo/mediamtx.yml"),
            env("DEMO_MEDIAMTX_BIN", "mediamtx"),
            env("DEMO_FFMPEG_BIN", "ffmpeg"),
        )

    serve(app, addr, port)


if __name__ == "__main__":
    main()
