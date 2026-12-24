# Blinkit Hot Wheels stock alert bot

Watches Blinkit for Hot Wheels die-cast cars at your delivery addresses and sends you rich
**Telegram alerts** (direct links, product photos, stock counts, collector rarity tags, price
tiers, and interactive commands) when a car **newly arrives**, **comes back in stock**, gets a
**fresh case restock**, or **drops in price**. Checks each address about once a minute, 24/7.

> **It must run on a computer at home in India** (an old laptop, a PC that stays on, or a
> Raspberry Pi). Blinkit blocks cloud servers and foreign internet connections.
> For personal use only. Keep the polling speed at 45 seconds or slower so you don't load
> Blinkit's servers or get your home internet blocked.

---

## Features

- **Rich Telegram Alerts (HTML + Photos):** Direct clickable Blinkit product links (`prid`),
  product photos via `sendPhoto` for single/priority drops, safe HTML chunking for long lists,
  and one-tap **`🔍 Check TH/Value`** lookup links.
- **Exact Stock & Deal Detection:** Extracts `inventory` counts (`⚠️ Only 1 left!`), delivery
  ETA, MRP vs. selling price discounts (`🏷 X% off`), **fresh-case quantity jumps**
  (`qty_jump_alert_min`), and **price drops** (`min_price_drop_inr`).
- **Beginner-Friendly Collector Tags:** Automatically tags cars (`💎 STH/RARE`,
  `💎 CHASE/LTD`, `🏆 TREASURE HUNT`, `⭐ PREMIUM`, `🇯🇵 JDM`, `🇪🇺 EURO/EXOTIC`,
  `🏁 RACE/LIVERY`, `🎬 POP CULTURE`, `💪 MUSCLE/US`, `🕰 VINTAGE`, `🎲 RANDOM PICK`,
  `⚪ FANTASY`) with strict word-boundary matching and a demand verdict.
- **Interactive Telegram Commands:** Manage and inspect the bot right from your phone
  (strictly locked to your configured `chat_id`):
  - `/stock` — currently in-stock cars sorted by collector score, with links & tags
  - `/guide` — pocket guide explaining STH, TH, Chase, JDM, Fantasy & Blinkit tips
  - `/status` — uptime, check/error counts, active filters & last scan per address
  - `/history` — last 10 stock events from `history.csv`
  - `/stats` — peak restock hours, drops per address & priority breakdown
  - `/watchlist` · `/watch <word>` · `/unwatch <word>` — edit priority keywords live
  - `/maxprice <₹>` — cap max price live (`0` clears the cap)
  - `/pause` · `/resume` — mute or unmute alerts while continuing to track
  - `/ping` · `/help`
- **Smart Quiet Hours & Daily Digest:** Non-priority alerts arrive silently during
  `quiet_hours` (default `01:00–07:00`) while `PRIORITY` drops still ring loudly, plus a daily
  health digest (`daily_digest_hour: 9`).
- **Windows & Linux 24/7 Reliability:** UTF-8 logging with rotation (`5 MB × 3`), atomic
  `state.json` saves, single-instance `bot.pid` lock, `history.csv` analytics, and Windows
  helper scripts (`start_bot.bat`, `stop_bot.bat`, `view_logs.bat`, `install_autostart.ps1`,
  `uninstall_autostart.ps1`).
- **Multi-address Support:** Monitor multiple dark stores (e.g. Home + Office) in parallel.

---

## What you need to change (everything is in `config.yaml`)

| What | Where in `config.yaml` | How to get it |
|---|---|---|
| Your address(es) | `addresses:` → `name`, `lat`, `lon` | Google Maps → right-click your building → click the numbers at the top (copies `lat, lon`). Phone: long-press the spot. |
| Telegram bot token | `alerts:` → `telegram:` → `bot_token` | Step 3 below (@BotFather) |
| Telegram chat id | `alerts:` → `telegram:` → `chat_id` | Step 3 below (@userinfobot) |
| *(optional)* Specific cars to watch | `watch_urls:` | Open the car on blinkit.com, copy the address bar |
| *(optional)* Filters & quiet hours | `exclude_keywords`, `max_price`, `wishlist_keywords`, `quiet_hours` | Defaults are ready to use; tune in `config.yaml` or live via Telegram |
| *(optional)* Check speed | `poll_interval_seconds` | Default 45. Don't go below 30. |

Every required line is marked `# <-- CHANGE` in `config.example.yaml`.
Nothing personal is stored anywhere else. **Never share or commit your `config.yaml`**.

---

## Setup

### 1. Install Python and the bot

**Windows (PowerShell):** install Python 3.10+ from python.org (tick "Add to PATH"), then:
```powershell
cd path\to\BlinkIt_Hotwheels_Bot
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
```

**Linux (Ubuntu / Raspberry Pi OS):**
```bash
sudo apt install -y python3-venv
cd ~/blinkit-hotwheels-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

### 2. Create your config
```bash
cp config.example.yaml config.yaml        # Windows: copy config.example.yaml config.yaml
nano config.yaml                          # Windows: notepad config.yaml
```
Fill in every line marked `# <-- CHANGE`. Keep indentation as spaces (not tabs).

### 3. Telegram alerts (free, about 5 minutes)
1. Install Telegram on your phone and sign up.
2. Search **@BotFather** (blue tick) → **Start** → `/newbot` → pick a name and a username ending
   in `bot`. Copy the **token** into `bot_token`.
3. Open **your new bot** and tap **Start**. (The bot can't message you until you do.)
4. Search **@userinfobot** → **Start** → copy your numeric **Id** into `chat_id`.
5. Tip: set a loud custom notification tone for your bot's chat so you don't miss drops.

### 4. Test
```bash
python bot.py --test-alert    # sends a rich HTML test alert to Telegram
python bot.py --once          # checks every address once and prints items, qty, tier & tags
```

### 5. Keep it running 24/7

**Windows:**
- Double-click **`start_bot.bat`** to run, **`stop_bot.bat`** to stop, and **`view_logs.bat`**
  to watch live logs in a dedicated PowerShell window.
- For automatic startup on login with crash auto-restart, run once in **PowerShell (Admin)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File ".\install_autostart.ps1"
  ```
  *(Remove later with `.\uninstall_autostart.ps1`.)*
- Turn off sleep in **Settings → System → Power**.

**Linux (systemd):**
Replace `YOURUSER` in all 3 places:
```bash
sudo tee /etc/systemd/system/blinkit-bot.service > /dev/null <<'EOF'
[Unit]
Description=Blinkit Hot Wheels stock bot
After=network-online.target
Wants=network-online.target

[Service]
User=YOURUSER
WorkingDirectory=/home/YOURUSER/blinkit-hotwheels-bot
ExecStart=/home/YOURUSER/blinkit-hotwheels-bot/venv/bin/python bot.py
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now blinkit-bot
systemctl status blinkit-bot
```

---

## How it works
Every ~45–55 seconds, for each address in parallel:
1. Opens Blinkit in headless Chromium with that address as the delivery location.
2. Searches `"hot wheels"`, intercepts Blinkit's JSON responses (extracting product ID,
   price, MRP, inventory count, ETA, and image URL), and scrolls until all results load.
3. Also opens any links in `watch_urls`, filters out excluded playsets/track sets, and
   attaches collector rarity/category tags.
4. Compares with `state.json` and sends a Telegram alert when a car:
   - is a **new arrival**,
   - is **back in stock** after being out of stock for `min_out_of_stock_minutes` (default 15m),
   - is **back** after being missing for 3+ hours,
   - gets a **fresh case quantity jump** (`+3` or more units), or
   - **drops in price** (≥ ₹20 and ≥ 5%).

It deliberately suppresses noise from initial startup (10-minute learning window), brief
flickers, store closures (24h baseline dip detection), and mass page restorations.

---

## Files
| File | What it is | Share / commit? |
|---|---|---|
| `bot.py` | The bot | yes |
| `config.example.yaml` | Settings template | yes |
| `requirements.txt` | Python dependencies | yes |
| `start_bot.bat` / `stop_bot.bat` / `view_logs.bat` | Windows helper scripts | yes |
| `install_autostart.ps1` / `uninstall_autostart.ps1` | Windows Scheduled Task scripts | yes |
| `README.md` | This guide | yes |
| `config.yaml` | **Your** addresses & Telegram token | **no** |
| `state.json` | Bot memory & live Telegram overrides | **no** |
| `history.csv` | Recorded stock event log | **no** |
| `bot.log` / `bot.log.*` | Rotating log files | **no** |
| `bot.pid` | Single-instance lock file | **no** |
| `venv/` | Local Python environment | no |

---

## Troubleshooting
- **`config.yaml needs fixing: ...`**: fill in the lines listed.
- **Telegram `400` / no test message**: verify `bot_token` and `chat_id`, and make sure you pressed **Start** in your bot's chat.
- **`Bot is already running (PID ...)`**: stop the running instance via `stop_bot.bat` first.
- **`Blinkit blocked this request`**: raise `poll_interval_seconds` (e.g. 90) and ensure you're on home internet in India (no VPN/cloud server).
- **`--once` shows 0 cars**: verify your `lat`/`lon` (India: ~8–37, ~68–97). Run `python bot.py --once --dump` to inspect screenshots/JSON in `dumps/`.
