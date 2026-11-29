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
