import importlib.util, json, os, sys, tempfile, threading, time
import urllib.request as U
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
sys.stdout.reconfigure(encoding="utf-8")
tmp = tempfile.mkdtemp(); os.environ["DB_PATH"] = os.path.join(tmp, "t.db")
spec = importlib.util.spec_from_file_location("b", os.path.join(os.path.dirname(__file__), "..", "app", "bridge.py"))
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)
K = ZoneInfo("Europe/Kyiv"); P = b.OUTAGES_PATH
assert P == os.path.join(tmp, "outages.json")

def put(obj, raw=None):
    with open(P, "w", encoding="utf-8") as f: f.write(raw if raw is not None else json.dumps(obj, ensure_ascii=False))
    st = os.stat(P); os.utime(P, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # defeat same-mtime cache

# time parsing
D = b._outage_dt
assert D("2026-11-09T24:00") == datetime(2026, 11, 10, 0, 0, tzinfo=K)
assert D("2026-11-09 24:00:00") == datetime(2026, 11, 10, tzinfo=K)
assert D("2026-11-09T10:24:00").hour == 10                     # minutes 24 are not "24:00"
assert D("2026-11-09T16:00:00+02:00").timestamp() == D("2026-11-09T16:00").timestamp()
assert D("2026-11-09T14:00:00Z").hour == 16
assert D("2026-03-29T24:00") == datetime(2026, 3, 30, tzinfo=K)  # DST day

# no file -> hidden
assert b.outages_view()["present"] is False and "battery" in b.outages_view()

now = datetime(2026, 11, 9, 17, 0, tzinfo=K)
put({"updated": "2026-11-09T08:00:59+02:00", "queue": "3.1", "address": "м. Приклад, вул. Тестова 1",
     "message": "", "outages": [
        {"start": "2026-11-09T04:00", "end": "2026-11-09T06:00", "type": "gpv"},          # past
        {"start": "2026-11-09T16:00", "end": "2026-11-09T18:00", "type": "gpv"},          # now
        {"start": "2026-11-09T20:00", "end": "2026-11-09T24:00", "type": "gpv"},
        {"start": "2026-11-09T23:00", "end": "2026-11-10T02:00", "type": "emergency", "note": "<b>x</b>"},
        {"start": "2026-11-12T09:00", "end": "2026-11-12T17:00", "type": "planned", "note": "Ремонт ПЛ"},
        {"start": "2026-11-09T18:00", "end": "2026-11-09T17:00"},                          # bad: end<start
        {"start": "nonsense", "end": "2026-11-09T17:00"},                                  # bad
        {"start": "2026-11-01T00:00", "end": "2026-11-20T00:00"},                          # bad: >7 days
        {"start": "2026-11-13T10:00", "end": "2026-11-13T12:00", "type": "weird"}]})       # unknown type -> gpv
v = b.outages_view(now)
assert v["present"] and v["skipped"] == 3 and v["queue"] == "3.1" and not v["stale"], v
assert [x["start_hm"] + "-" + x["end_hm"] for x in v["items"]] == \
    ["04:00-06:00", "16:00-18:00", "20:00-24:00", "23:00-02:00", "09:00-17:00", "10:00-12:00"], v["items"]
assert v["items"][-1]["type"] == "gpv"
today, tom = v["days"]
assert today["label"] == "Сьогодні" and tom["label"] == "Завтра" and today["wd"] == "пн" and tom["wd"] == "вт"
assert tom["start"] - today["start"] == 86400 and today["date"] == "09.11"
# yesterday's outages are dropped, today's past ones are kept for the day grid
put({"updated": "2026-11-09T08:00", "outages": [{"start": "2026-11-08T20:00", "end": "2026-11-08T24:00"},
     {"start": "2026-11-08T23:00", "end": "2026-11-09T01:00"}]})
assert [x["start_hm"] for x in b.outages_view(now)["items"]] == ["23:00"]
# tomorrow hidden when nothing on it
put({"updated": "2026-11-09T08:00", "outages": [{"start": "2026-11-09T20:00", "end": "2026-11-09T24:00"}]})
assert len(b.outages_view(now)["days"]) == 1
# stale
assert b.outages_view(now + timedelta(hours=40))["stale"] is True
# errors are reported, not raised
for raw, frag in (("[1,2]", "JSON-об'єкт"), ("{bad json", "JSONDecodeError"),
                  ('{"outages": []}', "KeyError"), ('{"updated":"2026-11-09T08:00","outages":{"a":1}}', "списком")):
    put(None, raw); v = b.outages_view(now); assert v["present"] and frag in v.get("error", ""), (raw, {k: v[k] for k in v if k != "items"})
put(None, '{"updated":"2026-11-09T08:00","outages":[],"pad":"' + "x" * 70000 + '"}')
assert "завеликий" in b.outages_view(now)["error"]
# long strings capped
put({"updated": "2026-11-09T08:00", "message": "м" * 5000, "outages": []})
assert len(b.outages_view(now)["message"]) == 1000

# HTTP + page
put({"updated": "2026-11-09T08:00", "outages": [{"start": "2026-11-09T20:00", "end": "2026-11-09T24:00"}]})
srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
j = json.load(U.urlopen(f"http://127.0.0.1:{port}/api/outages")); assert j["present"] and "items" in j, j
page = U.urlopen(f"http://127.0.0.1:{port}/").read().decode()
assert 'id="sch-note"' in page and 'id="sch-hours"' in page and 'id="sch-on"' in page
srv.shutdown()

# battery runtime: down to the last cutoff SOC, from the 60-min mean load
import time as T
with b.DB.lock, b.DB.conn() as c:
    for i in range(30):
        c.execute("INSERT OR REPLACE INTO samples(ts,data) VALUES (?,?)",
                  (int(T.time()) - i * 60, json.dumps({"213": 300, "215": 256, "232": 65536 - 130})))
b._ANALYTICS_CACHE.clear()
b.ENERGY.soc = lambda: (65.0, b.ENERGY.get())
r = b.battery_runtime()
assert r["soc"] == 65 and r["load_w"] == 300 and r["floor"] == 20.0 and 2.9 < r["hours"] < 3.4, r
assert "battery" in b.outages_view(now)
b.ENERGY.soc = lambda: (20.0, b.ENERGY.get()); assert b.battery_runtime()["hours"] == 0
# cutoff detection
b.ENERGY.soc = lambda: (31.4, b.ENERGY.get())
b.note_cutoff({215: 240, 232: 65536 - 120}); b.note_cutoff({215: 0, 232: 0})       # failed read
assert b.BATT_FLOOR["soc"] == 20.0
b.note_cutoff({215: 240, 232: 50}); b.note_cutoff({215: 77, 232: 0})               # was charging
assert b.BATT_FLOOR["soc"] == 20.0
b.note_cutoff({215: 240, 232: 65536 - 120}); b.note_cutoff({215: 77, 232: 0})      # BMS opened
assert b.BATT_FLOOR["soc"] == 31.4
b.BATT_FLOOR.update(soc=20.0); b.load_floor(); assert b.BATT_FLOOR["soc"] == 31.4  # persisted
print("all ok")
