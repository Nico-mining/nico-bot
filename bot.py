import os
import random
import sqlite3
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters

TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = 123456789  # حط ايديك هون اذا بدك
DB = "bot.db"

# ===== قاعدة البيانات =====
conn = sqlite3.connect(DB, check_same_thread=False)
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, balance REAL DEFAULT 0, referrals INTEGER DEFAULT 0, invited_by INTEGER)")
cur.execute("CREATE TABLE IF NOT EXISTS pending (user_id INTEGER, type TEXT, amount REAL, proof TEXT)")
conn.commit()

def get_user(user_id):
    cur.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
    return cur.fetchone()

def add_user(user_id, username, invited_by=None):
    if not get_user(user_id):
        cur.execute("INSERT INTO users VALUES (?,?,?,?,?)", (user_id, username, 0, 0, invited_by))
        if invited_by and get_user(invited_by):
            cur.execute("UPDATE users SET referrals = referrals + 1, balance = balance + 5 WHERE user_id=?", (invited_by,))
        conn.commit()

def main_keyboard(user_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 رصيدي", callback_data="balance"), InlineKeyboardButton("👥 دعوة أصدقاء", callback_data="invite")],
        [InlineKeyboardButton("⚡ شحن", callback_data="charge"), InlineKeyboardButton("💸 سحب", callback_data="withdraw")],
        [InlineKeyboardButton("🛒 المتجر", callback_data="shop"), InlineKeyboardButton("📞 الدعم", callback_data="support")],
    ])

# ===== /start =====
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    invited_by = None
    if context.args:
        try:
            invited_by = int(context.args[0])
            if invited_by == user.id:
                invited_by = None
        except:
            pass

    add_user(user.id, user.username or user.first_name, invited_by)

    text = (
        "🖤  أهلاً فيك ببوت NICO | نيكو ✨\n\n"
        "🔥 أفضل بوت لربح الرصيد\n"
        "💎 ادعِ أصدقائك واربح على كل دعوة\n"
        "⚡ شحن فوري وسحب سريع\n\n"
        "اختر من القائمة بالأسفل 👇"
    )
    try:
        await update.message.reply_photo(
            photo="https://i.ibb.co/0jQ7Z8v/nico.jpg",
            caption=text,
            reply_markup=main_keyboard(user.id)
        )
    except:
        await update.message.reply_text(text, reply_markup=main_keyboard(user.id))

# ===== الأزرار =====
async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data
    u = get_user(user_id)

    if data == "balance":
        bal = u[2] if u else 0
        ref = u[3] if u else 0
        await query.message.reply_text(f"💰 رصيدك: {bal}$\n👥 دعواتك: {ref}", reply_markup=main_keyboard(user_id))

    elif data == "invite":
        link = f"https://t.me/{context.bot.username}?start={user_id}"
        await query.message.reply_text(f"👥 رابط دعوتك:\n{link}\n\nعلى كل صديق بيدخل من رابطك بتربح 5$", reply_markup=main_keyboard(user_id))

    elif data == "charge":
        await query.message.reply_text("⚡ للشحن تواصل مع الدعم:\n@NicoSupport", reply_markup=main_keyboard(user_id))

    elif data == "withdraw":
        bal = u[2] if u else 0
        if bal < 10:
            await query.message.reply_text(f"❌ رصيدك {bal}$، الحد الأدنى للسحب 10$", reply_markup=main_keyboard(user_id))
        else:
            await query.message.reply_text("💸 ابعت رقم محفظتك للسحب، وسيتم التواصل معك.", reply_markup=main_keyboard(user_id))

    elif data == "shop":
        await query.message.reply_text("🛒 المتجر قريباً...", reply_markup=main_keyboard(user_id))

    elif data == "support":
        await query.message.reply_text("📞 الدعم: @NicoSupport", reply_markup=main_keyboard(user_id))

    elif data == "back":
        await query.message.reply_text("🏠 القائمة الرئيسية", reply_markup=main_keyboard(user_id))

# ===== تشغيل =====
def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button))
    print("Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
