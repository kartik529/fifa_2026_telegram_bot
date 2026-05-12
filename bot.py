"""
FIFA World Cup 2026 Ticket Price Alert Bot
Scrapes fifacollect.info every 30 minutes and sends Telegram alerts on price changes.
"""

import os
import json
import time
import logging
import asyncio
import threading
from datetime import datetime
from typing import Optional

import requests
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ["BOT_TOKEN"]          # Required env var
CHECK_INTERVAL = 30 * 60                      # 30 minutes in seconds
DATA_FILE = "price_data.json"                # Persists last-known prices
SOURCE_URL = "https://www.fifacollect.info/tickets/world-cup-2026/listings"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

# ── Storage helpers ───────────────────────────────────────────────────────────

def load_data() -> dict:
    """Load persisted price data and subscriber list."""
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {"prices": {}, "subscribers": [], "alerts": {}}


def save_data(data: dict) -> None:
    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=2)


# ── Scraper ───────────────────────────────────────────────────────────────────

def scrape_prices() -> Optional[dict]:
    """
    Scrape the FIFA Collect listings page and return a dict of:
        { "M1 CAT1": {"match": "...", "category": "...", "price": 5530.0, "face_value": 2140.0} }
    Returns None on failure.
    """
    try:
        resp = requests.get(SOURCE_URL, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error("Scrape failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    prices = {}

    # The table rows contain match info. We look for <tr> rows with price data.
    rows = soup.select("table tr")
    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 8:
            continue

        # Extract text from relevant columns
        match_text = cells[0].get_text(strip=True)
        category_text = cells[3].get_text(strip=True)
        face_val_text = cells[4].get_text(strip=True)
        starting_text = cells[7].get_text(strip=True)

        # Skip header-like or empty rows
        if not match_text or not starting_text:
            continue

        # Parse dollar values
        def parse_price(text: str) -> Optional[float]:
            text = text.replace("$", "").replace(",", "").strip()
            # Take only the first token (ignore trailing text like "18 hr ago")
            token = text.split()[0] if text else ""
            try:
                return float(token)
            except ValueError:
                return None

        price = parse_price(starting_text)
        face = parse_price(face_val_text)

        if price is None:
            continue

        key = f"{match_text[:30]} | {category_text}"
        prices[key] = {
            "match": match_text,
            "category": category_text,
            "price": price,
            "face_value": face,
            "updated": datetime.utcnow().isoformat(),
        }

    log.info("Scraped %d price entries", len(prices))
    return prices if prices else None


# ── Alert logic ───────────────────────────────────────────────────────────────

async def send_alert(app: Application, chat_id: int, message: str) -> None:
    try:
        await app.bot.send_message(
            chat_id=chat_id,
            text=message,
            parse_mode="HTML",
        )
    except Exception as e:
        log.error("Failed to send alert to %s: %s", chat_id, e)


async def check_and_notify(app: Application) -> None:
    """Core check: scrape → compare → alert subscribers."""
    log.info("Running price check…")
    data = load_data()
    old_prices = data.get("prices", {})
    custom_alerts = data.get("alerts", {})   # {chat_id: {key: threshold_pct}}
    subscribers = data.get("subscribers", [])

    new_prices = scrape_prices()
    if new_prices is None:
        log.warning("Could not fetch prices – skipping cycle.")
        return

    changes = []
    for key, info in new_prices.items():
        new_p = info["price"]
        old_info = old_prices.get(key)
        if old_info is None:
            continue  # first time seeing this match
        old_p = old_info["price"]
        if old_p == 0:
            continue

        pct_change = ((new_p - old_p) / old_p) * 100
        if abs(pct_change) >= 1:  # ignore sub-1% noise
            direction = "📉 DROP" if pct_change < 0 else "📈 HIKE"
            changes.append({
                "key": key,
                "match": info["match"],
                "category": info["category"],
                "old": old_p,
                "new": new_p,
                "pct": pct_change,
                "direction": direction,
            })

    if changes:
        # Build broadcast message
        lines = [f"<b>⚽ FIFA WC 2026 Ticket Price Alert</b>\n<i>{datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}</i>\n"]
        for c in changes:
            lines.append(
                f"{c['direction']} <b>{c['match']}</b> [{c['category']}]\n"
                f"   ${c['old']:,.0f} → <b>${c['new']:,.0f}</b>  ({c['pct']:+.1f}%)\n"
            )
        broadcast = "\n".join(lines)

        for chat_id in subscribers:
            # Check per-user threshold
            user_alerts = custom_alerts.get(str(chat_id), {})
            threshold = float(user_alerts.get("threshold", 1))
            filtered = [c for c in changes if abs(c["pct"]) >= threshold]
            if filtered:
                user_lines = [f"<b>⚽ FIFA WC 2026 Ticket Price Alert</b>\n<i>{datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}</i>\n"]
                for c in filtered:
                    user_lines.append(
                        f"{c['direction']} <b>{c['match']}</b> [{c['category']}]\n"
                        f"   ${c['old']:,.0f} → <b>${c['new']:,.0f}</b>  ({c['pct']:+.1f}%)\n"
                    )
                await send_alert(app, chat_id, "\n".join(user_lines))
    else:
        log.info("No significant price changes detected.")

    # Persist updated prices
    data["prices"] = new_prices
    save_data(data)


# ── Scheduler (runs in background thread) ────────────────────────────────────

def run_scheduler(app: Application, loop: asyncio.AbstractEventLoop) -> None:
    """Periodically call check_and_notify every CHECK_INTERVAL seconds."""
    while True:
        future = asyncio.run_coroutine_threadsafe(check_and_notify(app), loop)
        try:
            future.result(timeout=120)
        except Exception as e:
            log.error("Scheduler error: %s", e)
        time.sleep(CHECK_INTERVAL)


# ── Bot commands ──────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    data = load_data()
    if chat_id not in data["subscribers"]:
        data["subscribers"].append(chat_id)
        save_data(data)
        await update.message.reply_text(
            "✅ <b>Subscribed!</b> You'll receive FIFA WC 2026 ticket price alerts every time prices change (checked every 30 min).\n\n"
            "Use /help to see all commands.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("You're already subscribed! Use /help to see commands.")


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    data = load_data()
    if chat_id in data["subscribers"]:
        data["subscribers"].remove(chat_id)
        save_data(data)
        await update.message.reply_text("🔕 Unsubscribed. Use /start to re-subscribe anytime.")
    else:
        await update.message.reply_text("You're not subscribed.")


async def cmd_prices(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Show current top-10 cheapest listings."""
    data = load_data()
    prices = data.get("prices", {})
    if not prices:
        await update.message.reply_text("⏳ No price data yet. Please wait for the first check cycle.")
        return

    sorted_items = sorted(prices.items(), key=lambda x: x[1]["price"])[:10]
    lines = ["<b>⚽ FIFA WC 2026 — Cheapest 10 Listings</b>\n"]
    for key, info in sorted_items:
        fv = f"${info['face_value']:,.0f}" if info.get("face_value") else "N/A"
        lines.append(
            f"<b>{info['match']}</b> [{info['category']}]\n"
            f"  💰 <b>${info['price']:,.0f}</b>  (Face: {fv})\n"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_setalert(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Usage: /setalert <threshold_percent>"""
    chat_id = update.effective_chat.id
    try:
        threshold = float(ctx.args[0])
        if threshold < 0.1 or threshold > 100:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text(
            "Usage: /setalert <percent>\nExample: /setalert 5  → alert when price changes ≥5%"
        )
        return

    data = load_data()
    if "alerts" not in data:
        data["alerts"] = {}
    data["alerts"][str(chat_id)] = {"threshold": threshold}
    # Auto-subscribe if not already
    if chat_id not in data["subscribers"]:
        data["subscribers"].append(chat_id)
    save_data(data)
    await update.message.reply_text(
        f"✅ Alert threshold set to <b>{threshold}%</b>. You'll be alerted when any ticket price changes by at least {threshold}%.",
        parse_mode="HTML",
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    data = load_data()
    subscribed = chat_id in data["subscribers"]
    threshold = data.get("alerts", {}).get(str(chat_id), {}).get("threshold", 1)
    total_listings = len(data.get("prices", {}))
    last_updated = "Never"
    if data.get("prices"):
        any_info = next(iter(data["prices"].values()))
        last_updated = any_info.get("updated", "Unknown")

    await update.message.reply_text(
        f"<b>📊 Bot Status</b>\n\n"
        f"Subscribed: {'✅ Yes' if subscribed else '❌ No'}\n"
        f"Alert threshold: <b>{threshold}%</b>\n"
        f"Total listings tracked: <b>{total_listings}</b>\n"
        f"Last price check: <b>{last_updated}</b>\n"
        f"Check interval: <b>30 minutes</b>",
        parse_mode="HTML",
    )


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Force an immediate price check."""
    await update.message.reply_text("🔄 Running manual price check…")
    app = ctx.application
    await check_and_notify(app)
    await update.message.reply_text("✅ Manual check complete. Any changes have been sent to all subscribers.")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "<b>⚽ FIFA WC 2026 Ticket Bot — Commands</b>\n\n"
        "/start — Subscribe to price alerts\n"
        "/stop — Unsubscribe from alerts\n"
        "/prices — Show current cheapest 10 listings\n"
        "/setalert <b>&lt;%&gt;</b> — Set your alert threshold (e.g. /setalert 5)\n"
        "/check — Force an immediate price check now\n"
        "/status — See your subscription & bot status\n"
        "/help — Show this help message\n\n"
        "<i>Prices are checked every 30 minutes from the official FIFA Collect marketplace.</i>",
        parse_mode="HTML",
    )


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()

    # Register commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("prices", cmd_prices))
    app.add_handler(CommandHandler("setalert", cmd_setalert))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("help", cmd_help))

    log.info("Bot starting up…")

    # Run an initial price check to populate data immediately
    async def post_init(application: Application) -> None:
        await check_and_notify(application)

    app.post_init = post_init

    # Start background scheduler thread
    loop = asyncio.new_event_loop()

    def start_scheduler():
        # Give the main event loop time to spin up
        time.sleep(5)
        main_loop = asyncio.get_event_loop()
        run_scheduler(app, main_loop)

    scheduler_thread = threading.Thread(target=start_scheduler, daemon=True)
    scheduler_thread.start()

    # Run the bot (long polling — no webhook needed)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
