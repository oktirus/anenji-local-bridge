#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Anenji inverter local bridge.

The stock Wi-Fi dongle is a transparent TCP <-> RS485 bridge: it opens an
outbound TCP session to the vendor cloud, and the cloud acts as the Modbus
master. By redirecting that session here (dst-nat on the router) this process
becomes the master instead, so all telemetry stays on the LAN.

Reads use function 0x03. Writes use function 0x10 (0x06 as a fallback) and are
restricted to the WRITABLE whitelist below: every write is range-checked server side, read back
for verification, and recorded in the audit table.
"""
import asyncio
import json
import os
import sqlite3
import struct
import threading
import time
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import gpv_collect  # same directory: the outage collector, reused by the "Оновити" button
except ImportError:
    gpv_collect = None

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = int(os.environ.get("BRIDGE_PORT", "18899"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8099"))
DB_PATH = os.environ.get("DB_PATH", "/data/anenji.db")
SLAVE_ID = 1
FAST_INTERVAL = int(os.environ.get("FAST_INTERVAL", "10"))
SLOW_INTERVAL = int(os.environ.get("SLOW_INTERVAL", "300"))
HEARTBEAT_INTERVAL = 30
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
REQUEST_TIMEOUT = 5.0
# A register write may involve an EEPROM commit, which is far slower than a read.
WRITE_TIMEOUT = 15.0
INTER_FRAME_DELAY = 0.15

# Blocks mirrored from what the vendor cloud polls, so the inverter sees
# request patterns it already answers.
FAST_BLOCKS = [(100, 2), (108, 2), (201, 15), (216, 5), (223, 7),
               (231, 10), (242, 3), (420, 1)]
SLOW_BLOCKS = [(112, 4), (171, 1), (184, 1), (186, 12), (200, 1),
               (300, 4), (305, 12), (320, 16), (336, 12), (348, 10),
               (404, 3),
               (420, 10), (626, 8), (639, 9)]

MODBUS_ERRORS = {
    1: "функція не підтримується",
    2: "адреса регістра недоступна",
    3: "значення поза допустимим діапазоном",
    4: "збій на боці пристрою",
    6: "пристрій зайнятий",
    8: "змінити можна лише на вимкненому інверторі",
    11: "у доступі відмовлено (регістр заблокований прошивкою)",
}

# reg -> (label, scale, unit, group)
# Names marked "?" are not confirmed yet; raw values are always shown too.
REGISTERS = {
    100: ("Код аварії (hi)", 1, "", "status"),
    101: ("Код аварії (lo)", 1, "", "status"),
    108: ("Код попередження (hi)", 1, "", "status"),
    109: ("Код попередження (lo)", 1, "", "status"),
    171: ("Тип пристрою", 1, "", "info"),
    184: ("Версія протоколу", 1, "", "info"),
    198: ("Стан потоку енергії", 1, "", "status"),
    201: ("Режим роботи", 1, "", "status"),
    202: ("Мережа: напруга", 0.1, "V", "grid"),
    203: ("Мережа: частота", 0.01, "Hz", "grid"),
    204: ("Мережа: активна потужність", 1, "W", "grid"),
    205: ("Інвертор: напруга", 0.1, "V", "inverter"),
    206: ("Інвертор: струм", 0.1, "A", "inverter"),
    207: ("Інвертор: частота", 0.01, "Hz", "inverter"),
    208: ("Інвертор: активна потужність", 1, "W", "inverter"),
    209: ("Потужність заряду від мережі", 1, "W", "grid"),
    210: ("Вихід: напруга", 0.1, "V", "output"),
    211: ("Вихід: струм", 0.1, "A", "output"),
    212: ("Вихід: частота", 0.01, "Hz", "output"),
    213: ("Вихід: активна потужність", 1, "W", "output"),
    214: ("Вихід: повна потужність", 1, "VA", "output"),
    215: ("Батарея: напруга", 0.1, "V", "battery"),
    216: ("Батарея: струм (дубль 232)", 0.1, "A", "battery"),
    217: ("Батарея: потужність (− розряд)", 1, "W", "status"),
    218: ("? 218 (хмара його не читає)", 1, "", "unknown"),
    219: ("СЕС: напруга", 0.1, "V", "pv"),
    220: ("СЕС: струм", 0.1, "A", "pv"),
    223: ("СЕС: потужність (не доведено)", 1, "W", "pv"),
    224: ("СЕС: потужність заряду (не доведено)", 1, "W", "pv"),
    225: ("СЕС: струм заряду (не доведено)", 0.1, "A", "pv"),
    226: ("Температура DC-модуля", 1, "°C", "temp"),
    227: ("Температура INV-модуля", 1, "°C", "temp"),
    228: ("Температура СЕС-модуля", 1, "°C", "temp"),
    229: ("Батарея: SOC", 1, "%", "battery"),
    231: ("? 231 (константа, = рег. 115)", 1, "", "unknown"),
    232: ("Батарея: струм (− розряд)", 0.1, "A", "battery"),
    235: ("? 235", 1, "", "unknown"),
    237: ("Вихід L1: активна потужність", 1, "W", "output"),
    238: ("Вихід L1: повна потужність", 1, "VA", "output"),
    239: ("? 239 (signed)", 1, "", "unknown"),
    242: ("Навантаження", 1, "%", "output"),
    244: ("Вихід L2: напруга", 0.1, "V", "output"),
    300: ("Режим виходу", 1, "", "settings"),
    301: ("Пріоритет джерела виходу", 1, "", "settings"),
    302: ("Режим входу", 1, "", "settings"),
    303: ("Режим зумера", 1, "", "settings"),
    305: ("Підсвітка LCD", 1, "", "settings"),
    306: ("Автоповернення LCD на головну", 1, "", "settings"),
    313: ("Вирівнювання АКБ (вкл/викл)", 1, "", "settings"),
    308: ("Автоперезапуск після перевантаження", 1, "", "settings"),
    309: ("Автоперезапуск після перегріву", 1, "", "settings"),
    310: ("Перехід на байпас при перевантаженні", 1, "", "settings"),
    314: ("? 314 (signed)", 1, "", "unknown"),
    315: ("? 315", 1, "", "unknown"),
    320: ("Вихідна напруга (уставка)", 0.1, "V", "settings"),
    321: ("Вихідна частота (уставка)", 0.01, "Hz", "settings"),
    322: ("Тип батареї", 1, "", "settings"),
    323: ("Захист АКБ по перенапрузі", 0.1, "V", "settings"),
    324: ("Максимальна напруга заряду", 0.1, "V", "settings"),
    325: ("Напруга підтримки (float)", 0.1, "V", "settings"),
    326: ("Точка відновлення розряду в режимі мережі", 0.1, "V", "settings"),
    327: ("Відсічка АКБ у режимі мережі", 0.1, "V", "settings"),
    328: ("? 328", 1, "", "settings"),
    329: ("Відсічка АКБ в off-grid", 0.1, "V", "settings"),
    330: ("Очікування переходу на float", 1, "хв", "settings"),
    331: ("Пріоритет джерела заряду", 1, "", "settings"),
    332: ("Максимальний струм заряду", 0.1, "A", "settings"),
    333: ("Макс. струм заряду від мережі", 0.1, "A", "settings"),
    334: ("Напруга вирівнювання (Eq)", 0.1, "V", "settings"),
    335: ("Тривалість вирівнювання", 1, "хв", "settings"),
    336: ("Таймаут виходу з вирівнювання", 1, "хв", "settings"),
    337: ("Інтервал вирівнювання", 1, "дн", "settings"),
    338: ("Вихід від мережі без натискання кнопки", 1, "", "settings"),
    339: ("Автоактивація літієвої АКБ", 1, "", "settings"),
    341: ("Поріг захисту по SOC у режимі мережі", 1, "%", "settings"),
    342: ("Поріг відновлення по SOC у режимі мережі", 1, "%", "settings"),
    343: ("Поріг захисту SOC для OP1 в off-grid", 1, "%", "settings"),
    344: ("Відсічка по SOC", 1, "%", "settings"),
    345: ("Номінальна потужність", 1, "W", "info"),
    347: ("? 347", 1, "", "settings"),
    351: ("Захист по макс. струму розряду", 1, "A", "settings"),
    352: ("Відсічка АКБ для OP1 в off-grid", 0.1, "V", "settings"),
    353: ("Поріг тривоги перевантаження OP2", 1, "%", "settings"),
    354: ("OP2: дозвіл виходу", 1, "", "settings"),
    355: ("? 355", 1, "", "settings"),
    356: ("? 356", 1, "", "settings"),
    404: ("? 404", 1, "", "settings"),
    406: ("Спосіб увімкнення", 1, "", "settings"),
    420: ("Дистанційний вимикач", 1, "", "settings"),
    421: ("? 421", 1, "", "settings"),
    422: ("? 422", 1, "", "settings"),
    423: ("? 423", 1, "", "settings"),
    424: ("? 424", 1, "", "settings"),
    425: ("Команда: вирівняти негайно", 1, "", "settings"),
    426: ("Команда: вийти з аварійного блокування", 1, "", "settings"),
    427: ("? 427", 1, "", "settings"),
    428: ("? 428", 1, "", "settings"),
    429: ("? 429", 1, "", "settings"),
    639: ("? 639", 1, "", "info"),
    640: ("Апаратна межа струму заряду", 0.1, "A", "info"),
    641: ("Тип пристрою (дубль 171)", 1, "", "info"),
    643: ("Номінальна потужність (дубль 345)", 1, "W", "info"),
    645: ("Заводське значення уставки 324", 0.1, "V", "info"),
    646: ("Заводське значення уставки 325", 0.1, "V", "info"),
    647: ("Заводське значення уставки 332", 0.1, "A", "info"),
}

SIGNED_REGS = {204, 208, 213, 216, 217, 232, 237, 239, 314}
SERIAL_RANGE = range(186, 198)
FIRMWARE_RANGE = range(626, 634)

WORK_MODE = {0: "Очікування", 1: "Ініціалізація", 2: "Від мережі",
             3: "Від батареї (off-grid)", 4: "Байпас", 5: "Заряд",
             6: "Аварія"}

# Registers this bridge is allowed to write, with raw-value bounds enforced
# server side. "confirmed" means the meaning was verified against live values;
# the rest are editable only with an explicit force flag.
#
# Bounds are deliberately conservative and sized for a 24 V bank: the ceiling
# on every charge-voltage register is 30.0 V (3.75 V/cell on 8S LiFePO4), which
# is above any sane setpoint but below the range where a pack is damaged.
WRITABLE = {
    # ---- Вихід ----
    320: {"label": "Вихідна напруга", "scale": 0.1, "unit": "V",
          "options": {2200: "220 В", 2300: "230 В", 2400: "240 В"},
          "min": 2000, "max": 2400, "confirmed": True, "group": "Вихід",
          "hint": "Output Voltage Setting. У додатку — 230 V."},
    321: {"label": "Вихідна частота", "scale": 0.01, "unit": "Hz",
          "options": {5000: "50 Hz", 6000: "60 Hz"},
          "min": 5000, "max": 6000, "confirmed": True, "group": "Вихід"},
    353: {"label": "Поріг тривоги перевантаження OP2", "scale": 1, "unit": "%",
          "min": 0, "max": 100, "confirmed": True, "group": "Вихід",
          "hint": "OP2 overload alarm setting. Зіставлено за значенням 50 %."},

    # ---- Заряд ----
    324: {"label": "Максимальна напруга заряду", "scale": 0.1, "unit": "V",
          "min": 240, "max": 300, "confirmed": True, "group": "Заряд",
          "hint": "Maximum charging voltage. Для LiFePO4 8S штатно 28.4–29.2 V "
                  "(3.55–3.65 V на комірку)."},
    325: {"label": "Напруга підтримки (float)", "scale": 0.1, "unit": "V",
          "min": 240, "max": 290, "confirmed": True, "group": "Заряд",
          "hint": "Floating charge voltage. Має бути нижчою за напругу заряду."},
    323: {"label": "Захист АКБ по перенапрузі", "scale": 0.1, "unit": "V",
          "min": 280, "max": 340, "confirmed": True, "group": "Заряд",
          "hint": "Battery overvoltage protection point. Стоїть вище напруги заряду."},
    332: {"label": "Максимальний струм заряду", "scale": 0.1, "unit": "A",
          "min": 0, "max": 1200, "confirmed": True, "group": "Заряд",
          "hint": "Апаратна межа апарата — 120.0 A (рег. 640)."},
    333: {"label": "Макс. струм заряду від мережі", "scale": 0.1, "unit": "A",
          "min": 0, "max": 1200, "confirmed": True, "group": "Заряд"},

    # ---- Батарея ----
    322: {"label": "Тип батареї", "scale": 1, "unit": "",
          "min": 0, "max": 9, "confirmed": True, "group": "Батарея",
          "options": {0: "agm", 1: "fld", 2: "User", 4: "Li2", 6: "Li4",
                      8: "LiB"},
          "hint": "Зняте зі сніфера, поки в додатку перебирались усі шість "
                  "пунктів списку. Пропуски 3, 5, 7 — приховані Li1/Li3/Li5. "
                  "Профілі Li* чекають BMS по RS485; без кабелю BMS інвертор "
                  "піднімає попередження 19 і блокує вихід і заряд — для "
                  "LiFePO4 без зв'язку потрібен User. LiB перезаписує 323, "
                  "325 і 327 своїми уставками, решта профілів напруг не "
                  "чіпає."},
    327: {"label": "Відсічка АКБ у режимі мережі", "scale": 0.1, "unit": "V",
          "min": 200, "max": 260, "confirmed": True, "group": "Батарея",
          "hint": "Mains mode battery low voltage protection point."},
    329: {"label": "Відсічка АКБ в off-grid", "scale": 0.1, "unit": "V",
          "min": 190, "max": 260, "confirmed": True, "group": "Батарея",
          "hint": "Off-grid mode battery low voltage protection point. Для LiFePO4 "
                  "розумна межа — 22.4–24.0 V (2.8–3.0 V на комірку)."},
    352: {"label": "Відсічка АКБ для OP1 в off-grid", "scale": 0.1, "unit": "V",
          "min": 190, "max": 260, "confirmed": True, "group": "Батарея",
          "hint": "Off-grid mode OP1 battery low voltage protection point. "
                  "Зіставлено за значенням 22.0 V."},

    # ---- Захист і SOC ----
    341: {"label": "Поріг захисту по SOC у режимі мережі", "scale": 1, "unit": "%",
          "min": 0, "max": 100, "confirmed": True, "group": "Захист і SOC",
          "hint": "Low DC Protection SOC In AC Mode. Пару з рег. 342 зіставлено "
                  "за значеннями 20 / 30 %, порядок може бути зворотним."},
    342: {"label": "Поріг відновлення по SOC у режимі мережі", "scale": 1, "unit": "%",
          "min": 0, "max": 100, "confirmed": True, "group": "Захист і SOC",
          "hint": "Low DC Recovery SOC In AC Mode."},
    343: {"label": "Поріг захисту SOC для OP1 в off-grid", "scale": 1, "unit": "%",
          "min": 0, "max": 100, "confirmed": True, "group": "Захист і SOC"},
    344: {"label": "Відсічка по SOC", "scale": 1, "unit": "%",
          "min": 0, "max": 100, "confirmed": True, "group": "Захист і SOC",
          "hint": "Battery Low Cut Off SOC."},

    313: {"label": "Вирівнювання АКБ", "scale": 1, "unit": "",
          "options": {0: "Заборонено", 1: "Дозволено"},
          "min": 0, "max": 1, "confirmed": True, "group": "Вирівнювання",
          "hint": "Battery Eq mode enable. Для LiFePO4 має лишатись "
                  "заборонено — вирівнювання тримає 29.2 В годину, це "
                  "свинцева процедура і вона розбалансовує літій."},
    326: {"label": "Точка відновлення розряду в режимі мережі", "scale": 0.1,
          "unit": "V", "min": 0, "max": 300, "confirmed": True,
          "group": "Батарея",
          "hint": "Mains mode battery discharge recovery point. 0 = вимкнено."},
    330: {"label": "Очікування переходу на float", "scale": 1, "unit": "хв",
          "min": 0, "max": 600, "confirmed": True, "group": "Заряд",
          "hint": "Constant pressure to float waiting time."},
    331: {"label": "Пріоритет джерела заряду", "scale": 1, "unit": "",
          "options": {1: "CSO — спершу сонце", 2: "SNU — сонце й мережа разом",
                      3: "OSO — тільки сонце"},
          "min": 1, "max": 3, "confirmed": True, "group": "Заряд",
          "hint": "Charger Source Priority. Нумерація з одиниці. Без панелей "
                  "усі три однакові. З панелями CSO економніший за SNU: мережа "
                  "чекає, поки сонця справді забракне."},
    351: {"label": "Захист по макс. струму розряду", "scale": 1, "unit": "A",
          "min": 0, "max": 200, "confirmed": True, "group": "Захист і SOC",
          "hint": "Maximum discharge current protection. 0 = без обмеження."},

    # ---- Система ----
    305: {"label": "Підсвітка LCD", "scale": 1, "unit": "",
          "options": {0: "Гасне за таймером", 1: "Завжди увімкнена"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система"},
    306: {"label": "Автоповернення LCD на головну", "scale": 1, "unit": "",
          "options": {0: "Не повертатись", 1: "Через 1 хвилину"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система"},
    302: {"label": "Режим входу", "scale": 1, "unit": "",
          "options": {0: "APL — широкий діапазон", 1: "UPS — вузький діапазон",
                      2: "GNT — генератор"},
          "min": 0, "max": 2, "confirmed": True, "group": "Система",
          "hint": "Input Mode. APL приймає ~90–280 В, UPS ~170–280 В з швидким "
                  "перемиканням і більшим власним споживанням, GNT послаблює "
                  "допуск по частоті для генератора. При мережі 204–212 В "
                  "тримати APL."},
    303: {"label": "Режим зумера", "scale": 1, "unit": "",
          "options": {0: "Вимкнено", 1: "Увімкнено",
                      2: "Мовчати при зміні джерела", 3: "Тільки в аварії"},
          "min": 0, "max": 3, "confirmed": True, "group": "Система",
          "hint": "Buzzer Mode. Усі чотири коди зняті."},
    308: {"label": "Автоперезапуск після перевантаження", "scale": 1, "unit": "",
          "options": {0: "Не перезапускати", 1: "Перезапускати"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система"},
    309: {"label": "Автоперезапуск після перегріву", "scale": 1, "unit": "",
          "options": {0: "Не перезапускати", 1: "Перезапускати"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система"},
    310: {"label": "Перехід на байпас при перевантаженні", "scale": 1, "unit": "",
          "options": {0: "Заборонено", 1: "Дозволено"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система"},
    338: {"label": "Вихід від мережі без натискання кнопки", "scale": 1, "unit": "",
          "options": {0: "Без кнопки виходу немає", 1: "Вихід є і без кнопки"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система",
          "hint": "Automatic mains output enable. Саме через 0 інвертор, "
                  "вимкнений кнопкою, заряджає АКБ від мережі, але тримає "
                  "вихідне реле розімкнутим."},
    339: {"label": "Автоактивація літієвої АКБ", "scale": 1, "unit": "",
          "options": {0: "Вимкнено", 1: "Увімкнено"},
          "min": 0, "max": 1, "confirmed": True, "group": "Система",
          "hint": "Має сенс лише з BMS по RS485."},
    420: {"label": "Дистанційний вимикач", "scale": 1, "unit": "",
          "options": {0: "Вимкнено", 1: "Увімкнено"},
          "min": 0, "max": 1, "confirmed": True, "group": "Живлення",
          "hint": "Remote switch. Той самий вимикач, що й кнопка на корпусі. Перевірено: донгл лишається на зв'язку і при вимкненому апараті, тож увімкнути назад можна звідси."},
    406: {"label": "Спосіб увімкнення", "scale": 1, "unit": "",
          "options": {0: "Локально або дистанційно",
                      1: "Тільки локально (кнопкою)",
                      2: "Тільки дистанційно"},
          "min": 0, "max": 2, "confirmed": False, "group": "Система",
          "hint": "Boot method. ТРИМАТИ 0. Варіант 1 забирає дистанційне "
                  "керування, варіант 2 вимикає кнопку на корпусі — а донгл "
                  "живиться від інвертора, тож вимкнений апарат у режимі 2 "
                  "не запустити ні кнопкою, ні з мережі. Записується лише "
                  "з force."},

    # ---- Вихід ----
    300: {"label": "Режим виходу", "scale": 1, "unit": "",
          "options": {0: "Single"},
          "min": 0, "max": 0, "confirmed": True, "group": "Вихід",
          "hint": "Output mode. У списку додатка єдиний пункт — ця модель "
                  "паралельної роботи не підтримує."},
    301: {"label": "Пріоритет джерела виходу", "scale": 1, "unit": "",
          "options": {0: "UTI — спершу мережа", 1: "SOL — спершу сонце",
                      2: "SBU — сонце, батарея, мережа",
                      3: "SUB — сонце, мережа, батарея",
                      4: "SUF — поведінка не з'ясована"},
          "min": 0, "max": 4, "confirmed": True, "group": "Вихід",
          "hint": "Output Priority. Без панелей усі режими з сонцем на початку "
                  "вироджуються, і SBU при цьому саджав би банку в дім "
                  "цілодобово. З панелями доречний SUB: сонце в дім, мережа "
                  "добирає, батарея лишається резервом."},
    354: {"label": "OP2: дозвіл виходу", "scale": 1, "unit": "",
          "options": {0: "Заборонено", 1: "Дозволено"},
          "min": 0, "max": 1, "confirmed": True, "group": "Вихід"},

    # ---- Вирівнювання ----
    334: {"label": "Напруга вирівнювання (Eq)", "scale": 0.1, "unit": "V",
          "min": 240, "max": 300, "confirmed": True, "group": "Вирівнювання",
          "hint": "Eq charging voltage. Для LiFePO4 вирівнювання не застосовують — "
                  "у додатку Battery Eq mode стоїть Prohibit."},
    335: {"label": "Тривалість вирівнювання", "scale": 1, "unit": "хв",
          "min": 0, "max": 900, "confirmed": True, "group": "Вирівнювання"},
    336: {"label": "Таймаут виходу з вирівнювання", "scale": 1, "unit": "хв",
          "min": 0, "max": 900, "confirmed": True, "group": "Вирівнювання"},
    337: {"label": "Інтервал вирівнювання", "scale": 1, "unit": "дн",
          "min": 0, "max": 365, "confirmed": True, "group": "Вирівнювання"},
}

# Settings registers that could not be matched to any screen in the app.
# Editable only behind the force flag, and never with a guessed range.
# 326, 330, 331, 354, 406 and 420 have since been identified and have proper
# entries above; 425 and 426 are one-shot commands, kept here so they stay
# behind the "allow writing" checkbox.
UNIDENTIFIED_WRITABLE = [328, 347, 355, 356, 404, 421, 422, 423, 424, 425,
                         426, 427, 428, 429]

for _reg in UNIDENTIFIED_WRITABLE:
    if _reg in WRITABLE:
        continue
    _meta = REGISTERS.get(_reg)
    WRITABLE[_reg] = {
        "label": _meta[0] if _meta else f"рег. {_reg}",
        "scale": _meta[1] if _meta else 1,
        "unit": _meta[2] if _meta else "",
        "min": 0, "max": 65535, "confirmed": False,
        "group": "Не ідентифіковані",
    }


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return struct.pack("<H", crc)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.registers = {}
        self.updated = {}
        self.peer = None
        self.connected_since = None
        self.last_poll = None
        self.last_error = None
        self.poll_count = 0
        self.error_count = 0
        self.log = []

    def note(self, msg):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
        print(line, flush=True)
        with self.lock:
            self.log.append(line)
            del self.log[:-200]

    def update(self, values):
        now = time.time()
        with self.lock:
            self.registers.update(values)
            for k in values:
                self.updated[k] = now
            self.last_poll = now
            self.poll_count += 1

    def snapshot(self):
        with self.lock:
            return dict(self.registers), dict(self.updated)


STATE = State()


class Db:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        with self.conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS samples ("
                      "ts INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS writes ("
                      "id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, "
                      "reg INTEGER, old_value INTEGER, new_value INTEGER, "
                      "readback INTEGER, result TEXT, source TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS config ("
                      "key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def config_get(self, key):
        with self.lock, self.conn() as c:
            row = c.execute("SELECT value FROM config WHERE key=?",
                            (key,)).fetchone()
        return row[0] if row else None

    def config_set(self, key, value):
        with self.lock, self.conn() as c:
            c.execute("INSERT OR REPLACE INTO config(key, value) VALUES (?, ?)",
                      (key, str(value)))

    def conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def store(self, values):
        with self.lock, self.conn() as c:
            c.execute("INSERT OR REPLACE INTO samples(ts, data) VALUES (?, ?)",
                      (int(time.time()), json.dumps(values)))

    def log_write(self, reg, old, new, readback, result, source):
        with self.lock, self.conn() as c:
            c.execute("INSERT INTO writes(ts, reg, old_value, new_value, "
                      "readback, result, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (int(time.time()), reg, old, new, readback, result,
                       source))

    def write_log(self, limit=100):
        with self.lock, self.conn() as c:
            rows = c.execute(
                "SELECT ts, reg, old_value, new_value, readback, result, "
                "source FROM writes ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [{"ts": r[0], "reg": r[1], "old": r[2], "new": r[3],
                 "readback": r[4], "result": r[5], "source": r[6]}
                for r in rows]

    def prune(self):
        cutoff = int(time.time()) - RETENTION_DAYS * 86400
        with self.lock, self.conn() as c:
            c.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))

    def history(self, minutes):
        since = int(time.time()) - minutes * 60
        with self.lock, self.conn() as c:
            rows = c.execute("SELECT ts, data FROM samples WHERE ts >= ? "
                             "ORDER BY ts", (since,)).fetchall()
        return [(ts, json.loads(d)) for ts, d in rows]


DB = Db(DB_PATH)


class ModbusError(Exception):
    pass


class Link:
    """Owns the single TCP session the dongle opens to us."""

    def __init__(self):
        self.reader = None
        self.writer = None
        self.queue = asyncio.Queue()
        self.expect = 0
        self.io_lock = asyncio.Lock()
        self.ready = asyncio.Event()

    def attach(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.queue = asyncio.Queue()
        self.expect = 0
        self.ready.set()

    def detach(self):
        self.reader = self.writer = None
        self.ready.clear()

    async def pump(self):
        buf = bytearray()
        reader = self.reader
        while True:
            data = await reader.read(4096)
            if not data:
                return
            buf += data
            while buf:
                if buf[:3] == b"AT+":
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    line = bytes(buf[:idx + 1])
                    del buf[:idx + 1]
                    await self.on_at(line)
                    continue
                if self.expect:
                    if len(buf) >= 5 and buf[1] & 0x80:
                        resp = bytes(buf[:5])
                        del buf[:5]
                        self.expect = 0
                        self.queue.put_nowait(resp)
                        continue
                    if len(buf) >= self.expect:
                        resp = bytes(buf[:self.expect])
                        del buf[:self.expect]
                        self.expect = 0
                        self.queue.put_nowait(resp)
                        continue
                    break
                STATE.note("невідомі дані від донгла: " + bytes(buf[:64]).hex())
                del buf[:]
                break

    async def on_at(self, line):
        text = line.decode("ascii", "replace").strip()
        if text.startswith("AT+HTBT"):
            # The cloud answers a heartbeat query with the same verb.
            if text.endswith("?") and self.writer:
                self.writer.write(b"AT+HTBT:\r\n")
                await self.writer.drain()
        else:
            STATE.note(f"AT від донгла: {text!r}")

    async def heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            if not self.writer:
                return
            async with self.io_lock:
                try:
                    self.writer.write(b"AT+HTBT?\r\n")
                    await self.writer.drain()
                except Exception:
                    return

    async def transact(self, frame, expect, what, timeout=None):
        if not self.writer:
            raise ModbusError("донгл не підключений")
        async with self.io_lock:
            while not self.queue.empty():
                self.queue.get_nowait()
            self.expect = expect
            STATE.note(f"→ {frame.hex()}  ({what})")
            self.writer.write(frame)
            await self.writer.drain()
            try:
                resp = await asyncio.wait_for(
                    self.queue.get(), timeout or REQUEST_TIMEOUT)
            except asyncio.TimeoutError:
                self.expect = 0
                # Hold the lock a moment longer: a late reply to this request
                # would otherwise be read as the answer to the next one.
                await asyncio.sleep(1.0)
                raise ModbusError(f"немає відповіді на {what}")
        if resp[1] & 0x80:
            code = resp[2]
            raise ModbusError(
                f"інвертор відхилив {what}: "
                f"{MODBUS_ERRORS.get(code, f'код {code}')}")
        if crc16(resp[:-2]) != resp[-2:]:
            raise ModbusError(f"CRC помилка на {what}")
        return resp

    async def read_registers(self, addr, count, retries=1):
        frame = struct.pack(">BBHH", SLAVE_ID, 3, addr, count)
        frame += crc16(frame)
        for attempt in range(retries + 1):
            try:
                resp = await self.transact(frame, 5 + 2 * count,
                                           f"читання {addr}x{count}")
                break
            except ModbusError as exc:
                # A desynced stream shows up as a CRC mismatch; one retry after
                # the buffer has drained is enough to recover.
                if "CRC" not in str(exc) or attempt == retries:
                    raise
                STATE.note(f"CRC на {addr}x{count}, повтор")
                await asyncio.sleep(0.5)
        body = resp[3:3 + 2 * count]
        return [struct.unpack(">H", body[i:i + 2])[0]
                for i in range(0, len(body), 2)]

    async def read_with_function(self, fn, addr, count):
        """Diagnostic read. Rejects anything that is not a read function."""
        if fn not in (1, 2, 3, 4):
            raise ModbusError("діагностика дозволяє лише функції читання")
        frame = struct.pack(">BBHH", SLAVE_ID, fn, addr, count)
        frame += crc16(frame)
        expect = 5 + 2 * count if fn in (3, 4) else 5 + (count + 7) // 8
        resp = await self.transact(frame, expect,
                                   f"читання fn=0x{fn:02x} {addr}x{count}")
        return resp.hex()

    async def write_register(self, addr, value):
        """Write one register.

        This path answers only to 0x10 (write multiple). Function 0x06 is
        silently dropped — as are 0x02 and 0x04 — so 0x10 goes first and 0x06
        is kept only as a fallback for firmware that behaves differently.
        """
        frame = struct.pack(">BBHHBH", SLAVE_ID, 0x10, addr, 1, 2, value)
        frame += crc16(frame)
        try:
            resp = await self.transact(frame, 8, f"запис 0x10 {addr}={value}",
                                       timeout=WRITE_TIMEOUT)
            echo_addr, echo_count = struct.unpack(">HH", resp[2:6])
            if echo_addr != addr or echo_count != 1:
                raise ModbusError(
                    f"підтверджено інший запис ({echo_addr}x{echo_count})")
            return value
        except ModbusError as exc:
            if "немає відповіді" not in str(exc):
                raise
            STATE.note(f"0x10 без відповіді, пробую 0x06 для {addr}={value}")
        frame = struct.pack(">BBHH", SLAVE_ID, 6, addr, value)
        frame += crc16(frame)
        resp = await self.transact(frame, 8, f"запис 0x06 {addr}={value}",
                                   timeout=WRITE_TIMEOUT)
        echo_addr, echo_val = struct.unpack(">HH", resp[2:6])
        if echo_addr != addr:
            raise ModbusError(
                f"підтверджено інший регістр ({echo_addr}, не {addr})")
        return echo_val


LINK = Link()


# Voltage setpoints must keep their ladder. Names below follow the vendor app.
# (lower register, upper register, wording)

# The app splits its settings into three screens; mirror that so the page and
# the phone agree on where a setting lives. 420 and 338 are pulled out on top
# because they are the two that decide whether the house has power at all.
APP_GROUPS = {
    "Живлення": [420, 338],
    "Акумулятор": [313, 322, 323, 324, 325, 326, 327, 329, 330, 331, 332, 333,
                   334, 335, 336, 337, 341, 342, 343, 344, 351, 352],
    "Системні": [302, 303, 305, 306, 308, 309, 310, 339, 406],
    "Базові": [300, 301, 320, 321, 353, 354],
}
SETTINGS_ORDER = {}
for _name, _regs in APP_GROUPS.items():
    for _i, _reg in enumerate(_regs):
        if _reg in WRITABLE:
            WRITABLE[_reg]["group"] = _name
            SETTINGS_ORDER[_reg] = _i

ORDERING = [
    (325, 324, "напруга підтримки не може бути вищою за максимальну напругу заряду"),
    (324, 323, "максимальна напруга заряду не може бути вищою за захист по перенапрузі"),
    (334, 323, "напруга вирівнювання не може бути вищою за захист по перенапрузі"),
    (329, 327, "відсічка в off-grid не може бути вищою за відсічку в режимі мережі"),
    (352, 327, "відсічка OP1 в off-grid не може бути вищою за відсічку в режимі мережі"),
]


def ordering_problems(reg, value):
    """Reject a write that would invert the voltage ladder."""
    registers, _ = STATE.snapshot()
    prospective = dict(registers)
    prospective[reg] = value
    problems = []
    for low, high, wording in ORDERING:
        if low not in prospective or high not in prospective:
            continue
        if reg not in (low, high):
            continue
        if prospective[low] > prospective[high]:
            lo = round(prospective[low] * 0.1, 1)
            hi = round(prospective[high] * 0.1, 1)
            problems.append(f"{wording}: вийшло {lo} V проти {hi} V")
    return problems


async def guarded_write(reg, value, force, source):
    """Validate, write, read back. The only path that can emit 0x06."""
    spec = WRITABLE.get(reg)
    if spec is None:
        raise ModbusError(f"регістр {reg} не дозволений до запису")
    if not spec["confirmed"] and not force:
        raise ModbusError(
            f"призначення регістра {reg} не підтверджене — "
            "потрібне явне підтвердження")
    if not isinstance(value, int) or not (0 <= value <= 0xFFFF):
        raise ModbusError("значення має бути цілим 0…65535")
    if not (spec["min"] <= value <= spec["max"]):
        lo = round(spec["min"] * spec["scale"], 2)
        hi = round(spec["max"] * spec["scale"], 2)
        raise ModbusError(
            f"значення поза дозволеним діапазоном {lo}…{hi} {spec['unit']}")

    for msg in ordering_problems(reg, value):
        raise ModbusError(msg)

    before = await LINK.read_registers(reg, 1)
    old = before[0]
    if old == value:
        DB.log_write(reg, old, value, old, "без змін (значення вже таке)",
                     source)
        STATE.note(f"запис {reg}={value}: значення вже таке, нічого не змінено")
        return {"ok": True, "reg": reg, "old": old, "readback": old,
                "changed": False, "result": "значення вже таке"}
    try:
        await LINK.write_register(reg, value)
    except ModbusError as exc:
        DB.log_write(reg, old, value, old, f"відмова: {exc}", source)
        STATE.note(f"запис {reg}={value} відхилено: {exc}")
        raise
    await asyncio.sleep(0.3)
    after = await LINK.read_registers(reg, 1)
    readback = after[0]
    ok = readback == value
    result = "ок" if ok else f"зворотне читання дало {readback}"
    DB.log_write(reg, old, value, readback, result, source)
    STATE.note(f"запис {reg}: {old} → {value}, зворотне читання {readback}"
               f" ({result})")
    with STATE.lock:
        STATE.registers[reg] = readback
    return {"ok": ok, "reg": reg, "old": old, "readback": readback,
            "changed": True, "result": result}


async def poll_blocks(blocks):
    values = {}
    for addr, count in blocks:
        try:
            regs = await LINK.read_registers(addr, count)
        except Exception as exc:
            STATE.error_count += 1
            STATE.last_error = f"{time.strftime('%H:%M:%S')} {exc}"
            STATE.note(f"помилка опитування: {exc}")
            await asyncio.sleep(1)
            continue
        for i, v in enumerate(regs):
            values[addr + i] = v
        await asyncio.sleep(INTER_FRAME_DELAY)
    return values


POLL = {"fast": FAST_INTERVAL, "slow": SLOW_INTERVAL}
POLL_LIMITS = {"fast": (2, 600), "slow": (30, 86400)}


def load_poll_config():
    for key in POLL:
        stored = DB.config_get("poll_" + key)
        if stored is None:
            continue
        try:
            POLL[key] = clamp_poll(key, int(stored))
        except ValueError:
            pass


def clamp_poll(key, value):
    lo, hi = POLL_LIMITS[key]
    return max(lo, min(int(value), hi))


async def poller():
    last_slow = 0
    last_prune = 0
    while True:
        await LINK.ready.wait()
        try:
            values = await poll_blocks(FAST_BLOCKS)
            if time.time() - last_slow > POLL["slow"]:
                values.update(await poll_blocks(SLOW_BLOCKS))
                last_slow = time.time()
            if values:
                STATE.update(values)
                DB.store(values)
                try:
                    ENERGY.integrate(values)
                except Exception as exc:
                    STATE.note(f"лічильники енергії: {exc}")
                note_cutoff(values)
                await charge_limit_tick()
            if time.time() - last_prune > 3600:
                DB.prune()
                last_prune = time.time()
        except Exception as exc:
            STATE.note(f"цикл опитування впав: {exc}")
        await asyncio.sleep(POLL["fast"])


async def on_connect(reader, writer):
    peer = writer.get_extra_info("peername")
    STATE.note(f"донгл підключився: {peer}")
    if LINK.writer is not None:
        try:
            LINK.writer.close()
        except Exception:
            pass
    LINK.attach(reader, writer)
    with STATE.lock:
        STATE.peer = f"{peer[0]}:{peer[1]}"
        STATE.connected_since = time.time()
    hb = asyncio.create_task(LINK.heartbeat())
    try:
        await LINK.pump()
    except Exception as exc:
        STATE.note(f"з'єднання впало: {exc}")
    finally:
        hb.cancel()
        LINK.detach()
        with STATE.lock:
            STATE.peer = None
            STATE.connected_since = None
        STATE.note("донгл відключився")
        try:
            writer.close()
        except Exception:
            pass


LOOP = None


def decode(registers):
    out = []
    for reg, value in sorted(registers.items()):
        meta = REGISTERS.get(reg)
        raw = value
        if reg in SIGNED_REGS and value > 0x7FFF:
            value -= 0x10000
        if meta:
            label, scale, unit, group = meta
            scaled = round(value * scale, 2) if scale != 1 else value
        else:
            label, unit, group, scaled = f"рег. {reg}", "", "unknown", value
        out.append({"reg": reg, "label": label, "value": scaled,
                    "unit": unit, "group": group, "raw": raw})
    return out


def settings_view(registers):
    out = []
    for reg, spec in sorted(WRITABLE.items()):
        raw = registers.get(reg)
        out.append({
            "reg": reg,
            "label": spec["label"],
            "scale": spec["scale"],
            "unit": spec["unit"],
            "min": spec["min"],
            "max": spec["max"],
            "confirmed": spec["confirmed"],
            "group": spec["group"],
            "order": SETTINGS_ORDER.get(reg, 999),
            "hint": spec.get("hint", ""),
            "options": spec.get("options"),
            "raw": raw,
            "value": (round(raw * spec["scale"], 2)
                      if raw is not None and spec["scale"] != 1 else raw),
        })
    return out


def ascii_block(registers, span):
    chars = []
    for reg in span:
        v = registers.get(reg)
        if not v:
            continue
        chars.append(chr(v >> 8))
        chars.append(chr(v & 0xFF))
    return "".join(c for c in chars if c.isprintable()).strip()


def serial_number(registers):
    return ascii_block(registers, SERIAL_RANGE)


WARN_BITS = {
    0: "Мережі на вході немає — дім живиться від батареї",
    1: "Перемикання джерела живлення",
    8: "Низька напруга батареї",
    19: "Збій зв'язку з BMS літієвої батареї (профіль Li без кабелю BMS)",
}

# States, not problems: these describe what the inverter is doing, so they are
# shown plainly instead of as an alarm.
INFO_WARN_BITS = {0, 1}


# Bit 6 is on in every reading since 2026-09-15, in every mode, and the LCD
# never shows it — the inverter does not treat it as an operator warning.
SILENT_WARN_BITS = {6}


def warning_bits(registers):
    """Set warning bit numbers, newest naming where known."""
    word = (registers.get(108, 0) << 16) | registers.get(109, 0)
    out = []
    for bit in range(32):
        if word >> bit & 1:
            out.append({"bit": bit, "name": WARN_BITS.get(bit, ""),
                        "silent": bit in SILENT_WARN_BITS,
                        "info": bit in INFO_WARN_BITS})
    return out

def summary(registers):
    def val(reg, scale=1):
        v = registers.get(reg)
        if v is None:
            return None
        if reg in SIGNED_REGS and v > 0x7FFF:
            v -= 0x10000
        return round(v * scale, 2) if scale != 1 else v

    mode = registers.get(201)
    mode_text = None
    if mode is not None:
        mode_text = WORK_MODE.get(mode, f"невідомо ({mode})")
    batt_v = val(215, 0.1)
    batt_i = val(232, 0.1)
    batt_p = None
    if batt_v is not None and batt_i is not None:
        batt_p = round(batt_v * batt_i)
    return {
        "mode": mode_text,
        "fault": (registers.get(100, 0) << 16) | registers.get(101, 0),
        "warning": (registers.get(108, 0) << 16) | registers.get(109, 0),
        "warning_bits": warning_bits(registers),
        "serial": serial_number(registers),
        "firmware": ascii_block(registers, FIRMWARE_RANGE),
        "grid_v": val(202, 0.1),
        "grid_f": val(203, 0.01),
        "grid_p": val(204),
        "inv_v": val(205, 0.1),
        "inv_i": val(206, 0.1),
        "inv_f": val(207, 0.01),
        "inv_p": val(208),
        "out_v": val(210, 0.1),
        "out_i": val(211, 0.1),
        "out_f": val(212, 0.01),
        "out_p": val(213),
        "out_va": val(214),
        "pv_p": val(223),
        "pv_v": val(219, 0.1),
        "batt_v": batt_v,
        "batt_p": batt_p,
        "batt_i": batt_i,
        "soc": val(229),
        "charge_limit": charge_limit_view(registers),
        "load_pct": val(242),
        "temps": [val(226), val(227), val(228)],
    }


                                                                            # noqa
# ---------------------------------------------------------------------------
# Derived metrics.
#
# The inverter's own SOC is voltage-based, which is close to meaningless on
# LiFePO4: measured over 1.8 h it dropped 17 points while only ~7 % of the bank
# had actually been drawn. So everything that needs a state of charge uses our
# own coulomb counter instead, integrated from the battery current at poll rate.
# ---------------------------------------------------------------------------

BATTERY_AH = float(os.environ.get("BATTERY_AH", "100"))
BATTERY_V_NOM = float(os.environ.get("BATTERY_V_NOM", "25.6"))
TARIFF = float(os.environ.get("TARIFF_UAH_KWH", "4.32"))
RATED_W_FALLBACK = 4200.0
MAX_DT = 60.0            # ignore gaps larger than this when integrating
FULL_TAIL_C = 0.02       # charge current below 0.02C at float => battery full

# register -> short name, for the windowed statistics
FIELDS = {"bv": 215, "bi": 232, "load": 213, "va": 214, "gv": 202, "gp": 204,
          "pv": 302, "mode": 201, "t1": 226, "t2": 227, "t3": 228, "soc": 229,
          "warn": 108}
SIGNED_FIELDS = {"bi", "load", "gp", "pv"}


def _signed(v):
    return v - 0x10000 if v is not None and v > 0x7FFF else v


class Energy:
    """Lifetime counters, integrated once per poll cycle."""

    COLS = ("last_ts", "ah_net", "ah_dis", "ah_chg", "wh_load", "wh_dis",
            "wh_chg", "wh_grid", "wh_pv", "wh_idle", "full_ts", "ah_since_full",
            "anchor_soc", "anchor_ts", "cycles")

    def __init__(self, db):
        self.db = db
        with db.lock, db.conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS energy ("
                      "id INTEGER PRIMARY KEY CHECK(id=1), " +
                      ", ".join(f"{k} REAL" for k in self.COLS) + ")")
            c.execute("INSERT OR IGNORE INTO energy(id) VALUES (1)")

    def get(self):
        with self.db.lock, self.db.conn() as c:
            row = c.execute("SELECT " + ", ".join(self.COLS) +
                            " FROM energy WHERE id=1").fetchone()
        return {k: (row[i] if row[i] is not None else 0.0)
                for i, k in enumerate(self.COLS)}

    def put(self, st):
        with self.db.lock, self.db.conn() as c:
            c.execute("UPDATE energy SET " +
                      ", ".join(f"{k}=?" for k in self.COLS) + " WHERE id=1",
                      [st.get(k, 0.0) for k in self.COLS])

    def integrate(self, values):
        bv = values.get(215)
        bi = _signed(values.get(232))
        if bv is None or bi is None:
            return
        bv *= 0.1
        bi *= 0.1
        load = _signed(values.get(213)) or 0
        grid = _signed(values.get(204)) or 0
        pv = _signed(values.get(302)) or 0
        bp = bv * bi

        st = self.get()
        now = time.time()
        dt = 0.0 if not st["last_ts"] else min(now - st["last_ts"], MAX_DT)
        st["last_ts"] = now
        if dt <= 0:
            self.put(st)
            return
        h = dt / 3600.0

        st["ah_net"] += bi * h
        if bi < 0:
            st["ah_dis"] += -bi * h
            st["wh_dis"] += -bp * h
            st["ah_since_full"] += -bi * h
        else:
            st["ah_chg"] += bi * h
            st["wh_chg"] += bp * h
            st["ah_since_full"] = max(0.0, st["ah_since_full"] - bi * h)
        st["wh_load"] += max(load, 0) * h
        st["wh_grid"] += max(grid, 0) * h
        st["wh_pv"] += max(pv, 0) * h
        if abs(load) <= 1:
            st["wh_idle"] += abs(bp) * h
        st["cycles"] = st["ah_dis"] / BATTERY_AH if BATTERY_AH else 0.0

        # Full-charge detection: absorbing at (or above) the float setpoint with
        # only a trickle of current left. That is the only reliable place to
        # re-anchor a coulomb counter without a shunt.
        float_v = STATE.registers.get(325)
        if float_v and bi > 0 and bi < FULL_TAIL_C * BATTERY_AH \
                and bv >= float_v * 0.1 - 0.3:
            st["full_ts"] = now
            st["ah_since_full"] = 0.0
            st["anchor_soc"] = 100.0
            st["anchor_ts"] = now
            st["ah_net"] = 0.0

        if not st["anchor_ts"]:
            # Nothing to calibrate against yet: seed from the inverter's own
            # estimate and flag it downstream as uncalibrated.
            soc = values.get(229)
            if soc is not None:
                st["anchor_soc"] = float(soc)
                st["anchor_ts"] = now
                st["ah_net"] = 0.0
        self.put(st)

    def soc(self):
        st = self.get()
        if not st["anchor_ts"] or not BATTERY_AH:
            return None, st
        soc = st["anchor_soc"] + st["ah_net"] / BATTERY_AH * 100.0
        return max(0.0, min(100.0, soc)), st


ENERGY = None  # set once Db exists; see bottom of this section


def _rows(minutes):
    since = int(time.time()) - int(minutes * 60)
    cols = ", ".join(f"json_extract(data,'$.\"{r}\"')" for r in FIELDS.values())
    with DB.lock, DB.conn() as c:
        raw = c.execute(f"SELECT ts, {cols} FROM samples WHERE ts>=? "
                        "ORDER BY ts", (since,)).fetchall()
    keys = list(FIELDS)
    out = []
    for row in raw:
        d = {"ts": row[0]}
        for i, k in enumerate(keys):
            v = row[i + 1]
            d[k] = _signed(v) if k in SIGNED_FIELDS else v
        out.append(d)
    return out


def _pct(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    k = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[k]


def _fmt(v, nd=1):
    return None if v is None else round(v, nd)


def analytics(minutes):
    rows = _rows(minutes)
    regs = dict(STATE.registers)
    rated = float(regs.get(345) or RATED_W_FALLBACK)
    cutoff_soc = regs.get(344)
    cap_wh = BATTERY_AH * BATTERY_V_NOM

    # ---- derive per-sample series -------------------------------------------
    seq = []
    for r in rows:
        if r["bv"] is None or r["bi"] is None:
            continue
        bv = r["bv"] * 0.1
        bi = r["bi"] * 0.1
        seq.append({"ts": r["ts"], "bv": bv, "bi": bi, "bp": bv * bi,
                    "load": r["load"], "va": r["va"],
                    "gv": (r["gv"] or 0) * 0.1, "gp": r["gp"],
                    "pv": r["pv"], "mode": r["mode"], "soc": r["soc"],
                    "t": [r["t1"], r["t2"], r["t3"]]})

    out = {"minutes": minutes, "samples": len(seq),
           "capacity_ah": BATTERY_AH, "capacity_wh": cap_wh,
           "rated_w": rated, "tariff": TARIFF}
    if not seq:
        out["empty"] = True
        return out

    span_h = (seq[-1]["ts"] - seq[0]["ts"]) / 3600.0 or None

    # ---- energy over the window ---------------------------------------------
    wh = {"load": 0.0, "dis": 0.0, "chg": 0.0, "grid": 0.0, "pv": 0.0}
    for a, b in zip(seq, seq[1:]):
        dt = min(b["ts"] - a["ts"], MAX_DT) / 3600.0
        if dt <= 0:
            continue
        wh["load"] += max(a["load"] or 0, 0) * dt
        wh["grid"] += max(a["gp"] or 0, 0) * dt
        wh["pv"] += max(a["pv"] or 0, 0) * dt
        if a["bp"] < 0:
            wh["dis"] += -a["bp"] * dt
        else:
            wh["chg"] += a["bp"] * dt
    out["energy_wh"] = {k: _fmt(v) for k, v in wh.items()}

    # ---- efficiency ---------------------------------------------------------
    idle = [abs(s["bp"]) for s in seq if (s["load"] or 0) <= 1 and s["bp"] < 0]
    busy = [s for s in seq if (s["load"] or 0) > 50 and s["bp"] < 0]
    eff = None
    if busy:
        eff = sum(s["load"] for s in busy) / sum(-s["bp"] for s in busy) * 100
    out["efficiency"] = {
        "inverter_pct": _fmt(eff),
        "idle_w": _fmt(sum(idle) / len(idle)) if idle else None,
        "idle_samples": len(idle),
        "idle_wh_day": _fmt(sum(idle) / len(idle) * 24) if idle else None,
        "overhead_pct": _fmt((1 - wh["load"] / wh["dis"]) * 100) if wh["dis"] > 1 else None,
        "roundtrip_pct": _fmt(wh["dis"] / wh["chg"] * 100) if wh["chg"] > 1 else None,
    }

    # ---- coulomb counter / autonomy -----------------------------------------
    soc, est = ENERGY.soc()
    last = seq[-1]
    reserve = (soc - (cutoff_soc or 0)) / 100.0 * cap_wh if soc is not None else None

    def hours(power_w):
        if not reserve or not power_w or power_w <= 0:
            return None
        return reserve / power_w

    def ema(minutes_back):
        cut = last["ts"] - minutes_back * 60
        vals = [-s["bp"] for s in seq if s["ts"] >= cut and s["bp"] < 0]
        return sum(vals) / len(vals) if vals else None

    draw_now = -last["bp"] if last["bp"] < 0 else 0
    idle_w = out["efficiency"]["idle_w"] or 0
    eff_frac = (eff or 85) / 100.0
    out["autonomy"] = {
        "soc": _fmt(soc),
        "soc_inverter": last["soc"],
        "calibrated": bool(est.get("full_ts")),
        "anchor_ts": est.get("anchor_ts"),
        "cutoff_soc": cutoff_soc,
        "reserve_wh": _fmt(reserve),
        "draw_now_w": _fmt(draw_now),
        "h_now": _fmt(hours(draw_now), 2),
        "h_15m": _fmt(hours(ema(15)), 2),
        "h_60m": _fmt(hours(ema(60)), 2),
        "scenarios": [{"load_w": p,
                       "battery_w": _fmt(p / eff_frac + idle_w),
                       "hours": _fmt(hours(p / eff_frac + idle_w), 2)}
                      for p in (0, 50, 100, 200, 500, 1000)],
        "ah_since_full": _fmt(est.get("ah_since_full"), 2),
        "cycles": _fmt(est.get("cycles"), 2),
        "life_wh": {"load": _fmt(est.get("wh_load")), "dis": _fmt(est.get("wh_dis")),
                    "chg": _fmt(est.get("wh_chg")), "grid": _fmt(est.get("wh_grid")),
                    "pv": _fmt(est.get("wh_pv")), "idle": _fmt(est.get("wh_idle"))},
    }
    charging = last["bp"] > 5
    if charging and soc is not None:
        need_ah = (100 - soc) / 100.0 * BATTERY_AH
        out["autonomy"]["h_to_full"] = _fmt(need_ah / last["bi"], 2) if last["bi"] > 0 else None

    # ---- battery health -----------------------------------------------------
    steps = []
    for a, b in zip(seq, seq[1:]):
        dt = b["ts"] - a["ts"]
        di = b["bi"] - a["bi"]
        if 0 < dt <= 30 and abs(di) >= 2.0:
            r = (b["bv"] - a["bv"]) / di
            if 0 < r < 0.5:            # 0..500 mOhm, anything else is noise
                steps.append(r)
    rest = [s for s in seq if abs(s["bi"]) < 0.5]
    v_at = lambda lo, hi: [s["bv"] for s in seq if lo <= -s["bi"] < hi]
    light, heavy = v_at(0, 2), v_at(8, 100)
    out["health"] = {
        "resistance_mohm": _fmt(sorted(steps)[len(steps) // 2] * 1000) if steps else None,
        "resistance_samples": len(steps),
        "ocv_v": _fmt(rest[-1]["bv"], 2) if rest else None,
        "ocv_ts": rest[-1]["ts"] if rest else None,
        "sag_v": _fmt(sum(light) / len(light) - sum(heavy) / len(heavy), 2)
                 if light and heavy else None,
        "c_rate_max": _fmt(max(abs(s["bi"]) for s in seq) / BATTERY_AH, 2),
        "charge_c_max": _fmt(max([s["bi"] for s in seq] + [0]) / BATTERY_AH, 2),
        "dod_pct": _fmt(est.get("ah_since_full") / BATTERY_AH * 100) if BATTERY_AH else None,
        "measured_ah": None,   # needs a full charge -> discharge -> full cycle
    }

    # ---- grid ---------------------------------------------------------------
    up, outages, cur = 0.0, [], None
    hour_up = [[0.0, 0.0] for _ in range(24)]
    for a, b in zip(seq, seq[1:]):
        dt = min(b["ts"] - a["ts"], MAX_DT)
        if dt <= 0:
            continue
        present = (a["gv"] or 0) > 50
        hh = time.localtime(a["ts"]).tm_hour
        hour_up[hh][1] += dt
        if present:
            up += dt
            hour_up[hh][0] += dt
            if cur is not None:
                outages.append(a["ts"] - cur)
                cur = None
        elif cur is None:
            cur = a["ts"]
    total = seq[-1]["ts"] - seq[0]["ts"] or 1
    ongoing = (seq[-1]["ts"] - cur) if cur is not None else None
    out["grid"] = {
        "availability_pct": _fmt(up / total * 100),
        "outages": len(outages) + (1 if cur is not None else 0),
        "mean_outage_h": _fmt(sum(outages) / len(outages) / 3600, 2) if outages else None,
        "max_outage_h": _fmt(max(outages) / 3600, 2) if outages else None,
        "ongoing_outage_h": _fmt(ongoing / 3600, 2) if ongoing else None,
        "present": (seq[-1]["gv"] or 0) > 50,
        "by_hour": [_fmt(u / t * 100) if t else None for u, t in hour_up],
    }

    # ---- load ---------------------------------------------------------------
    loads = [s["load"] for s in seq if s["load"] is not None]
    vas = [(s["load"], s["va"]) for s in seq
           if s["load"] and s["va"] and s["va"] > 0]
    over = sum(min(b["ts"] - a["ts"], MAX_DT) for a, b in zip(seq, seq[1:])
               if (a["load"] or 0) > 0.8 * rated)
    buckets = [0] * 8
    edges = [0, 25, 50, 100, 200, 400, 800, 1600]
    for v in loads:
        for i in range(7, -1, -1):
            if v >= edges[i]:
                buckets[i] += 1
                break
    out["load"] = {
        "min": min(loads) if loads else None,
        "mean": _fmt(sum(loads) / len(loads)) if loads else None,
        "max": max(loads) if loads else None,
        "p95": _pct(loads, 0.95),
        "base": _pct(loads, 0.05),
        "pf": _fmt(sum(a for a, _ in vas) / sum(b for _, b in vas), 2) if vas else None,
        "headroom_w": _fmt(rated - (_pct(loads, 0.95) or 0)),
        "over80_h": _fmt(over / 3600, 2),
        "hist": [{"from": edges[i], "n": buckets[i]} for i in range(8)],
    }

    # ---- temperature --------------------------------------------------------
    temps = []
    for i in range(3):
        vals = [s["t"][i] for s in seq if s["t"][i] is not None]
        rise = None
        if len(vals) > 2 and span_h:
            rise = (vals[-1] - vals[0]) / span_h
        temps.append({"min": min(vals) if vals else None,
                      "max": max(vals) if vals else None,
                      "mean": _fmt(sum(vals) / len(vals)) if vals else None,
                      "rise_per_h": _fmt(rise, 2)})
    out["temps"] = temps

    # ---- faults -------------------------------------------------------------
    fault_time = sum(min(b["ts"] - a["ts"], MAX_DT) for a, b in zip(seq, seq[1:])
                     if a["mode"] == 6)
    modes = {}
    for a, b in zip(seq, seq[1:]):
        dt = min(b["ts"] - a["ts"], MAX_DT)
        if dt > 0:
            modes[a["mode"]] = modes.get(a["mode"], 0) + dt
    warn_flips = 0
    prev_w = None
    for r in rows:
        w = r.get("warn")
        if w is not None and w != prev_w:
            if prev_w is not None:
                warn_flips += 1
            prev_w = w
    accounted = sum(modes.values())
    share = {str(k): _fmt(v / total * 100) for k, v in modes.items()}
    if total - accounted > 60:
        share["nodata"] = _fmt((total - accounted) / total * 100)
    out["faults"] = {
        "fault_h": _fmt(fault_time / 3600, 2),
        "warn_hi": regs.get(108, 0),
        "warn_lo": regs.get(109, 0),
        "warn_flips": warn_flips,
        "mode_share": share,
    }

    # ---- money --------------------------------------------------------------
    out["money"] = {
        "grid_uah": _fmt(wh["grid"] / 1000 * TARIFF, 2),
        "avoided_uah": _fmt(max(wh["load"] - wh["grid"], 0) / 1000 * TARIFF, 2),
        "idle_uah_day": _fmt((out["efficiency"]["idle_wh_day"] or 0) / 1000 * TARIFF, 2),
    }
    return out


ENERGY = Energy(DB)


# ---------------------------------------------------------------------------
# Generator safeguard. When the bank drops below CHARGE_LIMIT_SOC (coulomb
# counter, not the inverter's voltage-based SOC) the grid charge current 333 is
# cut to 15 A. The value lives in the inverter itself, so if the bank is then
# run flat and a generator brings the inverter back, it starts at 15 A instead
# of 50 A even with the bridge out of reach. The previous value comes back after
# the next detected full charge, unless 333 was changed by hand meanwhile.
# ---------------------------------------------------------------------------

CHARGE_LIMIT_REG = 333
CHARGE_LIMIT_RETRY = 60          # s to wait after a failed write
CL_FRESH_EVERY = 300             # s between fresh reads of 333 while armed and low
_charge_limit_next_try = 0.0
_charge_limit_fails = 0
_cl_fresh_ts = 0.0

# Editable on the settings tab, persisted as cl_<key> in the config table.
CL = {"enabled": 1, "soc": 50, "amps": 15.0}
CL_LIMITS = {"soc": (5, 95), "amps": (1.0, 50.0)}


def parse_cl(key, value):
    if key == "enabled":
        if value not in (0, 1, True, False):
            raise ValueError("увімкнення: 0 або 1")
        return int(bool(value))
    lo, hi = CL_LIMITS[key]
    v = round(float(value), 1) if key == "amps" else int(float(value))
    if not lo <= v <= hi:
        name = "поріг" if key == "soc" else "струм"
        raise ValueError(f"{name}: дозволено {lo}…{hi}")
    return v


def load_cl_config():
    for key in CL:
        stored = DB.config_get("cl_" + key)
        if stored is None:
            continue
        try:
            CL[key] = parse_cl(key, json.loads(stored))
        except ValueError:
            pass


def charge_limit_action(soc, latch, full_ts, current, cfg=CL):
    """'limit', 'restore' or None.

    latch: None, or {"since", "restore", "limit", "soc"} plus "pending" until
    the inverter has been seen holding the limit."""
    if latch is None:
        if not cfg["enabled"] or soc is None or current is None:
            return None
        return ("limit" if soc < cfg["soc"] and current > round(cfg["amps"] * 10)
                else None)
    if latch.get("pending"):
        if not cfg["enabled"] or (full_ts and full_ts > latch["since"]):
            return "restore"     # give up: cleared, written back only if it landed
        return "limit"           # finish the write, or confirm that it landed
    # Release still works when disabled, so a latched limit never gets stuck.
    return "restore" if full_ts and full_ts > latch["since"] else None


def charge_limit_state():
    raw = DB.config_get("charge_limit")
    return json.loads(raw) if raw else None


def charge_limit_view(registers):
    latch = charge_limit_state()
    if not latch:
        return None
    cur = registers.get(CHARGE_LIMIT_REG)
    pending = bool(latch.get("pending"))
    return {"amps": None if cur is None else round(cur * 0.1, 1),
            "restore": round(latch["restore"] * 0.1, 1),
            "soc": latch.get("soc", 50), "since": latch["since"],
            "pending": pending,
            "manual": (not pending and cur is not None
                       and cur != latch.get("limit", 150))}


async def charge_limit_tick():
    global _charge_limit_next_try, _charge_limit_fails, _cl_fresh_ts
    now = time.time()
    if now < _charge_limit_next_try:
        return
    try:
        soc, st = ENERGY.soc()
        latch = charge_limit_state()
        current = STATE.registers.get(CHARGE_LIMIT_REG)
        action = charge_limit_action(soc, latch, st["full_ts"], current)
        low = (latch is None and CL["enabled"] and soc is not None
               and soc < CL["soc"])
        if action or (low and now - _cl_fresh_ts > CL_FRESH_EVERY):
            # 333 sits in the slow poll (up to an hour): never act on a stale
            # copy, and never stay silent because of one either.
            current = (await LINK.read_registers(CHARGE_LIMIT_REG, 1))[0]
            _cl_fresh_ts = now
            with STATE.lock:
                STATE.registers[CHARGE_LIMIT_REG] = current
            action = charge_limit_action(soc, latch, st["full_ts"], current)
        if action == "limit":
            if latch is None:
                # Saved before writing: if the write lands but its answer is
                # lost, the value to come back to must not be lost with it.
                latch = {"since": now, "restore": current,
                         "limit": round(CL["amps"] * 10), "soc": CL["soc"],
                         "pending": 1}
                DB.config_set("charge_limit", json.dumps(latch))
            if current > latch["limit"]:
                res = await guarded_write(CHARGE_LIMIT_REG, latch["limit"], False,
                                          f"авто: SOC нижче {latch['soc']} %")
                current = res["readback"]
                if current != latch["limit"] and current < latch["restore"]:
                    # Rounded or clamped by the inverter: keep what it holds
                    # rather than rewrite its EEPROM every minute.
                    STATE.note(f"запобіжник: інвертор прийняв {current / 10:g} А "
                               f"замість {latch['limit'] / 10:g} А")
                    latch["limit"] = current
            if current > latch["limit"]:
                raise ModbusError(f"обмеження не записалось, у 333 зараз {current}")
            # current <= limit: written, or lowered by hand — never raise it.
            del latch["pending"]
            DB.config_set("charge_limit", json.dumps(latch))
            STATE.note(f"запобіжник: струм заряду від мережі "
                       f"{latch['restore'] / 10:g} → {current / 10:g} А")
        elif action == "restore":
            if current == latch.get("limit", 150):
                res = await guarded_write(CHARGE_LIMIT_REG, latch["restore"],
                                          False, "авто: повний заряд")
                if res["readback"] != latch["restore"]:
                    raise ModbusError(
                        f"повернення не записалось, у 333 зараз {res['readback']}")
            DB.config_set("charge_limit", "")
            STATE.note("запобіжник знято" if latch.get("pending")
                       else "запобіжник знято: банка повністю заряджена")
        _charge_limit_fails = 0
    except Exception as exc:
        _charge_limit_fails += 1
        _charge_limit_next_try = time.time() + min(
            CHARGE_LIMIT_RETRY * 2 ** (_charge_limit_fails - 1), 3600)
        STATE.note(f"запобіжник заряду: {exc}")

# ---------------------------------------------------------------------------
# Outage schedule. Any external job (cron script, agent, etc.) drops outages.json
# next to the database (format in docs/outages.md); the status tab shows it.
# The file comes from outside, so every field is checked and capped.
# ---------------------------------------------------------------------------

OUTAGES_PATH = os.path.join(os.path.dirname(DB_PATH), "outages.json")
# Optional live refresh from the UI (queue selector + button), see docs/outages.md.
GPV_URL = os.environ.get("GPV_URL", "").strip()
GPV_CONFIG_PATH = os.path.join(os.path.dirname(DB_PATH), "gpv_config.json")
GPV_DEFAULT_QUEUES = tuple(f"{a}.{b}" for a in range(1, 7) for b in (1, 2))
_gpv_lock = threading.Lock()
OUTAGES_MAX_BYTES = 65536
OUTAGES_STALE_H = 36
OUTAGE_TYPES = ("gpv", "planned", "emergency")
KYIV = ZoneInfo(os.environ.get("BRIDGE_TZ", "Europe/Kyiv"))
_outages_cache = (None, None)


def _outage_dt(value):
    """ISO 8601 -> aware datetime; no offset means Kyiv; T24:00 means next midnight."""
    text = str(value).strip()
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[T ]24:00(?::00)?", text)
    if m:
        return datetime.fromisoformat(m.group(1)).replace(tzinfo=KYIV) + timedelta(days=1)
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=KYIV) if dt.tzinfo is None else dt.astimezone(KYIV)


def load_outages():
    """Parsed file, {"error": ...}, or None when no file has been written yet."""
    global _outages_cache
    try:
        st = os.stat(OUTAGES_PATH)
    except FileNotFoundError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    if _outages_cache[0] == key:
        return _outages_cache[1]
    try:
        if st.st_size > OUTAGES_MAX_BYTES:
            raise ValueError(f"файл завеликий ({st.st_size} байт)")
        with open(OUTAGES_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("очікується JSON-об'єкт")
        listed = raw.get("outages") or []
        if not isinstance(listed, list):
            raise ValueError("outages має бути списком")
        items, skipped = [], 0
        for it in listed[:200]:
            try:
                start, end = _outage_dt(it["start"]), _outage_dt(it["end"])
                if not start < end <= start + timedelta(days=7):
                    raise ValueError
            except Exception:
                skipped += 1
                continue
            kind = it.get("type") if it.get("type") in OUTAGE_TYPES else "gpv"
            items.append({"start": start, "end": end, "type": kind,
                          "note": str(it.get("note") or "")[:300]})
        items.sort(key=lambda x: x["start"])
        parsed = {"updated": _outage_dt(raw["updated"]),
                  "queue": str(raw.get("queue") or "")[:40],
                  "address": str(raw.get("address") or "")[:200],
                  "message": str(raw.get("message") or "")[:1000],
                  "items": items, "skipped": skipped + max(0, len(listed) - 200)}
    except Exception as exc:
        parsed = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    _outages_cache = (key, parsed)
    return parsed


def outages_view(now=None):
    data = load_outages()
    if data is None:
        return {"present": False, "battery": battery_runtime()}
    if "error" in data:
        return {"present": True, "error": data["error"], "battery": battery_runtime()}
    now = now or datetime.now(KYIV)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def hm(dt, day_start):
        # An outage that runs to midnight reads "…–24:00", as on the VOE site.
        return "24:00" if dt == day_start + timedelta(days=1) else dt.strftime("%H:%M")

    items = []
    for it in data["items"]:
        if it["end"] <= midnight:
            continue
        day = it["start"].replace(hour=0, minute=0, second=0, microsecond=0)
        items.append({"start": it["start"].timestamp(), "end": it["end"].timestamp(),
                      "date": it["start"].strftime("%d.%m"),
                      "start_hm": it["start"].strftime("%H:%M"),
                      "end_hm": hm(it["end"], day), "type": it["type"], "note": it["note"]})
    days = []
    for i, label in enumerate(("Сьогодні", "Завтра")):
        d0 = midnight + timedelta(days=i)
        a, b = d0.timestamp(), (d0 + timedelta(days=1)).timestamp()
        if i == 0 or any(x["start"] < b and x["end"] > a for x in items):
            days.append({"label": label, "date": d0.strftime("%d.%m"),
                         "wd": ("пн", "вт", "ср", "чт", "пт", "сб", "нд")[d0.weekday()],
                         "start": a, "end": b})
    updated = data["updated"]
    return {"present": True, "now": now.timestamp(), "items": items[:40], "days": days,
            "battery": battery_runtime(),
            "queue": data["queue"], "address": data["address"],
            "message": data["message"], "skipped": data["skipped"],
            "updated": updated.strftime("%d.%m %H:%M"),
            "stale": (now - updated) > timedelta(hours=OUTAGES_STALE_H)}


# ---------------------------------------------------------------------------
# Main interface: static files from web/ next to this script, served under /new/.
# Only plain file names with a known extension are served: no sub-folders, no dot files.
# ---------------------------------------------------------------------------

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
WEB_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
             ".js": "text/javascript; charset=utf-8", ".png": "image/png",
             ".ttf": "font/ttf", ".txt": "text/plain; charset=utf-8"}
WEB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


# ---------------------------------------------------------------------------
# Battery runtime for the status tab. Counted down to the SOC at which the bank
# last cut out (the weaker block's BMS opens first), not to 0 %.
# ---------------------------------------------------------------------------

# Until the first BMS cut-out is observed, count down to BATTERY_FLOOR_SOC.
BATT_FLOOR = {"soc": float(os.environ.get("BATTERY_FLOOR_SOC", "20")), "ts": None,
              "src": "типовий поріг (BATTERY_FLOOR_SOC)"}
IDLE_W_FALLBACK = float(os.environ.get("INVERTER_IDLE_W", "37"))  # own draw of the inverter
_floor_prev = {"bv": None, "bi": None}


def load_floor():
    raw = DB.config_get("batt_floor")
    if raw:
        try:
            BATT_FLOOR.update(json.loads(raw))
        except ValueError:
            pass


def note_cutoff(values):
    """Battery voltage collapsing below 20 V while discharging = BMS opened."""
    bv, bi = values.get(215), _signed(values.get(232))
    if bv is None or bi is None:
        return
    prev = dict(_floor_prev)
    _floor_prev.update(bv=bv, bi=bi)
    # 0 is a failed read, not an open BMS (that reads 7-8 V through the inverter)
    if prev["bv"] is None or not (10 <= bv < 200 <= prev["bv"] and prev["bi"] < 0):
        return
    soc, _ = ENERGY.soc()
    if soc is None or not 5 <= soc <= 90:
        return
    BATT_FLOOR.update(soc=round(soc, 1), ts=time.time(),
                      src=time.strftime("%d.%m.%Y %H:%M") + ", розмикання BMS")
    DB.config_set("batt_floor", json.dumps(BATT_FLOOR))
    STATE.note(f"АКБ відключилась при SOC {soc:.1f} % — новий поріг для розрахунку автономії")


def battery_runtime():
    soc, _ = ENERGY.soc()
    loads = [r["load"] for r in _rows(60) if r["load"] is not None]
    if soc is None or not loads:
        return None
    load_w = sum(max(x, 0) for x in loads) / len(loads)
    eff = analytics_cached(1440).get("efficiency") or {}
    batt_w = (load_w / ((eff.get("inverter_pct") or 85) / 100)
              + (eff.get("idle_w") or IDLE_W_FALLBACK))
    wh = max(0.0, soc - BATT_FLOOR["soc"]) / 100 * BATTERY_AH * BATTERY_V_NOM
    return {"soc": round(soc), "floor": BATT_FLOOR["soc"], "floor_src": BATT_FLOOR["src"],
            "load_w": round(load_w), "hours": round(wh / batt_w, 2)}


_ANALYTICS_CACHE = {}


def gpv_status():
    """Queue selector state for the UI: what is configured and what the source offers."""
    cfg = gpv_collect.load_config(GPV_CONFIG_PATH) if gpv_collect else {}
    queues = [str(q)[:10] for q in (cfg.get("queues") or []) if isinstance(q, str)][:200]
    return {"refresh_enabled": bool(GPV_URL and gpv_collect),
            "configured_queue": str(cfg.get("queue") or os.environ.get("GPV_QUEUE", "")).strip()[:10],
            "available_queues": queues or list(GPV_DEFAULT_QUEUES)}


def refresh_outages(queue=None):
    """Fetch GPV_URL now for `queue` (or the configured one), rewrite outages.json, remember the queue."""
    if not (GPV_URL and gpv_collect):
        raise PermissionError("оновлення вимкнене: не задано GPV_URL")
    if queue is not None and not re.fullmatch(r"\d{1,2}\.\d{1,2}", str(queue)):
        raise ValueError(f"некоректна черга: {str(queue)[:20]!r}")
    with _gpv_lock:
        gpv_collect.collect(GPV_URL, OUTAGES_PATH, queue, os.environ.get("GPV_ADDRESS", ""),
                            float(os.environ.get("GPV_MAX_AGE_H", "6")))
    view = outages_view()
    view.update(gpv_status())
    return view


def analytics_cached(minutes, ttl=30):
    hit = _ANALYTICS_CACHE.get(minutes)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    data = analytics(minutes)
    _ANALYTICS_CACHE[minutes] = (time.time(), data)
    return data


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send_json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body, ctype, cache, code=200, headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def serve_web(self, name):
        ext = os.path.splitext(name)[1]
        path = os.path.join(WEB_DIR, name)
        if not (WEB_NAME.fullmatch(name) and ext in WEB_TYPES and os.path.isfile(path)):
            self.send_json({"error": "not found"}, 404)
            return
        with open(path, "rb") as f:
            body = f.read()
        # fonts and the picture never change in place; css, js and html must show edits at once
        self.send_bytes(body, WEB_TYPES[ext],
                        "public, max-age=3600" if ext in (".png", ".ttf") else "no-cache")

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/config":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("очікується JSON-об'єкт")
            except Exception as exc:
                self.send_json({"error": f"некоректний запит: {exc}"}, 400)
                return
            changed = {}
            for key in POLL:
                if key not in payload:
                    continue
                try:
                    value = clamp_poll(key, payload[key])
                except (TypeError, ValueError):
                    self.send_json({"error": f"{key}: потрібне ціле число"}, 400)
                    return
                if value != POLL[key]:
                    POLL[key] = value
                    DB.config_set("poll_" + key, value)
                    changed[key] = value
                    STATE.note(f"період опитування {key} = {value} с")
            cl_in = payload.get("charge_limit") or {}
            try:
                parsed = {k: parse_cl(k, cl_in[k]) for k in CL if k in cl_in}
            except (TypeError, ValueError, OverflowError) as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            for key, value in parsed.items():
                if value != CL[key]:
                    CL[key] = value
                    DB.config_set("cl_" + key, json.dumps(value))
                    changed["cl_" + key] = value
                    STATE.note(f"запобіжник заряду: {key} = {value}")
            self.send_json({"ok": True, "poll": POLL, "charge_limit": CL,
                            "changed": changed})
            return
        if url.path == "/api/outages/refresh":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("очікується JSON-об'єкт")
            except Exception as exc:
                self.send_json({"error": f"некоректний запит: {exc}"}, 400)
                return
            queue = payload.get("queue")
            if queue is not None and not re.fullmatch(r"\d{1,2}\.\d{1,2}", str(queue)):
                self.send_json({"error": f"некоректна черга: {str(queue)[:20]!r}"}, 400)
                return
            try:
                view = refresh_outages(queue)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, 409)
                return
            except Exception as exc:
                self.send_json({"error": f"{type(exc).__name__}: {exc}"[:300]}, 502)
                return
            STATE.note(f"графік відключень оновлено, черга {view.get('queue') or '—'}")
            self.send_json({"ok": True, "outages": view})
            return
        if url.path != "/api/write":
            self.send_json({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            reg = int(payload["reg"])
            value = int(payload["value"])
            force = bool(payload.get("force"))
        except Exception as exc:
            self.send_json({"error": f"некоректний запит: {exc}"}, 400)
            return
        if LOOP is None or LINK.writer is None:
            self.send_json({"error": "донгл не підключений"}, 503)
            return
        source = self.client_address[0]
        fut = asyncio.run_coroutine_threadsafe(
            guarded_write(reg, value, force, source), LOOP)
        try:
            result = fut.result(timeout=REQUEST_TIMEOUT * 3 + 2)
        except ModbusError as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        except Exception as exc:
            self.send_json({"error": str(exc)}, 502)
            return
        self.send_json(result)

    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/":
            self.send_bytes(b"", "text/plain", "no-store", 302, [("Location", "/new/")])
            return
        if url.path == "/new":
            self.send_bytes(b"", "text/plain", "no-store", 301, [("Location", "/new/")])
            return
        if url.path.startswith("/new/"):
            self.serve_web(url.path[5:] or "home.html")
            return
        if url.path == "/api/latest":
            registers, updated = STATE.snapshot()
            with STATE.lock:
                meta = {"peer": STATE.peer,
                        "connected_since": STATE.connected_since,
                        "last_poll": STATE.last_poll,
                        "last_error": STATE.last_error,
                        "poll_count": STATE.poll_count,
                        "error_count": STATE.error_count,
                        "log": STATE.log[-40:]}
            self.send_json({"meta": meta, "summary": summary(registers),
                            "registers": decode(registers),
                            "settings": settings_view(registers),
                            "updated": updated, "now": time.time()})
            return
        if url.path == "/api/outages":
            view = outages_view()
            view.update(gpv_status())
            self.send_json(view)
            return
        if url.path == "/api/config":
            self.send_json({"poll": POLL, "limits": POLL_LIMITS,
                            "retention_days": RETENTION_DAYS,
                            "charge_limit": CL, "charge_limit_limits": CL_LIMITS})
            return
        if url.path == "/api/analytics":
            minutes = int(qs.get("minutes", ["1440"])[0])
            minutes = max(5, min(minutes, 60 * 24 * 31))
            try:
                self.send_json(analytics_cached(minutes))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 500)
            return
        if url.path == "/api/writes":
            self.send_json({"writes": DB.write_log()})
            return
        if url.path == "/api/history":
            minutes = int(qs.get("minutes", ["60"])[0])
            regs = [int(r) for r in
                    qs.get("regs", ["213,215,229,302"])[0].split(",")]
            series = {r: [] for r in regs}
            for ts, data in DB.history(minutes):
                for r in regs:
                    v = data.get(str(r))
                    if v is None:
                        continue
                    if r in SIGNED_REGS and v > 0x7FFF:
                        v -= 0x10000
                    series[r].append([ts, v])
            self.send_json({"series": {str(k): v for k, v in series.items()}})
            return
        if url.path == "/api/diag":
            fn = int(qs.get("fn", ["3"])[0])
            addr = int(qs.get("addr", ["333"])[0])
            count = int(qs.get("count", ["1"])[0])
            if LOOP is None or LINK.writer is None:
                self.send_json({"error": "донгл не підключений"}, 503)
                return
            fut = asyncio.run_coroutine_threadsafe(
                LINK.read_with_function(fn, addr, count), LOOP)
            try:
                self.send_json({"resp": fut.result(timeout=REQUEST_TIMEOUT + 3)})
            except Exception as exc:
                self.send_json({"error": str(exc)}, 502)
            return
        if url.path == "/api/scan":
            start = int(qs.get("start", ["0"])[0])
            count = min(int(qs.get("count", ["16"])[0]), 64)
            if LOOP is None or LINK.writer is None:
                self.send_json({"error": "донгл не підключений"}, 503)
                return
            fut = asyncio.run_coroutine_threadsafe(
                LINK.read_registers(start, count), LOOP)
            try:
                regs = fut.result(timeout=REQUEST_TIMEOUT + 2)
            except Exception as exc:
                self.send_json({"error": str(exc)}, 502)
                return
            self.send_json({"start": start, "count": count, "regs": regs})
            return
        self.send_json({"error": "not found"}, 404)




def http_thread():
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    srv.serve_forever()


async def main():
    global LOOP
    LOOP = asyncio.get_running_loop()
    load_poll_config()
    load_cl_config()
    load_floor()
    threading.Thread(target=http_thread, daemon=True).start()
    STATE.note(f"веб-інтерфейс на :{HTTP_PORT}")
    server = await asyncio.start_server(on_connect, LISTEN_HOST, LISTEN_PORT)
    STATE.note(f"чекаю донгл на {LISTEN_HOST}:{LISTEN_PORT}")
    asyncio.create_task(poller())
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
