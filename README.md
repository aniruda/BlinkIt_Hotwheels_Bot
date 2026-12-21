# Blinkit Hot Wheels stock alert bot

Watches Blinkit for Hot Wheels die-cast cars at your delivery addresses and sends you a
**Telegram message** when a car **newly arrives** or **comes back in stock**. It checks each
address about once a minute, 24/7.

> **It must run on a computer at home in India** (an old laptop, a PC that stays on, or a
> Raspberry Pi). Blinkit blocks cloud servers and foreign internet connections.
> For personal use only. Keep the polling speed at 45 seconds or slower so you don't load
> Blinkit's servers or get your home internet blocked.

---

## What you need to change (everything is in `config.yaml`)

| What | Where in `config.yaml` | How to get it |
|---|---|---|
| Your address(es) | `addresses:` → `name`, `lat`, `lon` | Google Maps → right-click your building → click the numbers at the top (copies `lat, lon`). Phone: long-press the spot. |
| Telegram bot token | `alerts:` → `telegram:` → `bot_token` | Step 3 below (@BotFather) |
| Telegram chat id | `alerts:` → `telegram:` → `chat_id` | Step 3 below (@userinfobot) |
| *(optional)* Specific cars to watch | `watch_urls:` | Open the car on blinkit.com, copy the address bar |
| *(optional)* Check speed | `poll_interval_seconds` | Default 45. Don't go below 30. |

Every line you need to edit is marked `# <-- CHANGE` in `config.example.yaml`.
Nothing personal is stored anywhere else. **Never share your `config.yaml`**: it contains your
addresses and your Telegram token.

---

## Setup

### 1. Install Python and the bot

**Linux (Ubuntu / Raspberry Pi OS):**
```bash
sudo apt install -y python3-venv          # tool to create a private Python environment
cd ~/blinkit-hotwheels-bot                # go to the folder with these files
python3 -m venv venv                      # create the environment in ./venv
source venv/bin/activate                  # switch into it (prompt shows "(venv)")
pip install -r requirements.txt           # install playwright, pyyaml, requests
python -m playwright install --with-deps chromium   # download headless Chrome + the libraries it needs
```

**Windows (PowerShell):** install Python 3.10+ from python.org (tick "Add to PATH"), then:
```powershell
cd $HOME\Desktop\blinkit-hotwheels-bot     # go to the folder with these files
python -m venv venv                        # create a private Python environment
venv\Scripts\activate                      # switch into it
pip install -r requirements.txt            # install the libraries
python -m playwright install chromium      # download headless Chrome
```

### 2. Create your config
```bash
cp config.example.yaml config.yaml        # Windows: copy config.example.yaml config.yaml
nano config.yaml                          # Windows: notepad config.yaml
```
Fill in every line marked `# <-- CHANGE`. Keep the indentation (spaces, not tabs).

### 3. Telegram alerts (free, about 5 minutes)
1. Install Telegram on your phone and sign up.
2. Search **@BotFather** (blue tick) → **Start** → send `/newbot` → give it a name and a
   username ending in `bot`. It replies with a **token** like `7123456789:AAH...`.
   Put it in `bot_token`. Don't share it with anyone.
3. Open **your new bot** (tap the `t.me/...` link BotFather sent) and press **Start**.
   The bot can't message you until you do this.
4. Search **@userinfobot** (the one with ~600k users, not the ads) → **Start**. It replies with
   **Id: 123456789**. Put that number in `chat_id`.
5. Tip: in your bot's chat → tap its name → Notifications → set a loud custom sound.

### 4. Test
```bash
python bot.py --test-alert    # you should get a Telegram message "Test alert from your Hot Wheels bot"
python bot.py --once          # one check of every address; prints the cars it found
```
If `--once` lists Hot Wheels cars with `[IN STOCK]` / `[out of stock]`, it works.
If the config is missing something, the bot tells you exactly what to fix.

### 5. Keep it running 24/7

**Linux (recommended): run it as a service.** It starts on boot and restarts itself after a crash.
Replace `YOURUSER` with your Linux username (run `whoami` to see it) in **all 3 places**:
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
sudo systemctl daemon-reload              # make systemd read the new file
sudo systemctl enable --now blinkit-bot   # start now and on every boot
systemctl status blinkit-bot              # should say "active (running)"; press q to exit
```

**Windows:** keep a PowerShell window open running `python bot.py` (with the venv activated),
and turn off sleep in Settings → System → Power.

---

## Everyday commands (Linux service)
```bash
systemctl is-active blinkit-bot                 # prints "active" if it's running
journalctl -u blinkit-bot -f                    # live log (Ctrl+C stops watching; the bot keeps running)
journalctl -u blinkit-bot -n 30 --no-pager      # last 30 log lines
journalctl -u blinkit-bot --since today | grep ALERT                     # alerts sent today
journalctl -u blinkit-bot --since today -o cat | grep -E "STOCK-|store "  # every stock change and why it did/didn't alert
sudo systemctl restart blinkit-bot              # restart after editing config.yaml or bot.py
sudo systemctl stop blinkit-bot                 # stop it
```
Optional shortcuts. Paste once, then type `botlog`, `botstatus`, etc.:
```bash
cat >> ~/.bashrc <<'EOF'
alias botlog='journalctl -u blinkit-bot -f'
alias botlast='journalctl -u blinkit-bot -n 30 --no-pager'
alias botalerts='journalctl -u blinkit-bot --since today --no-pager | grep ALERT'
alias botchanges='journalctl -u blinkit-bot --since today -o cat | grep -E "STOCK-|store "'
alias botstatus='systemctl is-active blinkit-bot'
alias botrestart='sudo systemctl restart blinkit-bot'
EOF
source ~/.bashrc
```

---

## How it works
Every ~45-55 seconds, for each address at the same time:
1. Opens Blinkit in an invisible (headless) Chrome with that address as the delivery location.
2. Searches "hot wheels" and scrolls until the whole list has loaded.
3. Keeps only die-cast cars (see `only_if_name_has`), and opens each link in `watch_urls`.
4. Compares with its memory (`state.json`) and sends a Telegram alert only when a car:
   - is a **new arrival**: never seen at that address before,
   - is **back in stock** after being clearly "Out of stock" / "Coming soon" for 15+ minutes, or
   - is **back** after being missing from the page for 3+ hours.

It deliberately **does not** alert for:
- anything already in stock when the bot starts (it learns for the first 10 minutes),
- cars that flicker in and out of stock for a few minutes (e.g. the last unit in someone's cart),
- a store closing at night and reopening (it tracks each store's normal size over 24 hours),
- many cars reappearing at once (page glitch or store restored).

Every decision is logged, e.g.
`STOCK-BACK after 6 min out of stock -> no alert (shorter than 15 min, treated as a flicker)`.

If 10 checks in a row fail (for example, Blinkit blocking your connection), it sends you a
Telegram message about it.

## Files
| File | What it is | Share it? |
|---|---|---|
| `bot.py` | The bot | yes |
| `config.example.yaml` | Settings template | yes |
| `requirements.txt` | Python libraries needed | yes |
| `README.md` | This guide | yes |
| `config.yaml` | **Your** settings: addresses, Telegram token | **no** |
| `state.json` | The bot's memory of stock at your addresses | **no** |
| `bot.log` | Log file (contains your address labels) | **no** |
| `venv/` | Your private Python install | no (everyone creates their own) |

## Troubleshooting
- **`config.yaml needs fixing: ...`**: fill in the lines it lists.
- **`Telegram failed` / no test message**: check the token and chat id, and that you pressed **Start** in your bot's chat.
- **`Blinkit blocked this request`**: raise `poll_interval_seconds` (e.g. 90), and make sure you're on home internet in India, not a VPN or cloud server.
- **`--once` shows 0 cars for an address that has Hot Wheels in the app**: check the lat/lon (first number about 8-37, second about 68-97 for India). If that's right, run `python bot.py --once --dump` and look at the screenshots saved in `dumps/`.
- **Laptop as a server**: turn off sleep and lid-close suspend, and keep it plugged in. A power cut longer than the battery means missed checks; the service restarts the bot when the laptop boots again.
