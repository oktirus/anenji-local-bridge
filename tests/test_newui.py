import http.client, importlib.util, os, re, sys, tempfile, threading, shutil
sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
APP = os.path.join(tempfile.mkdtemp(), "app")
shutil.copytree(os.path.join(HERE, "..", "app"), APP)
spec = importlib.util.spec_from_file_location("b", os.path.join(APP, "bridge.py"))
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)
WEB = b.WEB_DIR
assert os.path.isdir(WEB), WEB
# files that must never be served, even if they sit in web/
open(os.path.join(WEB, "x.py"), "w").write("print(1)")
open(os.path.join(WEB, "_secret.css"), "w").write("a{}")
open(os.path.join(WEB, ".hidden.css"), "w").write("a{}")
os.makedirs(os.path.join(WEB, "sub"), exist_ok=True); open(os.path.join(WEB, "sub", "y.css"), "w").write("a{}")

srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
conn = http.client.HTTPConnection("127.0.0.1", port)         # one keep-alive connection for all requests
def get(path):
    conn.request("GET", path); r = conn.getresponse(); body = r.read()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body

st, h, body = get("/new");  assert st == 301 and h["location"] == "/new/" and h["content-length"] == "0", (st, h)
st, h, body = get("/new/"); assert st == 200 and h["content-type"].startswith("text/html") and h["cache-control"] == "no-cache" and b'id="nodes"' in body
for name, ctype, cache in (("home.css", "text/css", "no-cache"), ("home.js", "text/javascript", "no-cache"),
                           ("energy-house.png", "image/png", "public, max-age=3600"),
                           ("Manrope.ttf", "font/ttf", "public, max-age=3600"), ("GolosText.ttf", "font/ttf", "public, max-age=3600"),
                           ("manrope-OFL.txt", "text/plain", "no-cache")):
    st, h, body = get("/new/" + name)
    assert st == 200 and h["content-type"].startswith(ctype) and h["cache-control"] == cache and int(h["content-length"]) == len(body) > 100, (name, st, h)
assert get("/new/energy-house.png")[2][:8] == b"\x89PNG\r\n\x1a\n"
assert get("/new/home.html")[0] == 200

# nothing outside the whitelist is reachable
for bad in ("/new/../bridge.py", "/new/%2e%2e%2fbridge.py", "/new/..%2fbridge.py", "/new/.hidden.css", "/new/_secret.css",
            "/new/sub/y.css", "/new/x.py", "/new/home.css/", "/new//home.css", "/new/nope.css", "/new/home.css%00.png",
            "/new/..%5cbridge.py", "/new/C:/x.css"):
    st, h, body = get(bad)
    assert st == 404 and b"print(1)" not in body and b"WEB_DIR" not in body, (bad, st)

# the page only references files that exist
html = get("/new/")[2].decode()
refs = re.findall(r'(?:src|href)="([^"/][^":]*)"', html)
for r in refs:
    if r in ("./", ) or r.startswith("#"): continue
    assert os.path.isfile(os.path.join(WEB, r)), f"home.html references missing {r}"
css = get("/new/home.css")[2].decode()
for u in re.findall(r"url\('([^']+)'\)", css):
    assert os.path.isfile(os.path.join(WEB, u)), f"home.css references missing {u}"
assert "assets/" not in css and "dispatch" not in css
js = get("/new/home.js")[2].decode()
for api in ("/api/latest", "/api/outages", "/api/history"):
    assert api in js
# home.js never writes to the inverter; its only POST refreshes the outage schedule
assert "/api/write" not in js and "/api/config" not in js, "home.js must not change inverter settings"
assert js.count("POST") == 1 and "/api/outages/refresh" in js, "unexpected POST in home.js"

# Root enters the main UI; the legacy PAGE is retired and APIs still work.
st, h, body = get("/")
assert st == 302 and h['location'] == '/new/' and h['cache-control'] == 'no-store' and body == b''
assert not hasattr(b, 'PAGE') and 'Класичний інтерфейс' not in html and 'id="ui-switch"' not in html
assert get("/api/config")[0] == 200
print("all ok")
