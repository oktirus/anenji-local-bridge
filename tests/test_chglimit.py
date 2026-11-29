import asyncio, importlib.util, os, sys, tempfile
sys.stdout.reconfigure(encoding="utf-8")
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
spec = importlib.util.spec_from_file_location("b", os.path.join(os.path.dirname(__file__), "..", "app", "bridge.py"))
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)

# pure decision
A = b.charge_limit_action
assert A(49, None, 0, 500) == "limit"
assert A(50, None, 0, 500) is None          # not below
assert A(None, None, 0, 500) is None        # counter not ready
assert A(30, None, 0, None) is None         # 333 not read yet
assert A(30, None, 0, 120) is None          # already lower (e.g. 12 A by hand) - never raise it
assert A(30, {"since": 100, "restore": 500}, 50, 150) is None    # full before latch
assert A(99, {"since": 100, "restore": 500}, 200, 150) == "restore"

# tick with a fake inverter
reg = {333: 500}
async def fake_write(r, v, force, src):
    old = reg[r]; reg[r] = v; b.STATE.registers[r] = v
    return {"ok": True, "old": old, "readback": v}
b.guarded_write = fake_write
async def fake_read(addr, n): return [reg[addr]]
b.LINK.read_registers = fake_read
b.STATE.registers[333] = 500
soc = {"v": 60.0, "full": 0.0}
b.ENERGY.soc = lambda: (soc["v"], {"full_ts": soc["full"]})
run = lambda: asyncio.run(b.charge_limit_tick())

run(); assert reg[333] == 500 and b.charge_limit_state() is None
soc["v"] = 49.5; run()
assert reg[333] == 150, reg
lt = b.charge_limit_state(); assert lt["restore"] == 500
v = b.summary(b.STATE.registers)["charge_limit"]; assert v["amps"] == 15.0 and v["restore"] == 50.0, v
soc["v"] = 40; run(); assert reg[333] == 150      # stays, no re-write
soc["v"] = 70; run(); assert reg[333] == 150      # not full yet -> stays 15 A
soc["v"] = 100; soc["full"] = lt["since"] + 10; run(); print("DBG", reg, b.charge_limit_state(), b.STATE.log[-3:])
assert reg[333] == 500 and b.charge_limit_state() is None
assert b.summary(b.STATE.registers)["charge_limit"] is None
# re-arms after restore
soc["v"] = 45; run(); assert reg[333] == 150
# changed by hand while limited -> restore leaves it alone
reg[333] = 300; b.STATE.registers[333] = 300
soc["v"] = 100; soc["full"] = b.charge_limit_state()["since"] + 10; run()
assert reg[333] == 300 and b.charge_limit_state() is None
# write failure -> no latch, back-off
async def bad(*a): raise b.ModbusError("тиша")
b.guarded_write = bad; b.STATE.registers[333] = 500; reg[333] = 500
soc["v"] = 30; run(); st_ = b.charge_limit_state(); assert st_ and st_["pending"] and st_["restore"] == 500 and b._charge_limit_next_try > 0
b.DB.config_set("charge_limit", "")


# --- configurable rule ---
b.guarded_write = fake_write; b._charge_limit_next_try = 0
P = b.parse_cl
assert P("soc", 40) == 40 and P("amps", 12.34) == 12.3 and P("enabled", 0) == 0
for k, v in (("soc", 3), ("soc", 99), ("amps", 0.5), ("amps", 60), ("enabled", 5), ("amps", "x")):
    try: P(k, v); raise SystemExit(f"accepted {k}={v}")
    except ValueError: pass
cfg = {"enabled": 0, "soc": 50, "amps": 15.0}
assert A(10, None, 0, 500, cfg) is None                       # disabled: no new limit
assert A(99, {"since": 1, "restore": 500}, 5, 150, cfg) == "restore"  # but releases
cfg = {"enabled": 1, "soc": 40, "amps": 12.0}
assert A(45, None, 0, 500, cfg) is None and A(39, None, 0, 500, cfg) == "limit"
assert A(39, None, 0, 120, cfg) is None                       # already at 12 A

# end-to-end with edited config: 12 A at 40 %
b.CL.update({"enabled": 1, "soc": 40, "amps": 12.0})
reg[333] = 500; b.STATE.registers[333] = 500; b.DB.config_set("charge_limit", "")
soc["v"] = 41; soc["full"] = 0; run(); assert reg[333] == 500
soc["v"] = 39; run(); assert reg[333] == 120, reg
lt = b.charge_limit_state(); assert lt["limit"] == 120 and lt["soc"] == 40
v = b.summary(b.STATE.registers)["charge_limit"]; assert v["amps"] == 12.0 and v["soc"] == 40, v
soc["v"] = 100; soc["full"] = lt["since"] + 5; run(); assert reg[333] == 500

# HTTP API round trip + persistence
import threading, json as J, urllib.request as U
srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
def post(body):
    rq = U.Request(f"http://127.0.0.1:{port}/api/config", J.dumps(body).encode(), {"Content-Type": "application/json"})
    try: return J.load(U.urlopen(rq))
    except U.HTTPError as e: return J.load(e)
r = post({"charge_limit": {"enabled": 1, "soc": 35, "amps": 10}}); assert r["ok"] and r["charge_limit"]["soc"] == 35, r
r = post({"charge_limit": {"soc": 2}}); assert "error" in r and b.CL["soc"] == 35, r
r = post({"fast": b.POLL["fast"]}); assert r["ok"] and not r["changed"], r      # poll path untouched
g = J.load(U.urlopen(f"http://127.0.0.1:{port}/api/config")); assert g["charge_limit"]["amps"] == 10.0, g
b.CL.update({"enabled": 1, "soc": 50, "amps": 15.0}); b.load_cl_config()
assert b.CL == {"enabled": 1, "soc": 35, "amps": 10.0}, b.CL
page = U.urlopen(f"http://127.0.0.1:{port}/new/workspace.js").read().decode()
assert "input('cl-amps'" in page and "cl.amps" in page
srv.shutdown()


# stale cache: cache says 50 A, inverter already at 12 A by hand -> never raise
b.guarded_write = fake_write; b._charge_limit_next_try = 0
b.CL.update({"enabled": 1, "soc": 50, "amps": 15.0}); b.DB.config_set("charge_limit", "")
reg[333] = 120; b.STATE.registers[333] = 500
soc["v"] = 30; soc["full"] = 0; run()
assert reg[333] == 120 and b.charge_limit_state() is None and b.STATE.registers[333] == 120
# restore from stale cache: latched at 150, changed on LCD to 200 -> leave 200
reg[333] = 500; b.STATE.registers[333] = 500; run()
assert reg[333] == 150; lt = b.charge_limit_state()
reg[333] = 200          # LCD change, cache still 150
soc["v"] = 100; soc["full"] = lt["since"] + 5; run()
assert reg[333] == 200 and b.charge_limit_state() is None
# Infinity over the API
srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
rq = U.Request(f"http://127.0.0.1:{port}/api/config", b'{"charge_limit": {"soc": Infinity}}', {"Content-Type": "application/json"})
try: U.urlopen(rq); raise SystemExit("accepted Infinity")
except U.HTTPError as e: assert e.code == 400, e.code
page = U.urlopen(f"http://127.0.0.1:{port}/").read().decode()
assert 'id="system-notices"' in page and 'src="workspace.js"' in page
srv.shutdown()

def reset(r333=500, cache=None):
    b.guarded_write = fake_write; b._charge_limit_next_try = 0; b._cl_fresh_ts = 0
    b.CL.update({"enabled": 1, "soc": 50, "amps": 15.0}); b.DB.config_set("charge_limit", "")
    reg[333] = r333; b.STATE.registers[333] = r333 if cache is None else cache
    soc["v"] = 60; soc["full"] = 0
def retry(): b._charge_limit_next_try = 0; run()

# R1: write lands, answer lost -> pending latch keeps 500; next tick confirms; restore works
reset()
async def lost_ack(r, v, force, src):
    reg[r] = v; raise b.ModbusError("немає відповіді на запис")
b.guarded_write = lost_ack
soc["v"] = 30; run()
lt = b.charge_limit_state(); assert lt["pending"] and lt["restore"] == 500 and reg[333] == 150, lt
assert b.charge_limit_view({333: 500})["pending"] is True
b.guarded_write = fake_write; retry()
lt = b.charge_limit_state(); assert "pending" not in lt and lt["restore"] == 500, lt
soc["v"] = 100; soc["full"] = lt["since"] + 5; run(); assert reg[333] == 500 and b.charge_limit_state() is None

# R1b: write fails outright -> pending, retried until it lands
reset()
async def refuse(r, v, force, src): raise b.ModbusError("немає відповіді")
b.guarded_write = refuse; soc["v"] = 30; run()
assert reg[333] == 500 and b.charge_limit_state()["pending"]
b.guarded_write = fake_write; retry(); assert reg[333] == 150 and "pending" not in b.charge_limit_state()

# R1c: pending, then lowered by hand to 12 A -> confirmed without a write, never raised
reset(); b.guarded_write = refuse; soc["v"] = 30; run()
reg[333] = 120; b.guarded_write = fake_write; retry()
assert reg[333] == 120 and "pending" not in b.charge_limit_state()
assert b.charge_limit_view({333: 120})["manual"] is True

# R2: restore readback mismatch -> latch kept, retried
reset(); soc["v"] = 30; run(); lt = b.charge_limit_state()
async def sticky(r, v, force, src):
    old = reg[r]; return {"ok": False, "old": old, "readback": old}
b.guarded_write = sticky; soc["v"] = 100; soc["full"] = lt["since"] + 5; run()
assert b.charge_limit_state() is not None and reg[333] == 150
b.guarded_write = fake_write; retry(); assert reg[333] == 500 and b.charge_limit_state() is None

# R2b: restore lands but answer lost -> next tick sees 500 and just clears
reset(); soc["v"] = 30; run(); lt = b.charge_limit_state()
b.guarded_write = lost_ack; soc["v"] = 100; soc["full"] = lt["since"] + 5; run()
assert reg[333] == 500 and b.charge_limit_state() is not None
b.guarded_write = fake_write; retry(); assert b.charge_limit_state() is None and reg[333] == 500

# R3: inverter clamps 150 -> 160: adopt, no endless rewrite
reset(); writes = []
async def clamp(r, v, force, src):
    writes.append(v); old = reg[r]; reg[r] = 160; b.STATE.registers[r] = 160
    return {"ok": False, "old": old, "readback": 160}
b.guarded_write = clamp; soc["v"] = 30; run(); retry(); retry()
lt = b.charge_limit_state(); assert lt["limit"] == 160 and "pending" not in lt and writes == [150], (lt, writes)

# R4: stale cache 150, real 500, battery low -> fresh read fires the limit
reset(r333=500, cache=150); soc["v"] = 30; run()
assert reg[333] == 150 and b.charge_limit_state() is not None
# ...and the fresh read is throttled while nothing needs doing
reset(r333=120); reads = []
async def counting_read(addr, n): reads.append(addr); return [reg[addr]]
b.LINK.read_registers = counting_read; soc["v"] = 30
run(); run(); run(); assert len(reads) == 1, reads
b.LINK.read_registers = fake_read

# R5: non-object JSON body -> 400
srv = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
for body in (b"[]", b'"x"', b"5"):
    rq = U.Request(f"http://127.0.0.1:{port}/api/config", body, {"Content-Type": "application/json"})
    try: U.urlopen(rq); raise SystemExit(f"accepted {body!r}")
    except U.HTTPError as e: assert e.code == 400, (body, e.code)
page = U.urlopen(f"http://127.0.0.1:{port}/new/workspace.js").read().decode()
assert "cl = c.charge_limit" in page and "cl.pending" in page
srv.shutdown()

# P1: inverter acks but ignores the write; disabling the rule ends the loop
reset()
async def ignore(r, v, force, src):
    return {"ok": False, "old": reg[r], "readback": reg[r]}
b.guarded_write = ignore; soc["v"] = 30; run()
assert b.charge_limit_state()["pending"] and reg[333] == 500
b.CL["enabled"] = 0; retry()
assert b.charge_limit_state() is None and reg[333] == 500

# P1b: pending cancelled by a full charge; if the write had landed, it is undone
reset(); b.guarded_write = refuse; soc["v"] = 30; run()
lt = b.charge_limit_state(); reg[333] = 150          # it landed after all
b.guarded_write = fake_write; soc["v"] = 100; soc["full"] = lt["since"] + 5; retry()
assert b.charge_limit_state() is None and reg[333] == 500

# P1c: back-off grows and is capped at an hour, resets on success
reset(); b.guarded_write = refuse; soc["v"] = 30
gaps = []
for _ in range(9):
    b._charge_limit_next_try = 0; t0 = __import__("time").time(); run()
    gaps.append(round(b._charge_limit_next_try - t0))
assert gaps[:4] == [60, 120, 240, 480] and max(gaps) == 3600, gaps
b.guarded_write = fake_write; retry(); assert b._charge_limit_fails == 0 and reg[333] == 150

# P2: inverter rounds 155 down to 150 -> adopted, restore still comes back
reset(); b.CL["amps"] = 15.5
async def round_down(r, v, force, src):
    old = reg[r]; reg[r] = 150; b.STATE.registers[r] = 150
    return {"ok": False, "old": old, "readback": 150}
b.guarded_write = round_down; soc["v"] = 30; run()
lt = b.charge_limit_state(); assert lt["limit"] == 150 and "pending" not in lt, lt
assert b.charge_limit_view({333: 150})["manual"] is False
b.guarded_write = fake_write; soc["v"] = 100; soc["full"] = lt["since"] + 5; run()
assert reg[333] == 500 and b.charge_limit_state() is None
print("all ok")
