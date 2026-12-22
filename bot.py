import asyncio, random, sqlite3, time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

TOKEN = "6178532831:AAHL2gn279a6xStO31b4tOlwjkUpIOZuW1I"

def db():
    con = sqlite3.connect("nico.db")
    con.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, balance REAL DEFAULT 0, last_mine INTEGER DEFAULT 0, refs INTEGER DEFAULT 0)")
    return con

def get_user(uid):
    con = db(); cur = con.cursor()
    cur.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (uid,))
    con.commit()
    cur.execute("SELECT balance, last_mine, refs FROM users WHERE id=?", (uid,))
    r = cur.fetchone(); con.close(); return r

def add_balance(uid, amt):
    con = db(); con.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid)); con.commit(); con.close()

def keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⛏️ Mine", callback_data="mine"), InlineKeyboardButton("💰 Balance", callback_data="balance")],
        [InlineKeyboardButton("🎡 Spin Wheel", callback_data="wheel"), InlineKeyboardButton("👥 Invite", callback_data="invite")],
        [InlineKeyboardButton("📋 Tasks", callback_data="tasks"), InlineKeyboardButton("💸 Withdraw", callback_data="withdraw")]
    ])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    get_user(uid)
    if context.args and context.args[0].isdigit():
        ref = int(context.args[0])
        if ref != uid:
            add_balance(ref, 50)
            con = db(); con.execute("UPDATE users SET refs=refs+1 WHERE id=?", (ref,)); con.commit(); con.close()
    await update.message.reply_text("👋 Welcome to *NICO Mining* 💎\n\nMine free NICO coins every hour!\n\n⛏️ Mine every 60 min\n🎡 Spin & Win\n👥 Invite = +50 NICO", parse_mode="Markdown", reply_markup=keyboard())

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer(); uid = q.from_user.id
    bal, last, refs = get_user(uid)
    if q.data == "balance":
        await q.edit_message_text(f"💰 Your Balance: *{bal:.2f} NICO*\n👥 Referrals: {refs}", parse_mode="Markdown", reply_markup=keyboard())
    elif q.data == "mine":
        now = int(time.time())
        if now - last < 3600:
            left = (3600 - (now-last))//60
            await q.edit_message_text(f"⏳ Wait {left} min to mine again!", reply_markup=keyboard())
        else:
            amt = random.uniform(5, 15)
            add_balance(uid, amt)
            con = db(); con.execute("UPDATE users SET last_mine=? WHERE id=?", (now, uid)); con.commit(); con.close()
            await q.edit_message_text(f"⛏️ Mined! *+{amt:.2f} NICO* 💎\nCome back in 1 hour!", parse_mode="Markdown", reply_markup=keyboard())
    elif q.data == "wheel":
        prize = random.choice([0, 5, 10, 20, 50, 100])
        add_balance(uid, prize)
        await q.edit_message_text(f"🎡 Wheel: You won *{prize} NICO*! 🎉", parse_mode="Markdown", reply_markup=keyboard())
    elif q.data == "invite":
        link = f"https://t.me/samr1bot?start={uid}"
        await q.edit_message_text(f"👥 Invite friends & earn +50 NICO each!\n\nYour link:\n{link}", reply_markup=keyboard())
    elif q.data == "tasks":
        await q.edit_message_text("📋 Daily Tasks:\n✅ Join Channel - +100 NICO\n✅ Invite 3 Friends - +150 NICO\n✅ Mine 5 Times - +50 NICO", reply_markup=keyboard())
    elif q.data == "withdraw":
        await q.edit_message_text(f"💸 Withdraw\nMin: 1000 NICO\nYour balance: {bal:.2f} NICO\n\nSend your TON Wallet to request.", reply_markup=keyboard())

if __name__ == "__main__":
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button))
    print("NICO Bot Running...")
    app.run_polling()
