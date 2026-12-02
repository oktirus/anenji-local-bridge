# Встановлення без Docker (systemd)

Міст — це один файл на стандартній бібліотеці Python. Pip не потрібен, віртуальне оточення теж.

Вимоги: Linux, Python 3.11 або новіший, статична IP-адреса сервера (див. [install-docker.md](install-docker.md), крок 1).

## 1. Код і користувач

```bash
python3 --version                                   # 3.11+
sudo useradd --system --home /opt/anenji-local-bridge --shell /usr/sbin/nologin anenji
sudo git clone <url-цього-репозиторію> /opt/anenji-local-bridge
sudo cp /opt/anenji-local-bridge/.env.example /opt/anenji-local-bridge/.env
sudo nano /opt/anenji-local-bridge/.env
```

Якщо в системі немає бази часових поясів (зрідка трапляється на мінімальних образах), встановіть пакет `tzdata`: `sudo apt install tzdata`.

## 2. Сервіс

```bash
sudo cp /opt/anenji-local-bridge/deploy/systemd/anenji-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now anenji-bridge
journalctl -u anenji-bridge -f
```

Unit-файл запускає міст від непривілейованого користувача `anenji`. Записувати можна лише в `/var/lib/anenji-bridge/`, там лежать база й `outages.json`. Шлях задано в `DB_PATH` усередині unit-файлу.

## Що змінити, щоб усе працювало

Параметри задаються у `/opt/anenji-local-bridge/.env`, його читають обидва сервіси. Після змін: `sudo systemctl restart anenji-bridge`.

| Що | Обов'язково | Примітка |
|---|---|---|
| Статична адреса сервера й логера, правила на роутері | ✅ | [router/README.md](router/README.md) |
| Вхідні TCP `18899` і `8099` з LAN | ✅ | `ufw allow from 192.168.1.0/24 to any port 18899,8099 proto tcp` |
| `BATTERY_AH`, `BATTERY_V_NOM`, `BATTERY_FLOOR_SOC` | рекомендовано | SOC і прогноз автономії |
| `GPV_URL`, `GPV_QUEUE` | для графіка | Вмикають вибір черги й кнопку «Оновити», див. [outages.md](outages.md) |
| Таймер `anenji-gpv.timer` | за бажанням | Автооновлення графіка кожні 30 хв (див. [outages.md](outages.md)) |

Дані лежать у `/var/lib/anenji-bridge/`: база, `outages.json`, `gpv_config.json`. Сервіси працюють від користувача `anenji`. Якщо графік пише ваш власний скрипт від іншого користувача, додайте того користувача в групу `anenji` і дайте групі право запису: `sudo chmod 2775 /var/lib/anenji-bridge`.

## 3. Запуск вручну (для перевірки)

```bash
cd /opt/anenji-local-bridge
DB_PATH=./data/anenji.db python3 -u app/bridge.py
```

## Windows

Міст запуститься і на Windows (`py -3.12 app\bridge.py`), але для зони `Europe/Kyiv` потрібен пакет `pip install tzdata`. Для постійної роботи зручніше Linux або Docker.

## Оновлення

```bash
cd /opt/anenji-local-bridge && sudo git pull && sudo systemctl restart anenji-bridge
```
