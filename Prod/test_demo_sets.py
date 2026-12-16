"""python test_demo_sets.py - demo sets: even sharing, looping playlist, file access."""
import json
import os
import shutil
import tempfile
from collections import Counter

import demo

with tempfile.TemporaryDirectory() as d:
    for s in range(40):
        os.makedirs(f"{d}/set{s:02d}")
        for cam in range(1, 8):
            with open(f"{d}/set{s:02d}/{cam}.ts", "wb") as f:
                f.write(b"AAABBBBCC")
            with open(f"{d}/set{s:02d}/{cam}.m3u8", "w") as f:
                f.write("#EXT-X-BYTERANGE:3@0\n#EXT-X-BYTERANGE:4@3\n#EXT-X-BYTERANGE:2@7\n")
    buses = [f"DL1PD{n}" for n in range(8600, 8677)]
    with open(f"{d}/buses.txt", "w") as f:
        f.write("\n".join(buses))
    assert demo.load_sets(d) == 40
    first = {b: demo.set_for(b) for b in buses}
    assert max(Counter(first.values()).values()) == 2 and len(set(first.values())) == 40
    assert sorted(json.loads(demo.fetch("order", {})[2])["order"]) == buses
    demo.load_sets(d)
    assert first == {b: demo.set_for(b) for b in buses}          # same after a restart
    assert demo.set_for("dl1pd 8600") == first["DL1PD8600"]
    assert demo.set_for("OTHERDEPOT1") is None
    try:
        demo.fetch("bus/OTHERDEPOT1/1/index.m3u8", {})
        raise AssertionError("unlisted bus got a set")
    except demo.Unavailable:  # built-in clips, not running in this test
        pass

    assert demo.fetch("bus/DL1PD8600/2/1.ts", {})[2] == b"BBBB"
    assert demo.fetch("bus/DL1PD8600/9/index.m3u8", {})[0] == 200  # cam 9 -> 2
    for bad in ("bus/DL1PD8600/1/3.ts", "bus/DL1PD8600/1/..%2f1.ts", "bus/DL1PD8600/1/1.m3u8", "bus/../../1.ts"):
        try:
            demo.fetch(bad, {})
        except (ValueError, demo.Unavailable):
            continue
        raise AssertionError(bad)

    # a bus with its own footage gets it (also under the vendor's spelling), the rest stay even
    for s in ("DLPD8611_2026-12-15", "DL1PD8621_2026-12-16"):
        shutil.copytree(f"{d}/set00", f"{d}/{s}")
    demo.load_sets(d)
    assert demo.set_for("DL1PD8611") == demo.set_for("DLPD8611") == "DLPD8611_2026-12-15"
    assert demo.set_for("DL1PD8621") == "DL1PD8621_2026-12-16"
    assert max(Counter(demo.set_for(b) for b in buses if b not in ("DL1PD8611", "DL1PD8621")).values()) == 2

    # the real case: 5 buses x 3 days for 50 buses. Own footage: 3 first, 2 in the middle; neighbours never alike.
    for s in os.listdir(d):
        if s != "buses.txt" and s != "set00":
            shutil.rmtree(f"{d}/{s}")
    own = buses[:5]
    for b in own:
        for day in (14, 15, 16):
            shutil.copytree(f"{d}/set00", f"{d}/{b}_2026-12-{day}")
    shutil.rmtree(f"{d}/set00")
    with open(f"{d}/buses.txt", "w") as f:
        f.write("\n".join(buses[:50]))
    assert demo.load_sets(d) == 15
    order = json.loads(demo.fetch("order", {})[2])["order"]
    shown = [demo.set_for(b) for b in order]
    assert len(order) == 50 and set(order[:3]) < set(own) and not set(order[-5:]) & set(own)
    assert all(demo.set_for(b).startswith(b) for b in own)
    assert all(len(set(shown[i:i + 8])) == 8 for i in range(43)) and max(Counter(shown).values()) <= 5
    assert len(set(shown[-5:])) == 5

    os.remove(f"{d}/buses.txt")
    demo.load_sets(d)
    assert demo.set_for("ANY1") in demo.sets and demo.set_for("ANY1") == demo.set_for("any 1")

# 100 segments: window 98,99,0,1,2,3 -> the jump is marked where the loop restarts,
# and the discontinuity count goes up only once that mark has left the window.
p = demo.live_playlist(100, 2 * 1003)
assert "MEDIA-SEQUENCE:998\n#EXT-X-DISCONTINUITY-SEQUENCE:9\n" in p
assert "99.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:2.0,\n0.ts" in p and p.endswith("3.ts\n")
assert "DISCONTINUITY-SEQUENCE:9\n#EXT-X-DISCONTINUITY\n" in demo.live_playlist(100, 2 * 1005)
assert "DISCONTINUITY-SEQUENCE:10\n#EXTINF" in demo.live_playlist(100, 2 * 1006)
print("ok")

# Live: the fleet's name reaches a unit Chemito has registered without the "1", and so does the vendor's own.
from api import App  # noqa: E402
from services.stream_service import StreamService  # noqa: E402
from vendors.chemitoapi_adapter import Adapter  # noqa: E402
from vendors.registry import Registry  # noqa: E402

a = Adapter("http://x", "u", "p")
a._call = lambda op, fn: {"T1"} if op == "online devices" else [
    {"carlicence": "DLPD8594", "terid": "T1", "channelcount": 9}, {"carlicence": "DL1PD8621", "terid": "T2"}]
app = App(StreamService(Registry(a)), {}, "", "*")
assert app.vendor_for("DL1PD8594") == app.vendor_for("DLPD8594") == ("chemitoapi", {"terid": "T1"})
assert app.vendor_for("DL1PD8621")[1] == {"terid": "T2"} and app.vendor_for("DL1PD9999") == (None, None)
assert {b["id"]: b.get("live", False) for b in app.fleet_summary()["buses"]} == {"DL1PD8594": True, "DL1PD8621": False}
print("live names ok")
