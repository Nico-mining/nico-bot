"""@samr1bot — 24-hour mining bot with levels, TON wallet verification,
referrals, daily login, lucky wheel, ad tasks, and manual withdrawals.

Payments are submitted as a transaction hash and approved by an admin
after checking the TON transfer. Nothing here holds private keys.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from mining import MiningStore, format_amount, format_duration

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

BTN_MINE = "⛏️ بدء التعدين"
BTN_CLAIM = "🎁 استلام المكافأة"
BTN_BALANCE = "💰 رصيدي"
BTN_STATUS = "⏳ حالة التعدين"
BTN_LEVEL = "📈 مستواي والترقية"
BTN_VERIFY = "✅ توثيق المحفظة"
BTN_WITHDRAW = "💸 سحب"
BTN_DAILY = "📅 تسجيل دخول يومي"
BTN_WHEEL = "🎡 عجلة الحظ"
BTN_TASKS = "📋 المهام"
BTN_INVITE = "👥 دعوة الأصدقاء"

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


async def reply(update: Update, text: str) -> None:
    await update.message.reply_text(text, reply_markup=KEYBOARD)


# ---------- user commands ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    referred_by = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            referred_by = int(context.args[0][4:])
        except ValueError:
            referred_by = None
    state = store.ensure_user(user.id, referred_by=referred_by)
    await reply(
        update,
        f"أهلًا {user.first_name} 👋\n\n"
        f"هاد بوت تعدين {COIN_NAME}.\n"
        f"• جلسة التعدين: 24 ساعة، ومكافأة مستواك الحالي "
        f"({state.level}) هي {coins(store.reward_for_level(state.level))}\n"
        f"• توثيق المحفظة: {format_amount(store.verification_ton)} TON\n"
        f"• الحد الأدنى للسحب: {coins(store.min_withdrawal)} وللموثّقين فقط\n"
        "• السحب يفتح نهاية الموسم الأول بتاريخ 15 يناير 2027\n\n"
        "العملات نقاط داخل البوت، والسحب بيخضع لشروط المشروع ومراجعة الإدارة.",
    )


async def mine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, state = store.start_session(update.effective_user.id)
    if ok:
        text = (
            "⛏️ بلّش التعدين!\n"
            f"بعد 24 ساعة بتستلم {coins(state.session_reward or 0)}."
        )
    elif code == "claim_first":
        text = "🎁 جلستك خلصت! استلم مكافأتك أولًا، وبعدها ابدأ جلسة جديدة."
    else:
        text = f"⏳ التعدين شغّال. باقي: {format_duration(store.seconds_left(state) or 0)}."
    await reply(update, text)


async def claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    before = store.ensure_user(user_id)
    ok, code, state = store.claim(user_id)
    if ok:
        text = (
            f"🎉 استلمت {coins(before.session_reward or 0)}.\n"
            f"رصيدك: {coins(state.balance)}"
        )
    elif code == "no_session":
        text = "ما عندك جلسة تعدين. اضغط «بدء التعدين» أولًا."
    else:
        text = f"⏳ لسا ما خلصت الجلسة. باقي: {format_duration(store.seconds_left(state) or 0)}."
    await reply(update, text)


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    state = store.ensure_user(user_id)
    await reply(
        update,
        f"💰 رصيدك: {coins(state.balance)}\n"
        f"📈 المستوى: {state.level} من {store.max_level} ({store.tier_for_level(state.level)[1]} {store.tier_for_level(state.level)[0]})\n"
        f"✅ التوثيق: {'موثّق' if state.verified else 'غير موثّق'}\n"
        f"👥 الأصدقاء المدعوون: {store.referral_count(user_id)}\n"
        f"🎡 دورات عجلة إضافية: {state.wheel_spins}\n"
        f"🎁 مرات الاستلام: {state.total_claims}",
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    left = store.seconds_left(state)
    if left is None:
        text = "ما في جلسة تعدين شغّالة. اضغط «بدء التعدين»."
    elif left == 0:
        text = f"🎁 جلستك خلصت! مكافأتك {coins(state.session_reward or 0)} جاهزة للاستلام."
    else:
        text = (
            "⛏️ التعدين شغّال.\n"
            f"باقي: {format_duration(left)}\n"
            f"المكافأة عند الاستلام: {coins(state.session_reward or 0)}"
        )
    await reply(update, text)


async def level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    price = store.price_for_next_level(state.level)
    coin_price = store.coin_price_for_next_level(state.level)
    example_target = 10 if state.level < 10 else min(store.max_level, state.level + 1)
    example_ton_price = store.ton_price_to_level(state.level, example_target)
    lines = [
        f"📈 مستواك الحالي: {state.level} من {store.max_level} ({store.tier_for_level(state.level)[1]} {store.tier_for_level(state.level)[0]})",
        f"مكافأة الجلسة: {coins(store.reward_for_level(state.level))} كل 24 ساعة",
    ]
    if price is None:
        lines.append("وصلت لأعلى مستوى 🏆")
    else:
        lines.append(
            f"المستوى {state.level + 1} بيعطي "
            f"{coins(store.reward_for_level(state.level + 1))} كل 24 ساعة"
        )
        lines.append(
            f"⬆️ ترقية بعملاتك: {coins(coin_price)} "
            f"(رصيدك {coins(state.balance)}) — ابعت /upgrade_coins\n"
            "أو اشترِ مستوى معيّن دفعة وحدة بسعر المستوى نفسه فقط، مثال المستوى 10 بـ28 NIC: /upgrade_coins 10"
        )
        lines.append(
            f"⚡ ترقية فورية بالدفع: {ton(price)}\n"
            f"أو اشترِ مستوى معيّن دفعة وحدة بسعر المستوى نفسه فقط، "
            f"مثال المستوى {example_target} بـ{ton(example_ton_price or 0)}: "
            f"/buy_level <رقم المعاملة> {example_target}"
        )
        if not state.verified:
            lines.append("رفع المستوى للموثّقين فقط، وثّق محفظتك أولًا.")
        elif OWNER_TON_WALLET:
            lines.append(
                f"للترقية: ادفع {ton(price)} إلى:\n{OWNER_TON_WALLET}\n"
                "وبعدها ابعت:\n/buy_level <رابط أو رقم المعاملة>"
            )
        else:
            lines.append("محفظة الدفع غير مضبوطة بعد من الإدارة.")
    await reply(update, "\n".join(lines))


async def verify_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    if state.verified:
        await reply(update, f"✅ محفظتك موثّقة:\n{state.verified_wallet}")
        return
    if not OWNER_TON_WALLET:
        await reply(update, "محفظة الدفع غير مضبوطة بعد من الإدارة.")
        return
    await reply(
        update,
        f"✅ لتوثيق محفظتك ادفع {format_amount(store.verification_ton)} TON "
        f"من محفظتك إلى:\n{OWNER_TON_WALLET}\n\n"
        "وبعدها ابعت:\n/verify <عنوان محفظتك> <رقم المعاملة>\n\n"
        f"التوثيق بيعطيك مكافأة {coins(store.verification_reward)}، وبيفتح السحب ورفع المستوى، وبيعطي اللي دعاك مكافأة الإحالة. "
        "كل محفظة بتنربط بحساب واحد فقط.",
    )


async def verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) < 2:
        await reply(update, "الصيغة: /verify <عنوان محفظتك> <رقم المعاملة>")
        return
    ok, code, payment_id = store.submit_verification(
        update.effective_user.id, context.args[0], context.args[1]
    )
    messages = {
        "pending": f"📩 وصل طلب التوثيق (رقم {payment_id}). رح تراجعه الإدارة وتأكده بعد التحقق من المعاملة.",
        "already_verified": "محفظتك موثّقة أصلًا ✅",
        "wallet_used": "هالمحفظة مربوطة بحساب ثاني، ما فينا نستخدمها مرة ثانية.",
        "tx_used": "رقم المعاملة هاد مستخدم من قبل.",
        "banned": "تم حظر حسابك.",
    }
    await reply(update, messages.get(code, code))


async def buy_level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await reply(update, "الصيغة: /buy_level <رقم المعاملة> [المستوى الهدف] — مثال: /buy_level <الرقم> 5")
        return
    target = None
    if len(context.args) > 1:
        if not context.args[1].isdigit():
            await reply(update, "المستوى الهدف لازم يكون رقمًا، مثال: /buy_level <رقم المعاملة> 5")
            return
        target = int(context.args[1])
    ok, code, payment_id = store.submit_level_purchase(
        update.effective_user.id, context.args[0], target_level=target
    )
    messages = {
        "pending": f"📩 وصل طلب الترقية (رقم {payment_id}). رح تراجعه الإدارة بعد التحقق من الدفع.",
        "not_verified": "لازم توثّق محفظتك أولًا.",
        "max_level": "وصلت لأعلى مستوى 🏆",
        "invalid_target": "المستوى الهدف غير صالح، اختر مستوى أعلى من مستواك الحالي وحتى 100.",
        "tx_used": "رقم المعاملة هاد مستخدم من قبل.",
        "banned": "تم حظر حسابك.",
    }
    await reply(update, messages.get(code, code))


async def upgrade_coins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state_before = store.ensure_user(update.effective_user.id)
    target = state_before.level + 1
    if context.args:
        if not context.args[0].isdigit():
            await reply(update, "الصيغة: /upgrade_coins [المستوى الهدف] — مثال: /upgrade_coins 5")
            return
        target = int(context.args[0])
    cost = store.coin_price_to_level(state_before.level, target)
    ok, code, state = store.upgrade_with_coins(
        update.effective_user.id, target_level=target)
    if ok:
        text = (
            f"⬆️ مبروك! صرت بالمستوى {state.level}.\n"
            f"انخصم {coins(cost or 0)} من رصيدك، وضل معك {coins(state.balance)}.\n"
            f"مكافأة جلستك صارت {coins(store.reward_for_level(state.level))} كل 24 ساعة."
        )
    elif code == "max_level":
        text = "وصلت لأعلى مستوى 🏆"
    elif code == "invalid_target":
        text = "المستوى الهدف غير صالح، اختر مستوى أعلى من مستواك الحالي وحتى 100."
    elif code == "not_verified":
        text = "لازم توثّق محفظتك أولًا قبل رفع المستوى، سواء بـ NIC أو بـ TON."
    else:
        text = (
            f"رصيدك ما بيكفي. الترقية للمستوى {target} "
            f"بتكلف {coins(cost or 0)} ورصيدك {coins(state.balance)}."
        )
    await reply(update, text)


async def withdraw_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = store.ensure_user(update.effective_user.id)
    if not state.verified:
        await reply(update, "السحب للموثّقين فقط. وثّق محفظتك أولًا من زر «توثيق المحفظة».")
        return
    await reply(
        update,
        f"💰 رصيدك: {coins(state.balance)}\n"
        f"الحد الأدنى للسحب: {coins(store.min_withdrawal)}\n"
        "السحب يفتح نهاية الموسم الأول بتاريخ 15 يناير 2027\n"
        f"محفظة الاستلام: {state.verified_wallet}\n\n"
        "لطلب سحب ابعت:\n/withdraw <المبلغ>\n"
        "الطلب بيروح لمراجعة الإدارة قبل التنفيذ.",
    )


async def withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await withdraw_info(update, context)
        return
    try:
        amount = float(context.args[0])
    except ValueError:
        await reply(update, "الصيغة: /withdraw <المبلغ> — مثال: /withdraw 30")
        return
    ok, code, withdrawal_id, state = store.request_withdrawal(
        update.effective_user.id, amount
    )
    messages = {
        "pending": (
            f"📩 تم إرسال طلب السحب (رقم {withdrawal_id}) بمبلغ {coins(amount)}.\n"
            f"رصيدك الحالي: {coins(state.balance)}\n"
            "رح تراجعه الإدارة، وإذا انرفض بيرجع المبلغ لرصيدك."
        ),
        "not_verified": "السحب للموثّقين فقط.",
        "below_minimum": f"الحد الأدنى للسحب {coins(store.min_withdrawal)}.",
        "insufficient_balance": f"رصيدك ما بيكفي. رصيدك: {coins(state.balance)}",
        "banned": "تم حظر حسابك.",
        "withdrawal_frozen": "سحبك مجمّد مؤقتًا لمراجعة الإدارة بسبب اشتباه بإحالات وهمية. تواصل مع الإدارة.",
    }
    await reply(update, messages.get(code, code))


async def daily(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, state = store.daily_login(update.effective_user.id)
    if ok:
        text = f"📅 أخدت مكافأة الدخول اليومي {coins(store.daily_login_reward * state.daily_streak)} (يوم {state.daily_streak} على التوالي، وكل يوم +0.1).\nرصيدك: {coins(state.balance)}"
    else:
        text = "أخدت مكافأة اليوم أصلًا. ارجع بعد 24 ساعة من آخر استلام."
    await reply(update, text)


async def wheel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, prize, state = store.spin_wheel(update.effective_user.id)
    if ok:
        text = (
            f"🎡 مبروك! ربحت {coins(prize)} من عجلة الحظ.\n"
            f"رصيدك: {coins(state.balance)}\n"
            f"دورات إضافية متبقية: {state.wheel_spins}"
        )
    else:
        text = (
            "دوّرت العجلة اليوم أصلًا وما عندك دورات إضافية. "
            "ارجع بعد 24 ساعة، أو ادعُ صديقًا يوثّق محفظته لتحصل على دورتين."
        )
    await reply(update, text)


async def tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    store.ensure_user(user_id)
    items = store.list_tasks(user_id)
    watched = store.ads_watched_today(user_id)
    lines = [
        "📺 الإعلانات: "
        f"شاهدت {watched} اليوم، "
        f"كل إعلان {coins(store.ad_reward)}، وكل 5 إعلانات لفّة عجلة إضافية — ابعت /watch_ad بعد مشاهدة إعلان.",
        "",
        "📋 المهام المتاحة:",
    ]
    if not items:
        lines.append("ما في مهام إضافية حاليًا.")
        await reply(update, "\n".join(lines))
        return
    for item in items:
        mark = "✅" if item["done"] else "⬜"
        lines.append(
            f"{mark} {item['id']}. {item['title']} — {coins(item['reward'])}"
            + (f"\n{item['url']}" if item["url"] else "")
        )
    lines.append("\nبعد تنفيذ المهمة ابعت: /done_task <رقم المهمة>")
    await reply(update, "\n".join(lines))


async def watch_ad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ok, code, watched, state = store.watch_ad(update.effective_user.id)
    if ok:
        text = (
            f"📺 انضافت {coins(store.ad_reward)} عن الإعلان.\n"
            f"رصيدك: {coins(state.balance)}\n"
            f"شاهدت اليوم: {watched} إعلان"
            + ("\n🎡 ربحت لفّة عجلة حظ إضافية!" if code == "credited_spin" else "")
        )
    else:
        text = "تم حظر حسابك."
    await reply(update, text)


async def done_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or not context.args[0].isdigit():
        await reply(update, "الصيغة: /done_task <رقم المهمة>")
        return
    ok, code, state = store.complete_task(
        update.effective_user.id, int(context.args[0])
    )
    messages = {
        "claimed": f"🎉 تمت المهمة وانضافت المكافأة. رصيدك: {coins(state.balance)}",
        "already_done": "عملت هالمهمة من قبل.",
        "no_task": "ما لقيت هالمهمة.",
        "no_channel_url": "رابط القناة غير مضبوط حاليًا، حاول بعد قليل.",
        "banned": "تم حظر حسابك.",
    }
    await reply(update, messages.get(code, code))


async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    store.ensure_user(user_id)
    link = f"https://t.me/{context.bot.username}?start=ref_{user_id}"
    await reply(
        update,
        "👥 رابط دعوتك:\n"
        f"{link}\n\n"
        f"بتحصل على {store.referral_wheel_spins} دورة عجلة حظ إضافية "
        "عن كل صديق بيوثّق محفظته. التسجيل لحاله بدون توثيق ما بيعطي مكافأة.\n"
        "🛡️ الحماية: رشق الإحالات غير الموثقة أو محفظة مكررة بيعلّم الحساب مشتبهًا وبيجمّد مكافآت الإحالة والسحب حتى مراجعة الإدارة، بدون حظر تلقائي.",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(
        update,
        "الأوامر:\n"
        "/mine بدء التعدين — /claim الاستلام\n"
        "/balance الرصيد — /status الحالة — /level المستوى\n"
        "/verify توثيق المحفظة — /buy_level شراء مستوى\n"
        "/withdraw طلب سحب — /daily مكافأة يومية\n"
        "/wheel عجلة الحظ — /tasks المهام — /watch_ad إعلان — /invite الدعوة",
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
    ok, code = store.approve_payment(int(context.args[0]))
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


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN غير موجود في ملف .env")
    app = Application.builder().token(BOT_TOKEN).build()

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
    }
    for label, handler in buttons.items():
        app.add_handler(MessageHandler(filters.Text([label]), handler))

    logger.info("Bot is running. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
