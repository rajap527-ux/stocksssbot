import os
import re
import io
import sqlite3
import logging
import asyncio
from datetime import datetime, time
from zoneinfo import ZoneInfo

import feedparser
import yfinance as yf
import pandas as pd
import matplotlib.pyplot as plt
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)

# =========================
# CONFIG
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Dubai")
DB_FILE = os.getenv("DB_FILE", "bot.db")

# Optional: put your own IPO/GMP/bond RSS sources here.
# GMP is unofficial; always verify manually.
RSS_SOURCES = {
    "market": [
        "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
        "https://www.moneycontrol.com/rss/marketreports.xml",
    ],
    "ipo": [
        "https://www.chittorgarh.com/rss/ipo.xml",
    ],
    "bonds": [
        "https://economictimes.indiatimes.com/markets/bonds/rssfeeds/2146842.cms",
    ]
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# =========================
# DATABASE
# =========================
def db():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    cur = con.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS portfolio (
        user_id INTEGER,
        symbol TEXT,
        qty REAL,
        buy_price REAL,
        added_at TEXT,
        PRIMARY KEY(user_id, symbol)
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS alerts (
        user_id INTEGER PRIMARY KEY,
        enabled INTEGER DEFAULT 1,
        alert_hour INTEGER DEFAULT 9,
        alert_minute INTEGER DEFAULT 0,
        alert_type TEXT DEFAULT 'daily'
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS watchlist (
        user_id INTEGER,
        symbol TEXT,
        PRIMARY KEY(user_id, symbol)
    )
    """)
    con.commit()
    con.close()


def upsert_alert(user_id: int, hour: int, minute: int, enabled: int = 1):
    con = db()
    con.execute("""
    INSERT INTO alerts(user_id, enabled, alert_hour, alert_minute)
    VALUES(?, ?, ?, ?)
    ON CONFLICT(user_id) DO UPDATE SET
    enabled=excluded.enabled,
    alert_hour=excluded.alert_hour,
    alert_minute=excluded.alert_minute
    """, (user_id, enabled, hour, minute))
    con.commit()
    con.close()


def get_alerts():
    con = db()
    rows = con.execute("SELECT * FROM alerts WHERE enabled=1").fetchall()
    con.close()
    return rows


# =========================
# UTILS
# =========================
def disclaimer():
    return "\n\n⚠️ Educational analysis only. Not SEBI-registered investment advice. Verify before investing."

def normalize_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if "." not in s and not s.startswith("^"):
        # Default Indian NSE symbol
        s = s + ".NS"
    return s

def money(x):
    try:
        return f"₹{x:,.2f}"
    except Exception:
        return str(x)

def pct(x):
    try:
        return f"{x:.2f}%"
    except Exception:
        return str(x)


# =========================
# MARKET DATA
# =========================
def fetch_stock(symbol: str):
    symbol = normalize_symbol(symbol)
    t = yf.Ticker(symbol)
    hist = t.history(period="1y", interval="1d")
    info = {}
    try:
        info = t.info or {}
    except Exception:
        pass
    if hist.empty:
        return None, None, None
    return symbol, hist, info


def stock_analysis(symbol: str):
    symbol, hist, info = fetch_stock(symbol)
    if hist is None:
        return f"Stock not found. Try format: RELIANCE.NS, TCS.NS, INFY.NS"

    close = hist["Close"]
    current = float(close.iloc[-1])
    sma50 = float(close.rolling(50).mean().iloc[-1]) if len(close) >= 50 else current
    sma200 = float(close.rolling(200).mean().iloc[-1]) if len(close) >= 200 else current
    high_52 = float(close.max())
    low_52 = float(close.min())

    trend = "Positive" if current > sma50 > sma200 else "Neutral" if current > sma50 else "Weak"
    risk = "Low/Medium" if trend == "Positive" else "Medium/High"

    buy_low = current * 0.97
    buy_high = current * 1.01
    target_low = current * 1.08
    target_high = current * 1.15
    stop_loss = current * 0.92

    pe = info.get("trailingPE", "NA")
    name = info.get("longName", symbol)

    return f"""
📈 Stock Analysis: {name} ({symbol})

Current Price: {money(current)}
52W Low / High: {money(low_52)} / {money(high_52)}
50-DMA: {money(sma50)}
200-DMA: {money(sma200)}
PE: {pe}

Trend: {trend}
Risk: {risk}

Suggested Action: {"WATCH / BUY NEAR ZONE" if trend != "Weak" else "WAIT / AVOID FRESH ENTRY"}
Buy Zone: {money(buy_low)} – {money(buy_high)}
Target/Sell Zone: {money(target_low)} – {money(target_high)}
Estimated Review Period: 2–4 months
Stop Loss: {money(stop_loss)}

Why:
1. Trend checked using 50-DMA and 200-DMA.
2. Target is estimated as a zone, not guaranteed.
3. Final decision should include latest results/news.
""".strip() + disclaimer()


# =========================
# PORTFOLIO
# =========================
def add_stock(user_id, symbol, qty, buy_price):
    symbol = normalize_symbol(symbol)
    con = db()
    con.execute("""
    INSERT INTO portfolio(user_id, symbol, qty, buy_price, added_at)
    VALUES(?, ?, ?, ?, ?)
    ON CONFLICT(user_id, symbol) DO UPDATE SET
    qty=excluded.qty,
    buy_price=excluded.buy_price
    """, (user_id, symbol, qty, buy_price, datetime.now().isoformat()))
    con.commit()
    con.close()
    return symbol


def remove_stock(user_id, symbol):
    symbol = normalize_symbol(symbol)
    con = db()
    con.execute("DELETE FROM portfolio WHERE user_id=? AND symbol=?", (user_id, symbol))
    con.commit()
    con.close()
    return symbol


def portfolio_rows(user_id):
    con = db()
    rows = con.execute("SELECT * FROM portfolio WHERE user_id=?", (user_id,)).fetchall()
    con.close()
    return rows


def portfolio_summary(user_id):
    rows = portfolio_rows(user_id)
    if not rows:
        return "Portfolio empty. Add stock like:\n/addstock TCS.NS 10 3400"

    total_invested = 0
    total_current = 0
    lines = ["💼 Portfolio Summary\n"]

    for r in rows:
        symbol = r["symbol"]
        qty = float(r["qty"])
        buy = float(r["buy_price"])
        fetched = fetch_stock(symbol)
        if fetched[1] is None:
            continue
        current = float(fetched[1]["Close"].iloc[-1])
        invested = qty * buy
        value = qty * current
        pl = value - invested
        ret = (pl / invested * 100) if invested else 0

        total_invested += invested
        total_current += value

        action = "HOLD" if ret > -8 else "REVIEW / REDUCE RISK"
        lines.append(
            f"{symbol}\n"
            f"Qty: {qty:g} | Buy: {money(buy)} | Current: {money(current)}\n"
            f"P&L: {money(pl)} ({pct(ret)}) | Action: {action}\n"
        )

    total_pl = total_current - total_invested
    total_ret = (total_pl / total_invested * 100) if total_invested else 0

    header = (
        f"Invested: {money(total_invested)}\n"
        f"Current Value: {money(total_current)}\n"
        f"Total P&L: {money(total_pl)} ({pct(total_ret)})\n\n"
    )
    return header + "\n".join(lines) + disclaimer()


def create_portfolio_graph(user_id):
    rows = portfolio_rows(user_id)
    if not rows:
        return None

    data = []
    for r in rows:
        symbol = r["symbol"]
        qty = float(r["qty"])
        buy = float(r["buy_price"])
        fetched = fetch_stock(symbol)
        if fetched[1] is None:
            continue
        current = float(fetched[1]["Close"].iloc[-1])
        invested = qty * buy
        value = qty * current
        data.append({"symbol": symbol.replace(".NS", ""), "P&L": value - invested})

    if not data:
        return None

    df = pd.DataFrame(data)
    fig, ax = plt.subplots(figsize=(9, 5))
    ax.bar(df["symbol"], df["P&L"])
    ax.axhline(0)
    ax.set_title("Portfolio Stock-wise Profit / Loss")
    ax.set_xlabel("Stock")
    ax.set_ylabel("Profit / Loss")
    plt.xticks(rotation=30, ha="right")
    plt.tight_layout()

    bio = io.BytesIO()
    plt.savefig(bio, format="png", dpi=150)
    plt.close(fig)
    bio.seek(0)
    return bio


# =========================
# NEWS / IPO / BONDS
# =========================
def read_rss(urls, limit=6):
    items = []
    for url in urls:
        try:
            feed = feedparser.parse(url)
            for e in feed.entries[:limit]:
                items.append({
                    "title": e.get("title", ""),
                    "link": e.get("link", ""),
                    "summary": re.sub("<.*?>", "", e.get("summary", ""))[:250]
                })
        except Exception as ex:
            logger.warning("RSS error %s %s", url, ex)
    return items[:limit]


def news_impact():
    items = read_rss(RSS_SOURCES["market"], 6)
    if not items:
        return "No market news found right now."

    lines = ["📰 Market News Impact\n"]
    for i, it in enumerate(items, 1):
        title = it["title"]
        impact = "Medium"
        sectors = "Nifty/Sensex, sector-specific stocks"
        why = "This news may affect sentiment, FII flow, earnings expectation, or sector valuation."

        low = title.lower()
        if "crude" in low or "oil" in low:
            sectors = "Aviation, paints, tyres, OMC, upstream oil"
            why = "Crude movement affects inflation, margins and India import cost."
            impact = "High"
        elif "rbi" in low or "rate" in low:
            sectors = "Banks, NBFC, real estate, auto"
            why = "Interest-rate expectations affect lending, borrowing cost and valuations."
            impact = "High"
        elif "fed" in low or "dollar" in low:
            sectors = "IT, pharma, gold, INR, FII flows"
            why = "US rates and dollar movement influence foreign flows and currency-sensitive sectors."
            impact = "High"

        lines.append(
            f"{i}. {title}\n"
            f"Impact: {impact}\n"
            f"Affected: {sectors}\n"
            f"Why: {why}\n"
        )
    return "\n".join(lines) + disclaimer()


def ipo_gmp_info():
    items = read_rss(RSS_SOURCES["ipo"], 8)
    if not items:
        return (
            "IPO/GMP feed not available now.\n"
            "Use /ipoanalysis IPO_NAME after adding reliable sources.\n"
            "Note: GMP is unofficial and not guaranteed."
        )

    lines = ["📌 IPO / GMP Updates\n"]
    for i, it in enumerate(items, 1):
        lines.append(
            f"{i}. {it['title']}\n"
            f"Note: Check GMP, subscription, price band, valuation and RHP before applying.\n"
            f"Link: {it['link']}\n"
        )
    return "\n".join(lines) + "\n⚠️ GMP is unofficial grey-market data; not guaranteed." + disclaimer()


def bond_info():
    items = read_rss(RSS_SOURCES["bonds"], 6)
    if not items:
        return "No bond/NCD updates found right now."

    lines = ["🏦 Bond / NCD Updates\n"]
    for i, it in enumerate(items, 1):
        lines.append(
            f"{i}. {it['title']}\n"
            f"Check: rating, yield, tenure, liquidity, tax, issuer risk.\n"
        )
    return "\n".join(lines) + disclaimer()


# =========================
# STOCK SCREENER
# =========================
DEFAULT_SCREEN = [
    "RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS", "ICICIBANK.NS",
    "LT.NS", "SBIN.NS", "AXISBANK.NS", "BHARTIARTL.NS", "SUNPHARMA.NS",
    "TITAN.NS", "MARUTI.NS", "ULTRACEMCO.NS", "BAJFINANCE.NS"
]


def screen_stocks(mode="today"):
    results = []
    for symbol in DEFAULT_SCREEN:
        fetched = fetch_stock(symbol)
        if fetched[1] is None:
            continue
        hist = fetched[1]
        close = hist["Close"]
        current = float(close.iloc[-1])
        sma50 = float(close.rolling(50).mean().iloc[-1]) if len(close) >= 50 else current
        sma200 = float(close.rolling(200).mean().iloc[-1]) if len(close) >= 200 else current
        ret_3m = ((current / float(close.iloc[-60])) - 1) * 100 if len(close) > 60 else 0

        score = 0
        if current > sma50: score += 1
        if current > sma200: score += 1
        if sma50 > sma200: score += 1
        if ret_3m > 3: score += 1

        if mode in ["safe", "longterm"] and symbol in ["TCS.NS", "INFY.NS", "HDFCBANK.NS", "ICICIBANK.NS", "LT.NS"]:
            score += 1

        results.append({
            "symbol": symbol,
            "current": current,
            "score": score,
            "buy_low": current * 0.97,
            "buy_high": current * 1.01,
            "target_low": current * 1.08,
            "target_high": current * 1.15,
            "stop": current * 0.92
        })

    results = sorted(results, key=lambda x: x["score"], reverse=True)[:5]
    if not results:
        return "No stocks passed screening now."

    lines = [f"📊 Screened Stocks: {mode.upper()}\n"]
    for i, r in enumerate(results, 1):
        action = "WATCH / BUY NEAR ZONE" if r["score"] >= 3 else "WATCH ONLY"
        lines.append(
            f"{i}. {r['symbol']}\n"
            f"Current: {money(r['current'])}\n"
            f"Score: {r['score']}/5\n"
            f"Action: {action}\n"
            f"Buy Zone: {money(r['buy_low'])} – {money(r['buy_high'])}\n"
            f"Target/Sell Zone: {money(r['target_low'])} – {money(r['target_high'])}\n"
            f"Estimated Review Date: 2–4 months\n"
            f"Stop Loss: {money(r['stop'])}\n"
        )
    return "\n".join(lines) + disclaimer()


# =========================
# TELEGRAM HANDLERS
# =========================
MENU_TEXT = """
🤖 Stock Wealth Bot Commands

📈 Stocks
/price TCS.NS
/analyze RELIANCE.NS
/screen
/screen safe
/screen growth

💼 Portfolio
/addstock TCS.NS 10 3400
/portfolio
/graph
/holdsell
/removestock TCS.NS

🔔 Alerts
/dailyalert on
/dailyalert off
/setalert 9:00
/showalert

📰 News
/news
/marketimpact

📌 IPO / GMP / Bonds
/ipo
/gmp
/bonds

💰 Mutual Funds
/mf HDFC Balanced Advantage
/bestmf safe

❓ Ask
Type any question, example:
Is TCS good for long term?
""".strip()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📊 Screen Stocks", callback_data="screen")],
        [InlineKeyboardButton("💼 Portfolio", callback_data="portfolio"),
         InlineKeyboardButton("📈 Graph", callback_data="graph")],
        [InlineKeyboardButton("📰 News Impact", callback_data="news"),
         InlineKeyboardButton("📌 IPO/GMP", callback_data="ipo")],
        [InlineKeyboardButton("🏦 Bonds", callback_data="bonds")]
    ]
    await update.message.reply_text(MENU_TEXT, reply_markup=InlineKeyboardMarkup(keyboard))


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if q.data == "screen":
        await q.message.reply_text(screen_stocks())
    elif q.data == "portfolio":
        await q.message.reply_text(portfolio_summary(uid))
    elif q.data == "graph":
        img = create_portfolio_graph(uid)
        if img:
            await q.message.reply_photo(photo=img, caption="📈 Portfolio Graph")
        else:
            await q.message.reply_text("Portfolio empty. Add stock using /addstock TCS.NS 10 3400")
    elif q.data == "news":
        await q.message.reply_text(news_impact())
    elif q.data == "ipo":
        await q.message.reply_text(ipo_gmp_info())
    elif q.data == "bonds":
        await q.message.reply_text(bond_info())


async def price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Use: /price TCS.NS")
        return
    symbol = normalize_symbol(context.args[0])
    fetched = fetch_stock(symbol)
    if fetched[1] is None:
        await update.message.reply_text("Stock not found.")
        return
    current = float(fetched[1]["Close"].iloc[-1])
    await update.message.reply_text(f"{symbol} current price: {money(current)}")


async def analyze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Use: /analyze RELIANCE.NS")
        return
    await update.message.reply_text(stock_analysis(context.args[0]))


async def screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.args[0].lower() if context.args else "today"
    await update.message.reply_text(screen_stocks(mode))


async def addstock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        symbol, qty, buy = context.args[0], float(context.args[1]), float(context.args[2])
        symbol = add_stock(update.effective_user.id, symbol, qty, buy)
        await update.message.reply_text(f"✅ Added/updated {symbol}: Qty {qty:g}, Buy {money(buy)}")
    except Exception:
        await update.message.reply_text("Use: /addstock TCS.NS 10 3400")


async def removestock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Use: /removestock TCS.NS")
        return
    symbol = remove_stock(update.effective_user.id, context.args[0])
    await update.message.reply_text(f"✅ Removed {symbol}")


async def portfolio_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(portfolio_summary(update.effective_user.id))


async def graph_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    img = create_portfolio_graph(update.effective_user.id)
    if img:
        await update.message.reply_photo(photo=img, caption="📈 Portfolio Stock-wise P&L Graph")
    else:
        await update.message.reply_text("Portfolio empty. Add stock using /addstock TCS.NS 10 3400")


async def news_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(news_impact())


async def ipo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(ipo_gmp_info())


async def bonds_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(bond_info())


async def setalert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Use: /setalert 9:00 or /setalert 18:30")
        return
    txt = " ".join(context.args)
    m = re.search(r"(\d{1,2})[:.](\d{2})", txt)
    if not m:
        await update.message.reply_text("Use time format: /setalert 9:00")
        return
    hour = int(m.group(1))
    minute = int(m.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        await update.message.reply_text("Invalid time. Use 24-hour format, example /setalert 9:00")
        return
    upsert_alert(update.effective_user.id, hour, minute, 1)
    reschedule_jobs(context.application)
    await update.message.reply_text(f"✅ Daily alert set for {hour:02d}:{minute:02d} UAE time.")


async def dailyalert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    arg = context.args[0].lower() if context.args else "on"
    con = db()
    if arg == "off":
        con.execute("UPDATE alerts SET enabled=0 WHERE user_id=?", (uid,))
        con.commit()
        con.close()
        reschedule_jobs(context.application)
        await update.message.reply_text("❌ Daily alerts turned off.")
    else:
        con.execute("""
        INSERT INTO alerts(user_id, enabled, alert_hour, alert_minute)
        VALUES(?, 1, 9, 0)
        ON CONFLICT(user_id) DO UPDATE SET enabled=1
        """, (uid,))
        con.commit()
        con.close()
        reschedule_jobs(context.application)
        await update.message.reply_text("✅ Daily alerts turned on. Default time: 09:00 UAE. Change using /setalert 8:45")


async def showalert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    con = db()
    row = con.execute("SELECT * FROM alerts WHERE user_id=?", (update.effective_user.id,)).fetchone()
    con.close()
    if not row:
        await update.message.reply_text("No alert set. Use /setalert 9:00")
        return
    status = "ON" if row["enabled"] else "OFF"
    await update.message.reply_text(f"🔔 Alert: {status}\nTime: {row['alert_hour']:02d}:{row['alert_minute']:02d} UAE")


async def mf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💰 Mutual fund module Phase-1:\n"
        "Use AMFI NAV source for live NAV.\n"
        "For now, ask: /bestmf safe or /bestmf growth\n\n"
        "Safe: Balanced Advantage / Short Duration Debt / Large Cap Index\n"
        "Growth: Flexi Cap / Large & Mid Cap / Nifty 50 Index\n" + disclaimer()
    )


async def bestmf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    risk = context.args[0].lower() if context.args else "safe"
    if risk == "growth":
        text = "Growth MF categories: Flexi Cap, Large & Mid Cap, Nifty Next 50, Mid Cap. Use SIP and 5+ years."
    else:
        text = "Safe MF categories: Nifty 50 Index, Balanced Advantage, Short Duration Debt, Conservative Hybrid."
    await update.message.reply_text(text + disclaimer())


async def holdsell_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(portfolio_summary(update.effective_user.id))


async def unknown_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.lower()
    if text in ["hi", "hello", "menu", "commands", "help"]:
        await start(update, context)
    else:
        await update.message.reply_text(
            "I can answer using commands now. Use /help to see menu.\n\n"
            "For AI free-text Q&A, connect OpenAI/Gemini API in Phase-2."
        )


# =========================
# ALERT JOBS
# =========================
async def send_daily_alert(app: Application, user_id: int):
    msg = (
        "🔔 Daily Market Alert\n\n"
        + screen_stocks("today")
        + "\n\n"
        + news_impact()
        + "\n\n"
        + "📌 IPO/GMP:\nUse /ipo for latest IPO/GMP updates.\n\n"
        + "🏦 Bonds:\nUse /bonds for bond/NCD updates."
    )
    try:
        await app.bot.send_message(chat_id=user_id, text=msg[:3900])
    except Exception as ex:
        logger.warning("Alert send failed: %s", ex)


def reschedule_jobs(app: Application):
    scheduler = app.bot_data.get("scheduler")
    if not scheduler:
        return
    scheduler.remove_all_jobs()
    for row in get_alerts():
        user_id = row["user_id"]
        hour = row["alert_hour"]
        minute = row["alert_minute"]
        scheduler.add_job(
            send_daily_alert,
            CronTrigger(hour=hour, minute=minute, timezone=ZoneInfo(TIMEZONE)),
            args=[app, user_id],
            id=f"daily_{user_id}",
            replace_existing=True
        )


async def post_init(app: Application):
    scheduler = AsyncIOScheduler(timezone=ZoneInfo(TIMEZONE))
    app.bot_data["scheduler"] = scheduler
    scheduler.start()
    reschedule_jobs(app)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable missing.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CallbackQueryHandler(button))

    app.add_handler(CommandHandler("price", price))
    app.add_handler(CommandHandler("analyze", analyze))
    app.add_handler(CommandHandler("screen", screen))

    app.add_handler(CommandHandler("addstock", addstock_cmd))
    app.add_handler(CommandHandler("removestock", removestock_cmd))
    app.add_handler(CommandHandler("portfolio", portfolio_cmd))
    app.add_handler(CommandHandler("graph", graph_cmd))
    app.add_handler(CommandHandler("holdsell", holdsell_cmd))

    app.add_handler(CommandHandler(["news", "marketimpact"], news_cmd))
    app.add_handler(CommandHandler(["ipo", "gmp", "openipo"], ipo_cmd))
    app.add_handler(CommandHandler(["bonds", "openbonds"], bonds_cmd))

    app.add_handler(CommandHandler("setalert", setalert_cmd))
    app.add_handler(CommandHandler("dailyalert", dailyalert_cmd))
    app.add_handler(CommandHandler("showalert", showalert_cmd))

    app.add_handler(CommandHandler("mf", mf_cmd))
    app.add_handler(CommandHandler("bestmf", bestmf_cmd))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_text))

    logger.info("Bot running...")
    app.run_polling()


if __name__ == "__main__":
    main()