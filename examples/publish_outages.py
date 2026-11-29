#!/usr/bin/env python3
"""Atomically publish an outage schedule for the bridge.

Usage: python publish_outages.py schedule.json /path/to/data/outages.json
Validates the JSON shape before replacing the target, so the bridge never reads a half-written file.
"""
import json
import os
import sys
from pathlib import Path


def publish(payload: dict, target: Path) -> None:
    if not isinstance(payload.get("outages"), list) or "updated" not in payload:
        raise ValueError("need 'updated' and an 'outages' list")
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


if __name__ == "__main__":
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    publish(json.loads(src.read_text(encoding="utf-8")), dst)
    print(f"published {dst}")
