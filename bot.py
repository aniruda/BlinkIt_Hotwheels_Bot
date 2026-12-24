#!/usr/bin/env python3
"""
Blinkit Hot Wheels stock alert bot (enhanced edition).

Checks Blinkit for Hot Wheels at your delivery addresses and sends rich alerts
(Telegram with photos, direct links, stock counts, priority tags, and interactive
bot commands / WhatsApp / phone call) when a car newly arrives or comes back in stock.
All personal settings live in config.yaml - see README.md.

Usage:
  python bot.py                 # run forever (with Telegram command listener & daily digest)
  python bot.py --once          # one check of every address, print results, exit
  python bot.py --once --dump   # same, and save raw Blinkit responses to ./dumps
  python bot.py --test-alert    # send a test alert on every enabled channel
  python bot.py --show          # run with a visible browser window (debugging)
"""
import argparse
import asyncio
import csv
import datetime as dt
import html
import json
import logging
import os
import random
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

import requests
import yaml
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
HISTORY_FILE = HERE / "history.csv"
PID_FILE = HERE / "bot.pid"
DUMP_DIR = HERE / "dumps"
BLINKIT = "https://blinkit.com"

HISTORY_HEADERS = [
    "timestamp", "address", "event", "product_id",
    "name", "price", "inventory", "priority", "collector_verdict",
    "collector_tags", "url",
]

log = logging.getLogger("hotwheels")


# --------------------------------------------------------------------------
# Config / state / history / single-instance lock
# --------------------------------------------------------------------------
def load_config():
    path = HERE / "config.yaml"
    if not path.exists():
        sys.exit("config.yaml not found. Copy config.example.yaml to config.yaml and fill it in.")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    problems = []
    addrs = cfg.get("addresses") or []
    if not addrs:
        problems.append("add at least one address under 'addresses:'")
    for a in addrs:
        try:
            lat, lon = float(a.get("lat")), float(a.get("lon"))
        except (TypeError, ValueError):
            problems.append(f"address '{a.get('name')}' needs numeric lat and lon")
            continue
        if lat == 0 or lon == 0:
            problems.append(f"address '{a.get('name')}' still has placeholder coordinates (0, 0)")
    al = cfg.get("alerts") or {}
    if not any((al.get(c) or {}).get("enabled") for c in ("telegram", "twilio", "callmebot")):
        problems.append("turn on at least one alert channel under 'alerts:' (Telegram is easiest)")
    tg = al.get("telegram") or {}
    if tg.get("enabled") and (not tg.get("bot_token") or "PASTE" in str(tg.get("bot_token"))
                              or not tg.get("chat_id") or "PASTE" in str(tg.get("chat_id"))):
        problems.append("Telegram is enabled but bot_token / chat_id are not filled in")
    if problems:
        sys.exit("config.yaml needs fixing:\n  - " + "\n  - ".join(problems))
    return cfg


def load_state():
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception as e:
            log.warning("Could not read state.json (%s); starting fresh", e)
    return {}


def save_state(state):
    """Atomic write so a crash or power cut cannot corrupt state.json."""
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def get_meta(state):
    meta = state.setdefault("_meta", {})
    if not isinstance(meta, dict):
        meta = state["_meta"] = {}
    return meta


def log_history(addr_name, event, product, priority=False):
    """Append a stock event to history.csv."""
    exists = HISTORY_FILE.exists()
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow(HISTORY_HEADERS)
            col = product.get("collector") or {}
            w.writerow([
                ts,
                addr_name,
                event,
                product.get("id", ""),
                product.get("name", ""),
                product.get("price", ""),
                "" if product.get("inventory") is None else product["inventory"],
                "yes" if priority else "no",
                col.get("verdict", ""),
                "; ".join(col.get("tags", [])),
                product.get("url", ""),
            ])
    except Exception as e:
        log.warning("Failed to write history.csv: %s", e)


def read_recent_history(limit=10):
    if not HISTORY_FILE.exists():
        return []
    try:
        with HISTORY_FILE.open("r", newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        return rows[-limit:]
    except Exception as e:
        log.warning("Failed to read history.csv: %s", e)
        return []


def count_history_since(hours=24):
    if not HISTORY_FILE.exists():
        return 0
    cutoff = dt.datetime.now() - dt.timedelta(hours=hours)
    count = 0
    try:
        with HISTORY_FILE.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("event") not in ("new arrival", "back in stock"):
                    continue
                try:
                    t = dt.datetime.strptime(row.get("timestamp", ""), "%Y-%m-%d %H:%M:%S")
                    if t >= cutoff:
                        count += 1
                except ValueError:
                    pass
    except Exception:
        pass
    return count


def _pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_pid_lock():
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _pid_alive(old_pid):
                sys.exit(f"Bot is already running (PID {old_pid}). Stop it first or run stop_bot.bat.")
        except ValueError:
            pass
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")


def release_pid_lock():
    try:
        if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink()
    except Exception:
        pass


# --------------------------------------------------------------------------
# Product extraction (tolerant of Blinkit changing its JSON shape)
# --------------------------------------------------------------------------
NAME_KEYS = ("name", "display_name", "product_name", "title")
ID_KEYS = ("product_id", "prid", "identity", "id", "pid")


def _text(v):
    """Blinkit often wraps strings as {"text": "..."}."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("text", "title", "value", "name"):
            if isinstance(v.get(k), str):
                return v[k]
    return None


def _ident(d):
    for k in ID_KEYS:
        v = d.get(k)
        if isinstance(v, (int, str)) and str(v).strip():
            return str(v).strip()
        if isinstance(v, dict):
            inner = v.get("id") or v.get("product_id")
            if inner:
                return str(inner).strip()
    return None


def _inventory(d):
    for k in ("inventory", "available_quantity", "quantity_available", "max_allowed_quantity"):
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return None


def _in_stock(d):
    """Return True/False if the dict says so, None if it doesn't say."""
    inv = _inventory(d)
    if inv is not None:
        return inv > 0
    for k in ("is_sold_out", "sold_out", "out_of_stock", "is_out_of_stock", "oos", "coming_soon", "is_coming_soon"):
        v = d.get(k)
        if isinstance(v, bool):
            return not v
    for k in ("in_stock", "is_in_stock", "available", "is_available"):
        v = d.get(k)
        if isinstance(v, bool):
            return v
    v = d.get("product_state") or d.get("state") or d.get("stock_status")
    if isinstance(v, str):
        v = v.lower()
        if "out" in v or "sold" in v or "unavailable" in v or "coming" in v:
            return False
        if "avail" in v or "in_stock" in v:
            return True
    return None


def _parse_price_num(val):
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val) if float(val).is_integer() else float(val)
    if isinstance(val, str):
        m = re.search(r"(\d[\d,]*(?:\.\d+)?)", val)
        if m:
            num = float(m.group(1).replace(",", ""))
            return int(num) if num.is_integer() else num
    return None


def _price(d):
    for k in ("normal_price", "price", "offer_price", "selling_price", "mrp"):
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return f"₹{int(v)}" if float(v).is_integer() else f"₹{v}"
        t = _text(v)
        if t:
            return f"₹{t}" if t.isdigit() else t
    return ""


def _image_url(d):
    img = d.get("image")
    if isinstance(img, dict) and isinstance(img.get("url"), str) and img["url"].startswith("http"):
        return img["url"]
    if isinstance(d.get("image_url"), str) and d["image_url"].startswith("http"):
        return d["image_url"]
    return ""


def _eta(d):
    eta_tag = d.get("eta_tag")
    if isinstance(eta_tag, dict):
        t = _text(eta_tag.get("title"))
        if t:
            return t.strip()
    return ""


def _slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or "product"


def _product_url(pid, name):
    if pid and str(pid).isdigit():
        return f"{BLINKIT}/prn/{_slugify(name)}/prid/{pid}"
    return ""


def _merge_record(prev, new):
    if prev is None:
        return new
    merged = dict(prev)
    if merged.get("in_stock") is None and new.get("in_stock") is not None:
        merged["in_stock"] = new["in_stock"]
    for key in ("price", "price_num", "mrp_num", "inventory", "image_url", "eta", "url"):
        if merged.get(key) in (None, "") and new.get(key) not in (None, ""):
            merged[key] = new[key]
    return merged


def extract_products(obj, terms, out):
    """Walk any JSON and collect Hot Wheels-looking product dicts with rich metadata."""
    if isinstance(obj, dict):
        name = None
        for k in NAME_KEYS:
            name = _text(obj.get(k))
            if name:
                break
        pid = _ident(obj)
        # need a product id too, so headings like "Results for hot wheels" don't count
        if name and pid and any(t in name.lower() for t in terms):
            stock = _in_stock(obj)
            inv = _inventory(obj)
            price_str = _price(obj)
            price_num = _parse_price_num(price_str)
            mrp_num = _parse_price_num(obj.get("mrp"))
            img = _image_url(obj)
            eta = _eta(obj)

            # Dig into atc_action.add_to_cart.cart_item (carries exact price, mrp, inventory, image_url)
            cart_item = (obj.get("atc_action") or {}).get("add_to_cart", {}).get("cart_item")
            if isinstance(cart_item, dict):
                if inv is None:
                    inv = _inventory(cart_item)
                if stock is None:
                    stock = _in_stock(cart_item)
                if price_num is None:
                    price_num = _parse_price_num(cart_item.get("price"))
                if mrp_num is None:
                    mrp_num = _parse_price_num(cart_item.get("mrp"))
                if not img:
                    img = _image_url(cart_item)
                if not price_str and price_num is not None:
                    price_str = f"₹{price_num}"

            if stock is None:
                for v in obj.values():
                    if isinstance(v, dict):
                        stock = _in_stock(v)
                        if stock is not None:
                            break

            rec = {
                "id": pid,
                "name": name.strip(),
                "in_stock": stock,
                "price": price_str,
                "price_num": price_num,
                "mrp_num": mrp_num,
                "inventory": inv,
                "image_url": img,
                "eta": eta,
                "url": _product_url(pid, name),
            }
            out[pid] = _merge_record(out.get(pid), rec)
        for v in obj.values():
            extract_products(v, terms, out)
    elif isinstance(obj, list):
        for v in obj:
            extract_products(v, terms, out)


DOM_SCRAPE_JS = r"""
(terms) => {
  const res = [];
  const seen = new Set();
  const nodes = Array.from(document.querySelectorAll('div, a'));
  for (const n of nodes) {
    const own = Array.from(n.childNodes).filter(c => c.nodeType === 3).map(c => c.textContent).join(' ').trim();
    if (!own) continue;
    const t = own;
    if (t.length > 300) continue;
    const low = t.toLowerCase();
    if (!terms.some(x => low.includes(x))) continue;
    let card = n, hops = 0;
    while (card && hops < 8) {
      const ct = (card.innerText || '');
      if (/\bADD\b/.test(ct) || /out of stock|coming soon/i.test(ct) || /notify/i.test(ct)) break;
      card = card.parentElement; hops++;
    }
    if (!card) continue;
    const ct = card.innerText || '';
    const nameLine = t.split('\n').find(l => terms.some(x => l.toLowerCase().includes(x))) || t;
    if (seen.has(nameLine)) continue;
    seen.add(nameLine);
    const oos = /out of stock|notify me|sold out|coming soon/i.test(ct);
    const add = /\bADD\b/.test(ct);
    const price = (ct.match(/₹\s?\d[\d,]*/) || [''])[0];
    res.push({ name: nameLine, in_stock: oos ? false : (add ? true : null), price });
  }
  return res;
}
"""


PRODUCT_PAGE_JS = r"""
() => {
  const h = document.querySelector('h1');
  const name = h ? h.innerText.trim() : '';
  const body = document.body.innerText || '';
  let start = name ? body.indexOf(name) : 0;
  if (start < 0) start = 0;
  let end = body.toLowerCase().indexOf('why shop from blinkit', start);
  if (end < 0) end = start + 600;
  const seg = body.slice(start, end);
  const oos = /coming soon|out of stock|notify me|sold out|currently unavailable/i.test(seg);
  const add = /add to cart/i.test(seg) || /\bADD\b/.test(seg);
  const price = (seg.match(/₹\s?\d[\d,]*/) || [''])[0];
  const img = document.querySelector('meta[property="og:image"]')?.content || '';
  return { name, in_stock: oos ? false : (add ? true : null), price, image_url: img };
}
"""


# --------------------------------------------------------------------------
# Blinkit checker
# --------------------------------------------------------------------------
class Checker:
    def __init__(self, cfg, headless=True, dump=False):
        self.cfg = cfg
        self.headless = headless
        self.dump = dump
        self.terms = [t.lower() for t in cfg.get("must_contain", ["hot wheels", "hotwheels"])]
        self.pw = self.browser = None

    async def start(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(
            headless=self.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )

    async def stop(self):
        if self.browser:
            await self.browser.close()
        if self.pw:
            await self.pw.stop()

    async def check_address(self, addr):
        """Return {product_id: {...}} for Hot Wheels at this address."""
        lat, lon = str(addr["lat"]), str(addr["lon"])
        ctx = await self.browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            geolocation={"latitude": float(lat), "longitude": float(lon)},
            permissions=["geolocation"],
            viewport={"width": 1366, "height": 900},
        )
        await ctx.add_cookies([
            {"name": "gr_1_lat", "value": lat, "domain": "blinkit.com", "path": "/"},
            {"name": "gr_1_lon", "value": lon, "domain": "blinkit.com", "path": "/"},
            {"name": "gr_1_locality", "value": "1", "domain": "blinkit.com", "path": "/"},
        ])
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            f"try{{localStorage.setItem('location', JSON.stringify({{coords:{{lat:{lat},lon:{lon},isDefault:false}}}}));}}catch(e){{}}"
        )

        async def add_loc_headers(route):
            h = dict(route.request.headers)
            h["lat"], h["lon"] = lat, lon
            await route.continue_(headers=h)

        await ctx.route(re.compile(r"blinkit\.com/v\d+/"), add_loc_headers)

        products = {}
        raw = []
        page = await ctx.new_page()

        async def on_response(resp):
            url = resp.url
            if "blinkit.com" not in url or "/v" not in url:
                return
            if "json" not in (resp.headers.get("content-type") or ""):
                return
            try:
                data = await resp.json()
            except Exception:
                return
            if self.dump:
                raw.append({"url": url, "data": data})
            extract_products(data, self.terms, products)

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

        try:
            for q in self.cfg.get("search_queries", ["hot wheels"]):
                await page.goto(f"{BLINKIT}/s/?q={quote(q)}", wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(3500)
                last_h, same = 0, 0
                for _ in range(15):
                    await page.mouse.wheel(0, 3000)
                    await page.wait_for_timeout(1200)
                    h = await page.evaluate("document.body.scrollHeight")
                    same = same + 1 if h == last_h else 0
                    if same >= 2:
                        break
                    last_h = h

            # Fallback / cross-check from what's rendered on screen
            dom = await page.evaluate(DOM_SCRAPE_JS, self.terms)
            for item in dom:
                key = "dom:" + item["name"].lower()
                if not any(p["name"].lower() == item["name"].lower() for p in products.values()):
                    products[key] = {
                        "id": key,
                        "name": item["name"],
                        "in_stock": item["in_stock"],
                        "price": item["price"],
                        "price_num": _parse_price_num(item["price"]),
                        "mrp_num": None,
                        "inventory": None,
                        "image_url": "",
                        "eta": "",
                        "url": "",
                    }
                else:
                    for p in products.values():
                        if p["name"].lower() == item["name"].lower():
                            if p["in_stock"] is None:
                                p["in_stock"] = item["in_stock"]
                            if not p.get("price") and item.get("price"):
                                p["price"] = item["price"]
                                p["price_num"] = _parse_price_num(item["price"])

            # Specific products you care about: open each product page directly
            for url in self.cfg.get("watch_urls") or []:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(3000)
                info = await page.evaluate(PRODUCT_PAGE_JS)
                if not info["name"]:
                    slug = re.search(r"/prn/([^/]+)/", url)
                    info["name"] = slug.group(1).replace("-", " ").title() if slug else url
                key = "url:" + url
                products[key] = {
                    "id": key,
                    "watched": True,
                    "url": url,
                    "name": info["name"],
                    "in_stock": info["in_stock"],
                    "price": info["price"],
                    "price_num": _parse_price_num(info["price"]),
                    "mrp_num": None,
                    "inventory": None,
                    "image_url": info.get("image_url", ""),
                    "eta": "",
                }
                body = (await page.inner_text("body"))[:2000].lower()
                if "access denied" in body or "you have been blocked" in body:
                    raise RuntimeError("Blinkit blocked this request (access denied page).")

            text = (await page.inner_text("body"))[:2000].lower()
            if "access denied" in text or "you have been blocked" in text:
                raise RuntimeError("Blinkit blocked this request (access denied page). "
                                   "Slow down polling, or run with --show once to pass the check.")
            if "not serviceable" in text or "currently unavailable in your area" in text:
                log.warning("[%s] Blinkit says this location may not be serviceable right now", addr["name"])
        finally:
            if self.dump:
                DUMP_DIR.mkdir(exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                safe = re.sub(r"\W+", "_", addr["name"])
                (DUMP_DIR / f"{stamp}_{safe}.json").write_text(
                    json.dumps(raw, indent=1, ensure_ascii=False)[:20_000_000], encoding="utf-8"
                )
                await page.screenshot(path=str(DUMP_DIR / f"{stamp}_{safe}.png"), full_page=True)
            await ctx.close()
        return products


# --------------------------------------------------------------------------
# Filtering, tagging, and formatting
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Collector intelligence (beginner-friendly rarity & demand tags)
# --------------------------------------------------------------------------
COLLECTOR_RULES = [
    # (tag, score, keywords) - short <=3 char tokens match whole words
    ("💎 STH/RARE", 5, [
        "super treasure hunt", "sth", "spectraflame", "real riders", "rlc", "red line club",
    ]),
    ("💎 CHASE/LTD", 5, [
        "chase", "0/5", "zamac", "redline", "red line", "convention", "exclusive",
    ]),
    ("🏆 TREASURE HUNT", 4, [
        "treasure hunt", "th",
    ]),
    ("⭐ PREMIUM", 3, [
        "car culture", "boulevard", "team transport", "silver series", "premium",
        "pop culture", "neon speeders", "ultra hots", "heritage", "elite 64",
    ]),
    ("🇯🇵 JDM", 3, [
        "nissan", "skyline", "gt-r", "gtr", "datsun", "toyota", "supra", "mazda",
        "rx-7", "rx7", "787b", "honda", "civic", "nsx", "s2000", "subaru", "impreza",
        "wrx", "mitsubishi", "evo", "lancer", "ae86", "fairlady", "silvia", "350z",
        "370z", "2000gt", "city turbo", "lexus", "isuzu", "acura",
    ]),
    ("🇪🇺 EURO/EXOTIC", 3, [
        "porsche", "ferrari", "lamborghini", "mclaren", "bugatti", "pagani",
        "koenigsegg", "aston martin", "mercedes", "amg", "bmw", "audi", "alfa romeo",
        "lotus", "maserati", "volkswagen", "vw", "golf", "beetle", "fiat", "volvo",
        "renault", "peugeot", "lancia", "jaguar", "bentley", "rolls-royce", "ducati",
    ]),
    ("🏁 RACE/LIVERY", 3, [
        "f1", "formula 1", "formula one", "red bull", "williams", "haas", "indycar",
        "le mans", "gt3", "gt4", "nascar", "rally", "drift", "lbwk", "liberty walk",
        "hks", "gulf", "martini", "motul", "brembo", "advan", "falken",
    ]),
    ("🎬 POP CULTURE", 2, [
        "fast & furious", "fast and furious", "f&f", "batmobile", "batman", "barbie",
        "mario", "pokemon", "star wars", "marvel", "spider-man", "back to the future",
        "delorean", "cyberpunk", "snoopy", "tmnt", "ghostbusters", "transformers",
        "optimus", "jurassic", "scooby", "peanuts",
    ]),
    ("💪 MUSCLE/US", 2, [
        "mustang", "ford", "gt40", "shelby", "chevy", "chevrolet", "camaro",
        "corvette", "chevelle", "impala", "dodge", "challenger", "charger", "viper",
        "pontiac", "firebird", "gto", "plymouth", "barracuda", "cuda", "buick",
        "cadillac", "gmc", "jeep", "bronco", "tesla", "cybertruck", "hummer", "silverado",
    ]),
    ("🚙 OFFROAD", 1, [
        "land rover", "defender", "range rover", "g-class", "g-wagon", "tacoma",
        "tundra", "hilux", "raptor", "ram", "unimog", "monster truck",
    ]),
    ("😄 TOONED", 1, ["tooned"]),
    ("📦 MULTI/SET", 0, [
        "transporter", "carrier", "5-pack", "5 pack", "10-pack", "10 pack",
        "20-pack", "pack of", "gift pack", "mega", "ultimate",
    ]),
    ("🎲 RANDOM PICK", 0, ["assorted", "random", "mystery"]),
]

VINTAGE_YEAR_RE = re.compile(r"(?:'(?:5\d|6\d|7\d|8\d|9\d)\b|\b19(?:5\d|6\d|7\d|8\d|9\d)\b)")
VINTAGE_WORDS = ("vintage", "classic", "retro", "throwback", "anniversary")


def _has_token(low_text, kw):
    return bool(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", low_text))


def analyze_collector(product):
    """Tag a Hot Wheels product with beginner-friendly collector rarity & demand info."""
    name = product.get("name", "")
    low = name.lower()
    tags = []
    score = 0
    for tag, pts, kws in COLLECTOR_RULES:
        if any(_has_token(low, kw) for kw in kws):
            tags.append(tag)
            score += pts

    if VINTAGE_YEAR_RE.search(low) or any(w in low for w in VINTAGE_WORDS):
        tags.append("🕰 VINTAGE")
        score += 2

    is_multi = "📦 MULTI/SET" in tags
    is_random = "🎲 RANDOM PICK" in tags
    # Check title signals; card-only rare variants (like hidden TH/STH) can't be seen from text alone.
    if score >= 5:
        verdict = "💎 Grail / Must-Check"
    elif score >= 3:
        verdict = "🔥 High Demand"
    elif score == 2:
        verdict = "👍 Collectible"
    elif score == 1:
        verdict = "🙂 Nice Find"
    elif is_multi:
        verdict = "📦 Play / Gift Set"
    elif is_random:
        verdict = "🎲 Mystery (check card on delivery)"
    else:
        verdict = "⚪ Fantasy / Common"
        tags.append("⚪ FANTASY")

    return {"tags": tags, "score": score, "verdict": verdict}


def price_tier(cfg, product):
    p = product.get("price_num")
    if p is None:
        return ""
    mainline_max = float(cfg.get("mainline_max_price", 250))
    premium_max = float(cfg.get("premium_max_price", 999))
    if p <= mainline_max:
        return "MAINLINE"
    if p <= premium_max:
        return "PREMIUM/PACK"
    return "SET"


def effective_wishlist(cfg, state=None):
    base = [str(x).strip() for x in (cfg.get("wishlist_keywords") or []) if str(x).strip()]
    if not state:
        return base
    meta = get_meta(state)
    removed = {str(x).strip().lower() for x in (meta.get("removed_wishlist") or [])}
    extra = [str(x).strip() for x in (meta.get("extra_wishlist") or []) if str(x).strip()]
    out, seen = [], set()
    for kw in base + extra:
        low = kw.lower()
        if low in removed or low in seen:
            continue
        seen.add(low)
        out.append(kw)
    return out


def effective_max_price(cfg, state=None):
    if state:
        meta = get_meta(state)
        if "max_price_override" in meta:
            return meta["max_price_override"]
    return cfg.get("max_price")


def is_quiet_hours(cfg, now_dt=None):
    qh = cfg.get("quiet_hours")
    if not qh or len(qh) != 2:
        return False
    try:
        start, end = int(qh[0]) % 24, int(qh[1]) % 24
    except (TypeError, ValueError):
        return False
    if start == end:
        return False
    hr = (now_dt or dt.datetime.now()).hour
    if start < end:
        return start <= hr < end
    return hr >= start or hr < end


def _lookup_url(product):
    q = f"{product.get('name', '')} treasure hunt value"
    return f"https://www.google.com/search?q={quote(q.strip())}"


def match_wishlist(cfg, name, state=None):
    kws = effective_wishlist(cfg, state)
    low = (name or "").lower()
    matched = []
    for kw in kws:
        kw_s = str(kw).strip().lower()
        if kw_s and _has_token(low, kw_s):
            matched.append(kw)
    return matched


def clean_products(cfg, prods, state=None):
    # key by product name, not id: the same product can come back with a
    # JSON id on one check and a "dom:" id on the next, which caused false alerts
    deduped = {}
    for p in prods.values():
        k = p["name"].strip().lower()
        if k.startswith(("showing results", "results for", "search results")):
            continue
        deduped[k] = _merge_record(deduped.get(k), p)

    # Optional positive filter (backwards compatible)
    only = [w.lower() for w in cfg.get("only_if_name_has") or []]
    if only:
        deduped = {k: p for k, p in deduped.items()
                   if p.get("watched") or any(w in k.replace("-", " ") for w in only)}

    # Optional negative filter (skip pure track sets / playsets, etc.)
    excludes = [w.lower() for w in cfg.get("exclude_keywords") or []]
    if excludes:
        deduped = {k: p for k, p in deduped.items()
                   if p.get("watched") or not any(w in k.replace("-", " ") for w in excludes)}

    # Optional max price cap (supports live /maxprice override)
    max_price = effective_max_price(cfg, state)
    if max_price is not None and float(max_price) > 0:
        cap = float(max_price)
        deduped = {k: p for k, p in deduped.items()
                   if p.get("watched") or p.get("price_num") is None or p["price_num"] <= cap}

    # Annotate priority, tier, discount, and collector rarity/category tags
    for p in deduped.values():
        p["tier"] = price_tier(cfg, p)
        hits = match_wishlist(cfg, p["name"], state)
        p["priority"] = bool(hits)
        p["matched_wishlist"] = hits
        p["collector"] = analyze_collector(p)
        if p["collector"]["score"] >= 4:
            p["priority"] = True
        pn, mrp = p.get("price_num"), p.get("mrp_num")
        p["discount_pct"] = int(round((mrp - pn) * 100.0 / mrp)) if (pn and mrp and mrp > pn) else 0
    return deduped


def fmt(p):
    s = {True: "IN STOCK", False: "out of stock", None: "stock unknown"}[p["in_stock"]]
    extras = []
    if p.get("price"):
        extras.append(p["price"])
    if p.get("tier"):
        extras.append(p["tier"])
    if p.get("inventory") is not None:
        extras.append(f"qty:{p['inventory']}")
    if p.get("eta"):
        extras.append(p["eta"])
    col = p.get("collector") or {}
    if col.get("verdict"):
        extras.append(col["verdict"])
    if col.get("tags"):
        extras.append(" ".join(col["tags"]))
    if p.get("priority"):
        extras.append("PRIORITY")
    meta = " | ".join(extras)
    return f"{p['name']}  {meta}  [{s}]"


def _short_name(name):
    """Trim repetitive Hot Wheels boilerplate for cleaner minimalist Telegram labels."""
    s = (name or "").strip()
    s = re.sub(r"^Hot\s+Wheels\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*&\s*\d+\s+1:64\s+Scale\s+Die[\s-]?Cast\s+Cars?$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+1:64\s+Scale\s+Die[\s-]?Cast\s+Cars?$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+Die[\s-]?Cast\s+Cars?$", "", s, flags=re.IGNORECASE)
    return s.strip() or (name or "").strip()


_TAG_CLEAN = {
    "💎 STH/RARE": "STH",
    "💎 CHASE/LTD": "Chase",
    "🏆 TREASURE HUNT": "Treasure Hunt",
    "⭐ PREMIUM": "Premium",
    "🇯🇵 JDM": "JDM",
    "🇪🇺 EURO/EXOTIC": "Euro",
    "🏁 RACE/LIVERY": "Race",
    "🎬 POP CULTURE": "Pop Culture",
    "💪 MUSCLE/US": "Muscle",
    "🚙 OFFROAD": "Offroad",
    "😄 TOONED": "Tooned",
    "🕰 VINTAGE": "Vintage",
    "📦 MULTI/SET": "Set",
    "🎲 RANDOM PICK": "Mystery",
    "⚪ FANTASY": "Fantasy",
}


def _short_tags(product):
    col = product.get("collector") or {}
    tags = [_TAG_CLEAN.get(t, t) for t in col.get("tags", [])]
    return " · ".join(dict.fromkeys(tags))


def _fmt_stock_line(cfg, p):
    esc = html.escape
    label = esc(_short_name(p["name"]))
    url = p.get("url")
    title = f'<a href="{esc(url)}">{label}</a>' if url else label
    prefix = "🔥 " if p.get("priority") else ""
    bits = []
    if p.get("price"):
        bits.append(esc(p["price"]))
    if p.get("discount_pct", 0) >= 5:
        bits.append(f"-{p['discount_pct']}%")
    st = _short_tags(p)
    if st:
        bits.append(f"<i>{esc(st)}</i>")
    inv = p.get("inventory")
    if inv is not None and inv <= int(cfg.get("low_stock_threshold", 2)):
        bits.append(f"{inv} left")
    meta = " · ".join(bits)
    return f"• {prefix}{title}" + (f" — {meta}" if meta else "")


def _fmt_html_line(cfg, p, why=None, include_lookup=True):
    esc = html.escape
    label = esc(_short_name(p["name"]))
    url = p.get("url")
    title = f'<a href="{esc(url)}"><b>{label}</b></a>' if url else f"<b>{label}</b>"
    if p.get("priority"):
        title = "🔥 " + title
    meta = []
    if p.get("price"):
        price_bit = esc(p["price"])
        if p.get("discount_pct", 0) >= 5 and p.get("mrp_num"):
            price_bit += f" <i>({p['discount_pct']}% off ₹{esc(str(p['mrp_num']))})</i>"
        meta.append(price_bit)
    inv = p.get("inventory")
    if inv is not None:
        meta.append(f"<b>{inv} left</b>" if inv <= int(cfg.get("low_stock_threshold", 2)) else f"Qty {inv}")
    if p.get("eta") and p["eta"].lower() != "earliest":
        meta.append(esc(p["eta"]))
    if why:
        meta.append(esc(why.capitalize()))

    lines = [title]
    if meta:
        lines.append(" · ".join(meta))

    col = p.get("collector") or {}
    st = _short_tags(p)
    verdict = (col.get("verdict") or "").split(" ", 1)[-1] if col.get("verdict") else ""
    if st and verdict and st.lower() != verdict.lower() and st not in ("Fantasy", "Set"):
        lines.append(f"<i>{esc(st)} · {esc(verdict)}</i>")
    elif st:
        lines.append(f"<i>{esc(st)}</i>")

    if include_lookup:
        links = [f'<a href="{esc(_lookup_url(p))}">Check rarity →</a>']
        if url:
            links.append(f'<a href="{esc(url)}">Open Blinkit →</a>')
        lines.append("  ·  ".join(links))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Alerts (Telegram HTML + photo support, Twilio, CallMeBot)
# --------------------------------------------------------------------------
def _split_html_chunks(text, limit=3900):
    """Split long HTML messages safely on line boundaries so tags are never sliced."""
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    blocks = text.split("\n\n")
    for block in blocks:
        candidate = f"{cur}\n\n{block}" if cur else block
        if len(candidate) <= limit:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
                cur = ""
            if len(block) <= limit:
                cur = block
            else:
                for line in block.split("\n"):
                    cand2 = f"{cur}\n{line}" if cur else line
                    if len(cand2) <= limit:
                        cur = cand2
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = line
    if cur:
        chunks.append(cur)
    return chunks


def _tg_post(tg, method, data, timeout=(10, 60)):
    url = f"https://api.telegram.org/bot{tg['bot_token']}/{method}"
    for attempt in (1, 2, 3):
        try:
            r = requests.post(url, data=data, timeout=timeout)
            if r.status_code >= 400:
                log.error("Telegram %s HTTP %d: %s", method, r.status_code, r.text[:400])
                if r.status_code < 500:
                    return False
            r.raise_for_status()
            return True
        except requests.exceptions.ReadTimeout:
            log.warning("Telegram %s timed out waiting for reply; likely delivered", method)
            return True
        except Exception as e:
            safe_err = str(e).replace(str(tg["bot_token"]), "***")
            log.error("Telegram %s failed (try %d/3): %s", method, attempt, safe_err)
            if attempt < 3:
                time.sleep(3)
    return False


def send_telegram_html(cfg, html_text, photo_url=None, disable_notification=False):
    tg = cfg.get("alerts", {}).get("telegram", {})
    if not tg.get("enabled"):
        return False
    chat_id = tg["chat_id"]
    if photo_url and tg.get("send_photos", True) and len(html_text) <= 1000:
        data = {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": html_text,
            "parse_mode": "HTML",
            "disable_notification": "true" if disable_notification else "false",
        }
        if _tg_post(tg, "sendPhoto", data):
            log.info("Telegram photo alert sent")
            return True
        log.warning("Falling back to sendMessage after sendPhoto failed")
    chunks = _split_html_chunks(html_text, limit=3900)
    ok_all = True
    for i, chunk in enumerate(chunks):
        data = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
            "disable_notification": "true" if (disable_notification or i > 0) else "false",
        }
        if not _tg_post(tg, "sendMessage", data):
            ok_all = False
    if ok_all:
        log.info("Telegram alert sent%s", f" ({len(chunks)} parts)" if len(chunks) > 1 else "")
    return ok_all


def send_alerts(cfg, title, lines, call=True, html_body=None, photo_url=None,
                priority=False, disable_notification=False):
    a = cfg.get("alerts", {})
    plain_body = title + "\n" + "\n".join(lines)
    ok_any = False

    tg = a.get("telegram", {})
    if tg.get("enabled"):
        msg_html = html_body if html_body is not None else (
            f"<b>{html.escape(title)}</b>\n" + "\n".join(html.escape(l) for l in lines)
        )
        if send_telegram_html(cfg, msg_html, photo_url=photo_url,
                              disable_notification=disable_notification):
            ok_any = True
            if priority and tg.get("priority_repeat_alert", True):
                time.sleep(2)
                send_telegram_html(cfg, f"🔥 <b>Reminder</b> · {html.escape(title)}")

    tw = a.get("twilio", {})
    if tw.get("enabled"):
        auth = (tw["account_sid"], tw["auth_token"])
        base = f"https://api.twilio.com/2010-04-01/Accounts/{tw['account_sid']}"
        if tw.get("whatsapp"):
            try:
                r = requests.post(f"{base}/Messages.json", auth=auth, timeout=15, data={
                    "From": tw["whatsapp_from"],
                    "To": "whatsapp:" + tw["your_number"],
                    "Body": plain_body[:1500],
                })
                r.raise_for_status()
                ok_any = True
                log.info("Twilio WhatsApp sent")
            except Exception as e:
                log.error("Twilio WhatsApp failed: %s %s", e, getattr(e, "response", None) and e.response.text)
        if tw.get("call") and call:
            try:
                say = title.replace("&", "and")
                twiml = (f'<Response><Say voice="alice" language="en-IN">{say}. '
                         f'Open Blinkit now.</Say><Pause length="1"/>'
                         f'<Say voice="alice" language="en-IN">{say}. Open Blinkit now.</Say></Response>')
                r = requests.post(f"{base}/Calls.json", auth=auth, timeout=15, data={
                    "From": tw["call_from"], "To": tw["your_number"], "Twiml": twiml,
                })
                r.raise_for_status()
                ok_any = True
                log.info("Twilio call placed")
            except Exception as e:
                log.error("Twilio call failed: %s %s", e, getattr(e, "response", None) and e.response.text)

    cmb = a.get("callmebot", {})
    if cmb.get("enabled"):
        try:
            r = requests.get("https://api.callmebot.com/whatsapp.php", timeout=20, params={
                "phone": cmb["phone"], "text": plain_body[:1000], "apikey": cmb["apikey"],
            })
            r.raise_for_status()
            ok_any = True
            log.info("CallMeBot WhatsApp sent")
        except Exception as e:
            log.error("CallMeBot failed: %s", e)

    if not ok_any:
        log.warning("No alert channel succeeded (are any enabled in config.yaml?)")
    return ok_any


# --------------------------------------------------------------------------
# Interactive Telegram command listener
# --------------------------------------------------------------------------
def _build_stock_reply(cfg, runtime):
    latest = runtime.get("latest", {})
    if not latest:
        return "Waiting for the first scan to finish…"
    chunks = []
    for addr in cfg["addresses"]:
        name = addr["name"]
        prods = latest.get(name, {})
        in_stock = sorted(
            [p for p in prods.values()
             if p["in_stock"] is True or (p["in_stock"] is None and not p.get("watched"))],
            key=lambda x: (
                not x.get("priority"),
                -(x.get("collector") or {}).get("score", 0),
                x.get("price_num") or 999999,
                x["name"],
            ),
        )
        header = f"<b>📍 {html.escape(name)}</b> · {len(in_stock)} in stock"
        if not in_stock:
            chunks.append(f"{header}\n<i>None right now</i>")
        else:
            lines = [_fmt_stock_line(cfg, p) for p in in_stock[:30]]
            chunks.append(header + "\n" + "\n".join(lines))
    return "\n\n".join(chunks)


def _build_status_reply(cfg, state, runtime):
    meta = get_meta(state)
    up_secs = int(time.time() - runtime["started_at"])
    hrs, rem = divmod(up_secs, 3600)
    mins, _ = divmod(rem, 60)
    badge = "⏸ Paused" if meta.get("paused") else "🟢 Active"
    mp = effective_max_price(cfg, state)
    cap_str = f"Max ₹{mp}" if mp and float(mp) > 0 else "No price cap"
    qh = cfg.get("quiet_hours")
    qh_str = f" · Quiet {int(qh[0]):02d}–{int(qh[1]):02d}" if (qh and len(qh) == 2) else ""
    lines = [
        f"<b>{badge}</b> · {hrs}h {mins}m",
        f"Checks: {runtime['checks']} ({runtime['errors']} errors) · Drops 24h: {count_history_since(24)}",
        f"Filters: {cap_str}{qh_str}",
        "",
    ]
    for addr in cfg["addresses"]:
        name = addr["name"]
        ts = runtime.get("last_ok", {}).get(name)
        ago = f"{int(time.time() - ts)}s ago" if ts else "pending"
        cnt = len(runtime.get("latest", {}).get(name, {}))
        lines.append(f"• <b>{html.escape(name)}</b> — {cnt} in stock · {ago}")
    return "\n".join(lines)


def _build_history_reply():
    rows = read_recent_history(10)
    if not rows:
        return "<b>Recent Activity</b>\n<i>No stock changes logged yet.</i>"
    lines = ["<b>Recent Activity</b>", ""]
    for r in reversed(rows):
        star = "🔥 " if r.get("priority") == "yes" else ""
        nm = html.escape(_short_name(r.get("name", "")))
        url = r.get("url", "")
        label = f'<a href="{html.escape(url)}">{nm}</a>' if url else nm
        price = f" — {html.escape(r['price'])}" if r.get("price") else ""
        when = html.escape(r.get("timestamp", "")[11:16])
        ev = html.escape((r.get("event", "")).capitalize())
        lines.append(f"• {star}{label}{price}\n  <i>{html.escape(r.get('address', ''))} · {ev} · {when}</i>")
    return "\n".join(lines)


def _build_guide_reply():
    return (
        "<b>Collector Cheat-Sheet</b>\n\n"
        "<b>Rarity</b>\n"
        "• <b>STH</b> — Metallic paint, rubber tires, gold flame behind car\n"
        "• <b>TH</b> — Small flame-in-circle logo hidden on car\n"
        "• <b>Chase / ZAMAC</b> — Rare 0/5 black or bare-metal variants\n"
        "• <b>Premium</b> — Metal base, rubber tires, richer detail\n\n"
        "<b>Most Wanted</b>\n"
        "• <b>JDM</b> — Skyline, Supra, RX-7, Civic, NSX, Datsun\n"
        "• <b>Euro</b> — Porsche, Ferrari, Lamborghini, McLaren, BMW\n"
        "• <b>Race</b> — F1, GT3, LBWK, Gulf, HKS\n"
        "• <b>Pop Culture</b> — Fast &amp; Furious, Batmobile, DeLorean\n"
        "• <b>Fantasy</b> — Original Mattel designs (common unless TH)\n\n"
        "<i>Always check the physical wheels &amp; cardboard on delivery — Blinkit titles don't show hidden TH/STH cars.</i>"
    )


def _build_stats_reply():
    if not HISTORY_FILE.exists():
        return "<b>Store Insights</b>\n<i>No history yet — check back after the first drop.</i>"
    by_addr, by_hour, by_event = {}, {}, {}
    total_drops = priority_drops = 0
    try:
        with HISTORY_FILE.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ev = r.get("event", "")
                by_event[ev] = by_event.get(ev, 0) + 1
                if ev != "out of stock":
                    total_drops += 1
                    addr = r.get("address", "?")
                    by_addr[addr] = by_addr.get(addr, 0) + 1
                    if r.get("priority") == "yes":
                        priority_drops += 1
                    ts = r.get("timestamp", "")
                    if len(ts) >= 13:
                        hr = ts[11:13]
                        by_hour[hr] = by_hour.get(hr, 0) + 1
    except Exception as e:
        return f"Could not read history.csv: {html.escape(str(e))}"
    if total_drops == 0 and not by_event:
        return "<b>Store Insights</b>\n<i>No stock changes logged yet.</i>"
    lines = [
        "<b>Store Insights</b>",
        f"Drops: {total_drops} total ({priority_drops} priority)",
    ]
    if by_addr:
        addr_str = " · ".join(f"{html.escape(k)} ({v})" for k, v in sorted(by_addr.items(), key=lambda x: -x[1]))
        lines.append(f"Stores: {addr_str}")
    if by_hour:
        top_hrs = sorted(by_hour.items(), key=lambda x: -x[1])[:4]
        hr_str = " · ".join(f"{h}:00 ({c})" for h, c in top_hrs)
        lines.append(f"Peak hours: {hr_str}")
    return "\n".join(lines)


def _build_watchlist_reply(cfg, state):
    kws = effective_wishlist(cfg, state)
    if not kws:
        return "<b>Watchlist</b>\n<i>Empty — add one with</i> <code>/watch porsche</code>"
    return (
        f"<b>Watchlist</b> · {len(kws)} keywords\n"
        + " · ".join(html.escape(k) for k in kws)
        + "\n\n<i>Edit:</i> <code>/watch word</code> · <code>/unwatch word</code>"
    )


def _build_help_reply():
    return (
        "<b>Commands</b>\n"
        "/stock — In-stock cars right now\n"
        "/history — Recent drops &amp; sold-outs\n"
        "/stats — Peak restock hours\n"
        "/status — Bot health &amp; filters\n"
        "/watchlist — Priority keywords\n"
        "/watch <i>word</i> · /unwatch <i>word</i>\n"
        "/maxprice <i>₹</i> — Price cap (0 = off)\n"
        "/pause · /resume — Mute alerts\n"
        "/guide — Collector cheat-sheet"
    )


def _register_tg_commands(tg):
    url = f"https://api.telegram.org/bot{tg['bot_token']}/setMyCommands"
    cmds = [
        {"command": "stock", "description": "In-stock Hot Wheels with collector tags"},
        {"command": "guide", "description": "Beginner's guide: what makes a car rare"},
        {"command": "status", "description": "Bot uptime, checks & active filters"},
        {"command": "history", "description": "Last 10 stock events"},
        {"command": "stats", "description": "Peak restock hours & store stats"},
        {"command": "watchlist", "description": "View active priority keywords"},
        {"command": "watch", "description": "Add a keyword to watchlist"},
        {"command": "unwatch", "description": "Remove a keyword from watchlist"},
        {"command": "maxprice", "description": "Set max price filter (0 = off)"},
        {"command": "pause", "description": "Pause stock alerts"},
        {"command": "resume", "description": "Resume stock alerts"},
        {"command": "ping", "description": "Check if bot is alive"},
        {"command": "help", "description": "List all commands"},
    ]
    try:
        requests.post(url, json={"commands": cmds}, timeout=15)
    except Exception as e:
        log.warning("Could not register Telegram command menu: %s", e)


async def telegram_command_loop(cfg, state, runtime):
    tg = cfg.get("alerts", {}).get("telegram", {})
    if not tg.get("enabled") or not tg.get("commands_enabled", True):
        return
    token = tg["bot_token"]
    allowed_chat = str(tg["chat_id"]).strip()
    meta = get_meta(state)
    offset = int(meta.get("tg_offset", 0))

    await asyncio.to_thread(_register_tg_commands, tg)
    log.info("Telegram command listener started (/stock /status /history /pause /resume /ping)")

    def poll_once(off):
        r = requests.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"timeout": 25, "offset": off, "allowed_updates": '["message"]'},
            timeout=35,
        )
        r.raise_for_status()
        return r.json().get("result", [])

    while True:
        try:
            updates = await asyncio.to_thread(poll_once, offset)
            for u in updates:
                offset = max(offset, int(u["update_id"]) + 1)
                meta["tg_offset"] = offset
                msg = u.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                if chat_id != allowed_chat:
                    continue
                text = (msg.get("text") or "").strip()
                if not text.startswith("/"):
                    continue
                cmd = text.split()[0].split("@")[0].lower()
                log.info("Telegram command received: %s", cmd)
                if cmd == "/ping":
                    reply = "🟢 Online."
                elif cmd in ("/help", "/start"):
                    reply = _build_help_reply()
                elif cmd == "/stock":
                    reply = _build_stock_reply(cfg, runtime)
                elif cmd == "/guide":
                    reply = _build_guide_reply()
                elif cmd == "/status":
                    reply = _build_status_reply(cfg, state, runtime)
                elif cmd == "/history":
                    reply = _build_history_reply()
                elif cmd == "/stats":
                    reply = _build_stats_reply()
                elif cmd == "/watchlist":
                    reply = _build_watchlist_reply(cfg, state)
                elif cmd == "/watch":
                    arg = text[len(text.split()[0]):].strip().lower()
                    if not arg:
                        reply = "Usage: <code>/watch porsche</code>"
                    else:
                        extra = [str(x).lower() for x in (meta.get("extra_wishlist") or [])]
                        removed = [str(x).lower() for x in (meta.get("removed_wishlist") or [])]
                        if arg in removed:
                            removed.remove(arg)
                            meta["removed_wishlist"] = removed
                        if arg not in extra:
                            extra.append(arg)
                            meta["extra_wishlist"] = extra
                        save_state(state)
                        reply = f"✅ Added <code>{html.escape(arg)}</code> to your live watchlist!"
                elif cmd == "/unwatch":
                    arg = text[len(text.split()[0]):].strip().lower()
                    if not arg:
                        reply = "Usage: <code>/unwatch porsche</code>"
                    else:
                        extra = [str(x).lower() for x in (meta.get("extra_wishlist") or [])]
                        removed = [str(x).lower() for x in (meta.get("removed_wishlist") or [])]
                        if arg in extra:
                            extra.remove(arg)
                            meta["extra_wishlist"] = extra
                        if arg not in removed:
                            removed.append(arg)
                            meta["removed_wishlist"] = removed
                        save_state(state)
                        reply = f"🗑 Removed <code>{html.escape(arg)}</code> from your live watchlist."
                elif cmd == "/maxprice":
                    arg = text[len(text.split()[0]):].strip()
                    if not arg:
                        mp = effective_max_price(cfg, state)
                        reply = (f"Current max price filter: <b>{'₹' + str(mp) if mp and float(mp) > 0 else 'off'}</b>\n"
                                 "Change with <code>/maxprice 250</code> or clear with <code>/maxprice 0</code>")
                    else:
                        try:
                            val = float(arg.replace("₹", "").replace(",", "").strip())
                            if val < 0:
                                raise ValueError("negative")
                            meta["max_price_override"] = int(val) if val.is_integer() else val
                            save_state(state)
                            reply = ("✅ Max price filter cleared (no cap)."
                                     if val == 0 else f"✅ Max price filter set to <b>₹{meta['max_price_override']}</b> (applies on next scan).")
                        except ValueError:
                            reply = "Please pass a valid number, e.g. <code>/maxprice 250</code> or <code>/maxprice 0</code>"
                elif cmd == "/pause":
                    meta["paused"] = True
                    save_state(state)
                    reply = "⏸ Alerts paused · Tracking continues silently.\nSend /resume anytime."
                elif cmd == "/resume":
                    meta["paused"] = False
                    save_state(state)
                    reply = "🟢 Alerts resumed."
                else:
                    reply = "Unknown command. Try /help"
                await asyncio.to_thread(send_telegram_html, cfg, reply, None, True)
            if updates:
                save_state(state)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Telegram command polling error: %s", e)
            await asyncio.sleep(5)


async def daily_digest_loop(cfg, state, runtime):
    hour = cfg.get("daily_digest_hour")
    if hour is None:
        return
    hour = int(hour)
    tg = cfg.get("alerts", {}).get("telegram", {})
    if not tg.get("enabled"):
        return
    while True:
        try:
            now_dt = dt.datetime.now()
            today = now_dt.strftime("%Y-%m-%d")
            meta = get_meta(state)
            if now_dt.hour >= hour and meta.get("last_digest_date") != today:
                meta["last_digest_date"] = today
                save_state(state)
                summary = "<b>Daily Summary</b>\n\n" + _build_status_reply(cfg, state, runtime)
                await asyncio.to_thread(send_telegram_html, cfg, summary, None, True)
                log.info("Daily digest sent for %s", today)
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Daily digest error: %s", e)
            await asyncio.sleep(60)


# --------------------------------------------------------------------------
# Alert decision engine
# --------------------------------------------------------------------------
def decide_alerts(cfg, state, name, prods, in_stock_now, now, record_history=True):
    """Return [(product, reason)] worth alerting about, and update the memory for this address."""
    gone = float(cfg.get("gone_minutes", 180)) * 60
    warmup = float(cfg.get("warmup_minutes", 10)) * 60
    min_oos = float(cfg.get("min_out_of_stock_minutes", 15)) * 60
    dip_ratio = float(cfg.get("store_dip_ratio", 0.6))
    qty_jump_min = int(cfg.get("qty_jump_alert_min", 3))
    min_drop_inr = float(cfg.get("min_price_drop_inr", 20))
    s = state.get(name)
    if not isinstance(s, dict) or "cars" not in s:
        s = state[name] = {"cars": {}}
    cars = s["cars"]
    last = s.get("last_check")
    if last is None or now - last > 20 * 60:
        s["warm_until"] = now + warmup
        log.info("[%s] learning what's normally in stock for %d min, no alerts until then",
                 name, warmup // 60)
    warming = now < s.get("warm_until", 0)
    s["last_check"] = now

    # --- store-wide dip detection ---
    n_in = len(in_stock_now)
    hours = {int(h): n for h, n in (s.get("hourly") or {}).items() if now - int(h) * 3600 < 86400}
    baseline = max(hours.values(), default=0)
    dipping = baseline >= 5 and n_in < dip_ratio * baseline
    if dipping:
        if not s.get("in_dip"):
            s["in_dip"] = True
            s["pre_dip"] = s.get("last_in_stock", [])
            log.warning("[%s] store looks closed/partial: %d in stock vs usual %d - "
                        "won't treat its return as a restock", name, n_in, baseline)
    else:
        hb = int(now // 3600)
        hours[hb] = max(hours.get(hb, 0), n_in)
        if s.get("in_dip"):
            s["in_dip"] = False
            s["dip_ended"] = now
            log.info("[%s] store back to normal (%d in stock)", name, n_in)
        s["last_in_stock"] = sorted(in_stock_now.keys())
    s["hourly"] = {str(h): n for h, n in hours.items()}
    s.pop("recent", None)
    pre_dip = set(s.get("pre_dip", [])) if (s.get("in_dip") or
                                             now - s.get("dip_ended", 0) < 1800) else set()
    if not pre_dip:
        s.pop("pre_dip", None)

    mass_return = sum(1 for k in in_stock_now
                      if cars.get(k) and not (cars[k].get("oos_at") and cars[k]["oos_at"] > cars[k].get("in_stock_at", 0))
                      and cars[k].get("in_stock_at") and now - cars[k]["in_stock_at"] > gone) >= 5
    if mass_return:
        log.info("[%s] many cars reappeared at once - store/page restored, not alerting those", name)

    out = []
    for k, p in prods.items():
        rec = cars.get(k)
        nm = p["name"]
        if k in in_stock_now:
            why, note = None, ""
            was_oos = rec and rec.get("oos_at") and rec["oos_at"] > rec.get("in_stock_at", 0)
            if rec is None:
                why, note = "new arrival", "STOCK-NEW"
            elif was_oos:
                mins = (now - rec["oos_at"]) / 60
                note = f"STOCK-BACK after {mins:.0f} min out of stock"
                if now - rec["oos_at"] >= min_oos:
                    why = "back in stock"
                else:
                    note += f" -> no alert (shorter than {min_oos / 60:.0f} min, treated as a flicker)"
            elif rec.get("in_stock_at") and now - rec["in_stock_at"] > 120:
                mins = (now - rec["in_stock_at"]) / 60
                note = f"STOCK-BACK after missing from the page for {mins:.0f} min"
                if now - rec["in_stock_at"] > gone and not mass_return:
                    why = "back in stock"
                elif mass_return:
                    note += " -> no alert (many cars reappeared at once: store/page restored)"
                else:
                    note += f" -> no alert (missing less than {gone / 60:.0f} min, treated as a page glitch)"
            # Detect fresh-case quantity jump or price drop on an already in-stock car
            if not why and rec is not None and not was_oos:
                prev_inv = rec.get("last_inventory")
                new_inv = p.get("inventory")
                prev_pn = rec.get("last_price_num")
                new_pn = p.get("price_num")
                if (qty_jump_min > 0 and isinstance(prev_inv, int) and isinstance(new_inv, int)
                        and new_inv - prev_inv >= qty_jump_min):
                    why = f"fresh case ({prev_inv}→{new_inv})"
                    note = f"STOCK-QTY-JUMP {prev_inv} -> {new_inv}"
                elif (isinstance(prev_pn, (int, float)) and isinstance(new_pn, (int, float))
                        and new_pn < prev_pn and (prev_pn - new_pn) >= max(min_drop_inr, prev_pn * 0.05)):
                    why = f"price drop (₹{int(prev_pn)}→₹{int(new_pn)})"
                    note = f"PRICE-DROP ₹{prev_pn} -> ₹{new_pn}"
            if why and (why == "back in stock" or why.startswith("fresh case")) and k in pre_dip:
                why, note = None, note + " -> no alert (store reopening after a closure)"
            if why and warming:
                why, note = None, note + " -> no alert (still learning after start)"
            if why and (why == "back in stock" or why.startswith("fresh case")) and dipping:
                why, note = None, note + " -> no alert (store looks closed right now)"
            if why:
                out.append((p, why))
                note += " -> ALERT SENT" if not get_meta(state).get("paused") else " -> PAUSED (logged only)"
                if record_history:
                    log_history(name, why, p, priority=p.get("priority", False))
            if note:
                log.info("[%s] %s: %s", name, note, nm)
            first = rec.get("first_seen", now) if rec else now
            cars[k] = {
                "name": nm,
                "in_stock_at": now,
                "oos_at": None,
                "first_seen": first,
                "last_inventory": p.get("inventory"),
                "last_price": p.get("price", ""),
                "last_price_num": p.get("price_num"),
            }
        elif p["in_stock"] is False:
            rec = cars.setdefault(k, {
                "name": nm,
                "in_stock_at": 0,
                "oos_at": None,
                "first_seen": now,
            })
            if not rec.get("oos_at") or rec.get("in_stock_at", 0) > rec["oos_at"]:
                rec["oos_at"] = now
                if rec.get("in_stock_at"):
                    log.info("[%s] STOCK-OUT (was in stock, now out of stock / coming soon): %s",
                             name, nm)
                    if record_history:
                        log_history(name, "out of stock", p, priority=p.get("priority", False))
    return out


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------
async def watch_address(cfg, checker, state, runtime, addr, once, interval, jitter, start_delay):
    """Check one address forever (or once). Each address runs in parallel."""
    name = addr["name"]
    failures = 0
    if not once and start_delay:
        await asyncio.sleep(start_delay)
    while True:
        t0 = time.time()
        try:
            prods = clean_products(cfg, await checker.check_address(addr), state)
            failures = 0
            runtime["checks"] += 1
            runtime["last_ok"][name] = time.time()
            runtime["latest"][name] = prods
        except Exception as e:
            failures += 1
            runtime["errors"] += 1
            log.error("[%s] check failed: %s", name, e)
            if failures == 10:
                await asyncio.to_thread(
                    send_alerts, cfg,
                    f"Hot Wheels bot: 10 checks in a row failed at {name}",
                    ["Blinkit may be blocking the bot. Check the logs."],
                    False,
                )
            if once:
                return
            await asyncio.sleep(interval + random.uniform(0, jitter))
            continue

        in_stock_now = {k: p for k, p in prods.items()
                        if p["in_stock"] is True or (p["in_stock"] is None and not p.get("watched"))}
        log.info("[%s] %d Hot Wheels listed, %d in stock (%.1fs)",
                 name, len(prods), len(in_stock_now), time.time() - t0)
        if once:
            print("\n".join([f"== {name} =="] + [f"   {fmt(p)}" for p in
                             sorted(prods.values(), key=lambda x: x["name"])]))

        if not prods:
            log.warning("[%s] got 0 results, ignoring this check", name)
        else:
            new = decide_alerts(cfg, state, name, prods, in_stock_now, time.time(),
                                record_history=not once)
            if new and not once:
                paused = get_meta(state).get("paused", False)
                has_priority = any(p.get("priority") for p, _ in new)
                quiet_silent = is_quiet_hours(cfg) and not has_priority
                plain_lines = [
                    f"- {'[PRIORITY] ' if p.get('priority') else ''}{p['name']} {p.get('price', '')}"
                    + (f" (qty:{p['inventory']})" if p.get("inventory") is not None else "")
                    + f" ({why})"
                    + (f"\n  {p['url']}" if p.get("url") else "")
                    for p, why in new
                ][:15]
                prefix = "🔥 " if has_priority else ""
                if len(new) == 1:
                    ev_label = new[0][1].capitalize()
                    title = f"{prefix}{name} · {ev_label}"
                    html_body = f"<b>{html.escape(title)}</b>\n\n" + _fmt_html_line(cfg, new[0][0], include_lookup=True)
                else:
                    title = f"{prefix}{name} · {len(new)} updates"
                    html_lines = [_fmt_html_line(cfg, p, why=why, include_lookup=False) for p, why in new[:15]]
                    if len(new) > 15:
                        html_lines.append(f"<i>+{len(new) - 15} more</i>")
                    search_link = f'<a href="{BLINKIT}/s/?q=hot%20wheels">Open Blinkit →</a>'
                    html_body = f"<b>{html.escape(title)}</b>\n\n" + "\n\n".join(html_lines) + f"\n\n{search_link}"

                # Send photo when a single drop has an image (or first priority drop)
                photo_url = None
                if len(new) == 1 and new[0][0].get("image_url"):
                    photo_url = new[0][0]["image_url"]
                else:
                    for p, _ in new:
                        if p.get("priority") and p.get("image_url"):
                            photo_url = p["image_url"]
                            break

                status_note = " (SUPPRESSED - PAUSED)" if paused else (" (QUIET - silent)" if quiet_silent else "")
                log.info("ALERT%s: %s\n%s", status_note, title, "\n".join(plain_lines))
                if not paused:
                    await asyncio.to_thread(
                        send_alerts, cfg, title, plain_lines + [BLINKIT + "/s/?q=hot%20wheels"],
                        not quiet_silent, html_body, photo_url, has_priority and not quiet_silent,
                        quiet_silent,
                    )
            save_state(state)
        if once:
            return
        await asyncio.sleep(max(0, interval - (time.time() - t0)) + random.uniform(0, jitter))


async def run(cfg, once=False, headless=True, dump=False):
    checker = Checker(cfg, headless=headless, dump=dump)
    await checker.start()
    state = load_state()
    runtime = {"started_at": time.time(), "checks": 0, "errors": 0, "last_ok": {}, "latest": {}}
    interval = max(30, int(cfg.get("poll_interval_seconds", 45)))
    jitter = int(cfg.get("jitter_seconds", 10))
    addrs = cfg["addresses"]
    tasks = [
        watch_address(cfg, checker, state, runtime, a, once, interval, jitter, i * interval / len(addrs))
        for i, a in enumerate(addrs)
    ]
    if not once:
        tasks.append(telegram_command_loop(cfg, state, runtime))
        tasks.append(daily_digest_loop(cfg, state, runtime))
    try:
        await asyncio.gather(*tasks)
    finally:
        await checker.stop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--show", action="store_true", help="show the browser window")
    ap.add_argument("--test-alert", action="store_true")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(HERE / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"),
        ],
    )
    cfg = load_config()
    if args.test_alert:
        test_html = (
            "<b>Test Alert</b>\n\n"
            "Telegram notifications are working.\n"
            "<i>Send /stock or /help anytime.</i>"
        )
        send_alerts(cfg, "Test alert from your Hot Wheels bot",
                    ["If you got this, alerts work."], html_body=test_html)
        return

    if not args.once:
        acquire_pid_lock()
    try:
        asyncio.run(run(cfg, once=args.once, headless=not args.show, dump=args.dump))
    except KeyboardInterrupt:
        log.info("Bot stopped by user")
    finally:
        if not args.once:
            release_pid_lock()


if __name__ == "__main__":
    main()
