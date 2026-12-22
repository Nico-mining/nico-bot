import os, threading, time, sqlite3, random
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN")
DB = "bot.db"

app_flask = Flask(__name__)
@app_flask.route('/')
def home(): return "NICO Mining Running!"
def run_flask():
    app_flask.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

conn = sqlite3.connect(DB, check_same_thread=False)
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, balance REAL DEFAULT 0, mined REAL DEFAULT 0, referrals INTEGER DEFAULT 0, last_mine INTEGER DEFAULT 0, last_spin INTEGER DEFAULT 0, tasks TEXT DEFAULT '')")
conn.commit()

def get_user(uid):
    cur.execute("SELECT * FROM users WHERE user_id=?", (uid,))
    return cur.fetchone()
def add_user(uid, username, invited_by=None):
    if not get_user(uid):
        # اول ما يفوت جديد ياخد 100 هدية متل الصورة
        cur.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?,?)", (uid, username, 100, 0, 0, 0, 0, ""))
        if invited_by and get_user(invited_by):
            cur.execute("UPDATE users SET referrals=referrals+1, balance=balance+50 WHERE user_id=?", (invited_by,))
        conn.commit()
def add_bal(uid, amt):
    cur.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amt, uid)); conn.commit()

def main_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⛏️ Mine", callback_data="mine")],
        [InlineKeyboardButton("🎡 Spin Wheel", callback_data="spin")],
        [InlineKeyboardButton("📋 Tasks", callback_data="tasks"), InlineKeyboardButton("👥 Invite", callback_data="invite")],
        [InlineKeyboardButton("💸 Withdraw", callback_data="withdraw")],
    ])

def home_text(user, u):
    return (
        f"👋 Welcome, {user.first_name}!\n"
        f"🪙 NICO Balance: {u[2]:,.0f} NICO\n"
        f"⛏️ Total Mined: {u[3]:,.0f} NICO\n"
        f"👥 Referrals: {u[4]}\n\n"
        f"Tap Mine every hour and Spin every day! 👇"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    inv = None
    if context.args:
        try:
            inv = int(context.args[0])
            if inv == user.id: inv = None
        except: pass
    add_user(user.id, user.username or user.first_name, inv)
    u = get_user(user.id)
    await update.message.reply_text(home_text(user, u), reply_markup=main_kb())

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id; u = get_user(uid)
    if not u:
        add_user(uid, q.from_user.username or "user"); u = get_user(uid)

    if q.data == "mine":
        now = int(time.time())
        if now - u[5] < 3600:
            left = (3600 - (now - u[5])) // 60
            await q.message.reply_text(f"⏳ Wait {left} min to Mine again!", reply_markup=main_kb())
            return
        reward = random.randint(20, 80)
        cur.execute("UPDATE users SET balance=balance+?, mined=mined+?, last_mine=? WHERE user_id=?", (reward, reward, now, uid)); conn.commit()
        await q.message.reply_text(f"⛏️ Mining Success!\n\n+ {reward} NICO 🪙\n🪙 Balance: {u[2]+reward:,.0f} NICO", reply_markup=main_kb())

    elif q.data == "spin":
        now = int(time.time())
        if now - u[6] < 86400:
            await q.message.reply_text("🎡 You already spinned today! Come tomorrow.", reply_markup=main_kb())
            return
        reward = random.choice([10, 20, 50, 100, 5, 30, 200])
        cur.execute("UPDATE users SET balance=balance+?, last_spin=? WHERE user_id=?", (reward, now, uid)); conn.commit()
        await q.message.reply_text(f"🎡 Spin Wheel...\n\n🎉 You won + {reward} NICO!\n🪙 Balance: {u[2]+reward:,.0f} NICO", reply_markup=main_kb())

    elif q.data == "tasks":
        await q.message.reply_text(
            "📋 Tasks:\n\n"
            "1️⃣ Mine 3 times - 🎁 100 NICO\n"
            "2️⃣ Invite 3 friends - 🎁 150 NICO\n"
            "3️⃣ Spin 1 time - 🎁 50 NICO\n\n"
            "Click to claim 👇",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Claim Mining Task", callback_data="task_mine")],
                [InlineKeyboardButton("✅ Claim Invite Task", callback_data="task_invite")],
                [InlineKeyboardButton("✅ Claim Spin Task", callback_data="task_spin")],
                [InlineKeyboardButton("🔙 Back", callback_data="back")],
            ]))

    elif q.data == "task_mine":
        if u[3] >= 60 and "mine_task" not in (u[7] or ""):
            add_bal(uid, 100); cur.execute("UPDATE users SET tasks=tasks||',mine_task' WHERE user_id=?", (uid,)); conn.commit()
            await q.message.reply_text("✅ +100 NICO Mining Task Done!", reply_markup=main_kb())
        elif "mine_task" in (u[7] or ""): await q.message.reply_text("❌ Already claimed", reply_markup=main_kb())
        else: await q.message.reply_text(f"❌ Mine more! {u[3]:.0f} / 60", reply_markup=main_kb())

    elif q.data == "task_invite":
        if u[4] >= 3 and "invite_task" not in (u[7] or ""):
            add_bal(uid, 150); cur.execute("UPDATE users SET tasks=tasks||',invite_task' WHERE user_id=?", (uid,)); conn.commit()
            await q.message.reply_text("✅ +150 NICO Invite Task Done!", reply_markup=main_kb())
        elif "invite_task" in (u[7] or ""): await q.message.reply_text("❌ Already claimed", reply_markup=main_kb())
        else: await q.message.reply_text(f"❌ Invite more! {u[4]} / 3", reply_markup=main_kb())

    elif q.data == "task_spin":
        if u[6] > 0 and "spin_task" not in (u[7] or ""):
            add_bal(uid, 50); cur.execute("UPDATE users SET tasks=tasks||',spin_task' WHERE user_id=?", (uid,)); conn.commit()
            await q.message.reply_text("✅ +50 NICO Spin Task Done!", reply_markup=main_kb())
        elif "spin_task" in (u[7] or ""): await q.message.reply_text("❌ Already claimed", reply_markup=main_kb())
        else: await q.message.reply_text("❌ Spin first!", reply_markup=main_kb())

    elif q.data == "invite":
        await q.message.reply_text(f"👥 Your Invite Link:\nhttps://t.me/{context.bot.username}?start={uid}\n\nEach friend = 50 NICO 🪙\nYour referrals: {u[4]}", reply_markup=main_kb())
    elif q.data == "withdraw":
        if u[2] < 1000:
            await q.message.reply_text(f"❌ Min Withdraw 1000 NICO\nYour Balance: {u[2]:,.0f} NICO\nKeep Mining!", reply_markup=main_kb())
        else:
            await q.message.reply_text(f"💸 Withdraw Request!\nBalance: {u[2]:,.0f} NICO\nSend your wallet address.", reply_markup=main_kb())
    elif q.data == "back":
        await q.message.reply_text(home_text(q.from_user, get_user(uid)), reply_markup=main_kb())

def main():
    threading.Thread(target=run_flask, daemon=True).start()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button))
    print("Bot is running...")
    app.run_polling()
if __name__ == "__main__": main()
