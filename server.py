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

import hashlib
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from flask import Flask, g, jsonify, request

try:  # اختياري: على الاستضافة تأتي المتغيرات من البيئة مباشرة
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from mining import MiningStore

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
    "daily_limit": "خلّصت إعلانات اليوم، ارجع بكرا.",
    "no_task": "ما لقينا هالمهمة.",
    "no_channel_url": "رابط القناة غير مضبوط حاليًا، حاول بعد قليل.",
    "already_done": "عملت هالمهمة من قبل.",
    "not_verified": "لازم توثّق محفظتك أولًا.",
    "max_level": "وصلت لأعلى مستوى.",
    "insufficient_balance": "رصيدك ما بيكفي.",
    "below_minimum": "المبلغ أقل من الحد الأدنى للسحب.",
    "already_verified": "محفظتك موثّقة أصلًا.",
    "wallet_used": "هالمحفظة مربوطة بحساب ثاني.",
    "tx_used": "رقم المعاملة هاد مستخدم من قبل.",
    "not_found": "الصفحة غير موجودة.",
    "server_error": "حدث خطأ في الخادم، حاول بعد قليل.",
}

# رموز تُرجع 403 بدل 400
FORBIDDEN_CODES = {"not_verified", "forbidden", "banned"}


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


def build_store() -> MiningStore:
    """نفس أسماء متغيرات البيئة المستخدمة في bot.py."""
    store = MiningStore(
        db_path=os.environ.get("DB_PATH", "mining.db"),
        database_url=os.environ.get("DATABASE_URL") or None,
        session_hours=env_float("SESSION_HOURS", 24),
        base_reward=env_float("BASE_REWARD", 10),
        level_reward_step=env_float("LEVEL_REWARD_STEP", 2.5),
        max_level=int(env_float("MAX_LEVEL", 100)),
        referral_wheel_spins=int(env_float("REFERRAL_WHEEL_SPINS", 2)),
        min_withdrawal=env_float("MIN_WITHDRAWAL", 30),
        verification_ton=env_float("VERIFICATION_TON", 0.06),
        verification_reward=env_float("VERIFICATION_REWARD", 1),
        level_price_start_ton=env_float("LEVEL_PRICE_START_TON", 1),
        level_price_max_ton=env_float("LEVEL_PRICE_MAX_TON", 99),
        level_upgrade_coin_base=env_float("LEVEL_UPGRADE_COIN_BASE", 10),
        level_upgrade_coin_step=env_float("LEVEL_UPGRADE_COIN_STEP", 1),
        ad_daily_limit=int(env_float("AD_DAILY_LIMIT", 100)),
        ad_reward=env_float("AD_REWARD", 0.01),
        daily_login_reward=env_float("DAILY_LOGIN_REWARD", 0.1),
        channel_task_reward=env_float("CHANNEL_TASK_REWARD", 0.3),
    )
    store.ensure_default_tasks(os.environ.get("CHANNEL_URL", ""))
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


def create_app(
    store: MiningStore | None = None,
    bot_token: str | None = None,
    admin_ids: set[int] | None = None,
) -> Flask:
    app = Flask(__name__)
    app.config["STORE"] = store if store is not None else build_store()
    app.config["ADMIN_IDS"] = admin_ids if admin_ids is not None else env_admin_ids()
    app.config["BOT_TOKEN"] = (
        bot_token if bot_token is not None else os.environ.get("BOT_TOKEN", "").strip()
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
        return jsonify(ok=False, code=code, error=ERROR_MESSAGES.get(code, code)), status

    def state_payload(telegram_id: int) -> dict:
        now = time.time()
        s = store.get_user(telegram_id)
        tier_name, tier_icon = store.tier_for_level(s.level)
        if s.session_ends_at is None:
            mining_status = "idle"
        elif now < s.session_ends_at:
            mining_status = "running"
        else:
            mining_status = "ready"
        watched = store.ads_watched_today(telegram_id, now=now)
        referral_stats = store.referral_stats(telegram_id)
        return {
            "telegram_id": s.telegram_id,
            "is_admin": telegram_id in app.config["ADMIN_IDS"],
            "is_banned": s.is_banned,
            "is_flagged": s.is_flagged,
            "balance": s.balance,
            "level": s.level,
            "max_level": store.max_level,
            "tier": {"name": tier_name, "icon": tier_icon},
            "verified": s.verified,
            "verified_wallet": s.verified_wallet,
            "mining": {
                "status": mining_status,
                "started_at": s.session_started_at,
                "ends_at": s.session_ends_at,
                "reward": s.session_reward,
                "seconds_left": store.seconds_left(s, now=now),
                "level_reward": store.reward_for_level(s.level),
            },
            "ads": {
                "watched_today": watched,
                "daily_limit": store.ad_daily_limit,
                "reward": store.ad_reward,
                "left_today": max(0, store.ad_daily_limit - watched),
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
            },
            "referrals": store.referral_count(telegram_id),
            "verified_referrals": referral_stats["verified_referrals"],
            "referral_spins_earned": referral_stats["referral_spins_earned"],
            "verified_referrals_today": store.verified_referrals_today(
                telegram_id, now=now
            ),
            "total_claims": s.total_claims,
            "tasks": store.list_tasks(telegram_id),
            "prices": {
                "upgrade_coins": store.coin_price_for_next_level(s.level),
                "upgrade_ton": store.price_for_next_level(s.level),
                "verification_ton": store.verification_ton,
                "verification_reward": store.verification_reward,
                "min_withdrawal": store.min_withdrawal,
                "owner_wallet": os.environ.get("OWNER_TON_WALLET", "").strip() or None,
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
        state = store.ensure_user(
            user["id"], referred_by=referred_by,
            username=(str(user["username"]) if user.get("username") else None),
            first_name=(str(user["first_name"]) if user.get("first_name") else None),
        )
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

    # ---------- endpoints ----------
    @app.get("/health")
    def health():
        return jsonify(ok=True, status="up", server_time=time.time())

    @app.get("/")
    def index():
        return jsonify(ok=True, service="Nicotine Mini App API", health="/health")

    @app.get("/api/state")
    def api_state():
        uid, err = auth_or_error()
        if err is not None:
            return err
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
        """قائمة المشتبهين والمحظورين لمراجعة الإدارة."""
        uid, err = auth_or_error(admin=True)
        if err is not None:
            return err
        return jsonify(ok=True, code="ok", users=store.list_flagged_users())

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
        return jsonify(ok=True, code="ok", users=store.list_users(limit))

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
            users=store.list_flagged_users(),
            all_users=store.list_users(),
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
            users=store.list_flagged_users(),
            all_users=store.list_users(),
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

        ملاحظة: التحقق من جهة الخادم عبر AdsGram Reward URL خطوة لاحقة؛
        هنا نفرض الحد اليومي فقط، كما في منطق البوت الحالي.
        """
        uid, err = auth_or_error()
        if err is not None:
            return err
        ok, code, left, _ = store.watch_ad(uid)
        return result_response(ok, code, uid, ads_left=left, reward=store.ad_reward if ok else 0)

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
        cost = store.coin_price_for_next_level(before.level)
        ok, code, _ = store.upgrade_with_coins(uid)
        return result_response(ok, code, uid, cost=cost if ok else None)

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

    @app.post("/api/verify")
    def api_verify():
        """إرسال محفظة + رقم معاملة التوثيق (0.06 TON) لمراجعة الإدارة."""
        uid, err = auth_or_error()
        if err is not None:
            return err
        data = body()
        wallet = str(data.get("wallet", "") or "").strip()
        tx_hash = str(data.get("tx_hash", "") or data.get("txHash", "") or "").strip()
        if not wallet or not tx_hash:
            return error("bad_request")
        ok, code, payment_id = store.submit_verification(uid, wallet, tx_hash)
        return result_response(ok, code, uid, payment_id=payment_id)

    @app.errorhandler(404)
    def not_found(_e):
        return error("not_found", 404)

    @app.errorhandler(500)
    def server_error(_e):
        return error("server_error", 500)

    return app


app = create_app()

if __name__ == "__main__":
    if not app.config["BOT_TOKEN"]:
        raise SystemExit("BOT_TOKEN غير موجود في متغيرات البيئة")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
