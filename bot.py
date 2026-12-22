import os, threading, asyncio, time
from flask import Flask, request, jsonify, send_from_directory
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

BOT_TOKEN = os.environ.get("BOT_TOKEN")
WEBAPP_URL = "https://nico-bot-vafo.onrender.com/app"

app = Flask(__name__)

@app.route("/")
def home():
    return "NICO Bot is running!"

@app.route("/app")
def serve_app():
    return send_from_directory(".", "index.html")

@app.route("/api/save", methods=["POST"])
def save():
    return jsonify({"ok": True})

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[InlineKeyboardButton("💎 افتح NeonMine", web_app=WebAppInfo(url=WEBAPP_URL))]]
    await update.message.reply_text(
        "💎 أهلاً فيك بـ NeonMine!\n\nعدّن، اجمع، واربح!",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

def run_flask():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

def main():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    threading.Thread(target=run_flask, daemon=True).start()
    time.sleep(1)

    application = ApplicationBuilder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    print("✅ Bot is running...")
    application.run_polling()

if __name__ == "__main__":
    main()
