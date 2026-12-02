#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Collect an hourly outage schedule (ГПВ) and publish it as outages.json for the bridge.

Source: any JSON in the community "outage-data-ua" format, e.g.
https://github.com/Baskerville42/outage-data-ua (data/<region>.json) or a fork for your region:

    {"lastUpdated": "...Z", "attention": {"text": "..."} | null,
     "fact": {"data": {"<unix ts of local midnight>": {"GPV1.1": {"1": "yes", ..., "24": "no"}}}}}

Hour key "1" is 00:00-01:00. Values: yes = power on, no = off for the hour,
first = off 00-30, second = off 30-60; maybe/mfirst/msecond = possible outage (skipped by default).

Configuration (environment or flags):
    GPV_URL     raw JSON URL                       --url
    GPV_QUEUE   default queue, e.g. 3.2            --queue
    GPV_OUT     path to outages.json (bridge data) --out
    GPV_ADDRESS optional label shown in the UI     --address
The queue picked in the web UI is kept in gpv_config.json next to outages.json and wins over
GPV_QUEUE (an explicit --queue wins over both). Future "planned"/"emergency" items already in
outages.json are kept, only the "gpv" part is replaced. On any error the previous outages.json
is left untouched (the UI marks it stale after 36 h). Standard library only.
The bridge imports this module for the "Оновити" button, so both paths share one parser.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("BRIDGE_TZ", "Europe/Kyiv"))
OFF_HALVES = {"yes": (False, False), "no": (True, True), "first": (True, False), "second": (False, True)}
MAYBE_HALVES = {"maybe": (True, True), "mfirst": (True, False), "msecond": (False, True)}
MAX_BYTES = 5_000_000
CONFIG_NAME = "gpv_config.json"


def fetch(url, timeout=30):
    req = Request(url, headers={"User-Agent": "anenji-local-bridge-gpv/1.0", "Cache-Control": "no-cache"})
    with urlopen(req, timeout=timeout) as r:
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("source too large")
    return json.loads(body)


def day_intervals(day, slots, include_possible=False):
    """24 hourly slot values -> [(start, end, possible)] in local time, merged across half-hours."""
    halves = []                                   # 48 entries: None (on) / "off" / "maybe"
    for hour in range(1, 25):
        v = slots.get(str(hour))
        if v in OFF_HALVES:
            halves += ["off" if x else None for x in OFF_HALVES[v]]
        elif v in MAYBE_HALVES:
            halves += [("maybe" if include_possible else None) if x else None for x in MAYBE_HALVES[v]]
        else:
            raise ValueError(f"unknown slot value {v!r} at hour {hour}")
    midnight = datetime.combine(day, datetime.min.time(), TZ)
    out, i = [], 0
    while i < 48:
        if halves[i] is None:
            i += 1
            continue
        kind, j = halves[i], i
        while j < 48 and halves[j] == kind:
            j += 1
        out.append((midnight + timedelta(minutes=30 * i), midnight + timedelta(minutes=30 * j), kind == "maybe"))
        i = j
    return out


def build(payload, queue, now, address="", max_age_h=6, include_possible=False):
    updated = datetime.fromisoformat(str(payload["lastUpdated"]).replace("Z", "+00:00"))
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if now - updated > timedelta(hours=max_age_h):
        raise ValueError(f"source is stale: lastUpdated {updated.isoformat()}")
    status = payload.get("lastUpdateStatus") or {}
    if status and status.get("ok") is False:
        raise ValueError(f"source reports a parse error: {status.get('message')}")
    data = (payload.get("fact") or {}).get("data")
    if not isinstance(data, dict):
        raise ValueError("fact.data missing")
    key = f"GPV{queue}"
    today = now.astimezone(TZ).date()
    by_day = {datetime.fromtimestamp(int(ts), TZ).date(): queues for ts, queues in data.items()}
    if today not in by_day or key not in by_day[today]:
        raise ValueError(f"no schedule for {key} today")
    outages = []
    for day in (today, today + timedelta(days=1)):
        slots = (by_day.get(day) or {}).get(key)
        if not slots:
            continue
        # some sources fill an unpublished tomorrow with all "yes": that is not a confirmed all-clear
        if day != today and all(v == "yes" for v in slots.values()):
            continue
        for start, end, possible in day_intervals(day, slots, include_possible):
            item = {"start": start.isoformat(timespec="seconds"), "end": end.isoformat(timespec="seconds"), "type": "gpv"}
            if possible:
                item["note"] = "можливе відключення"
            outages.append(item)
    attention = payload.get("attention")
    message = (attention.get("text") or "").strip()[:1000] if isinstance(attention, dict) else ""
    return {"updated": now.astimezone(TZ).isoformat(timespec="seconds"), "queue": queue,
            "address": address, "message": message, "outages": outages}


def queues_in(payload):
    """Queues present in the source, e.g. ["1.1", "1.2", ...], sorted numerically."""
    names = set()
    for queues in ((payload.get("fact") or {}).get("data") or {}).values():
        if isinstance(queues, dict):
            names.update(k[3:] for k in queues if k.startswith("GPV"))
    return sorted(names, key=lambda q: tuple(int(x) if x.isdigit() else 0 for x in q.split(".")))


def config_path(out):
    return Path(out).with_name(CONFIG_NAME)


def load_config(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def keep_extra(result, target, now):
    """Carry over future non-GPV items (planned works, emergencies) from the current file."""
    try:
        prev = json.loads(Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    for item in prev.get("outages") or []:
        try:
            if item.get("type") in ("planned", "emergency") and                     datetime.fromisoformat(item["end"]).astimezone(TZ) > now:
                result["outages"].append(item)
        except (KeyError, TypeError, ValueError):
            continue
    result["outages"].sort(key=lambda x: x["start"])
    return result


def publish(result, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def collect(url, out, queue=None, address="", max_age_h=6, include_possible=False, now=None, write=True):
    """Fetch, build and (optionally) publish. Returns (result, available_queues).

    Queue: explicit argument > gpv_config.json > GPV_QUEUE. Raises on any problem without writing.
    """
    now = now or datetime.now(timezone.utc)
    cfg_path = config_path(out)
    queue = (queue or load_config(cfg_path).get("queue") or os.environ.get("GPV_QUEUE") or "").strip()
    payload = fetch(url)
    available = queues_in(payload)
    if not queue:
        raise ValueError("queue is not set (GPV_QUEUE or the selector in the UI)")
    if available and queue not in available:
        raise ValueError(f"queue {queue} is not in the source (available: {', '.join(available)})")
    result = build(payload, queue, now, address, max_age_h, include_possible)
    if write:
        publish(keep_extra(result, out, now.astimezone(TZ)), out)
        publish({"queue": queue, "queues": available,
                 "updated": now.astimezone(TZ).isoformat(timespec="seconds")}, cfg_path)
    return result, available


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--url", default=os.environ.get("GPV_URL"))
    p.add_argument("--queue", help="override; default: gpv_config.json, then GPV_QUEUE")
    p.add_argument("--out", default=os.environ.get("GPV_OUT", "data/outages.json"))
    p.add_argument("--address", default=os.environ.get("GPV_ADDRESS", ""))
    p.add_argument("--max-age-hours", type=float, default=float(os.environ.get("GPV_MAX_AGE_H", "6")))
    p.add_argument("--include-possible", action="store_true", help="also show 'maybe' slots")
    p.add_argument("--dry-run", action="store_true", help="print the result, do not write")
    a = p.parse_args(argv)
    if not a.url:
        p.error("set --url or GPV_URL")
    try:
        result, available = collect(a.url, a.out, a.queue, a.address, a.max_age_hours,
                                    a.include_possible, write=not a.dry_run)
    except Exception as exc:
        print(f"outages.json not updated: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if a.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("available queues:", ", ".join(available), file=sys.stderr)
    else:
        print(f"queue {result['queue']}: published {len(result['outages'])} interval(s) to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
