import os
import threading
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
import sqlite3

TOKEN = os.environ.get("BOT_TOKEN")
DB = "bot.db"

# --- Flask مشان Render المجاني ما يطفي الخدمة ---
app_flask = Flask(__name__)
@app_flask.route('/')
def home():
    return "Bot is running!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app_flask.run(host="0.0.0.0", port=port)

# --- قاعدة البيانات ---
conn = sqlite3.connect(DB, check_same_thread=False)
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, balance REAL DEFAULT 0, referrals INTEGER DEFAULT 0, invited_by INTEGER)")
conn.commit()

def get_user(uid):
    cur.execute("SELECT * FROM users WHERE user_id=?", (uid,))
    return cur.fetchone()

def add_user(uid, username, invited_by=None):
    if not get_user(uid):
        cur.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid, username, 0, 0, invited_by))
        if invited_by and get_user(invited_by):
            cur.execute("UPDATE users SET referrals=referrals+1, balance=balance+5 WHERE user_id=?", (invited_by,))
        conn.commit()

def kb(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 رصيدي", callback_data="balance"), InlineKeyboardButton("👥 دعوة", callback_data="invite")],
        [InlineKeyboardButton("⚡ شحن", callback_data="charge"), InlineKeyboardButton("💸 سحب", callback_data="withdraw")],
        [InlineKeyboardButton("📞 الدعم", callback_data="support")],
    ])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    invited_by = None
    if context.args:
        try:
            invited_by = int(context.args[0])
            if invited_by == user.id: invited_by = None
        except: pass
    add_user(user.id, user.username or user.first_name, invited_by)
    text = "🖤 أهلاً فيك ببوت NICO | نيكو ✨\n\n🔥 ادعِ أصدقائك واربح على كل دعوة\n⚡ شحن فوري وسحب سريع\n\nاختر من القائمة 👇"
    try:
        await update.message.reply_photo(photo="https://i.ibb.co/0jQ7Z8v/nico.jpg", caption=text, reply_markup=kb(user.id))
    except:
        await update.message.reply_text(text, reply_markup=kb(user.id))

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    u = get_user(uid)
    if q.data == "balance":
        await q.message.reply_text(f"💰 رصيدك: {u[2] if u else 0}$\n👥 دعواتك: {u[3] if u else 0}", reply_markup=kb(uid))
    elif q.data == "invite":
        await q.message.reply_text(f"👥 رابطك:\nhttps://t.me/{context.bot.username}?start={uid}\n\nعلى كل صديق 5$", reply_markup=kb(uid))
    elif q.data == "charge":
        await q.message.reply_text("⚡ للشحن: @NicoSupport", reply_markup=kb(uid))
    elif q.data == "withdraw":
        bal = u[2] if u else 0
        if bal < 10:
            await q.message.reply_text(f"❌ رصيدك {bal}$، الحد الأدنى 10$", reply_markup=kb(uid))
        else:
            await q.message.reply_text("💸 ابعت رقم محفظتك", reply_markup=kb(uid))
    elif q.data == "support":
        await q.message.reply_text("📞 الدعم: @NicoSupport", reply_markup=kb(uid))

def main():
    threading.Thread(target=run_flask, daemon=True).start()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button))
    print("Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
