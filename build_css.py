"""Assemble web/home.css from the Habitat mockup (styles.css + flows.css + habitat.css).

Keeps only what the Habitat layout uses; the other four concepts are dropped.
Cascade order is the mockup's own: base, flows, habitat, then the live additions.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REF = str(ROOT / "css_src") + "/"
OUT = ROOT / "app" / "web" / "home.css"

OTHER = re.compile(r"dispatch|reserve|route|evening|inverter-mini|source-stack|inverter-block|"
                   r"mobile-dock|estimate|slider|calculator|forecast|agenda|home-note|"
                   r"scenario|day-switch|sidebar")
RENAME = [(".demo-toolbar", ".statusbar"), (".demo-note", ".fresh-note"),
          (".gallery-link", ".ui-switch"), (".today-demo", ".today-badge")]


def split_rules(s):
    out, depth, start, head = [], 0, 0, None
    for i, ch in enumerate(s):
        if ch == "{":
            if depth == 0:
                head = s[start:i].strip()
                body_start = i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append((head, s[body_start:i]))
                start = i + 1
    return out


def keep(selector_list):
    parts = [p.strip() for p in selector_list.split(",")]
    return [p for p in parts if p and not OTHER.search(p) and ".snapshot-time" not in p]


def filtered(path, keep_all=False, drop=None):
    src = open(REF + path, encoding="utf-8").read()
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    res = []
    for head, body in split_rules(src):
        if head.startswith("@font-face") or head.startswith("@keyframes"):
            res.append(head + "{" + body + "}")
        elif head.startswith("@media"):
            inner = []
            for h2, b2 in split_rules(body):
                ok = h2.split(",") if keep_all else keep(h2)
                if drop:
                    ok = [x for x in ok if not drop.search(x)]
                if ok:
                    inner.append(",".join(ok) + "{" + b2 + "}")
            if inner:
                res.append(head + "{" + "".join(inner) + "}")
        else:
            ok = head.split(",") if keep_all else keep(head)
            if drop:
                ok = [x for x in ok if not drop.search(x)]
            if ok:
                res.append(",".join(ok) + "{" + body + "}")
    text = "\n".join(res)
    for a, b in RENAME:
        text = text.replace(a, b)
    return text


base = filtered("styles.css")
flows = filtered("flows.css")
# the schedule panel is rebuilt in _additions.css (day switch and headline were not in the mockup)
habitat = filtered("habitat.css", keep_all=True, drop=re.compile(r"\.today-"))

base = base.replace("url('assets/Manrope.ttf')", "url('Manrope.ttf')").replace(
    "url('assets/GolosText.ttf')", "url('GolosText.ttf')")
assert "assets/" not in base, "font paths not rewritten"

additions = (ROOT / "css_src" / "additions.css").read_text(encoding="utf-8")

header = ("/* Anenji, новий інтерфейс «Дім». Зібрано з макета Inverter_Reference_5_20261110:\n"
          "   1) база, 2) потоки енергії, 3) «Дім» і графік на першому екрані, 4) доповнення для живих даних.\n"
          "   Порядок каскаду збережено як у макеті. Шрифти Manrope і Golos Text: OFL, ліцензії поруч. */\n")
workspace = (ROOT / "css_src" / "workspace.css").read_text(encoding="utf-8")
css = (header + "/* 1. base */\n" + base + "\n/* 2. flows */\n" + flows +
       "\n/* 3. habitat */\n" + habitat + "\n/* 4. live additions */\n" + additions +
       "\n/* 5. complete workspace */\n" + workspace + "\n")
temporary = OUT.with_suffix(".css.tmp")
temporary.write_text(css, encoding="utf-8", newline="\n")
temporary.replace(OUT)
sys.stdout.reconfigure(encoding="utf-8")
print(len(css), "bytes;", css.count("{"), "rules (with nested)")
for leftover in ("dispatch", "reserve", "route", "evening", "scenario"):
    assert leftover not in css, f"{leftover} leaked into home.css"
print("ok, no other-concept selectors")
