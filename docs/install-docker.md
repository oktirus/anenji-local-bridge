# Встановлення через Docker

Підійде будь-який Linux-хост із Docker: Raspberry Pi 3/4/5, міні-ПК, NAS (Synology, Unraid), віртуальна машина. Образ — офіційний `python:3.12-alpine`. Код монтується лише для читання, тому збирати власний образ не потрібно.

## 1. Статична адреса сервера

Логер буде підключатися на конкретну IP-адресу, тож вона не повинна змінюватися. Найпростіше закріпити адресу за MAC сервера в DHCP роутера. Далі в прикладах сервер має адресу `192.168.1.10`.

## 2. Docker

```bash
# Debian / Ubuntu / Raspberry Pi OS
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # потім перезайдіть у сесію
docker compose version          # має бути v2
```

## 3. Розгортання

```bash
git clone <url-цього-репозиторію> anenji-local-bridge
cd anenji-local-bridge
cp .env.example .env
nano .env                       # ємність батареї, тариф, часовий пояс
docker compose up -d
docker compose logs -f
```

Очікуваний журнал:

```
веб-інтерфейс на :8099
чекаю донгл на 0.0.0.0:18899
```

Рядок «донгл підключився» з'явиться після налаштування роутера ([router/README.md](router/README.md)).

## 4. Фаєрвол хоста

Якщо на хості увімкнено `ufw` або `firewalld`, дозвольте вхідні з'єднання з локальної мережі:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 18899 proto tcp
sudo ufw allow from 192.168.1.0/24 to any port 8099 proto tcp
```

> Docker публікує порти в обхід `ufw`. Щоб вебінтерфейс був доступний лише з одного інтерфейсу, прив'яжіть порт до адреси: `"192.168.1.10:8099:8099"` у `docker-compose.yml`.

## 5. Оновлення

```bash
git pull
docker compose restart          # потрібно лише після змін у bridge.py
```

Зміни HTML, CSS і JS діють одразу після перезавантаження сторінки, бо файли читаються з диска при кожному запиті.

## 6. Резервна копія

Усі дані лежать у `./data/`: `anenji.db` і `outages.json`. Найпростіше копіювати теку цілком. Щоб отримати узгоджений знімок бази без зупинки контейнера:

```bash
sqlite3 data/anenji.db ".backup data/anenji-$(date +%F).db"
```

## Видалення

```bash
docker compose down
```

Потім приберіть правила NAT на роутері, і логер повернеться до хмари виробника.
