"""Bridge: queue selector state in /api/outages and POST /api/outages/refresh (no network)."""
import http.client, importlib.util, json, os, sys, tempfile, threading
from datetime import datetime, timedelta, timezone
sys.stdout.reconfigure(encoding="utf-8")
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)                                   # bridge imports gpv_collect from its own folder
tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(tmp, "t.db"), GPV_URL="http://fixture.invalid/data.json", GPV_QUEUE="1.1")
spec = importlib.util.spec_from_file_location("b", os.path.join(APP, "bridge.py"))
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)
assert b.gpv_collect is not None and b.GPV_URL

today = datetime.now(b.KYIV).replace(hour=0, minute=0, second=0, microsecond=0)
slots = {str(h): "yes" for h in range(1, 25)}; slots["20"] = "no"
payload = {"lastUpdated": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
           "fact": {"data": {str(int(today.timestamp())): {"GPV1.1": slots, "GPV1.2": dict(slots, **{"8": "no"})}}}}
b.gpv_collect.fetch = lambda url, timeout=30: payload

srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
def call(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json"})
    r = c.getresponse(); return r.status, json.loads(r.read() or b"{}")

st, v = call("GET", "/api/outages")
assert st == 200 and v["present"] is False and v["refresh_enabled"] is True and v["configured_queue"] == "1.1", v
assert v["available_queues"][0] == "1.1" and len(v["available_queues"]) == 12        # default list before first fetch
st, r = call("POST", "/api/outages/refresh", {})
assert st == 200 and r["ok"] and r["outages"]["queue"] == "1.1", r
assert [x["start_hm"] for x in r["outages"]["items"]] == ["19:00"], r["outages"]["items"]
assert r["outages"]["available_queues"] == ["1.1", "1.2"]                              # now from the source
st, r = call("POST", "/api/outages/refresh", {"queue": "1.2"})
assert st == 200 and r["outages"]["queue"] == "1.2" and len(r["outages"]["items"]) == 2, r
assert call("GET", "/api/outages")[1]["configured_queue"] == "1.2"                     # remembered
assert call("POST", "/api/outages/refresh", {"queue": "../etc"})[0] == 400
st, r = call("POST", "/api/outages/refresh", {"queue": "7.1"})
assert st == 502 and "not in the source" in r["error"], r
assert json.load(open(b.OUTAGES_PATH, encoding="utf-8"))["queue"] == "1.2"           # failed refresh kept the file
b.GPV_URL = ""
assert call("POST", "/api/outages/refresh", {})[0] == 409
assert call("GET", "/api/outages")[1]["refresh_enabled"] is False
srv.shutdown()
print("all ok")
