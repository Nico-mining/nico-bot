"""@samr1bot — 24-hour mining bot with levels, TON wallet verification,
referrals, daily login, lucky wheel, ad tasks, and manual withdrawals.

Payments are submitted as a transaction hash and approved by an admin
after checking the TON transfer. Nothing here holds private keys.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from mining import (
    BOT_COMMANDS,
    MiningStore,
    format_amount,
    format_duration_en,
    friend_verified_message,
    new_user_admin_message,
)

load_dotenv()


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
COIN_NAME = os.environ.get("COIN_NAME", "Nicotine")
COIN_SYMBOL = os.environ.get("COIN_SYMBOL", "NIC")
OWNER_TON_WALLET = os.environ.get("OWNER_TON_WALLET", "").strip()
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
MINI_APP_URL = os.environ.get("MINI_APP_URL", "").strip() or "https://t.me/samr1bot/mining"
CHANNEL_URL = os.environ.get("CHANNEL_URL", "").strip() or "https://t.me/NICO_Mining"

store = MiningStore(
    db_path=os.environ.get("DB_PATH", "mining.db"),
    database_url=os.environ.get("DATABASE_URL") or None,
    session_hours=env_float("SESSION_HOURS", 24),
    base_reward=10,
    level_reward_step=2,
    max_level=int(env_float("MAX_LEVEL", 100)),
    referral_wheel_spins=int(env_float("REFERRAL_WHEEL_SPINS", 2)),
    min_withdrawal=env_float("MIN_WITHDRAWAL", 30),
    verification_ton=env_float("VERIFICATION_TON", 0.06),
    verification_reward=env_float("VERIFICATION_REWARD", 1),
    # أسعار TON المعتمدة ثابتة حتى لا تتغلب متغيرات بيئة قديمة عليها.
    level_price_start_ton=0.5,
    level_price_max_ton=49.5,
    ad_reward=env_float("AD_REWARD", 0.05),
    daily_login_reward=env_float("DAILY_LOGIN_REWARD", 0.1),
    channel_task_reward=env_float("CHANNEL_TASK_REWARD", 0.3),
    protected_ids=ADMIN_IDS,
)
store.ensure_default_tasks(os.environ.get("CHANNEL_URL", ""))

BTN_MINE = "⛏️ Start Mining"
BTN_CLAIM = "🎁 Claim Reward"
BTN_BALANCE = "💰 My Balance"
BTN_STATUS = "⏳ Mining Status"
BTN_LEVEL = "📈 My Level & Upgrade"
BTN_VERIFY = "✅ Verify Wallet"
BTN_WITHDRAW = "💸 Withdraw"
BTN_DAILY = "📅 Daily Check-in"
BTN_WHEEL = "🎡 Wheel of Fortune"
BTN_TASKS = "📋 Tasks"
BTN_INVITE = "👥 Invite Friends"

# أزرار عربية قديمة عند بعض المستخدمين: تبقى شغالة حتى تتحدث لوحتهم.
OLD_BTN_MINE = "⛏️ بدء التعدين"
OLD_BTN_CLAIM = "🎁 استلام المكافأة"
OLD_BTN_BALANCE = "💰 رصيدي"
OLD_BTN_STATUS = "⏳ حالة التعدين"
OLD_BTN_LEVEL = "📈 مستواي والترقية"
OLD_BTN_VERIFY = "✅ توثيق المحفظة"
OLD_BTN_WITHDRAW = "💸 سحب"
OLD_BTN_DAILY = "📅 تسجيل دخول يومي"
OLD_BTN_WHEEL = "🎡 عجلة الحظ"
OLD_BTN_TASKS = "📋 المهام"
OLD_BTN_INVITE = "👥 دعوة الأصدقاء"

# أزرار رسالة ترحيب /start: فتح التطبيق والانضمام لقناة المشروع.
START_KEYBOARD = InlineKeyboardMarkup(
    [
        [InlineKeyboardButton("⛏️ Open NICO Mining", url=MINI_APP_URL)],
        [InlineKeyboardButton("📢 Join the channel", url=CHANNEL_URL)],
    ]
)

KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_MINE, BTN_CLAIM],
        [BTN_BALANCE, BTN_STATUS],
        [BTN_LEVEL, BTN_VERIFY],
        [BTN_WITHDRAW, BTN_DAILY],
        [BTN_WHEEL, BTN_TASKS],
        [BTN_INVITE],
    ],
    resize_keyboard=True,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)


def coins(amount: float) -> str:
    return f"{format_amount(amount)} {COIN_SYMBOL}"


def ton(amount: float) -> str:
    return f"{amount:.2f}".rstrip("0").rstrip(".") + " TON"


def is_admin(update: Update) -> bool:
    return update.effective_user.id in ADMIN_IDS


async def reply(update: Update, text: str, reply_markup=None) -> None:
    await update.message.reply_text(
        text, reply_markup=reply_markup if reply_markup is not None else KEYBOARD
    )


# ---------- user commands ----------

async def notify_admins_new_user(
    context: ContextTypes.DEFAULT_TYPE, user
) -> None:
    """Alert every admin in the bot chat about a brand-new user.

    Called only by the entry path that claimed the alert in the
    database (first actual entry, any command), so it fires
    exactly once and never when the new user is an admin.
    A send failure never breaks the entry response.
    """
    if user.id in ADMIN_IDS:
        return
    try:
        text = new_user_admin_message(
            store, user.id, name=user.full_name, username=user.username
        )
    except Exception as exc:
        logger.warning("new user notification failed: %s", exc)
        return
    for admin_id in sorted(ADMIN_IDS):
        if admin_id == user.id:
            continue
        try:
            await context.bot.send_message(chat_id=admin_id, text=text)
        except Exception as exc:
            logger.warning("new user notification failed: %s", exc)


async def entry_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """معالج يسبق كل الأوامر (group=-1): تنبيه أول دخول فعلي.

    أي رسالة أولى دخول، لا /start وحده، وحتى لو سُجّل الحساب
    قبلها من التطبيق المصغّر. المطالبة ذرية في قاعدة البيانات
    فلا يتكرر التنبيه، وإحالة /start تُحفظ هنا قبل أن ينشئ
    معالج start الحساب دونها. فشل التنبيه لا يكسر الأمر نفسه.
    """
    user = update.effective_user
    message = update.message
    if user is None or message is None or user.is_bot:
        return
    referred_by = None
    parts = (message.text or "").split()
    if (
        len(parts) > 1
        and parts[0].lower().split("@")[0] == "/start"
        and parts[1].startswith("ref_")
    ):
        try:
            referred_by = int(parts[1][4:])
        except ValueError:
            referred_by = None
    try:
        _state, _created, should_alert = store.ensure_user_with_alert_claim(
            user.id,
            referred_by=referred_by,
            username=user.username,
            first_name=user.first_name,
        )
    except Exception as exc:
        logger.warning("new user entry claim failed: %s", exc)
        return
    if should_alert:
        await notify_admins_new_user(context, user)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    referred_by = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            referred_by = int(context.args[0][4:])
        except ValueError:
            referred_by = None
    state = store.ensure_user(
        user.id,
        referred_by=referred_by,
        username=user.username,
        first_name=user.first_name,
    )
    await reply(
        update,
        f"Welcome {user.first_name} 👋\n\n"
        f"⛏️ This is the NICO Mining bot — mine {COIN_NAME} coins "
        "every 24 hours.\n"
        f"• Your current level ({state.level}) reward: "
        f"{coins(store.reward_for_level(state.level))}\n"
        f"• Your balance: {coins(state.balance)}\n"
        f"• Wallet verification: {format_amount(store.verification_ton)} TON\n"
        f"• Minimum withdrawal: {coins(store.min_withdrawal)} "
        "for verified users only. Withdrawals open at the end of "
        "Season 1, on January 15, 2027.\n\n"
        "Tap a button below to open the app and start mining, "
        "or join our channel for updates.",
        reply_markup=START_KEYBOARD,
    )
    # تنبيه الدخول تولّاه entry_alert قبل هذا المعالج.


async def mine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, state = store.start_session(update.effective_user.id)
    if ok:
        text = (
            "⛏️ Mining started!\n"
            f"Come back in 24 hours to claim "
            f"{coins(state.session_reward or 0)}."
        )
    elif code == "claim_first":
        text = (
            "🎁 Your mining session is finished! Claim your reward "
            "first, then start a new session."
        )
    elif code == "banned":
        text = "Your account has been banned."
    else:
        text = (
            "⏳ Mining is already running. "
            f"Time left: {format_duration_en(store.seconds_left(state) or 0)}."
        )
    await reply(update, text)


async def claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    before = store.ensure_user(user_id)
    ok, code, state = store.claim(user_id)
    if ok:
        text = (
            f"🎉 You claimed {coins(before.session_reward or 0)}.\n"
            f"Your balance: {coins(state.balance)}"
        )
    elif code == "no_session":
        text = "You have no mining session. Send /mine to start mining."
    elif code == "banned":
        text = "Your account has been banned."
    else:
        text = (
            "⏳ Your session is not finished yet. "
            f"Time left: {format_duration_en(store.seconds_left(state) or 0)}."
        )
    await reply(update, text)


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    state = store.ensure_user(user_id)
    tier_name, tier_icon = store.tier_for_level_en(state.level)
    stats = store.referral_stats(user_id)
    await reply(
        update,
        f"💰 Your balance: {coins(state.balance)}\n"
        f"📈 Level: {state.level} of {store.max_level} "
        f"({tier_icon} {tier_name})\n"
        f"⛏️ Mining reward: {coins(store.reward_for_level(state.level))} "
        "every 24 hours\n"
        f"✅ Verification: {'Verified' if state.verified else 'Not verified'}\n"
        f"👥 Invited friends: {store.referral_count(user_id)}\n"
        f"✅ Verified referrals: {stats['verified_referrals']}\n"
        f"🎡 Extra wheel spins: {state.wheel_spins}\n"
        f"🎁 Total claims: {state.total_claims}",
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    left = store.seconds_left(state)
    if left is None:
        text = "No mining session is running. Send /mine to start mining."
    elif left == 0:
        text = (
            f"🎁 Your session is finished! Your reward of "
            f"{coins(state.session_reward or 0)} is ready to claim."
        )
    else:
        text = (
            "⛏️ Mining is running.\n"
            f"Time left: {format_duration_en(left)}\n"
            f"Reward when you claim: {coins(state.session_reward or 0)}"
        )
    await reply(update, text)


async def level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    price = store.price_for_next_level(state.level)
    coin_price = store.coin_price_for_next_level(state.level)
    example_target = 10 if state.level < 10 else min(store.max_level, state.level + 1)
    example_ton_price = store.ton_price_to_level(state.level, example_target)
    tier_name, tier_icon = store.tier_for_level_en(state.level)
    lines = [
        f"📈 Your current level: {state.level} of {store.max_level} "
        f"({tier_icon} {tier_name})",
        f"Session reward: {coins(store.reward_for_level(state.level))} "
        "every 24 hours",
    ]
    if price is None:
        lines.append("You have reached the max level 🏆")
    else:
        lines.append(
            f"Level {state.level + 1} gives "
            f"{coins(store.reward_for_level(state.level + 1))} every 24 hours"
        )
        lines.append(
            f"⬆️ Upgrade with your coins: {coins(coin_price)} "
            f"(your balance: {coins(state.balance)}) — send /upgrade_coins\n"
            "Or buy a specific level in one payment at that level's own "
            "price only. Example: Level 10 for 28 NIC: /upgrade_coins 10"
        )
        lines.append(
            f"⚡ Instant upgrade by payment: {ton(price)}\n"
            "Or buy a specific level in one payment at that level's own "
            f"price only. Example: Level {example_target} for "
            f"{ton(example_ton_price or 0)}: "
            f"/buy_level <transaction hash> {example_target}"
        )
        if not state.verified:
            lines.append(
                "Level upgrades are for verified users only. "
                "Verify your wallet first."
            )
        elif OWNER_TON_WALLET:
            lines.append(
                f"To upgrade, pay {ton(price)} to:\n{OWNER_TON_WALLET}\n"
                "Then send:\n/buy_level <transaction link or hash>"
            )
        else:
            lines.append("The payment wallet is not set by the team yet.")
    await reply(update, "\n".join(lines))


async def verify_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    if state.verified:
        await reply(update, f"✅ Your wallet is verified:\n{state.verified_wallet}")
        return
    if not OWNER_TON_WALLET:
        await reply(update, "The payment wallet is not set by the team yet.")
        return
    await reply(
        update,
        f"✅ To verify your wallet, pay "
        f"{format_amount(store.verification_ton)} TON from your wallet to:\n"
        f"{OWNER_TON_WALLET}\n\n"
        "Then send:\n/verify <your wallet address> <transaction hash>\n\n"
        f"Verification gives you a {coins(store.verification_reward)} "
        "reward, unlocks withdrawals and level upgrades, and pays the "
        "referral reward to the friend who invited you. Each wallet can "
        "be linked to only one account.",
    )


async def verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) < 2:
        await reply(
            update,
            "Usage: /verify <your wallet address> <transaction hash>",
        )
        return
    ok, code, payment_id = store.submit_verification(
        update.effective_user.id, context.args[0], context.args[1]
    )
    messages = {
        "pending": (
            f"📩 Verification request received (#{payment_id}). "
            "The team will review it and confirm it after checking "
            "the transaction."
        ),
        "already_verified": "Your wallet is already verified ✅",
        "wallet_used": (
            "This wallet is linked to another account and cannot be "
            "used again."
        ),
        "tx_used": "This transaction hash has already been used.",
        "banned": "Your account has been banned.",
    }
    await reply(update, messages.get(code, code))


async def buy_level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await reply(
            update,
            "Usage: /buy_level <transaction hash> [target level]\n"
            "Example: /buy_level <hash> 5",
        )
        return
    target = None
    if len(context.args) > 1:
        if not context.args[1].isdigit():
            await reply(
                update,
                "The target level must be a number. "
                "Example: /buy_level <transaction hash> 5",
            )
            return
        target = int(context.args[1])
    ok, code, payment_id = store.submit_level_purchase(
        update.effective_user.id, context.args[0], target_level=target
    )
    messages = {
        "pending": (
            f"📩 Upgrade request received (#{payment_id}). "
            "The team will review it after checking the payment."
        ),
        "not_verified": "Verify your wallet first.",
        "max_level": "You have reached the max level 🏆",
        "invalid_target": (
            "Invalid target level. Choose a level higher than your "
            "current level, up to 100."
        ),
        "tx_used": "This transaction hash has already been used.",
        "banned": "Your account has been banned.",
    }
    await reply(update, messages.get(code, code))


async def upgrade_coins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state_before = store.ensure_user(update.effective_user.id)
    target = state_before.level + 1
    if context.args:
        if not context.args[0].isdigit():
            await reply(
                update,
                "Usage: /upgrade_coins [target level]\n"
                "Example: /upgrade_coins 5",
            )
            return
        target = int(context.args[0])
    cost = store.coin_price_to_level(state_before.level, target)
    ok, code, state = store.upgrade_with_coins(
        update.effective_user.id, target_level=target)
    if ok:
        text = (
            f"⬆️ Congratulations! You are now Level {state.level}.\n"
            f"{coins(cost or 0)} was deducted from your balance. "
            f"Your balance is now {coins(state.balance)}.\n"
            f"Your session reward is now "
            f"{coins(store.reward_for_level(state.level))} every 24 hours."
        )
    elif code == "max_level":
        text = "You have reached the max level 🏆"
    elif code == "invalid_target":
        text = (
            "Invalid target level. Choose a level higher than your "
            "current level, up to 100."
        )
    elif code == "not_verified":
        text = (
            "Verify your wallet first before upgrading your level, "
            "with NIC or TON."
        )
    elif code == "banned":
        text = "Your account has been banned."
    else:
        text = (
            f"Your balance is not enough. Upgrading to Level {target} "
            f"costs {coins(cost or 0)} and your balance is "
            f"{coins(state.balance)}."
        )
    await reply(update, text)


async def withdraw_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    if not state.verified:
        await reply(
            update,
            "💸 Withdraw earnings\n"
            f"💰 Your balance: {coins(state.balance)}\n"
            f"Minimum withdrawal: {coins(store.min_withdrawal)}\n"
            "Withdrawals open at the end of Season 1, "
            "on January 15, 2027.\n"
            "Withdrawals are for verified users only. "
            "Verify your wallet first.",
        )
        return
    await reply(
        update,
        "💸 Withdraw earnings\n"
        f"💰 Your balance: {coins(state.balance)}\n"
        f"Minimum withdrawal: {coins(store.min_withdrawal)}\n"
        "Withdrawals open at the end of Season 1, on January 15, 2027.\n"
        f"Receiving wallet: {state.verified_wallet}\n\n"
        "To request a withdrawal, send:\n/withdraw <amount>\n"
        "Example: /withdraw 30\n"
        "The request will be reviewed by the team before processing.",
    )


async def withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await withdraw_info(update, context)
        return
    try:
        amount = float(context.args[0])
    except ValueError:
        await reply(update, "Usage: /withdraw <amount>\nExample: /withdraw 30")
        return
    ok, code, withdrawal_id, state = store.request_withdrawal(
        update.effective_user.id, amount
    )
    messages = {
        "pending": (
            f"📩 Withdrawal request #{withdrawal_id} sent "
            f"for {coins(amount)}.\n"
            f"Your balance: {coins(state.balance)}\n"
            "It will be reviewed by the team. If rejected, "
            "the amount returns to your balance."
        ),
        "not_verified": "Withdrawals are for verified users only.",
        "below_minimum": f"Minimum withdrawal is {coins(store.min_withdrawal)}.",
        "insufficient_balance": (
            f"Your balance is not enough. Your balance: {coins(state.balance)}"
        ),
        "banned": "Your account has been banned.",
        "withdrawal_frozen": (
            "Your withdrawals are temporarily frozen for review due to "
            "suspected fake referrals. Contact support."
        ),
    }
    await reply(update, messages.get(code, code))


async def daily(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, state = store.daily_login(update.effective_user.id)
    if ok:
        text = (
            f"📅 You claimed your daily check-in reward of "
            f"{coins(store.daily_login_reward * state.daily_streak)} "
            f"(day {state.daily_streak} in a row, +0.1 each day).\n"
            f"Your balance: {coins(state.balance)}"
        )
    elif code == "banned":
        text = "Your account has been banned."
    else:
        text = (
            "You already claimed today's reward. "
            "Come back 24 hours after your last claim."
        )
    await reply(update, text)


async def wheel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, prize, state = store.spin_wheel(update.effective_user.id)
    if ok:
        text = (
            f"🎡 Congratulations! You won {coins(prize)} from the wheel.\n"
            f"Your balance: {coins(state.balance)}\n"
            f"Extra spins left: {state.wheel_spins}"
        )
    elif code == "banned":
        text = "Your account has been banned."
    else:
        text = (
            "You already used your daily spin and have no extra spins "
            "left. Come back in 24 hours, or invite a friend who "
            "verifies their wallet to get 2 extra spins."
        )
    await reply(update, text)


async def tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    store.ensure_user(user_id)
    items = store.list_tasks(user_id)
    watched = store.ads_watched_today(user_id)
    lines = [
        "📺 Ads: "
        f"you watched {watched} today. Each ad gives "
        f"{coins(store.ad_reward)}, and every 5 ads gives 1 extra "
        "wheel spin. Send /watch_ad after watching an ad.",
        "",
        "📋 Daily tasks:",
    ]
    if not items:
        lines.append("No additional tasks right now.")
        await reply(update, "\n".join(lines))
        return
    for item in items:
        title = (
            "Join the Channel"
            if item["title"] == "انضم إلى القناة"
            else item["title"]
        )
        mark = "✅" if item["done"] else "⬜"
        lines.append(
            f"{mark} {item['id']}. {title} — {coins(item['reward'])}"
            + (f"\n{item['url']}" if item["url"] else "")
        )
    lines.append("\nAfter completing a task, send: /done_task <task number>")
    await reply(update, "\n".join(lines))


async def watch_ad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, watched, state = store.watch_ad(update.effective_user.id)
    if ok:
        text = (
            f"📺 {coins(store.ad_reward)} was added for the ad.\n"
            f"Your balance: {coins(state.balance)}\n"
            f"Watched today: {watched} ads"
            + ("\n🎡 You earned an extra wheel spin!"
               if code == "credited_spin" else "")
        )
    else:
        text = "Your account has been banned."
    await reply(update, text)


async def done_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or not context.args[0].isdigit():
        await reply(update, "Usage: /done_task <task number>")
        return
    ok, code, state = store.complete_task(
        update.effective_user.id, int(context.args[0])
    )
    messages = {
        "claimed": (
            f"🎉 Task completed and the reward was added. "
            f"Your balance: {coins(state.balance)}"
        ),
        "already_done": "You already completed this task.",
        "no_task": "Task not found.",
        "no_channel_url": "The channel link is not set right now. Try again shortly.",
        "banned": "Your account has been banned.",
    }
    await reply(update, messages.get(code, code))


async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    store.ensure_user(user_id)
    link = f"https://t.me/{context.bot.username}?start=ref_{user_id}"
    await reply(
        update,
        "👥 Your invite link:\n"
        f"{link}\n\n"
        f"You get {store.referral_wheel_spins} extra wheel spins "
        "for every friend who verifies their wallet. Signing up "
        "without verification does not earn a reward.\n"
        "🛡️ Protection: fake or unverified referral bursts and "
        "duplicate wallets flag the account and freeze referral "
        "rewards and withdrawals until the team reviews them. "
        "There is no automatic ban.",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(
        update,
        "Commands:\n"
        + "\n".join(
            f"/{command} — {description}"
            for command, description in BOT_COMMANDS
        ),
    )


# ---------- admin commands ----------

async def admin_payments(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    items = store.list_pending_payments()
    if not items:
        await reply(update, "ما في مدفوعات بانتظار المراجعة.")
        return
    lines = ["مدفوعات بانتظار المراجعة:"]
    for p in items:
        lines.append(
            f"#{p['id']} {p['purpose']} — مستخدم {p['telegram_id']} — "
            f"{format_amount(p['amount_ton'])} TON\n"
            f"المحفظة: {p['wallet']}\nالمعاملة: {p['tx_hash']}"
        )
    lines.append("للقبول: /approve_payment <رقم> — للرفض: /reject_payment <رقم>")
    await reply(update, "\n\n".join(lines))


async def admin_approve_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not context.args or not context.args[0].isdigit():
        return
    payment_id = int(context.args[0])
    payment = next(
        (p for p in store.list_pending_payments() if p["id"] == payment_id),
        None,
    )
    ok, code = store.approve_payment(payment_id)
    if ok and payment is not None and payment["purpose"] == "verify":
        # English friend-verified notice: friend's name only + account details.
        try:
            friend = store.get_user(payment["telegram_id"])
            if friend.referred_by:
                await context.bot.send_message(
                    chat_id=friend.referred_by,
                    text=friend_verified_message(
                        store, friend.referred_by,
                        friend.referral_bonus_paid,
                        friend_name=friend.first_name,
                    ),
                )
        except Exception as exc:  # فشل الإشعار لا يكسر الاعتماد
            logger.warning("friend verified notification failed: %s", exc)
    await reply(update, "تم القبول ✅" if ok else f"ما تم: {code}")


async def admin_reject_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update) or not context.args or not context.args[0].isdigit():
        return
    ok, code = store.reject_payment(int(context.args[0]))
    await reply(update, "تم الرفض." if ok else f"ما تم: {code}")


async def admin_withdrawals(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    items = store.list_pending_withdrawals()
    if not items:
        await reply(update, "ما في طلبات سحب بانتظار المراجعة.")
        return
    lines = ["طلبات سحب بانتظار المراجعة:"]
    for w in items:
        lines.append(
            f"#{w['id']} — مستخدم {w['telegram_id']} — {coins(w['amount'])}\n"
            f"المحفظة: {w['wallet']}"
        )
    lines.append("للقبول: /approve_withdrawal <رقم> — للرفض مع إرجاع الرصيد: /reject_withdrawal <رقم>")
    await reply(update, "\n\n".join(lines))


async def admin_decide_withdrawal(update: Update, context: ContextTypes.DEFAULT_TYPE, approve: bool) -> None:
    if not is_admin(update) or not context.args or not context.args[0].isdigit():
        return
    ok, code = store.decide_withdrawal(int(context.args[0]), approve)
    await reply(update, "تم ✅" if ok else f"ما تم: {code}")


async def admin_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """فحص الحسابات الوهمية ورشق الإحالات: تعليم مشتبه فقط، لا حظر."""
    if not is_admin(update):
        return
    scan = store.scan_fake_referrals()
    lines = [
        "🛡️ فحص الحماية خلص (تعليم مشتبه فقط، ما في حظر تلقائي).",
        f"مشتبهون جدد: {scan['newly_flagged_count']}",
        f"مجموع المشتبهين: {scan['flagged_users']} · المحظورون: {scan['banned_users']}",
        f"مكافآت إحالة مجمّدة: {scan['held_referral_bonuses']} "
        f"({scan['frozen_spins']} لفّة عجلة)",
    ]
    for item in scan["newly_flagged"][:20]:
        lines.append(f"• ID: {item['telegram_id']} — {item['reason']}")
    lines.append("للقائمة الكاملة: /flagged")
    await reply(update, "\n".join(lines))


async def admin_flagged(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """قائمة المشتبهين مع ID والخطورة والمجمّد."""
    if not is_admin(update):
        return
    users = store.list_flagged_users()
    if not users:
        await reply(update, "ما في مشتبهين حاليًا ✅")
        return
    lines = ["🛡️ المشتبهون (السحب ومكافآت الإحالة مجمّدة حتى المراجعة):"]
    for u in users[:30]:
        name = u.get("first_name") or (("@" + u["username"]) if u.get("username") else "بدون اسم")
        lines.append(
            f"• {name} — ID: {u['telegram_id']} — خطورة {u['risk_score']}%\n"
            f"  إحالات: {u['referrals']} (موثّقة {u['verified_referrals']}، "
            f"غير موثّقة {u['unverified_referrals']}) · "
            f"مجمّد: {u['frozen_spins']} لفّة\n"
            f"  السبب: {u.get('flag_reason') or 'بدون سبب مسجل'}"
        )
    await reply(update, "\n".join(lines))


async def admin_add_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Usage: /add_task <reward> | <title> | <url>"""
    if not is_admin(update):
        return
    parts = [p.strip() for p in " ".join(context.args).split("|")]
    if len(parts) < 2:
        await reply(update, "الصيغة: /add_task <المكافأة> | <عنوان المهمة> | <الرابط>")
        return
    try:
        reward = float(parts[0])
    except ValueError:
        await reply(update, "المكافأة لازم تكون رقمًا.")
        return
    task_id = store.add_task(parts[1], parts[2] if len(parts) > 2 else "", reward)
    await reply(update, f"انضافت المهمة رقم {task_id} ✅")


async def set_bot_commands(app: Application) -> None:
    """يسجّل قائمة الأوامر الإنجليزية الظاهرة عند ضغط زر «/»."""
    await app.bot.set_my_commands([
        BotCommand(command, description)
        for command, description in BOT_COMMANDS
    ])


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN غير موجود في ملف .env")
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(set_bot_commands)
        .build()
    )

    # تنبيه أول دخول قبل أي أمر، دون أن يمنع تنفيذ الأمر نفسه.
    app.add_handler(MessageHandler(filters.ALL, entry_alert), group=-1)

    commands = {
        "start": start, "mine": mine, "claim": claim, "balance": balance,
        "status": status, "level": level, "verify": verify,
        "buy_level": buy_level, "upgrade_coins": upgrade_coins, "withdraw": withdraw, "daily": daily,
        "wheel": wheel, "tasks": tasks, "done_task": done_task, "watch_ad": watch_ad,
        "invite": invite, "help": help_command,
        "payments": admin_payments,
        "approve_payment": admin_approve_payment,
        "reject_payment": admin_reject_payment,
        "withdrawals": admin_withdrawals,
        "add_task": admin_add_task, "scan_fake": admin_scan, "flagged": admin_flagged,
    }
    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(CommandHandler(
        "approve_withdrawal",
        lambda u, c: admin_decide_withdrawal(u, c, True),
    ))
    app.add_handler(CommandHandler(
        "reject_withdrawal",
        lambda u, c: admin_decide_withdrawal(u, c, False),
    ))

    buttons = {
        BTN_MINE: mine, BTN_CLAIM: claim, BTN_BALANCE: balance,
        BTN_STATUS: status, BTN_LEVEL: level, BTN_VERIFY: verify_info,
        BTN_WITHDRAW: withdraw_info, BTN_DAILY: daily, BTN_WHEEL: wheel,
        BTN_TASKS: tasks, BTN_INVITE: invite,
        OLD_BTN_MINE: mine, OLD_BTN_CLAIM: claim,
        OLD_BTN_BALANCE: balance, OLD_BTN_STATUS: status,
        OLD_BTN_LEVEL: level, OLD_BTN_VERIFY: verify_info,
        OLD_BTN_WITHDRAW: withdraw_info, OLD_BTN_DAILY: daily,
        OLD_BTN_WHEEL: wheel, OLD_BTN_TASKS: tasks,
        OLD_BTN_INVITE: invite,
    }
    for label, handler in buttons.items():
        app.add_handler(MessageHandler(filters.Text([label]), handler))

    logger.info("Bot is running. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
