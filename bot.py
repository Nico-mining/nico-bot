from flask import Flask
import threading
app = Flask(__name__)
@app.route('/')
def home():
    return "Bot is alive"
def run_web():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
import os, random, sqlite3, time
threading.Thread(target=run_web, daemon=True).start()
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN")
DB = "bot.db"
COOLDOWN = 60

def db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, balance REAL DEFAULT 0, last_mine INTEGER DEFAULT 0, ref INTEGER DEFAULT 0)")
    c.commit()
    return c

def get_user(uid):
    c = db()
    r = c.execute("SELECT balance, last_mine FROM users WHERE id=?", (uid,)).fetchone()
    if not r:
        c.execute("INSERT INTO users (id) VALUES (?)", (uid,))
        c.commit()
        r = (0, 0)
    c.close()
    return r

def add_balance(uid, amount):
    c = db()
    c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, uid))
    c.commit()
    c.close()

def menu():
    kb = [
        [InlineKeyboardButton("⛏️ تعدين", callback_data="mine")],
        [InlineKeyboardButton("💰 رصيدي", callback_data="balance"), InlineKeyboardButton("🏆 الترتيب", callback_data="top")],
        [InlineKeyboardButton("💸 سحب", callback_data="withdraw")]
    ]
    return InlineKeyboardMarkup(kb)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    get_user(uid)
    if context.args:
        try:
            ref = int(context.args[0])
            if ref != uid:
                add_balance(ref, 50)
        except: pass
    await update.message.reply_text("👋 أهلاً فيك ببوت التعدين NICO!\n\n⛏️ عدن واجمع نقاط وحولها لأرباح\nكل تعدينة = نقاط عشوائية", reply_markup=menu())

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    bal, last = get_user(uid)
    if q.data == "mine":
        now = int(time.time())
        if now - last < COOLDOWN:
            await q.edit_message_text(f"⏳ انتظر {COOLDOWN - (now-last)} ثانية قبل التعدين التالي", reply_markup=menu())
            return
        reward = round(random.uniform(5, 25), 2)
        c = db()
        c.execute("UPDATE users SET balance=balance+?, last_mine=? WHERE id=?", (reward, now, uid))
        c.commit()
        c.close()
        await q.edit_message_text(f"⛏️ عدنت وحصلت على +{reward} NICO!\n💰 رصيدك: {round(bal+reward,2)}", reply_markup=menu())
    elif q.data == "balance":
        await q.edit_message_text(f"💰 رصيدك: {round(bal,2)} NICO", reply_markup=menu())
    elif q.data == "top":
        c = db()
        rows = c.execute("SELECT id, balance FROM users ORDER BY balance DESC LIMIT 5").fetchall()
        c.close()
        txt = "🏆 Top 5:\n"
        for i, r in enumerate(rows, 1):
            txt += f"{i}. {r[0]} - {round(r[1],2)}\n"
        await q.edit_message_text(txt, reply_markup=menu())
    elif q.data == "withdraw":
        await q.edit_message_text("💸 للسحب راسل الأدمن: @Nico_mining", reply_markup=menu())

def main():
    import asyncio
    try:
        asyncio.set_event_loop(asyncio.new_event_loop())
    except Exception:
        pass
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button))
    print("Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
