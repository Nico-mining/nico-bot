import os, threading, asyncio
from flask import Flask, send_file
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://nico-bot-vafo.onrender.com/app")

app_flask = Flask(__name__)

@app_flask.route('/')
def home():
    return "NeonMine Bot Running!"

@app_flask.route('/app')
def app_page():
    return send_file('index.html')

def run_flask():
    # هاد السطر هو اللي بيصلح الغلط
    asyncio.set_event_loop(asyncio.new_event_loop())
    app_flask.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💎 افتح NeonMine", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await update.message.reply_text("💎 أهلاً فيك بـ NeonMine!\n\nاضغط الزر وافتح اللعبة 👇", reply_markup=kb)

def main():
    # شغل Flask بثريد منفصل
    threading.Thread(target=run_flask, daemon=True).start()
    # شغل البوت بالثريد الرئيسي
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    print("Bot running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
