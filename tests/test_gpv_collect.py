"""gpv_collect: slot conversion, tomorrow placeholder, staleness, atomic publish."""
import importlib.util, json, os, sys, tempfile
from datetime import datetime, timedelta, timezone
sys.stdout.reconfigure(encoding="utf-8")
spec = importlib.util.spec_from_file_location("g", os.path.join(os.path.dirname(__file__), "..", "app", "gpv_collect.py"))
g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)

now = datetime(2026, 11, 9, 10, 0, tzinfo=g.TZ)
day0 = int(datetime(2026, 11, 9, tzinfo=g.TZ).timestamp()); day1 = int(datetime(2026, 11, 10, tzinfo=g.TZ).timestamp())
slots = {str(h): "yes" for h in range(1, 25)}
slots.update({"10": "second", "11": "no", "12": "no", "13": "first", "23": "no", "24": "no", "17": "maybe"})
payload = {"lastUpdated": (now - timedelta(minutes=20)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
           "attention": {"text": "Діють стабілізаційні відключення"},
           "fact": {"data": {str(day0): {"GPV1.1": slots, "GPV2.1": {str(h): "no" for h in range(1, 25)}},
                             str(day1): {"GPV1.1": {str(h): "yes" for h in range(1, 25)}}}}}
r = g.build(payload, "1.1", now)
iv = [(x["start"][11:16], x["end"][11:16], x["end"][:10]) for x in r["outages"]]
# 09:30-12:30 merged across second/no/no/first; 22:00-24:00 ends at next midnight; maybe skipped; all-yes tomorrow skipped
assert iv == [("09:30", "12:30", "2026-11-09"), ("22:00", "00:00", "2026-11-10")], iv
assert r["queue"] == "1.1" and r["message"].startswith("Діють") and r["address"] == ""
r2 = g.build(payload, "1.1", now, include_possible=True)
assert any(x.get("note") == "можливе відключення" and x["start"][11:16] == "16:00" for x in r2["outages"]), r2
assert len(g.build(payload, "2.1", now)["outages"]) == 1          # whole day off = one interval
for bad, frag in ((dict(payload, lastUpdated="2026-11-08T00:00:00Z"), "stale"),
                  (dict(payload, lastUpdateStatus={"ok": False, "message": "422"}), "parse error")):
    try: g.build(bad, "1.1", now); raise AssertionError("no error")
    except ValueError as e: assert frag in str(e), e
try: g.build(payload, "9.9", now); raise AssertionError("no error")
except ValueError as e: assert "GPV9.9" in str(e)
out = os.path.join(tempfile.mkdtemp(), "outages.json"); g.publish(r, out)
assert json.load(open(out, encoding="utf-8"))["outages"] == r["outages"] and not os.path.exists(out + ".tmp")
# queues offered by the source, numeric order
assert g.queues_in(payload) == ["1.1", "2.1"], g.queues_in(payload)
assert g.queues_in({"fact": {"data": {"1": {"GPV10.1": {}, "GPV3.2": {}, "x": {}}}}}) == ["3.2", "10.1"]

# collect(): queue precedence explicit > gpv_config.json > GPV_QUEUE; future planned works survive
d = tempfile.mkdtemp(); out = os.path.join(d, "outages.json")
g.fetch = lambda url, timeout=30: payload
os.environ["GPV_QUEUE"] = "2.1"
open(out, "w", encoding="utf-8").write(json.dumps({"outages": [
    {"start": "2026-11-20T09:00:00+02:00", "end": "2026-11-20T17:00:00+02:00", "type": "planned", "note": "роботи"},
    {"start": "2026-11-01T09:00:00+02:00", "end": "2026-11-01T17:00:00+02:00", "type": "planned"},
    {"start": "2026-11-09T01:00:00+02:00", "end": "2026-11-09T02:00:00+02:00", "type": "gpv"}]}))
r, avail = g.collect("http://fixture", out, now=now)
assert r["queue"] == "2.1" and avail == ["1.1", "2.1"]                       # from env
cfg = json.load(open(os.path.join(d, "gpv_config.json"), encoding="utf-8"))
assert cfg["queue"] == "2.1" and cfg["queues"] == ["1.1", "2.1"]
saved = json.load(open(out, encoding="utf-8"))["outages"]
assert [x["type"] for x in saved] == ["gpv", "planned"], saved                # old gpv and past planned dropped
g.collect("http://fixture", out, queue="1.1", now=now)                        # UI choice is remembered
assert json.load(open(os.path.join(d, "gpv_config.json"), encoding="utf-8"))["queue"] == "1.1"
assert g.collect("http://fixture", out, now=now, write=False)[0]["queue"] == "1.1"   # config beats env
for bad in ("9.9",):
    try: g.collect("http://fixture", out, queue=bad, now=now); raise AssertionError("no error")
    except ValueError as e: assert "not in the source" in str(e)
print("all ok")
