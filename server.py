"""خادم API لربط واجهة Nicotine Mini App بمنطق البوت الحقيقي.

التشغيل محليًا:
    BOT_TOKEN=... python server.py

في الإنتاج (Render وغيرها) يُشغَّل عبر gunicorn:
    gunicorn server:app --bind 0.0.0.0:$PORT

الأمان:
- كل طلبات /api/* (عدا /health) تتطلب Telegram WebApp initData موقّعة،
  تُرسل في ترويسة X-Telegram-Init-Data أو Authorization: tma <initData>
  أو حقل initData في جسم JSON.
- يتحقق الخادم من توقيع HMAC-SHA256 بمفتاح مشتق من BOT_TOKEN
  (الطريقة الرسمية في وثائق تيليجرام)، ومن حداثة auth_date.
- لا يوجد أي توكن في الكود؛ BOT_TOKEN يُقرأ من متغيرات البيئة فقط.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlencode

from flask import Flask, g, jsonify, request

try:  # اختياري: على الاستضافة تأتي المتغيرات من البيئة مباشرة
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from mining import (
    BOT_COMMANDS,
    COMPETITION_END_AT,
    DEFAULT_CHANNEL_URL,
    MiningStore,
    format_amount,
    format_duration_en,
    friend_verified_message,
    new_user_admin_message,
    normalize_ton_address,
    normalize_ton_hash,
)

logger = logging.getLogger(__name__)

# رابط التطبيق المصغّر الرسمي (قابل للتجاوز بمتغير MINI_APP_URL)
DEFAULT_MINI_APP_URL = "https://t.me/samr1bot/mining"

# حساب الإدارة الذي يتواصل معه المستخدمون عند الحظر أو طلب الدعم
ADMIN_CONTACT_URL = "https://t.me/Nicotine_Support"

# بث إداري لمرة واحدة: فيديو تشويقي لكل المستخدمين من محادثة البوت.
# المفتاح ثابت حتى لا يتكرر الإرسال لمن وصله؛ بث جديد لاحقًا يحتاج
# مفتاحًا جديدًا. الفيديو يُرفع لجذر المستودع ويُقدَّم من GitHub Pages،
# ويمكن تجاوز رابطه بمتغير BROADCAST_VIDEO_URL.
# v2: الإرسال الأول وصل بالفيديو القديم، فغُيّر المفتاح ليعيد
# /broadcast_teaser confirm إرسال الفيديو الجديد للكل مرة واحدة.
BROADCAST_TEASER_KEY = "teaser-2026-12-27-v2"
BROADCAST_TEASER_CAPTION = (
    "Coming in the next few hours! Get ready, champion miners."
)
DEFAULT_BROADCAST_VIDEO_URL = (
    "https://nico-mining.github.io/nico-bot/teaser-banner-en.mp4"
)

# قناة المشروع الافتراضية من mining.py (قابلة للتجاوز بمتغير CHANNEL_URL)

# فترة تهدئة الرد التلقائي على حساب Telegram Business: مرة كل 6 ساعات
BUSINESS_AUTO_REPLY_COOLDOWN_SECONDS = 6 * 3600

# كلمات تدل على أن رسالة المستخدم بلاغ عن مشكلة، فيأخذ رد المشاكل
# الخاص بدل الرد الترحيبي (وبتهدئة مستقلة عنه)
BUSINESS_PROBLEM_KEYWORDS = (
    "مشكلة",
    "ما وصل",
    "خطأ",
    "سحب",
    "توثيق",
    "ما اشتغل",
    "ما عم يشتغل",
    "علّق",
    "علق",
    "واقف",
    # كل مواضيع البوت بشكل عام: أي سؤال عنها يأخذ رد المشاكل
    "تعدين",
    "إعلان",
    "اعلان",
    "عجلة",
    "مهام",
    "مهمة",
    "ترقية",
    "مستوى",
    "رصيد",
    "محفظة",
    "حظر",
    "محظور",
    "إحالة",
    "احالة",
    "مكافأة",
    "problem",
    "issue",
    "withdraw",
    "verify",
    "error",
    "stuck",
    "not working",
    "mining",
    "ads",
    "advert",
    "wheel",
    "spin",
    "tasks",
    "upgrade",
    "level",
    "balance",
    "wallet",
    "banned",
    "referral",
    "reward",
)

# رسائل خطأ عربية واضحة لكل رمز خطأ من منطق البوت
ERROR_MESSAGES = {
    "unauthorized": "بيانات تسجيل الدخول من تيليجرام غير صالحة أو منتهية. أعد فتح التطبيق من البوت.",
    "forbidden": "هذه الصفحة للإدارة فقط.",
    "banned": "تم حظر حسابك. إذا كنت تعتقد أن هذا خطأ، تواصل مع الإدارة.",
    "no_user": "ما لقينا هالمستخدم.",
    "cannot_ban_admin": "لا يمكن حظر حساب إدارة.",
    "bad_request": "طلب غير صالح، تحقق من البيانات المرسلة.",
    "already_mining": "عندك جلسة تعدين جارية أصلًا.",
    "claim_first": "جلستك انتهت، استلم مكافأتك أولًا ثم ابدأ جلسة جديدة.",
    "no_session": "ما عندك جلسة تعدين. ابدأ التعدين أولًا.",
    "not_ready": "لسا ما انتهت جلسة التعدين، ارجع بعد اكتمال 24 ساعة.",
    "too_soon": "أخدت مكافأة اليوم أصلًا، ارجع بعد 24 ساعة.",
    "no_task": "ما لقينا هالمهمة.",
    "already_done": "عملت هالمهمة من قبل.",
    "not_verified": "لازم توثّق محفظتك أولًا.",
    "max_level": "وصلت لأعلى مستوى.",
    "invalid_target": "المستوى الهدف غير صالح، اختر مستوى أعلى من مستواك الحالي وحتى 100.",
    "insufficient_balance": "رصيدك ما بيكفي.",
    "below_minimum": "المبلغ أقل من الحد الأدنى للسحب.",
    "withdrawal_not_open": "السحب يفتح في 15 يناير 2027.",
    "withdrawal_frozen": "سحبك مجمّد مؤقتًا لمراجعة الإدارة بسبب اشتباه بإحالات وهمية. تواصل مع الإدارة.",
    "already_verified": "محفظتك موثّقة أصلًا.",
    "wallet_used": "هالمحفظة مربوطة بحساب ثاني.",
    "tx_used": "رقم المعاملة هاد مستخدم من قبل.",
    "invalid_wallet": "عنوان المحفظة غير صالح، انسخه كاملًا من محفظتك.",
    "invalid_tx_hash": "رقم المعاملة غير صالح، انسخه كاملًا أو اتركه فارغًا إذا كتبت التعليق.",
    "tx_not_found": "ما لقينا دفعة التوثيق بعد. تأكد أنك أرسلت 0.06 TON لمحفظة الاستلام وكتبت التعليق، وانتظر دقيقة ثم حاول مجددًا.",
    "tx_mismatch": "لقينا معاملة لكنها لا تطابق شروط التوثيق (المبلغ أو التعليق أو المحفظة). راجع البيانات وحاول مجددًا.",
    "level_tx_not_found": "ما لقينا دفعة المستوى بعد. تأكد أنك أرسلت المبلغ كاملًا من محفظتك الموثّقة لمحفظة الاستلام وكتبت التعليق، وانتظر دقيقة ثم حاول مجددًا.",
    "level_tx_mismatch": "لقينا معاملة لكنها لا تطابق شروط شراء المستوى (المبلغ أو التعليق أو المحفظة). راجع البيانات وحاول مجددًا.",
    "level_changed": "تغيّر مستواك منذ الدفع، تواصل مع الإدارة لمراجعة دفعتك.",
    "ton_api_error": "خدمة التحقق من شبكة TON غير متاحة حاليًا، حاول بعد قليل.",
    "not_found": "الصفحة غير موجودة.",
    "server_error": "حدث خطأ في الخادم، حاول بعد قليل.",
}

# رموز تُرجع 403 بدل 400
FORBIDDEN_CODES = {"not_verified", "forbidden", "banned", "withdrawal_frozen", "withdrawal_not_open"}


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def env_admin_ids() -> set[int]:
    """معرّفات حسابات الإدارة من ADMIN_IDS (نفس صيغة bot.py)."""
    return {
        int(x)
        for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",")
        if x.isdigit()
    }


def network_fingerprint(ip_text: str | None, secret: str) -> str | None:
    """بصمة HMAC لشبكة /24 (IPv4) أو /64 (IPv6)، دون حفظ IP الخام."""
    if not ip_text:
        return None
    try:
        ip = ipaddress.ip_address(ip_text.strip())
    except ValueError:
        return None
    prefix = 24 if ip.version == 4 else 64
    network = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    key = (secret or "nicotine-network-fingerprint").encode()
    return hmac.new(
        key, str(network).encode(), hashlib.sha256
    ).hexdigest()


def build_store() -> MiningStore:
    """نفس أسماء متغيرات البيئة المستخدمة في bot.py."""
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
        protected_ids=env_admin_ids(),
    )
    store.ensure_default_tasks(
        os.environ.get("CHANNEL_URL", "").strip() or DEFAULT_CHANNEL_URL
    )
    return store


def validate_init_data(init_data: str, bot_token: str, max_age: int) -> dict | None:
    """يتحقق من توقيع initData ويرجع بيانات المستخدم أو None.

    الطريقة الرسمية: secret = HMAC_SHA256(key="WebAppData", msg=BOT_TOKEN)،
    ثم hash = HMAC_SHA256(key=secret, msg=data_check_string) حيث
    data_check_string هي أزواج key=value مرتبة أبجديًا ومفصولة بسطر جديد
    (بدون حقل hash نفسه).
    """
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None
    # حداثة البيانات: منع إعادة استخدام initData قديمة
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        return None
    if max_age > 0 and (auth_date <= 0 or time.time() - auth_date > max_age):
        return None
    try:
        user = json.loads(pairs.get("user", ""))
    except (ValueError, TypeError):
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    user["_start_param"] = pairs.get("start_param", "")
    return user


def telegram_api_call(bot_token: str, method: str, payload: dict) -> dict | None:
    """ينادي Telegram Bot API عبر HTTPS؛ يرجع الرد أو None عند الفشل.

    لا يرفع استثناء أبدًا حتى لا يكسر تشغيل الخادم أو رد الـwebhook.
    """
    if not bot_token:
        return None
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode() or "{}")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("Telegram API %s failed: %s", method, exc)
        return None


def register_telegram_webhook(
    bot_token: str,
    public_url: str,
    secret: str = "",
    api_call=None,
) -> bool:
    """يسجّل /telegram/webhook عند تيليجرام؛ الفشل لا يكسر التشغيل."""
    public_url = (public_url or "").strip().rstrip("/")
    if not bot_token or not public_url:
        return False
    payload: dict = {
        "url": f"{public_url}/telegram/webhook",
        "allowed_updates": ["message", "business_connection", "business_message"],
    }
    if secret:
        payload["secret_token"] = secret
    call = api_call or (lambda method, data: telegram_api_call(bot_token, method, data))
    try:
        result = call("setWebhook", payload)
    except Exception as exc:  # لا نكسر بدء الخادم أبدًا
        logger.warning("setWebhook failed: %s", exc)
        return False
    ok = bool(result and result.get("ok"))
    if ok:
        logger.info("Telegram webhook registered: %s", payload["url"])
    else:
        logger.warning("setWebhook not confirmed: %s", result)
    return ok


def register_telegram_commands(bot_token: str, api_call=None) -> bool:
    """يسجّل قائمة أوامر البوت الإنجليزية عند تيليجرام (زر «/»).

    الفشل يُسجَّل فقط ولا يكسر تشغيل الخادم، مثل تسجيل الـwebhook.
    """
    if not bot_token:
        return False
    payload = {
        "commands": [
            {"command": command, "description": description}
            for command, description in BOT_COMMANDS
        ]
    }
    call = api_call or (lambda method, data: telegram_api_call(bot_token, method, data))
    try:
        result = call("setMyCommands", payload)
    except Exception as exc:  # لا نكسر بدء الخادم أبدًا
        logger.warning("setMyCommands failed: %s", exc)
        return False
    ok = bool(result and result.get("ok"))
    if ok:
        logger.info("Telegram bot commands registered")
    else:
        logger.warning("setMyCommands not confirmed: %s", result)
    return ok


# ---------- التحقق التلقائي من دفعات TON على الشبكة ----------
# محفظة استلام التوثيق العامة (عنوان عام، ليس سرًا)؛ تُتجاوز بمتغير
# البيئة OWNER_TON_WALLET في Render عند تغيير المحفظة.
DEFAULT_OWNER_TON_WALLET = "UQCwc5qxugOUIu5XGzxqgFSyGF_-24fFcs-aaEG4ibg663F_"

# واجهة Toncenter العامة: تعمل دون مفتاح (حدّها طلب/ثانية تقريبًا)؛
# مفتاح TONCENTER_API_KEY الاختياري يرفع الحد فقط.
TONCENTER_API_BASE = "https://toncenter.com/api/v2"
# أقدم دفعة توثيق مقبولة: تمنع إعادة تقديم دفعات قديمة جدًا.
VERIFICATION_MAX_AGE_SECONDS = 30 * 24 * 3600


class TonVerifyError(Exception):
    """رمز خطأ تحقق TON يُترجم لرسالة عربية في ERROR_MESSAGES."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def owner_ton_wallet() -> str:
    return os.environ.get("OWNER_TON_WALLET", "").strip() or DEFAULT_OWNER_TON_WALLET


def verification_memo(telegram_id: int) -> str:
    """التعليق الذي يكتبه المستخدم مع الدفعة لربطها بحسابه."""
    return f"NIC-{telegram_id}"


def level_memo(telegram_id: int, level: int, target_level: int | None = None) -> str:
    """تعليق دفعة شراء المستوى: يربط الدفعة بالحساب والمستوى الحالي والهدف.

    للمستوى التالي فقط يبقى الشكل القديم NIC-LVL-<id>-<level>،
    وللهدف الأبعد يُضاف الهدف: NIC-LVL-<id>-<level>-<target>.
    """
    if target_level is None or target_level == level + 1:
        return f"NIC-LVL-{telegram_id}-{level}"
    return f"NIC-LVL-{telegram_id}-{level}-{target_level}"


def _memo_telegram_id(comment: str) -> int | None:
    m = re.search(r"\bNIC-(\d+)\b", comment or "", re.IGNORECASE)
    return int(m.group(1)) if m else None


def _memo_level(comment: str) -> tuple[int, ...] | None:
    m = re.search(
        r"\bNIC-LVL-(\d+)-(\d+)(?:-(\d+))?\b", comment or "", re.IGNORECASE)
    if not m:
        return None
    if m.group(3) is not None:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return (int(m.group(1)), int(m.group(2)))


def _message_comment(msg: dict) -> str:
    if msg.get("message"):
        return str(msg["message"])
    data = msg.get("msg_data") or {}
    if data.get("@type") == "msg.dataText" and data.get("text"):
        try:
            return base64.b64decode(data["text"]).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return ""
    return ""


def _payment_from_message(msg: dict, tx: dict) -> dict | None:
    try:
        value = int(msg.get("value") or 0)
    except (TypeError, ValueError):
        return None
    source = normalize_ton_address(str(msg.get("source") or ""))
    destination = normalize_ton_address(str(msg.get("destination") or ""))
    if not source or not destination or value <= 0:
        return None
    tx_id = tx.get("transaction_id") or {}
    return {
        "source": source,
        "destination": destination,
        "value_nano": value,
        "comment": _message_comment(msg),
        # هاش الرسالة الداخلية نفسه عند المرسل والمستلم: مفتاح منع
        # إعادة الاستخدام مهما كانت صيغة الهاش التي قدمها المستخدم.
        "message_hash": normalize_ton_hash(str(msg.get("hash") or "")),
        "tx_hash": normalize_ton_hash(str(tx_id.get("hash") or "")),
        "utime": int(tx.get("utime") or 0),
    }


def fetch_ton_transactions(address: str, lt: str = "", tx_hash: str = "") -> list[dict]:
    """أحدث معاملات عنوان من Toncenter العام؛ يرفع TonVerifyError."""
    params = {"address": address, "limit": "100"}
    if lt and tx_hash:
        params["lt"] = lt
        params["hash"] = tx_hash
    api_key = os.environ.get("TONCENTER_API_KEY", "").strip()
    if api_key:
        params["api_key"] = api_key
    url = f"{TONCENTER_API_BASE}/getTransactions?{urlencode(params)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode() or "{}")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("Toncenter getTransactions failed: %s", exc)
        raise TonVerifyError("ton_api_error") from exc
    if not payload.get("ok") or not isinstance(payload.get("result"), list):
        logger.warning("Toncenter unexpected response: %s", str(payload)[:200])
        raise TonVerifyError("ton_api_error")
    return payload["result"]


def _scan_transactions(fetcher, address: str, max_pages: int):
    """يولّد معاملات العنوان صفحة صفحة (الأحدث أولًا)."""
    lt = tx_hash = ""
    for page in range(max_pages):
        if page:
            time.sleep(1.05)  # حد Toncenter العام دون مفتاح
        txs = fetcher(address, lt, tx_hash)
        if not txs:
            return
        yield from txs
        last = txs[-1].get("transaction_id") or {}
        lt, tx_hash = str(last.get("lt") or ""), str(last.get("hash") or "")
        if not lt or not tx_hash or len(txs) < 100:
            return


def find_ton_payment(
    *, telegram_id: int, user_wallet: str, owner_wallet: str,
    amount_ton: float, tx_hash: str = "", fetcher=None, now: float | None = None,
    level: int | None = None,
    target_level: int | None = None,
) -> dict:
    """يجد دفعة TON صالحة على الشبكة أو يرفع TonVerifyError.

    الشروط كلها: من محفظة المستخدم إلى محفظة الاستلام، بمبلغ لا يقل
    عن المطلوب، وحديثة، وإما تعليقها يطابق الغرض (NIC-<telegram_id>
    للتوثيق، أو NIC-LVL-<telegram_id>-<level> لشراء المستوى) أو هاشها
    (معاملة أو رسالة، بأي صيغة) يطابق ما قدمه المستخدم. عند تقديم
    هاش معاملة المرسل تُفحص أيضًا معاملات محفظة المستخدم الصادرة،
    لأن هاش معاملة المرسل يختلف عن هاش معاملة المستلم.
    """
    fetcher = fetcher or fetch_ton_transactions
    now = time.time() if now is None else now
    user_raw = normalize_ton_address(user_wallet)
    owner_raw = normalize_ton_address(owner_wallet)
    if not user_raw:
        raise TonVerifyError("invalid_wallet")
    if not owner_raw:
        raise TonVerifyError("ton_api_error")
    wanted_hash = normalize_ton_hash(tx_hash) if tx_hash else None
    if tx_hash and not wanted_hash:
        raise TonVerifyError("invalid_tx_hash")
    min_nano = int(round(amount_ton * 1_000_000_000))
    saw_mismatch = False

    def check(payment: dict) -> dict | None:
        nonlocal saw_mismatch
        if payment["destination"] != owner_raw or payment["source"] != user_raw:
            return None
        if level is None:
            memo_id = _memo_telegram_id(payment["comment"])
            memo_match = memo_id == telegram_id
            memo_other = memo_id is not None and memo_id != telegram_id
            memo_wrong_level = False
        else:
            parsed = _memo_level(payment["comment"])
            target = level + 1 if target_level is None else target_level
            memo_match = parsed in (
                (telegram_id, level, target),
                # الشكل القديم صالح للمستوى التالي فقط
                (telegram_id, level) if target == level + 1 else None,
            )
            memo_other = parsed is not None and parsed[0] != telegram_id
            memo_wrong_level = (
                parsed is not None and parsed[0] == telegram_id
                and not memo_match
            )
        hash_match = bool(wanted_hash) and wanted_hash in (
            payment["message_hash"], payment["tx_hash"])
        if memo_other or memo_wrong_level:
            if hash_match or memo_wrong_level:
                saw_mismatch = True
            return None
        if wanted_hash and not hash_match:
            return None
        if not wanted_hash and not memo_match:
            return None
        if payment["value_nano"] < min_nano:
            saw_mismatch = True
            return None
        if payment["utime"] and now - payment["utime"] > VERIFICATION_MAX_AGE_SECONDS:
            saw_mismatch = True
            return None
        if not payment["message_hash"]:
            return None
        return payment

    # 1) معاملات محفظة الاستلام الواردة (مسار التعليق والهاش معًا)
    for tx in _scan_transactions(fetcher, owner_wallet, max_pages=5):
        msg = tx.get("in_msg") or {}
        payment = _payment_from_message(msg, tx) if msg else None
        if payment and (found := check(payment)):
            return found
    # 2) هاش معاملة المرسل: معاملات محفظة المستخدم الصادرة
    if wanted_hash:
        for tx in _scan_transactions(fetcher, user_wallet, max_pages=2):
            for msg in tx.get("out_msgs") or []:
                payment = _payment_from_message(msg, tx)
                if payment and (found := check(payment)):
                    return found
    if level is None:
        raise TonVerifyError("tx_mismatch" if saw_mismatch else "tx_not_found")
    raise TonVerifyError(
        "level_tx_mismatch" if saw_mismatch else "level_tx_not_found")


def find_verification_payment(**kwargs) -> dict:
    return find_ton_payment(**kwargs)


def find_level_payment(*, level: int, target_level: int | None = None, **kwargs) -> dict:
    return find_ton_payment(level=level, target_level=target_level, **kwargs)


def create_app(
    store: MiningStore | None = None,
    bot_token: str | None = None,
    admin_ids: set[int] | None = None,
    webhook_secret: str | None = None,
    public_url: str | None = None,
    mini_app_url: str | None = None,
    channel_url: str | None = None,
    telegram_sender=None,
    ton_fetcher=None,
    owner_wallet: str | None = None,
    register_commands: bool = False,
    broadcast_executor=None,
    broadcast_video_url: str | None = None,
    broadcast_delay_seconds: float = 0.05,
    competition_scheduler: bool = False,
) -> Flask:
    app = Flask(__name__)
    app.config["STORE"] = store if store is not None else build_store()
    app.config["ADMIN_IDS"] = admin_ids if admin_ids is not None else env_admin_ids()
    app.config["BOT_TOKEN"] = (
        bot_token if bot_token is not None else os.environ.get("BOT_TOKEN", "").strip()
    )
    app.config["TELEGRAM_WEBHOOK_SECRET"] = (
        webhook_secret
        if webhook_secret is not None
        else os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    )
    app.config["PUBLIC_URL"] = (
        public_url
        if public_url is not None
        else os.environ.get("PUBLIC_URL", "").strip()
    )
    app.config["MINI_APP_URL"] = (
        mini_app_url
        or os.environ.get("MINI_APP_URL", "").strip()
        or DEFAULT_MINI_APP_URL
    )
    app.config["CHANNEL_URL"] = (
        channel_url
        or os.environ.get("CHANNEL_URL", "").strip()
        or DEFAULT_CHANNEL_URL
    )
    # مرسِل قابل للحقن في الاختبارات: (method, payload) -> dict | None
    app.config["TELEGRAM_SENDER"] = telegram_sender or (
        lambda method, data: telegram_api_call(app.config["BOT_TOKEN"], method, data)
    )
    # جالب معاملات TON قابل للحقن في الاختبارات
    app.config["TON_FETCHER"] = ton_fetcher
    app.config["BROADCAST_VIDEO_URL"] = (
        broadcast_video_url
        or os.environ.get("BROADCAST_VIDEO_URL", "").strip()
        or DEFAULT_BROADCAST_VIDEO_URL
    )
    app.config["BROADCAST_DELAY_SECONDS"] = max(0.0, broadcast_delay_seconds)
    # منفّذ قابل للحقن في الاختبارات؛ في الإنتاج خيط خلفي حتى يرد
    # الـwebhook فورًا ولا ينتظر إرسال كل المستخدمين.
    app.config["BROADCAST_EXECUTOR"] = broadcast_executor or (
        lambda fn: threading.Thread(target=fn, daemon=True).start()
    )
    app.config["_broadcast_lock"] = threading.Lock()
    app.config["NETWORK_FINGERPRINT_SECRET"] = os.environ.get(
        "NETWORK_FINGERPRINT_SECRET", ""
    ).strip() or app.config["BOT_TOKEN"]
    app.config["COMPETITION_SCHEDULER"] = competition_scheduler
    app.config["_network_fingerprint_cache"] = {}
    app.config["_competition_lock"] = threading.Lock()
    app.config["_competition_last_process_at"] = 0.0
    app.config["OWNER_TON_WALLET"] = (
        owner_wallet.strip() if owner_wallet else owner_ton_wallet()
    )
    app.config["INIT_DATA_MAX_AGE"] = int(env_float("INIT_DATA_MAX_AGE", 86400))
    app.config["ALLOWED_ORIGINS"] = {
        o.strip()
        for o in os.environ.get(
            "ALLOWED_ORIGINS", "https://nico-mining.github.io"
        ).split(",")
        if o.strip()
    }

    store = app.config["STORE"]
    # مهمة القناة تتبع الرابط المحسوم (الافتراضي عند غياب CHANNEL_URL)
    # حتى تُصلَح مهمة قديمة أُنشئت برابط فارغ
    store.ensure_default_tasks(app.config["CHANNEL_URL"])
    # درع الحماية لا يعلّم حسابات الإدارة كمشتبهة تلقائيًا
    store.protected_ids = set(store.protected_ids) | set(app.config["ADMIN_IDS"])

    # ---------- CORS (الواجهة على GitHub Pages) ----------
    @app.after_request
    def add_cors(resp):
        origin = request.headers.get("Origin", "")
        if origin and (origin in app.config["ALLOWED_ORIGINS"] or "*" in app.config["ALLOWED_ORIGINS"]):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Headers"] = (
                "Content-Type, X-Telegram-Init-Data, Authorization"
            )
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Vary"] = "Origin"
        return resp

    @app.route("/api/<path:_any>", methods=["OPTIONS"])
    def options(_any):
        return ("", 204)

    # ---------- أدوات ----------
    def error(code: str, status: int | None = None):
        if status is None:
            status = 403 if code in FORBIDDEN_CODES else 400
            if code == "ton_api_error":
                status = 502
        payload = {
            "ok": False,
            "code": code,
            "error": ERROR_MESSAGES.get(code, code),
        }
        if code == "banned":
            payload["contact_url"] = ADMIN_CONTACT_URL
        return jsonify(payload), status

    def annotate_admin_users(users: list[dict]) -> list[dict]:
        """يعلّم حسابات الإدارة في القوائم حتى لا تظهر لها أزرار حظر."""
        for user in users:
            user["is_admin"] = user.get("telegram_id") in app.config["ADMIN_IDS"]
        return users

    def admin_category_lists() -> dict:
        """كل فئات الإدارة دفعة واحدة لتحديث الأزرار والعدّادات فورًا."""
        return {
            "users": annotate_admin_users(store.list_flagged_users()),
            "banned_users": annotate_admin_users(store.list_banned_users()),
            "clean_users": annotate_admin_users(store.list_clean_users()),
            "verified_users": annotate_admin_users(store.list_verified_users()),
            "all_users": annotate_admin_users(store.list_users()),
        }

    def unban_admin_if_needed(telegram_id: int, state):
        """حساب الإدارة لا يُحظر أبدًا؛ يُفك أي حظر قديم عند أول طلب."""
        if telegram_id in app.config["ADMIN_IDS"] and state.is_banned:
            ok, _ = store.set_banned(telegram_id, False)
            if ok:
                return store.get_user(telegram_id)
        return state

    def state_payload(telegram_id: int) -> dict:
        now = time.time()
        # لقطة واحدة باتصال واحد بدل ثمانية استعلامات منفصلة؛
        # هذا كان جزءًا كبيرًا من تأخر ردّ استلام مكافأة القناة.
        snapshot = store.user_snapshot(telegram_id, now=now)
        s = snapshot["state"]
        tier_name, tier_icon = store.tier_for_level(s.level)
        if s.session_ends_at is None:
            mining_status = "idle"
        elif now < s.session_ends_at:
            mining_status = "running"
        else:
            mining_status = "ready"
        return {
            "telegram_id": s.telegram_id,
            "is_admin": telegram_id in app.config["ADMIN_IDS"],
            "admin_contact_url": ADMIN_CONTACT_URL,
            "is_banned": s.is_banned,
            "is_flagged": s.is_flagged,
            "balance": s.balance,
            "level": s.level,
            "max_level": store.max_level,
            "tier": {"name": tier_name, "icon": tier_icon},
            "verified": s.verified,
            "verified_wallet": (
                None if str(s.verified_wallet or "").startswith("manual:")
                else s.verified_wallet
            ),
            "mining": {
                "status": mining_status,
                "started_at": s.session_started_at,
                "ends_at": s.session_ends_at,
                "reward": s.session_reward,
                "seconds_left": store.seconds_left(s, now=now),
                "level_reward": store.reward_for_level(s.level),
            },
            "ads": {
                "watched_today": snapshot["ads_today"],
                "watched_total": snapshot["ads_total"],
                "reward": store.ad_reward,
                "spin_every": store.ad_spin_every,
                "until_next_spin": snapshot["ads_until_next_spin"],
            },
            "daily": {
                "streak": s.daily_streak,
                "last_claim_at": s.last_daily_at,
                "next_at": (s.last_daily_at + 86400) if s.last_daily_at else None,
                "next_reward": store.daily_login_reward * (s.daily_streak + 1),
            },
            "wheel": {
                "extra_spins": s.wheel_spins,
                "last_spin_at": s.last_wheel_at,
                "next_at": (
                    s.last_wheel_at + store.wheel_cooldown_seconds
                    if s.last_wheel_at
                    else None
                ),
                "prizes": list(store.wheel_prizes),
                "weights": list(store.wheel_weights),
                "rare_prize": 50.0,
            },
            "competition": store.competition_for_user(telegram_id, now=now),
            "referrals": snapshot["referrals"],
            "verified_referrals": snapshot["verified_referrals"],
            "referral_spins_earned": snapshot["referral_spins_earned"],
            "verified_referrals_today": snapshot[
                "verified_referrals_today"
            ],
            "total_claims": s.total_claims,
            "tasks": snapshot["tasks"],
            "prices": {
                "upgrade_coins": store.coin_price_for_next_level(s.level),
                "upgrade_ton": store.price_for_next_level(s.level),
                "verification_ton": store.verification_ton,
                "verification_reward": store.verification_reward,
                "min_withdrawal": store.min_withdrawal,
                "owner_wallet": app.config["OWNER_TON_WALLET"],
                "verification_memo": verification_memo(telegram_id),
                "level_memo": (
                    level_memo(telegram_id, s.level)
                    if s.level < store.max_level else None
                ),
            },
            "server_time": now,
        }

    def ok_response(telegram_id: int, code: str = "ok", status: int = 200, **extra):
        payload = {"ok": True, "code": code, "state": state_payload(telegram_id)}
        payload.update(extra)
        return jsonify(payload), status

    def result_response(ok: bool, code: str, telegram_id: int, **extra):
        if not ok:
            return error(code)
        return ok_response(telegram_id, code=code, **extra)

    def authenticate() -> int | None:
        """يرجع telegram_id بعد التحقق من initData أو None."""
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        if not init_data:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("tma "):
                init_data = auth[4:].strip()
        if not init_data and request.is_json:
            body = request.get_json(silent=True) or {}
            init_data = str(body.get("initData", "") or "")
        if not init_data:
            init_data = request.args.get("initData", "")
        user = validate_init_data(
            init_data, app.config["BOT_TOKEN"], app.config["INIT_DATA_MAX_AGE"]
        )
        if user is None:
            return None
        referred_by = None
        start_param = str(user.get("_start_param", ""))
        if start_param.startswith("ref_"):
            try:
                referred_by = int(start_param[4:])
            except ValueError:
                referred_by = None
        # فتح التطبيق المصغّر دخول فعلي: طالب بتنبيه الإدارة هنا
        # حتى لا يضيع إن سجّل المستخدم من التطبيق قبل أي /start.
        state, _created, should_alert = store.ensure_user_with_alert_claim(
            user["id"], referred_by=referred_by,
            username=(str(user["username"]) if user.get("username") else None),
            first_name=(str(user["first_name"]) if user.get("first_name") else None),
        )
        if should_alert:
            full_name = " ".join(
                str(user.get(field) or "").strip()
                for field in ("first_name", "last_name")
            ).strip()
            # notify_admins_new_user معرّفة لاحقًا في نفس النطاق
            # وتُستدعى عند الطلب فقط، فالربط المتأخر سليم.
            notify_admins_new_user(
                user["id"],
                full_name or None,
                str(user["username"]) if user.get("username") else None,
            )
        state = unban_admin_if_needed(user["id"], state)
        # بصمة الشبكة من IP الطلب خلف بروكسي Render، مشفّرة بـHMAC؛
        # لا يُحفظ IP الخام أبدًا.
        # fingerprint failure must never break auth:
        # أي فشل بالبصمة لا يكسر الحالة ولا الإدارة.
        try:
            route = request.access_route
            fingerprint = network_fingerprint(
                route[0] if route else request.remote_addr,
                app.config["NETWORK_FINGERPRINT_SECRET"],
            )
            g.network_fingerprint = fingerprint
            if fingerprint:
                cache = app.config["_network_fingerprint_cache"]
                if cache.get(user["id"]) != fingerprint:
                    store.record_network_fingerprint(
                        user["id"], fingerprint)
                    cache[user["id"]] = fingerprint
        except Exception as exc:  # لا يكسر أي طلب مستخدم
            logger.warning("network fingerprint failed: %s", exc)
            g.network_fingerprint = None
        g.telegram_user = user
        g.is_banned = state.is_banned
        return user["id"]

    def auth_or_error(admin: bool = False):
        """(uid, None) عند النجاح أو (None, رد خطأ).

        المحظور يُرفض من كل النقاط، وغير الإدارة يُرفض من نقاط الإدارة.
        """
        uid = authenticate()
        if uid is None:
            return None, error("unauthorized", 401)
        if getattr(g, "is_banned", False):
            return None, error("banned", 403)
        if admin and uid not in app.config["ADMIN_IDS"]:
            return None, error("forbidden", 403)
        return uid, None

    def body() -> dict:
        return request.get_json(silent=True) or {}

    def target_level_from_body(current_level: int):
        """المستوى الهدف من الجسم؛ None إن غاب، وFalse إن كان غير صالح الشكل."""
        data = body()
        raw = data.get("target_level", data.get("targetLevel"))
        if raw is None or raw == "":
            return current_level + 1
        if isinstance(raw, bool):
            return False
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        if not isinstance(raw, int):
            return False
        return raw

    # ---------- endpoints ----------
    @app.get("/health")
    def health():
        process_competition_events()
        return jsonify(ok=True, status="up", server_time=time.time())

    @app.get("/")
    def index():
        return jsonify(ok=True, service="Nicotine Mini App API", health="/health")

    @app.get("/api/state")
    def api_state():
        uid, err = auth_or_error()
        if err is not None:
            return err
        process_competition_events()
        return ok_response(uid)

    @app.get("/api/admin/stats")
    def api_admin_stats():
        """إحصائيات البوت للإدارة فقط (ADMIN_IDS)."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(ok=True, code="ok", stats=store.admin_stats())

    @app.get("/api/admin/flagged")
    def api_admin_flagged():
        """قائمة المشتبهين فقط لمراجعة الإدارة (المحظورون منفصلون)."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(ok=True, code="ok", **admin_category_lists())

    @app.post("/api/admin/scan")
    def api_admin_scan():
        """فحص الحسابات الوهمية ورشق الإحالات الآن (تعليم فقط، لا حظر)."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        scan = store.scan_fake_referrals()
        return jsonify(
            ok=True, code="ok", scan=scan, stats=store.admin_stats(),
            **admin_category_lists(),
        )

    @app.get("/api/admin/banned")
    def api_admin_banned():
        """قائمة المحظورين فقط، في خانة مستقلة بالإدارة."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(
            ok=True, code="ok",
            users=annotate_admin_users(store.list_banned_users()),
        )

    @app.get("/api/admin/clean")
    def api_admin_clean():
        """الحسابات السليمة فقط: غير محظورة وبلا اشتباه."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(
            ok=True, code="ok",
            users=annotate_admin_users(store.list_clean_users()),
        )

    @app.get("/api/admin/verified")
    def api_admin_verified():
        """الحسابات الموثّقة المحفظة فقط."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(
            ok=True, code="ok",
            users=annotate_admin_users(store.list_verified_users()),
        )

    @app.get("/api/admin/users")
    def api_admin_users():
        """قائمة أحدث المستخدمين للإدارة فقط (حتى 200)."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        try:
            limit = int(request.args.get("limit", 200))
        except ValueError:
            limit = 200
        return jsonify(
            ok=True, code="ok",
            users=annotate_admin_users(store.list_users(limit)),
        )

    @app.post("/api/admin/user-search")
    def api_admin_user_search():
        """بحث الإدارة عن مستخدم بالـID: {telegram_id}."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        data = body()
        target = data.get("telegram_id")
        if isinstance(target, str) and target.strip().isdigit():
            target = int(target.strip())
        if not isinstance(target, int) or isinstance(target, bool):
            return error("bad_request")
        user = store.get_admin_user(target)
        if user is None:
            return error("no_user", 404)
        return jsonify(
            ok=True, code="ok",
            user=annotate_admin_users([user])[0],
        )

    @app.post("/api/admin/verify-user")
    def api_admin_verify_user():
        """توثيق يدوي من الإدارة: {telegram_id}، مرة واحدة فقط."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        data = body()
        target = data.get("telegram_id")
        if isinstance(target, str) and target.strip().isdigit():
            target = int(target.strip())
        if not isinstance(target, int) or isinstance(target, bool):
            return error("bad_request")
        ok, code = store.manual_verify_user(target)
        if not ok:
            return error(code, 404 if code == "no_user" else 400)
        # إشعار المستخدم أنه صار موثّقًا + إشعار الداعي كالتوثيق العادي
        try:
            send_telegram(
                target,
                "✅ Your account is now verified! "
                "You received the verification reward: +1 NIC. "
                "Withdrawals, level upgrades and referral rewards "
                "are unlocked.",
                with_app_button=True,
            )
        except Exception as exc:
            logger.warning("manual verify user notify failed: %s", exc)
        notify_referrer_friend_verified(target)
        user = store.get_admin_user(target)
        return jsonify(
            ok=True, code=code, telegram_id=target,
            user=annotate_admin_users([user])[0] if user else None,
            **admin_category_lists(),
        )

    @app.post("/api/admin/ban")
    def api_admin_ban():
        """حظر/فك حظر مستخدم: {telegram_id, banned}."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        data = body()
        target = data.get("telegram_id")
        banned = data.get("banned")
        if not isinstance(target, int) or not isinstance(banned, bool):
            return error("bad_request")
        if banned and target in app.config["ADMIN_IDS"]:
            return error("cannot_ban_admin")
        ok, code = store.set_banned(target, banned)
        if not ok:
            return error(code, 404)
        return jsonify(
            ok=True, code=code, telegram_id=target, banned=banned,
            **admin_category_lists(),
        )

    @app.post("/api/admin/flag")
    def api_admin_flag():
        """تعليم/إلغاء اشتباه: {telegram_id, flagged}."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        data = body()
        target = data.get("telegram_id")
        flagged = data.get("flagged")
        if not isinstance(target, int) or not isinstance(flagged, bool):
            return error("bad_request")
        ok, code = store.set_flagged(target, flagged)
        if not ok:
            return error(code, 404)
        return jsonify(
            ok=True, code=code, telegram_id=target, flagged=flagged,
            **admin_category_lists(),
        )

    @app.post("/api/start-mining")
    def api_start_mining():
        uid, err = auth_or_error()
        if err is not None:
            return err
        ok, code, _ = store.start_session(uid)
        return result_response(ok, code, uid)

    @app.post("/api/claim")
    def api_claim():
        uid, err = auth_or_error()
        if err is not None:
            return err
        before = store.ensure_user(uid)
        ok, code, _ = store.claim(uid)
        return result_response(ok, code, uid, claimed=before.session_reward if ok else 0)

    @app.post("/api/daily")
    def api_daily():
        uid, err = auth_or_error()
        if err is not None:
            return err
        ok, code, state = store.daily_login(uid)
        reward = store.daily_login_reward * state.daily_streak if ok else 0
        return result_response(ok, code, uid, reward=reward, streak=state.daily_streak)

    @app.post("/api/spin")
    def api_spin():
        uid, err = auth_or_error()
        if err is not None:
            return err
        ok, code, prize, _ = store.spin_wheel(uid)
        return result_response(ok, code, uid, prize=prize)

    @app.post("/api/ad")
    def api_ad():
        """يسجّل مشاهدة إعلان بعد نجاح AdsGram في الواجهة ويضيف المكافأة.

        ملاحظة: التحقق من جهة الخادم عبر AdsGram Reward URL خطوة لاحقة.
        الإعلانات بلا حد يومي.
        """
        uid, err = auth_or_error()
        if err is not None:
            return err
        ok, code, watched, _ = store.watch_ad(
            uid,
            source=body().get("source", "tads"),
            network_fingerprint=getattr(g, "network_fingerprint", None),
        )
        return result_response(
            ok, code, uid, ads_watched=watched,
            reward=store.ad_reward if ok else 0,
            spin_awarded=(code == "credited_spin"),
            ads_total=store.ads_watched_total(uid) if ok else None,
            ads_until_next_spin=store.ads_until_next_spin(uid) if ok else None,
        )

    @app.post("/api/task/complete")
    def api_task_complete():
        uid, err = auth_or_error()
        if err is not None:
            return err
        task_id = body().get("task_id")
        if not isinstance(task_id, int):
            return error("bad_request")
        ok, code, _ = store.complete_task(uid, task_id)
        return result_response(ok, code, uid)

    @app.post("/api/upgrade-coins")
    def api_upgrade_coins():
        uid, err = auth_or_error()
        if err is not None:
            return err
        before = store.ensure_user(uid)
        target = target_level_from_body(before.level)
        if target is False:
            return error("invalid_target")
        cost = store.coin_price_to_level(before.level, target)
        ok, code, _ = store.upgrade_with_coins(uid, target_level=target)
        return result_response(
            ok, code, uid, cost=cost if ok else None,
            target_level=target if ok else None)

    @app.post("/api/upgrade-ton")
    def api_upgrade_ton():
        """شراء مستوى بـTON تلقائيًا: تحقق من الدفعة على الشبكة ثم ترقية فورية.

        للموثّقين فقط؛ يمكن شراء مستوى هدف دفعة واحدة (target_level)
        بسعر المستوى الهدف نفسه فقط (المستوى 10 = 4.5 TON)،
        ويُدفع من المحفظة الموثّقة إلى محفظة الاستلام نفسها، بتعليق
        NIC-LVL-<telegram_id>-<level> للمستوى التالي أو
        NIC-LVL-<telegram_id>-<level>-<target> للهدف الأبعد،
        أو بهاش المعاملة في الجسم.
        """
        uid, err = auth_or_error()
        if err is not None:
            return err
        tx_hash = str(body().get("tx_hash", "") or body().get("txHash", "") or "").strip()
        state = store.ensure_user(uid)
        if state.is_banned:
            return error("banned")
        if not state.verified:
            return error("not_verified")
        if state.level >= store.max_level:
            return error("max_level")
        target = target_level_from_body(state.level)
        if target is False:
            return error("invalid_target")
        price = store.ton_price_to_level(state.level, target)
        if price is None:
            return error("invalid_target")
        if tx_hash and store.payment_key_used(tx_hash):
            return error("tx_used")
        try:
            payment = find_level_payment(
                telegram_id=uid,
                level=state.level,
                target_level=target,
                user_wallet=state.verified_wallet,
                owner_wallet=app.config["OWNER_TON_WALLET"],
                amount_ton=price,
                tx_hash=tx_hash,
                fetcher=app.config["TON_FETCHER"],
            )
        except TonVerifyError as exc:
            return error(exc.code)
        ok, code, payment_id = store.auto_upgrade_with_ton(
            uid, payment["message_hash"], expected_level=state.level,
            target_level=target,
        )
        return result_response(
            ok, code, uid, payment_id=payment_id,
            cost=price if ok else None,
            target_level=target if ok else None,
        )

    @app.post("/api/withdraw")
    def api_withdraw():
        uid, err = auth_or_error()
        if err is not None:
            return err
        try:
            amount = float(body().get("amount"))
        except (TypeError, ValueError):
            return error("bad_request")
        if amount <= 0:
            return error("bad_request")
        ok, code, withdrawal_id, _ = store.request_withdrawal(uid, amount)
        return result_response(ok, code, uid, withdrawal_id=withdrawal_id, amount=amount)

    @app.post("/api/verify-request")
    def api_verify_request():
        """كبس زر التوثيق: إشعار خاص للإدارة، مرة كل 6 ساعات.

        لا إشعار عن حسابات الإدارة ولا عن موثّق أصلًا؛ الحجز
        الذري في قاعدة البيانات يمنع التكرار عند الكبس المتكرر.
        """
        uid, err = auth_or_error()
        if err is not None:
            return err
        if uid in app.config["ADMIN_IDS"]:
            return jsonify(ok=True, code="ok", notified=False)
        state = store.ensure_user(uid)
        if state.verified or state.is_banned:
            return jsonify(ok=True, code="ok", notified=False)
        if not store.claim_verify_request_alert(uid):
            return jsonify(ok=True, code="ok", notified=False)
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            when = datetime.now(ZoneInfo("Asia/Damascus")).strftime(
                "%Y-%m-%d %H:%M")
            name = state.first_name or "—"
            username = ("@" + state.username) if state.username else "—"
            text = (
                "🔔 Verification request\n"
                f"Name: {name}\n"
                f"Username: {username}\n"
                f"ID: {uid}\n"
                f"Time: {when} (Asia/Damascus)"
            )
            for admin_id in sorted(app.config["ADMIN_IDS"]):
                if admin_id != uid:
                    send_telegram(admin_id, text)
        except Exception as exc:
            logger.warning("verify request notify failed: %s", exc)
        return jsonify(ok=True, code="ok", notified=True)

    @app.post("/api/verify")
    def api_verify():
        """توثيق تلقائي: تحقق من دفعة 0.06 TON على شبكة TON ثم توثيق فوري.

        الجسم: wallet (محفظة المستخدم) وtx_hash اختياري؛ بدونه يجب أن
        تحمل الدفعة تعليق NIC-<telegram_id>. المكافأة 1 NIC مرة واحدة
        ولفتا عجلة للداعي عند نجاح التوثيق.
        """
        uid, err = auth_or_error()
        if err is not None:
            return err
        data = body()
        wallet = str(data.get("wallet", "") or "").strip()
        tx_hash = str(data.get("tx_hash", "") or data.get("txHash", "") or "").strip()
        if not wallet:
            return error("invalid_wallet")
        state = store.ensure_user(uid)
        if state.is_banned:
            return error("banned")
        if state.verified:
            return error("already_verified")
        if normalize_ton_address(wallet) is None:
            return error("invalid_wallet")
        if store.reject_wallet_reuse(uid, wallet):
            return error("wallet_used")
        try:
            payment = find_verification_payment(
                telegram_id=uid,
                user_wallet=wallet,
                owner_wallet=app.config["OWNER_TON_WALLET"],
                amount_ton=store.verification_ton,
                tx_hash=tx_hash,
                fetcher=app.config["TON_FETCHER"],
            )
        except TonVerifyError as exc:
            return error(exc.code)
        ok, code, payment_id = store.auto_verify_wallet(
            uid, payment["source"], payment["message_hash"]
        )
        if ok:
            # إشعار الداعي فور توثيق صديقه، مع تفاصيل حساب الداعي.
            notify_referrer_friend_verified(uid)
        return result_response(ok, code, uid, payment_id=payment_id)

    # ---------- أوامر البوت النصية عبر Telegram Webhook ----------
    # Render يشغّل server.py فقط، فالأوامر النصية تُعالج هنا بدل bot.py
    # وبنفس قاعدة البيانات والمنطق.
    def send_telegram(
        chat_id: int,
        text: str,
        with_app_button: bool = False,
        with_channel_button: bool = False,
        with_contact_button: bool = False,
        app_button_text: str = "⛏️ Open NICO Mining",
    ):
        payload: dict = {"chat_id": chat_id, "text": text}
        keyboard = []
        if with_app_button:
            keyboard.append([{
                "text": app_button_text,
                "url": app.config["MINI_APP_URL"],
            }])
        if with_channel_button:
            keyboard.append([{
                "text": "📢 Join the channel",
                "url": app.config["CHANNEL_URL"],
            }])
        if with_contact_button:
            keyboard.append([{
                "text": "💬 Contact Support",
                "url": ADMIN_CONTACT_URL,
            }])
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            app.config["TELEGRAM_SENDER"]("sendMessage", payload)
        except Exception as exc:  # الرد على تيليجرام يبقى 200 دائمًا
            logger.warning("sendMessage failed: %s", exc)

    def run_broadcast_teaser(admin_chat_id: int) -> dict | None:
        """يرسل الفيديو التشويقي لكل مستخدم مسجل غير محظور، مرة واحدة.

        الحجز الذري في قاعدة البيانات قبل كل إرسال يمنع التكرار عند
        إعادة الأمر؛ الفاشلون فقط يمكن إعادة محاولتهم بأمر جديد.
        يرجع تقرير التشغيل، أو None إذا بث آخر جارٍ الآن. تقرير
        النتيجة يصل الإدارة في محادثة البوت عند الانتهاء.
        """
        lock = app.config["_broadcast_lock"]
        if not lock.acquire(blocking=False):
            send_telegram(admin_chat_id, "📣 A broadcast is already running.")
            return None
        try:
            recipients = store.broadcast_recipients()
            sent = failed = skipped = 0
            for uid in recipients:
                if not store.claim_broadcast_delivery(
                    BROADCAST_TEASER_KEY, uid
                ):
                    skipped += 1
                    continue
                payload = {
                    "chat_id": uid,
                    "video": app.config["BROADCAST_VIDEO_URL"],
                    "caption": BROADCAST_TEASER_CAPTION,
                    "reply_markup": {"inline_keyboard": [[{
                        "text": "⛏️ Open NICO Mining",
                        "url": app.config["MINI_APP_URL"],
                    }]]},
                }
                result = None
                error = None
                for _attempt in range(2):
                    try:
                        result = app.config["TELEGRAM_SENDER"](
                            "sendVideo", payload
                        )
                    except Exception as exc:
                        result, error = None, str(exc)
                    if result and result.get("ok"):
                        break
                    error = str(
                        (result or {}).get("description") or error
                        or "send_failed"
                    )
                    retry_after = (
                        ((result or {}).get("parameters") or {})
                        .get("retry_after")
                    )
                    if not retry_after:
                        break
                    time.sleep(min(float(retry_after), 60.0))
                ok = bool(result and result.get("ok"))
                store.mark_broadcast_delivery(
                    BROADCAST_TEASER_KEY, uid, ok, error=error
                )
                if ok:
                    sent += 1
                else:
                    failed += 1
                if app.config["BROADCAST_DELAY_SECONDS"]:
                    time.sleep(app.config["BROADCAST_DELAY_SECONDS"])
            report = store.broadcast_report(BROADCAST_TEASER_KEY)
            summary = {
                "total": len(recipients),
                "sent": sent,
                "failed": failed,
                "skipped": skipped,
                "sent_total": report["sent"],
            }
            send_telegram(
                admin_chat_id,
                "📣 Broadcast finished.\n"
                f"• Registered users: {summary['total']}\n"
                f"• Sent now: {sent}\n"
                f"• Failed: {failed}\n"
                f"• Skipped (already received): {skipped}\n"
                f"• Received in total: {report['sent']}",
            )
            return summary
        finally:
            lock.release()

    def notify_referrer_friend_verified(friend_id: int):
        """Send the inviter the English friend-verified bot-chat message.

        Includes only the friend's name plus the inviter's account
        details. A send failure never breaks verification.
        """
        try:
            friend = store.get_user(friend_id)
            if not friend.referred_by:
                return
            send_telegram(
                friend.referred_by,
                friend_verified_message(
                    store,
                    friend.referred_by,
                    friend.referral_bonus_paid,
                    friend_name=friend.first_name,
                ),
                with_app_button=True,
            )
        except Exception as exc:
            logger.warning("friend verified notification failed: %s", exc)

    def notify_admins_new_user(
        user_id: int, name: str | None, username: str | None
    ):
        """Alert every admin in the bot chat about a brand-new user.

        Called only by the entry path that claimed the alert in the
        database (first actual entry via /start, any other command,
        or the Mini App), so it fires exactly once and never when
        the new user is an admin. A send failure never breaks the
        entry response.
        """
        if user_id in app.config["ADMIN_IDS"]:
            return
        try:
            text = new_user_admin_message(
                store, user_id, name=name, username=username
            )
        except Exception as exc:
            logger.warning("new user notification failed: %s", exc)
            return
        for admin_id in sorted(app.config["ADMIN_IDS"]):
            if admin_id != user_id:
                send_telegram(admin_id, text)

    def process_competition_events(now: float | None = None) -> dict:
        """تنبيه 6 ساعات ودفع الجوائز عند النهاية، دون تكرار.

        يعمل بخيط خلفي في الإنتاج، وأيضًا انتهازيًا عند /health و
        /api/state حتى لو نامت خدمة Render ثم استيقظت بعد الموعد.
        قفل غير حاجب + تهدئة دقيقة يمنعان التكرار المتزامن، وجداول
        المسابقة في قاعدة البيانات تمنع الدفع/التنبيه المكرر بين
        العمليات وإعادة التشغيل.
        """
        now = time.time() if now is None else now
        lock = app.config["_competition_lock"]
        if not lock.acquire(blocking=False):
            return {"reminders": 0, "payouts": 0, "skipped": True}
        try:
            if now - app.config["_competition_last_process_at"] < 60:
                return {"reminders": 0, "payouts": 0, "skipped": True}
            app.config["_competition_last_process_at"] = now
            reminders = 0
            # Hourly competition reminder sends disabled.
            payouts = 0
            for payout in store.finalize_competition(now=now):
                sent = send_telegram(
                    int(payout["telegram_id"]),
                    "🏆 Congratulations!\n\n"
                    f"You finished #{int(payout['rank'])} in the Nicotine "
                    f"Referral Competition with {int(payout['points'])} "
                    f"points and won {float(payout['prize']):g} NIC "
                    f"+ {int(payout.get('spins') or 0)} wheel spins. "
                    "The prize has been added to your balance.",
                    with_app_button=True,
                )
                store.mark_competition_payout_notified(
                    int(payout["telegram_id"]), sent, now=now
                )
                payouts += 1 if sent else 0
            return {"reminders": reminders, "payouts": payouts}
        except Exception as exc:  # لا يكسر أي طلب مستخدم
            logger.warning("competition processing failed: %s", exc)
            return {"reminders": 0, "payouts": 0, "error": str(exc)}
        finally:
            lock.release()

    # للاختبارات والتشغيل اليدوي عند الحاجة
    app.config["PROCESS_COMPETITION_EVENTS"] = process_competition_events

    def handle_business_connection(connection: dict):
        """يحفظ حالة ربط حساب محمد الخاص عبر Telegram Business."""
        connection_id = str(connection.get("id") or "").strip()
        if not connection_id:
            return jsonify(ok=True, code="ignored")
        rights = connection.get("rights") or {}
        can_reply = rights.get("can_reply") if isinstance(rights, dict) else None
        user_chat_id = connection.get("user_chat_id")
        store.save_business_connection(
            connection_id,
            user_chat_id if isinstance(user_chat_id, int) else None,
            bool(connection.get("is_enabled")),
            can_reply if isinstance(can_reply, bool) else None,
        )
        code = (
            "business_connection_enabled"
            if connection.get("is_enabled")
            else "business_connection_disabled"
        )
        return jsonify(ok=True, code=code)

    def handle_business_message(message: dict):
        """رد تلقائي على رسائل حساب Telegram Business.

        الرسالة العادية تأخذ الرد الترحيبي، ورسالة المشكلة تأخذ رد
        المشاكل الخاص حتى لو سبقها الترحيب. لا نرد على رسائل الإدارة
        نفسها ولا على رسائل أرسلها البوت نيابة عن الحساب
        (sender_business_bot) حتى لا تحدث حلقة، ولا نكرر أي نوع رد
        لنفس المحادثة قبل مرور 6 ساعات (لكل نوع تهدئته المستقلة).
        """
        connection_id = str(message.get("business_connection_id") or "").strip()
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if (
            not connection_id
            or not isinstance(user_id, int)
            or not isinstance(chat_id, int)
        ):
            return jsonify(ok=True, code="ignored")
        if user_id in app.config["ADMIN_IDS"] or message.get("sender_business_bot"):
            return jsonify(ok=True, code="ignored_admin")
        if chat.get("type") not in (None, "private"):
            return jsonify(ok=True, code="ignored")
        known = store.get_business_connection(connection_id)
        if known is not None and (
            not known["is_enabled"] or known["can_reply"] is False
        ):
            return jsonify(ok=True, code="business_disabled")

        message_text = " ".join(
            str(message.get(field) or "")
            for field in ("text", "caption")
        ).lower()
        is_problem = any(
            keyword in message_text for keyword in BUSINESS_PROBLEM_KEYWORDS
        )
        reply_type = "problem" if is_problem else "welcome"

        now = time.time()
        if not store.claim_business_auto_reply(
            connection_id,
            chat_id,
            user_id,
            cooldown_seconds=BUSINESS_AUTO_REPLY_COOLDOWN_SECONDS,
            now=now,
            reply_type=reply_type,
        ):
            code = (
                "business_problem_cooldown"
                if is_problem
                else "business_cooldown"
            )
            return jsonify(ok=True, code=code)

        if is_problem:
            text = (
                "🛠️ We received your problem report. "
                "Please wait while our admin reviews it and gets back "
                "to you here. Please don't send the same problem again.\n\n"
                "🛠️ وصلتنا مشكلتك. انتظر حتى تراجعها الإدارة وترد "
                "عليك هنا، ولا ترسل نفس المشكلة مرة ثانية."
            )
        else:
            channel_url = app.config["CHANNEL_URL"]
            text = (
                "👋 Welcome to NICO Mining!\n"
                "Thanks for your message. This is an automatic reply — "
                "for mining, tasks and rewards, please use our bot:\n"
                f"{app.config['MINI_APP_URL']}\n"
                f"Join our channel for updates: {channel_url}\n\n"
                "👋 أهلاً بك في NICO Mining!\n"
                "شكراً لرسالتك. هذه رسالة تلقائية — للتعدين والمهام "
                "والمكافآت استخدم بوتنا:\n"
                f"{app.config['MINI_APP_URL']}\n"
                f"وانضم لقناتنا لتصلك آخر الأخبار: {channel_url}"
            )
        payload = {
            "business_connection_id": connection_id,
            "chat_id": chat_id,
            "text": text,
        }
        try:
            result = app.config["TELEGRAM_SENDER"]("sendMessage", payload)
        except Exception as exc:  # الرد على تيليجرام يبقى 200 دائمًا
            logger.warning("business sendMessage failed: %s", exc)
            result = None
        if not (isinstance(result, dict) and result.get("ok")):
            store.release_business_auto_reply(
                connection_id, chat_id, now, reply_type=reply_type
            )
            return jsonify(ok=True, code="business_send_failed")
        code = "business_problem_replied" if is_problem else "business_replied"
        return jsonify(ok=True, code=code)

    @app.post("/telegram/webhook")
    def telegram_webhook():
        secret = app.config["TELEGRAM_WEBHOOK_SECRET"]
        if secret:
            received = request.headers.get(
                "X-Telegram-Bot-Api-Secret-Token", ""
            )
            if not hmac.compare_digest(received, secret):
                return jsonify(ok=False, code="forbidden"), 403
        update = request.get_json(silent=True) or {}
        if isinstance(update.get("business_connection"), dict):
            return handle_business_connection(update["business_connection"])
        if isinstance(update.get("business_message"), dict):
            return handle_business_message(update["business_message"])
        message = update.get("message") or {}
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        text = str(message.get("text") or "").strip()
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if not isinstance(user_id, int) or not isinstance(chat_id, int) or not text:
            return jsonify(ok=True, code="ignored")

        parts = text.split()
        command = parts[0].lower().split("@")[0]
        args = parts[1:]

        referred_by = None
        if command == "/start" and args and args[0].startswith("ref_"):
            try:
                referred_by = int(args[0][4:])
            except ValueError:
                referred_by = None
        # أي رسالة أولى دخول فعلي، لا /start وحده: طالب بتنبيه
        # الإدارة ذريًا هنا وأرسله فورًا، حتى لو كان الحساب
        # مسجلًا من التطبيق المصغّر قبل هذه الرسالة.
        state, _created, should_alert = store.ensure_user_with_alert_claim(
            user_id,
            referred_by=referred_by,
            username=(str(sender["username"]) if sender.get("username") else None),
            first_name=(
                str(sender["first_name"]) if sender.get("first_name") else None
            ),
        )
        state = unban_admin_if_needed(user_id, state)

        def maybe_notify_new_user():
            if not should_alert:
                return
            full_name = " ".join(
                str(sender.get(field) or "").strip()
                for field in ("first_name", "last_name")
            ).strip()
            notify_admins_new_user(
                user_id,
                full_name or None,
                str(sender["username"]) if sender.get("username") else None,
            )

        maybe_notify_new_user()

        if state.is_banned:
            send_telegram(
                chat_id,
                "Your account has been banned. If you believe this is "
                "a mistake, contact support.",
                with_contact_button=True,
            )
            return jsonify(ok=True, code="banned")

        tier_name, tier_icon = store.tier_for_level_en(state.level)
        if command == "/start":
            name = str(sender.get("first_name") or "").strip()
            greeting = f"Welcome {name} 👋\n\n" if name else "Welcome 👋\n\n"
            send_telegram(
                chat_id,
                greeting
                + "⛏️ This is the NICO Mining bot — mine Nicotine coins every 24 hours.\n"
                + f"• Your current level ({state.level}) reward: "
                + f"{format_amount(store.reward_for_level(state.level))} NIC\n"
                + f"• Your balance: {format_amount(state.balance)} NIC\n"
                + f"• Minimum withdrawal: {format_amount(store.min_withdrawal)} NIC "
                + "for verified users only. Withdrawals open at the end of Season 1, on January 15, 2027.\n\n"
                + "Tap a button below to open the app and start mining, "
                + "or join our channel for updates.",
                with_app_button=True,
                with_channel_button=True,
                app_button_text="⛏️ Open NICO Mining",
            )
        elif command == "/balance":
            stats = store.referral_stats(user_id)
            send_telegram(
                chat_id,
                f"💰 Your balance: {format_amount(state.balance)} NIC\n"
                f"📈 Level: {state.level} of {store.max_level} "
                f"({tier_icon} {tier_name})\n"
                f"⛏️ Mining reward: "
                f"{format_amount(store.reward_for_level(state.level))} NIC "
                "every 24 hours\n"
                f"✅ Verification: "
                f"{'Verified' if state.verified else 'Not verified'}\n"
                f"👥 Invited friends: {store.referral_count(user_id)}\n"
                f"✅ Verified referrals: {stats['verified_referrals']}\n"
                f"🎡 Extra wheel spins: {state.wheel_spins}",
                with_app_button=True,
            )
        elif command == "/mine":
            ok, code, state = store.start_session(user_id)
            if ok:
                reply_text = (
                    "⛏️ Mining started!\n"
                    f"Come back in 24 hours to claim "
                    f"{format_amount(state.session_reward or 0)} NIC."
                )
            elif code == "claim_first":
                reply_text = (
                    "🎁 Your mining session is finished! Your reward of "
                    f"{format_amount(state.session_reward or 0)} NIC "
                    "is ready to claim in the app."
                )
            else:
                left = store.seconds_left(state) or 0
                reply_text = (
                    "⛏️ Mining is already running.\n"
                    f"Time left: {format_duration_en(left)}\n"
                    f"Reward when you claim: "
                    f"{format_amount(state.session_reward or 0)} NIC"
                )
            send_telegram(chat_id, reply_text, with_app_button=True)
        elif command == "/wheel":
            ok, code, prize, state = store.spin_wheel(user_id)
            if ok:
                reply_text = (
                    f"🎡 Congratulations! You won "
                    f"{format_amount(prize)} NIC from the wheel.\n"
                    f"💰 Your balance: {format_amount(state.balance)} NIC\n"
                    f"🎡 Extra spins left: {state.wheel_spins}"
                )
            else:
                left = store.wheel_cooldown_seconds
                if state.last_wheel_at:
                    left = max(
                        0,
                        store.wheel_cooldown_seconds
                        - (time.time() - state.last_wheel_at),
                    )
                reply_text = (
                    "🎡 You already used your daily spin and have no "
                    "extra spins left.\n"
                    f"Next daily spin in: {format_duration_en(left)}\n"
                    f"Invite a friend who verifies their wallet to get "
                    f"{store.referral_wheel_spins} extra spins."
                )
            send_telegram(chat_id, reply_text, with_app_button=True)
        elif command == "/tasks":
            lines = ["📋 Daily tasks:"]
            items = store.list_tasks(user_id)
            if not items:
                lines.append("No additional tasks right now.")
            for item in items:
                title = (
                    "Join the Channel"
                    if item["title"] == "انضم إلى القناة"
                    else item["title"]
                )
                mark = "✅" if item["done"] else "⬜"
                lines.append(
                    f"{mark} {title} — {format_amount(item['reward'])} NIC"
                    + (f"\n{item['url']}" if item["url"] else "")
                )
            lines.append(
                f"\n📺 Ads: +{format_amount(store.ad_reward)} NIC per ad. "
                f"Every {store.ad_spin_every} ads gives you 1 extra "
                "wheel spin.\n"
                f"Watched today: {store.ads_watched_today(user_id)} ads\n"
                f"🎡 Extra wheel spins: {state.wheel_spins}"
            )
            send_telegram(chat_id, "\n".join(lines), with_app_button=True)
        elif command == "/invite":
            link = f"{app.config['MINI_APP_URL']}?startapp=ref_{user_id}"
            send_telegram(
                chat_id,
                "👥 Your invite link:\n"
                f"{link}\n\n"
                f"You get {store.referral_wheel_spins} extra wheel spins "
                "for every friend who verifies their wallet. "
                "Referrals are unlimited.\n"
                "🛡️ Fake or unverified referrals do not earn rewards.",
            )
        elif command == "/withdraw":
            if not args:
                wallet_line = (
                    f"Receiving wallet: {state.verified_wallet}\n"
                    if state.verified else
                    "Withdrawals are for verified users only. "
                    "Verify your wallet first in the app.\n"
                )
                send_telegram(
                    chat_id,
                    "💸 Withdraw earnings\n"
                    f"💰 Your balance: {format_amount(state.balance)} NIC\n"
                    f"Minimum withdrawal: "
                    f"{format_amount(store.min_withdrawal)} NIC\n"
                    "Withdrawals open at the end of Season 1, "
                    "on January 15, 2027.\n"
                    f"{wallet_line}\n"
                    "To request a withdrawal, send:\n"
                    "/withdraw <amount>\n"
                    "Example: /withdraw 30",
                    with_app_button=True,
                )
            else:
                try:
                    amount = float(args[0])
                except ValueError:
                    amount = 0
                if amount <= 0:
                    send_telegram(
                        chat_id,
                        "Usage: /withdraw <amount>\nExample: /withdraw 30",
                        with_app_button=True,
                    )
                else:
                    ok, code, withdrawal_id, state = (
                        store.request_withdrawal(user_id, amount)
                    )
                    messages = {
                        "pending": (
                            f"📩 Withdrawal request #{withdrawal_id} sent "
                            f"for {format_amount(amount)} NIC.\n"
                            f"💰 Your balance: "
                            f"{format_amount(state.balance)} NIC\n"
                            "It will be reviewed by the team. If rejected, "
                            "the amount returns to your balance."
                        ),
                        "not_verified": (
                            "Withdrawals are for verified users only. "
                            "Verify your wallet first in the app."
                        ),
                        "withdrawal_not_open": (
                            "⏳ Withdrawals open on January 15, 2027. "
                            "Your balance stays safe until then."
                        ),
                        "below_minimum": (
                            "Minimum withdrawal is "
                            f"{format_amount(store.min_withdrawal)} NIC."
                        ),
                        "insufficient_balance": (
                            "Your balance is not enough. "
                            f"Your balance: {format_amount(state.balance)} NIC"
                        ),
                        "withdrawal_frozen": (
                            "Your withdrawals are temporarily frozen for "
                            "review due to suspected fake referrals. "
                            "Contact support."
                        ),
                        "banned": "Your account has been banned.",
                    }
                    send_telegram(
                        chat_id,
                        messages.get(code, code),
                        with_app_button=True,
                        with_contact_button=(code == "withdrawal_frozen"),
                    )
        elif command == "/broadcast_teaser":
            # أمر إدارة مخفي: لا يظهر في قائمة الأوامر العامة.
            if user_id not in app.config["ADMIN_IDS"]:
                send_telegram(chat_id, "This command is for admins only.")
            elif not args or args[0].lower() != "confirm":
                recipients = store.broadcast_recipients()
                report = store.broadcast_report(BROADCAST_TEASER_KEY)
                send_telegram(
                    chat_id,
                    "📣 Teaser broadcast preview\n"
                    f"• Registered users: {len(recipients)}\n"
                    f"• Already received: {report['sent']}\n"
                    f"• Failed before: {report['failed']}\n\n"
                    "Nothing was sent yet. To send the teaser video "
                    "to everyone who has not received it, send:\n"
                    "/broadcast_teaser confirm",
                )
            else:
                send_telegram(
                    chat_id,
                    "📣 Broadcast started. I will report here when "
                    "it finishes.",
                )
                app.config["BROADCAST_EXECUTOR"](
                    lambda: run_broadcast_teaser(chat_id)
                )
        elif command == "/help":
            send_telegram(
                chat_id,
                "Commands:\n"
                + "\n".join(
                    f"/{command_name} — {description}"
                    for command_name, description in BOT_COMMANDS
                ),
                with_app_button=True,
            )
        else:
            send_telegram(
                chat_id,
                "Open the NICO Mining app with the button below to mine, "
                "check your balance, and complete tasks.\n"
                "Available commands: "
                + " ".join(f"/{name}" for name, _ in BOT_COMMANDS),
                with_app_button=True,
            )
        return jsonify(ok=True, code="ok")

    @app.errorhandler(404)
    def not_found(_e):
        return error("not_found", 404)

    @app.errorhandler(500)
    def server_error(_e):
        return error("server_error", 500)

    # تسجيل الـwebhook عند بدء الخادم إذا ضُبط PUBLIC_URL (رابط Render)،
    # وقائمة الأوامر معه أو عند طلبها صراحة في تطبيق الإنتاج.
    # الفشل يُسجَّل فقط ولا يكسر التشغيل.
    if app.config["BOT_TOKEN"] and (
        app.config["PUBLIC_URL"] or register_commands
    ):
        if app.config["PUBLIC_URL"]:
            register_telegram_webhook(
                app.config["BOT_TOKEN"],
                app.config["PUBLIC_URL"],
                secret=app.config["TELEGRAM_WEBHOOK_SECRET"],
                api_call=app.config["TELEGRAM_SENDER"],
            )
        register_telegram_commands(
            app.config["BOT_TOKEN"],
            api_call=app.config["TELEGRAM_SENDER"],
        )

    if app.config["COMPETITION_SCHEDULER"]:
        def _competition_scheduler():
            while True:
                process_competition_events()
                time.sleep(60)

        threading.Thread(
            target=_competition_scheduler,
            name="competition-scheduler",
            daemon=True,
        ).start()

    return app


app = create_app(register_commands=True, competition_scheduler=True)

if __name__ == "__main__":
    if not app.config["BOT_TOKEN"]:
        raise SystemExit("BOT_TOKEN غير موجود في متغيرات البيئة")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
