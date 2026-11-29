# Налаштування роутера

Мета — щоб з'єднання логера, яке йде до хмари виробника, потрапляло на ваш сервер із мостом. Сам логер ніяк не змінюється.

```
до:     логер ──TCP 18899──▶ роутер ──▶ інтернет ──▶ хмара
після:  логер ──TCP 18899──▶ роутер ──DNAT──▶ сервер з bridge.py (у вашій мережі)
```

У прикладах нижче:

| Що | Адреса |
|---|---|
| Wi-Fi логер | `192.168.1.20` |
| Сервер із мостом | `192.168.1.10` |
| Домашня мережа | `192.168.1.0/24` |

Підставте свої значення.

---

## Крок 1. Знайдіть логер і закріпіть його адресу

1. Відкрийте в роутері список DHCP-клієнтів. Логер зазвичай видно під іменем на кшталт `ESP_…`, `HF-LPB…` або взагалі без імені. Найпростіше його впізнати так: вимкніть інвертор на хвилину й подивіться, який пристрій зник зі списку.
2. Створіть для його MAC **статичну оренду DHCP** (DHCP reservation / static lease).

   > Це обов'язково. Без цього логер після довгого знеструмлення отримає іншу адресу, і правила NAT перестануть діяти. Логер тоді мовчки повернеться до хмари.

## Крок 2. Переконайтеся, куди він підключається

Логер з'єднується з хмарою за IP-адресою на порти **18899** (керування й опитування) та **38899** (додаткове журналювання). Адреси серверів хмари бувають різні й можуть змінюватися, тому **правила треба прив'язувати до порту, а не до IP хмари**.

Перевірити можна в списку з'єднань роутера (Connections / Conntrack). На Linux-роутері:

```bash
conntrack -L -s 192.168.1.20 | grep -E '18899|38899'
```

## Крок 3. Три правила

Будь-який роутер має виконати три речі:

| # | Правило | Навіщо |
|---|---|---|
| 1 | **DNAT**: від логера, TCP 18899 і 38899 → `192.168.1.10:18899` | Розвернути з'єднання на міст |
| 2 | **SNAT / masquerade (hairpin)**: від логера до `192.168.1.10:18899` | Логер і сервер в одній мережі. Без цього сервер відповідатиме логеру напряму, в обхід роутера, і логер такі пакети відкине |
| 3 | **Блок**: логеру заборонено вихід в інтернет | Щоб він не повернувся до хмари на інший порт чи адресу |

Правило 2 не потрібне, якщо логер і сервер у різних підмережах або VLAN: тоді роутер і так стоїть на шляху відповіді.

## Крок 4. Перевірка

1. Вимкніть і ввімкніть живлення логера (або інвертора), щоб він перепідключився.
2. Протягом 1–2 хвилин у журналі мосту має з'явитися `донгл підключився: ('192.168.1.1', …)`. У режимі з hairpin джерелом буде адреса роутера, і це нормально.
3. `http://192.168.1.10:8099/` показує живі дані, а `curl -s http://192.168.1.10:8099/api/latest` повертає поле `meta.last_poll` зі свіжою міткою часу.

## Відкат

Видаліть три правила, і логер за кілька хвилин повернеться до хмари виробника. Фірмовий застосунок знову побачить пристрій.

---

# Рецепти

Позначки: ✅ — перевірено автором на реальному обладнанні; 📘 — складено за документацією платформи, на живому обладнанні не перевірялося. Якщо рецепт спрацював, напишіть в issue.

- [MikroTik RouterOS 7](#mikrotik-routeros-7) ✅
- [OpenWrt 22.03+ (fw4)](#openwrt-2203-fw4) 📘
- [pfSense / OPNsense](#pfsense--opnsense) 📘
- [Linux-роутер: nftables / iptables](#linux-роутер-nftables--iptables) 📘
- [Asuswrt-Merlin](#asuswrt-merlin) 📘
- [Ubiquiti EdgeRouter (EdgeOS)](#ubiquiti-edgerouter-edgeos) 📘
- [Звичайний домашній роутер без DNAT у локальній мережі](#звичайний-домашній-роутер-без-dnat-у-локальній-мережі)

---

## MikroTik RouterOS 7

✅ Перевірено на реальному обладнанні. Правила прив'язані до списку адрес, тож якщо логер колись отримає нову адресу, достатньо додати її в список.

```routeros
/ip dhcp-server lease make-static [find address=192.168.1.20]

/ip firewall address-list
add list=inverter-logger address=192.168.1.20 comment="inverter-bridge"

/ip firewall nat
add chain=dstnat src-address-list=inverter-logger protocol=tcp dst-port=18899,38899 \
    action=dst-nat to-addresses=192.168.1.10 to-ports=18899 comment="inverter-bridge" place-before=0
add chain=srcnat src-address-list=inverter-logger dst-address=192.168.1.10 protocol=tcp dst-port=18899 \
    action=masquerade comment="inverter-bridge" place-before=0

/ip firewall filter
add chain=forward src-address-list=inverter-logger out-interface-list=WAN action=drop \
    comment="inverter-bridge" place-before=0
```

- `place-before=0` ставить правило на початок списку. Інакше попереднє правило `accept` або `masquerade` спрацює раніше.
- `out-interface-list=WAN` має відповідати назві вашого списку WAN-інтерфейсів. Цей блок не заважає перенаправленню, бо після DNAT пакет іде в локальну мережу, а не у WAN.
- Відкат: `/ip firewall nat remove [find comment="inverter-bridge"]`, `/ip firewall filter remove [find comment="inverter-bridge"]`.

Лічильники правил: `/ip firewall nat print stats where comment="inverter-bridge"`.

## OpenWrt 22.03+ (fw4)

📘 Додайте в `/etc/config/firewall` (або те саме через LuCI: *Network → Firewall → Port Forwards / NAT Rules / Traffic Rules*):

```
config redirect
	option name 'inverter-logger-18899'
	option src 'lan'
	option src_ip '192.168.1.20'
	option src_dport '18899'
	option dest 'lan'
	option dest_ip '192.168.1.10'
	option dest_port '18899'
	option proto 'tcp'
	option target 'DNAT'

config redirect
	option name 'inverter-logger-38899'
	option src 'lan'
	option src_ip '192.168.1.20'
	option src_dport '38899'
	option dest 'lan'
	option dest_ip '192.168.1.10'
	option dest_port '18899'
	option proto 'tcp'
	option target 'DNAT'

config nat
	option name 'inverter-logger-hairpin'
	option src 'lan'
	option src_ip '192.168.1.20'
	option dest_ip '192.168.1.10'
	option dest_port '18899'
	option proto 'tcp'
	option target 'MASQUERADE'

config rule
	option name 'inverter-logger-no-wan'
	option src 'lan'
	option src_ip '192.168.1.20'
	option dest 'wan'
	option target 'REJECT'
```

Статична оренда: *Network → DHCP and DNS → Static Leases*, або так:

```
config host
	option name 'inverter-logger'
	option mac 'AA:BB:CC:DD:EE:FF'
	option ip '192.168.1.20'
```

Застосувати: `service firewall restart`. Перевірити: `nft list ruleset | grep -A3 inverter`.

## pfSense / OPNsense

📘 Через вебінтерфейс:

1. **Статична адреса**: *Services → DHCP Server → LAN → Static Mappings* — MAC логера → `192.168.1.20`.
2. **Alias** (зручно): *Firewall → Aliases* — `INVERTER_LOGGER` = `192.168.1.20`, `INVERTER_PORTS` = `18899, 38899`.
3. **Port Forward**: *Firewall → NAT → Port Forward → Add*:
   - Interface: **LAN**, Protocol: **TCP**
   - Source: `INVERTER_LOGGER`
   - Destination: **any**, Destination port: `INVERTER_PORTS`
   - Redirect target IP: `192.168.1.10`, Redirect target port: `18899`
   - NAT reflection: **Enable (Pure NAT)**. Саме ця опція дає hairpin.
   - Filter rule association: *Add associated filter rule*
4. **Hairpin для pfSense**: *System → Advanced → Firewall & NAT* — увімкніть *Enable automatic outbound NAT for Reflection*.
   В OPNsense це *Firewall → Settings → Advanced → Reflection for port forwards* + *Automatic outbound NAT for Reflection*.
5. **Блок інтернету**: *Firewall → Rules → LAN* — правило **Block**, Source `INVERTER_LOGGER`, Destination **any**. Поставте його **нижче** правила, яке створив Port Forward, і **вище** стандартного «LAN to any».

## Linux-роутер: nftables / iptables

📘 Для роутера на Debian, Ubuntu або VyOS-подібних систем. `lan0` і `wan0` — ваші інтерфейси.

**nftables:**

```nft
table ip inverter_bridge {
  chain prerouting {
    type nat hook prerouting priority dstnat; policy accept;
    ip saddr 192.168.1.20 tcp dport { 18899, 38899 } dnat to 192.168.1.10:18899
  }
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr 192.168.1.20 ip daddr 192.168.1.10 tcp dport 18899 masquerade
  }
  chain forward {
    type filter hook forward priority filter - 1; policy accept;
    ip saddr 192.168.1.20 oifname "wan0" drop
  }
}
```

**iptables:**

```bash
iptables -t nat -I PREROUTING -s 192.168.1.20 -p tcp -m multiport --dports 18899,38899 \
         -j DNAT --to-destination 192.168.1.10:18899
iptables -t nat -I POSTROUTING -s 192.168.1.20 -d 192.168.1.10 -p tcp --dport 18899 -j MASQUERADE
iptables -I FORWARD -s 192.168.1.20 -o wan0 -j DROP
```

Збереження після перезавантаження: `nft list ruleset > /etc/nftables.conf` або `netfilter-persistent save`.

## Asuswrt-Merlin

📘 Стокова прошивка ASUS не вміє перенаправляти з'єднання всередині локальної мережі, а Merlin уміє через користувацькі скрипти.

1. *Administration → System → Enable JFFS custom scripts and configs* = **Yes**.
2. Статична адреса: *LAN → DHCP Server → Manually Assigned IP*.
3. Створіть `/jffs/scripts/nat-start` (через SSH):

```sh
#!/bin/sh
iptables -t nat -I PREROUTING -s 192.168.1.20 -p tcp -m multiport --dports 18899,38899 \
         -j DNAT --to-destination 192.168.1.10:18899
iptables -t nat -I POSTROUTING -s 192.168.1.20 -d 192.168.1.10 -p tcp --dport 18899 -j MASQUERADE
```

4. Створіть `/jffs/scripts/firewall-start`:

```sh
#!/bin/sh
iptables -I FORWARD -s 192.168.1.20 -o $(nvram get wan0_ifname) -j DROP
```

5. `chmod +x /jffs/scripts/nat-start /jffs/scripts/firewall-start`, потім перезавантажте роутер.

## Ubiquiti EdgeRouter (EdgeOS)

📘 `switch0` — інтерфейс LAN, `eth0` — WAN.

```
configure
set service nat rule 10 description inverter-bridge-dnat
set service nat rule 10 type destination
set service nat rule 10 inbound-interface switch0
set service nat rule 10 protocol tcp
set service nat rule 10 source address 192.168.1.20
set service nat rule 10 destination port 18899,38899
set service nat rule 10 inside-address address 192.168.1.10
set service nat rule 10 inside-address port 18899

set service nat rule 5010 description inverter-bridge-hairpin
set service nat rule 5010 type masquerade
set service nat rule 5010 outbound-interface switch0
set service nat rule 5010 protocol tcp
set service nat rule 5010 source address 192.168.1.20
set service nat rule 5010 destination address 192.168.1.10
set service nat rule 5010 destination port 18899

set firewall name LAN_IN rule 10 description inverter-no-wan
set firewall name LAN_IN rule 10 action drop
set firewall name LAN_IN rule 10 source address 192.168.1.20
set firewall name LAN_IN rule 10 destination address '!192.168.1.0/24'
set interfaces switch0 firewall in name LAN_IN
commit ; save
```

> Якщо на `switch0` вже є набір правил для вхідного трафіку, додайте правило 10 у нього, а не створюйте `LAN_IN`. Інакше рядок `set interfaces … firewall in` замінить ваш наявний набір.

## Звичайний домашній роутер без DNAT у локальній мережі

Більшість стокових прошивок (TP-Link, Tenda, Xiaomi, ZTE від провайдера тощо) уміють перенаправляти порти лише **з інтернету всередину**, а не між пристроями однієї мережі. Ось варіанти від найпростішого.

### Варіант A. Окремий маленький роутер на OpenWrt для логера (найнадійніше)

Купіть дешевий роутер з підтримкою OpenWrt (наприклад, GL.iNet) і під'єднайте його WAN-портом до домашньої мережі. Логер налаштуйте на Wi-Fi цього роутера: зробіть скидання логера й пройдіть налаштування у фірмовому застосунку, вказавши нову мережу. Далі застосуйте [рецепт OpenWrt](#openwrt-2203-fw4) на маленькому роутері: `src` — його LAN, `dest_ip` — адреса сервера в основній мережі. Hairpin тут не потрібен, бо логер і сервер у різних мережах.

### Варіант B. Сервер із мостом як шлюз лише для логера

Якщо роутер дозволяє вимкнути вбудований DHCP або видавати шлюз окремому клієнту, нехай сервер стане шлюзом для логера й сам перехопить з'єднання. На сервері (Linux):

```bash
# 1. Пересилання пакетів
sudo sysctl -w net.ipv4.ip_forward=1
echo 'net.ipv4.ip_forward=1' | sudo tee /etc/sysctl.d/90-inverter.conf

# 2. Перехоплення на себе й заборона логеру виходити в інтернет
sudo iptables -t nat -I PREROUTING -s 192.168.1.20 -p tcp -m multiport --dports 18899,38899 -j REDIRECT --to-ports 18899
sudo iptables -I FORWARD -s 192.168.1.20 -j DROP
```

Далі логер має отримати `192.168.1.10` як **шлюз за замовчуванням**. З dnsmasq на сервері це робиться тегом, і лише для цього MAC:

```
# /etc/dnsmasq.d/inverter.conf — ЛИШЕ якщо dnsmasq і є DHCP-сервером мережі
dhcp-host=AA:BB:CC:DD:EE:FF,192.168.1.20,set:inverter
dhcp-option=tag:inverter,option:router,192.168.1.10
```

> ⚠️ Два DHCP-сервери в одній мережі конфліктуватимуть. Цей варіант годиться, лише якщо ви переносите весь DHCP на сервер (а на роутері його вимикаєте) або якщо роутер дає задати шлюз для окремого клієнта.

### Варіант C. Підміна DNS (зазвичай не працює)

Pi-hole чи AdGuard Home допоможуть, лише якщо логер звертається до хмари **за доменним іменем**. Логер, на якому перевірявся цей проєкт, підключається за IP-адресою, тож підміна DNS його не перенаправить. Перевірити свій можна в журналі запитів DNS: чи є там запити від IP логера.

---

## Типові проблеми

| Симптом | Причина |
|---|---|
| У журналі мосту нічого | Правило DNAT не спрацьовує: лічильник 0, неправильна адреса логера, правило стоїть нижче за інше `accept`. Логер мав перепідключитися: вимкніть його живлення |
| «донгл підключився», одразу «відключився» і так по колу | Немає hairpin (правило 2), і відповіді йдуть в обхід роутера |
| Підключився, але «немає відповіді на читання» | Друге з'єднання на 38899 без відповіді. Це нормально, міст його закриє. Якщо проблема з основним — перевірте, чи порт 18899 на сервері не зайнятий іншим процесом |
| Працювало, а після відключення світла перестало | Логер отримав нову адресу, бо немає статичної оренди (крок 1) |
| Фірмовий застосунок показує «офлайн» | Так і має бути: хмара більше не отримує даних |
