"""Core logic for the @samr1bot mining bot (v2).

Rules implemented from the owner's spec:
- Mining session: 24 hours. Reward by level: level 1 = 10 coins,
  +2 coins per extra level (level 2 = 12, level 10 = 28), up to
  level 100 (208). Tiers every 20 levels: bronze, silver, gold,
  platinum, diamond.
- Wallet verification costs 0.06 TON and pays a one-time 1-coin bonus.
  Only verified users can withdraw or upgrade their level,
  and a referral bonus (2 lucky-wheel spins) is paid only when the friend verifies.
- Ads: unlimited ads (no daily cap), 0.05 coin per ad.
- Minimum withdrawal: 30 coins, verified users only.
- Daily login reward, lucky wheel, and ad tasks.
- Level upgrades have two paths: pay with earned coins at the target
  level's own daily reward (12 coins for level 1 -> 2, 28 for level 10,
  up to 208 for 99 -> 100; buying a target level charges that level
  only), or pay instantly with TON (0.5 + (target level - 2) * 0.5:
  0.5 TON for level 2, 4.5 TON for level 10, up to 49.5 TON for
  level 100).

Verification payments are auto-verified on-chain by server.py (sender,
recipient, amount and memo/transaction hash via a public TON API) and
applied here atomically; the manual submit/approve path remains for the
text bot. Withdrawals are manual requests.
All amounts are configurable so the economics can be tuned without code.
"""

from __future__ import annotations

import base64
import binascii
import os
import random
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # PostgreSQL اختياري محليًا؛ مطلوب فقط عند ضبط DATABASE_URL
    import psycopg2
    import psycopg2.extensions
    import psycopg2.extras
except ImportError:  # pragma: no cover
    psycopg2 = None  # type: ignore[assignment]

# أخطاء تعارض القيود (مفتاح مكرر/قيمة فريدة) في كلا المحركين
INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (sqlite3.IntegrityError,) + (
    (psycopg2.IntegrityError,) if psycopg2 is not None else ()
)

# جداول ذات معرّف تلقائي: في Postgres نطلب المعرّف بـ RETURNING id
# بدل lastrowid الموجود في SQLite.
_ID_TABLES = ("payments", "withdrawals", "tasks")

# قائمة أوامر البوت الظاهرة عند ضغط زر «/» في تيليجرام.
# تُسجَّل من server.py عبر setMyCommands ومن bot.py عند بدء polling،
# حتى تبقى القائمة والردود متطابقة في المسارين.
BOT_COMMANDS = (
    ("start", "Start mining"),
    ("mine", "Mine NICO coins"),
    ("balance", "Check your balance"),
    ("wheel", "Spin the wheel"),
    ("tasks", "Daily tasks"),
    ("invite", "Invite friends"),
    ("withdraw", "Withdraw earnings"),
)

# عند إضافة عمود تنبيه الدخول لقاعدة قديمة: من سجّل قبل أكثر من
# يوم يُعدّ تنبيهه منجزًا حتى لا تغرق الإدارة بتنبيهات قديمة،
# ومن سجّل خلال آخر يوم يبقى تنبيهه معلّقًا ليصل عند دخوله التالي
# (يغطي من فاته التنبيه لأن تسجيله سبق /start أو تأخر نشر الخادم).
NEW_USER_ALERT_BACKFILL_GRACE_SECONDS = 24 * 3600

# فتح السحب المعلن: بداية 15 يناير 2027 بتوقيت دمشق.
# قبل هذا الوقت تُرفض كل طلبات السحب من الخادم نفسه، لا من الواجهة فقط.
try:
    WITHDRAWAL_OPEN_AT = datetime(
        2027, 1, 15, tzinfo=ZoneInfo("Asia/Damascus")
    ).timestamp()
except ZoneInfoNotFoundError:  # pragma: no cover
    WITHDRAWAL_OPEN_AT = 1799960400.0  # 2027-01-14T21:00:00Z

# قناة المشروع الافتراضية: تعمل مهمة الانضمام دون ضبط CHANNEL_URL،
# والمتغير يبقى لتجاوز الرابط عند الحاجة فقط.
DEFAULT_CHANNEL_URL = "https://t.me/NICO_Mining"

# مسابقة إحالات Nicotine: 27–30 ديسمبر 2026، 21:00 بتوقيت دمشق.
# النقطة فقط لصديق وثّق محفظته وشاهد إعلانًا واحدًا على الأقل وانضم
# لقناة البوت (إكمال مهمة القناة) داخل الفترة، وبحد أقصى إحالتين من بصمة الشبكة نفسها لكل داعٍ؛ الثالث
# لا تُحسب نقطته ويُعلَّم مشتبهًا للمراجعة دون حظر تلقائي.
try:
    _DAMASCUS = ZoneInfo("Asia/Damascus")
    COMPETITION_START_AT = datetime(2026, 12, 27, 21, tzinfo=_DAMASCUS).timestamp()
    COMPETITION_END_AT = datetime(2026, 12, 30, 21, tzinfo=_DAMASCUS).timestamp()
except ZoneInfoNotFoundError:  # pragma: no cover
    COMPETITION_START_AT = 1798394400.0  # 2026-12-27T18:00:00Z
    COMPETITION_END_AT = 1798653600.0  # 2026-12-30T18:00:00Z
COMPETITION_PRIZES = (50.0, 30.0, 15.0, 10.0, 8.0, 6.0, 5.0, 4.0, 3.0, 2.0)
COMPETITION_PRIZE_SPINS = (10, 8, 6, 5, 4, 3, 2, 2, 1, 1)
COMPETITION_SAME_NETWORK_CAP = 2
COMPETITION_REMINDER_AT = COMPETITION_END_AT - 6 * 3600


def normalize_database_url(url: str) -> str:
    """تطبيع رابط Postgres: مخطط postgresql:// وSSL إجباري لـ Neon."""
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if "neon.tech" in url and "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=require"
    return url


def translate_sql_for_postgres(sql: str) -> str:
    """ترجمة SQL المكتوب بصيغة SQLite إلى صيغة PostgreSQL.

    - علامات الاستفهام ? تصبح %s (لا توجد % حرفية في استعلاماتنا).
    - INSERT OR IGNORE تصبح INSERT ... ON CONFLICT DO NOTHING.
    - إدخال في جدول بمعرّف تلقائي يُلحق بـ RETURNING id.
    بقية الصيغ المستعملة (ON CONFLICT ... DO UPDATE وغيرها) مشتركة
    بين المحركين كما هي.
    """
    ignore = re.search(r"INSERT\s+OR\s+IGNORE\s+INTO", sql, re.IGNORECASE)
    if ignore:
        sql = re.sub(
            r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql,
            count=1, flags=re.IGNORECASE,
        )
    sql = sql.replace("?", "%s")
    returning = ""
    m = re.search(r"INSERT\s+INTO\s+(\w+)", sql, re.IGNORECASE)
    if m and m.group(1).lower() in _ID_TABLES and "RETURNING" not in sql.upper():
        returning = " RETURNING id"
    conflict = " ON CONFLICT DO NOTHING" if ignore else ""
    return sql.rstrip().rstrip(";") + returning + conflict


class _Cursor:
    """غلاف مؤشر يوحد lastrowid وrowcount بين SQLite وPostgres."""

    def __init__(self, raw, lastrowid=None):
        self._raw = raw
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount

    def fetchone(self):
        return self._raw.fetchone()

    def fetchall(self):
        return self._raw.fetchall()

    def __iter__(self):
        return iter(self._raw)


class _Connection:
    """اتصال موحد: ينفذ SQL بصيغة SQLite ويترجمه عند الحاجة.

    عند تمرير ``on_close`` (تجميع اتصالات PostgreSQL) يُعاد الاتصال
    الخام إلى المجمّع بدل إغلاقه، إلا إذا انكسر أثناء الاستعمال.
    """

    def __init__(self, raw, postgres: bool, on_close=None):
        self._raw = raw
        self.postgres = postgres
        self._on_close = on_close
        self._closed = False
        self._broken = False

    def _mark_broken(self, exc: BaseException) -> None:
        if self.postgres and psycopg2 is not None and isinstance(
            exc, (psycopg2.OperationalError, psycopg2.InterfaceError)
        ):
            self._broken = True

    def execute(self, sql: str, params: tuple = ()) -> _Cursor:
        if not self.postgres:
            cur = self._raw.execute(sql, params)
            return _Cursor(cur, lastrowid=cur.lastrowid)
        translated = translate_sql_for_postgres(sql)
        try:
            cur = self._raw.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor
            )
            cur.execute(translated, params)
            lastrowid = None
            if "RETURNING id" in translated:
                row = cur.fetchone()
                lastrowid = row["id"] if row else None
        except BaseException as exc:
            self._mark_broken(exc)
            raise
        return _Cursor(cur, lastrowid=lastrowid)

    def commit(self) -> None:
        # اتصالات PostgreSQL تعمل autocommit للقراءات، لكن _tx يفتح
        # BEGIN يدويًا. في psycopg2 لا يرسل raw.commit() أمر COMMIT
        # عند autocommit، فتبقى الكتابات غير ملتزمة وتختفي لاحقًا.
        # لذلك ننهي المعاملة اليدوية بأمر SQL صريح دائمًا.
        try:
            if self.postgres:
                cur = self._raw.cursor()
                try:
                    cur.execute("COMMIT")
                finally:
                    cur.close()
            else:
                self._raw.commit()
        except BaseException as exc:
            self._mark_broken(exc)
            raise

    def rollback(self) -> None:
        try:
            if self.postgres:
                cur = self._raw.cursor()
                try:
                    cur.execute("ROLLBACK")
                finally:
                    cur.close()
            else:
                self._raw.rollback()
        except BaseException as exc:
            self._mark_broken(exc)
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            self._on_close(self._raw, self._broken)
        else:
            self._raw.close()

    def __enter__(self) -> "_Connection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


def _crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def normalize_ton_address(address: str | None) -> str | None:
    """توحيد عنوان TON إلى الصيغة الخام ``workchain:hex`` أو None.

    يقبل الصيغة الودودة (EQ/UQ/kQ/0Q، مع التحقق من CRC16) والصيغة
    الخام، حتى لا تُستخدم المحفظة نفسها بصيغتين لحسابين مختلفين.
    """
    if not address:
        return None
    address = address.strip()
    m = re.fullmatch(r"(-1|0):([0-9a-fA-F]{64})", address)
    if m:
        return f"{m.group(1)}:{m.group(2).lower()}"
    if len(address) != 48:
        return None
    try:
        raw = base64.urlsafe_b64decode(address + "==")
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 36 or raw[0] not in (0x11, 0x51, 0x91, 0xD1):
        return None
    if _crc16_xmodem(raw[:34]) != int.from_bytes(raw[34:], "big"):
        return None
    workchain = raw[1] - 256 if raw[1] > 127 else raw[1]
    return f"{workchain}:{raw[2:34].hex()}"


def normalize_ton_hash(value: str | None) -> str | None:
    """توحيد هاش معاملة/رسالة TON (hex أو base64) إلى hex صغير."""
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return value.lower()
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=False)
    except (binascii.Error, ValueError):
        return None
    return raw.hex() if len(raw) == 32 else None


@dataclass
class UserState:
    telegram_id: int
    balance: float
    level: int
    verified_wallet: str | None
    session_started_at: float | None
    session_ends_at: float | None
    session_reward: float | None
    referred_by: int | None
    referral_bonus_paid: bool
    total_claims: int
    last_daily_at: float | None
    last_wheel_at: float | None
    wheel_spins: int = 0
    daily_streak: int = 0
    is_banned: bool = False
    is_flagged: bool = False
    flag_reason: str | None = None
    first_name: str | None = None
    username: str | None = None
    created_at: float | None = None
    new_user_alerted_at: float | None = None

    @property
    def verified(self) -> bool:
        return bool(self.verified_wallet)


class MiningStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        database_url: str | None = None,
        session_hours: float = 24.0,
        base_reward: float = 10.0,
        level_reward_step: float = 2.0,
        max_level: int = 100,
        referral_wheel_spins: int = 2,
        min_withdrawal: float = 30.0,
        withdrawal_open_at: float = WITHDRAWAL_OPEN_AT,
        verification_ton: float = 0.06,
        verification_reward: float = 1.0,
        level_price_start_ton: float = 0.5,
        level_price_max_ton: float = 49.5,
        level_upgrade_coin_base: float = 12.0,
        level_upgrade_coin_step: float = 2.0,
        ad_reward: float = 0.05,
        ad_spin_every: int = 5,
        daily_login_reward: float = 0.1,
        channel_task_reward: float = 0.3,
        wheel_cooldown_hours: float = 24.0,
        wheel_prizes: tuple[float, ...] = (0.05, 0.1, 0.15, 0.25, 0.5, 50.0),
        # الجوائز العادية متساوية تقريبًا؛ 50 NIC نادرة جدًا: 5/10000 = 0.05% (1 من 2000).
        wheel_weights: tuple[float, ...] = (1999, 1999, 1999, 1999, 1999, 5),
        # درع الحماية من رشق الإحالات: تعليم مشتبه فقط (لا حظر تلقائي)
        # عند إحالات غير موثقة كثيرة وسريعة. الإحالات العادية مفتوحة.
        referral_burst_hour_limit: int = 10,
        referral_burst_day_limit: int = 25,
        protected_ids=(),
    ) -> None:
        # الأولوية: DATABASE_URL صريح، ثم متغير البيئة DATABASE_URL
        # (فقط إن لم يُمرَّر db_path صراحة، حتى تبقى الاختبارات على
        # SQLite)، وإلا ملف SQLite محلي.
        if database_url is None and db_path is None:
            database_url = os.environ.get("DATABASE_URL") or None
        self.database_url = (
            normalize_database_url(database_url) if database_url else None
        )
        self.is_postgres = bool(self.database_url)
        if self.is_postgres and psycopg2 is None:
            raise RuntimeError(
                "DATABASE_URL مضبوط لكن psycopg2 غير مثبت؛"
                " ثبّت المتطلبات: pip install -r requirements.txt"
            )
        self.db_path = str(db_path or "mining.db")
        self.session_seconds = session_hours * 3600
        self.base_reward = base_reward
        self.level_reward_step = level_reward_step
        self.max_level = max_level
        self.referral_wheel_spins = referral_wheel_spins
        self.min_withdrawal = min_withdrawal
        self.withdrawal_open_at = withdrawal_open_at
        self.verification_ton = verification_ton
        self.verification_reward = verification_reward
        self.level_price_start_ton = level_price_start_ton
        self.level_price_max_ton = level_price_max_ton
        self.level_upgrade_coin_base = level_upgrade_coin_base
        self.level_upgrade_coin_step = level_upgrade_coin_step
        self.ad_reward = ad_reward
        self.ad_spin_every = max(1, int(ad_spin_every))
        self.daily_login_reward = daily_login_reward
        self.channel_task_reward = channel_task_reward
        self.wheel_cooldown_seconds = wheel_cooldown_hours * 3600
        self.wheel_prizes = wheel_prizes
        self.wheel_weights = wheel_weights
        self.referral_burst_hour_limit = max(2, int(referral_burst_hour_limit))
        self.referral_burst_day_limit = max(2, int(referral_burst_day_limit))
        # حسابات الإدارة لا يعلّمها كشف الرشق التلقائي كمشتبهة.
        self.protected_ids = {int(x) for x in (protected_ids or ())}
        # تجميع اتصالات PostgreSQL: فتح اتصال Neon جديد (TLS + مصادقة)
        # لكل استعلام صغير كان يضيف ثواني لطلبات بسيطة مثل استلام
        # مكافأة مهمة القناة، لأن حالة المستخدم وحدها تُجلب بعدة
        # استعلامات متتابعة. نعيد استعمال الاتصالات السليمة بدل ذلك.
        self._pg_pool: list[tuple[object, float]] = []
        self._pg_pool_lock = threading.Lock()
        self._pg_pool_max_idle = 8
        self._init_db()

    # ---------- infrastructure ----------

    def _new_postgres_connection(self):
        raw = psycopg2.connect(
            self.database_url,
            connect_timeout=10,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
        # القراءات لا تحتاج معاملة ضمنية ولا commit شبكيًا بعدها؛
        # الكتابات الحساسة تمرّ بـ _tx الذي يفتح BEGIN صراحةً
        # ويقفل استشاريًا، فيبقى التسلسل والذرية كما هما.
        raw.autocommit = True
        return raw

    def _checkout_postgres_connection(self):
        while True:
            with self._pg_pool_lock:
                if not self._pg_pool:
                    break
                raw, returned_at = self._pg_pool.pop()
            if getattr(raw, "closed", 0):
                continue
            try:
                if (
                    raw.get_transaction_status()
                    != psycopg2.extensions.TRANSACTION_STATUS_IDLE
                ):
                    raw.close()
                    continue
            except Exception:
                try:
                    raw.close()
                except Exception:
                    pass
                continue
            if time.monotonic() - returned_at > 30:
                # اتصال خامل طويلًا قد تكون Neon/الشبكة أغلقته بصمت
                # (خصوصًا بعد نوم Render): تحقق سريع واحد هنا أرخص
                # من فشل الطلب الحقيقي، ولا يحدث إلا بعد خمول.
                try:
                    cur = raw.cursor()
                    try:
                        cur.execute("SELECT 1")
                        cur.fetchone()
                    finally:
                        cur.close()
                except Exception:
                    try:
                        raw.close()
                    except Exception:
                        pass
                    continue
            return raw
        return self._new_postgres_connection()

    def _return_postgres_connection(self, raw, broken: bool = False) -> None:
        if broken or getattr(raw, "closed", 0):
            try:
                raw.close()
            except Exception:
                pass
            return
        try:
            # لا نعيد اتصالًا بمعاملة مفتوحة إلى المجمّع أبدًا.
            # raw.rollback() لا يرسل ROLLBACK مع autocommit، لذا
            # نغلق أي اتصال غير idle بدل تجميعه ملوثًا.
            if (
                raw.get_transaction_status()
                != psycopg2.extensions.TRANSACTION_STATUS_IDLE
            ):
                raw.close()
                return
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            return
        with self._pg_pool_lock:
            if len(self._pg_pool) < self._pg_pool_max_idle:
                self._pg_pool.append((raw, time.monotonic()))
                return
        raw.close()

    def close(self) -> None:
        """إغلاق اتصالات PostgreSQL الخاملة في المجمّع (عند الإيقاف)."""
        with self._pg_pool_lock:
            pooled, self._pg_pool = self._pg_pool, []
        for raw, _returned_at in pooled:
            try:
                raw.close()
            except Exception:
                pass

    def _connect(self) -> _Connection:
        if self.is_postgres:
            return _Connection(
                self._checkout_postgres_connection(),
                postgres=True,
                on_close=self._return_postgres_connection,
            )
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return _Connection(conn, postgres=False)

    @contextmanager
    def _tx(self) -> Iterator[_Connection]:
        conn = self._connect()
        try:
            if self.is_postgres:
                conn.execute("BEGIN")
                # قفل استشاري على مستوى المعاملة: يسلسل الكتابات كما
                # يفعل BEGIN IMMEDIATE في SQLite، فيمنع سباقات مثل
                # الاستلام المكرر بين طلبين متزامنين.
                conn.execute("SELECT pg_advisory_xact_lock(727272)")
            else:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _schema_statements(self) -> list[str]:
        # في Postgres: معرّفات تيليجرام BIGINT، والأعداد العشرية
        # DOUBLE PRECISION (لأن REAL هناك float4 ويفقد دقة الطوابع
        # الزمنية)، والمعرّفات التلقائية BIGSERIAL بدل AUTOINCREMENT.
        if self.is_postgres:
            id_col, int_id, real = "BIGSERIAL PRIMARY KEY", "BIGINT", "DOUBLE PRECISION"
        else:
            id_col, int_id, real = "INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER", "REAL"
        return [
            f"""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id {int_id} PRIMARY KEY,
                balance {real} NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 1,
                verified_wallet TEXT UNIQUE,
                session_started_at {real},
                session_ends_at {real},
                session_reward {real},
                referred_by {int_id},
                referral_bonus_paid INTEGER NOT NULL DEFAULT 0,
                total_claims INTEGER NOT NULL DEFAULT 0,
                last_daily_at {real},
                last_wheel_at {real},
                wheel_spins INTEGER NOT NULL DEFAULT 0,
                daily_streak INTEGER NOT NULL DEFAULT 0,
                is_banned INTEGER NOT NULL DEFAULT 0,
                is_flagged INTEGER NOT NULL DEFAULT 0,
                flag_reason TEXT,
                banned_at {real},
                flagged_at {real},
                verified_at {real},
                username TEXT,
                first_name TEXT,
                created_at {real} NOT NULL,
                new_user_alerted_at {real},
                network_fingerprint TEXT,
                network_seen_at {real},
                first_ad_at {real},
                competition_first_ad_at {real},
                competition_channel_joined_at {real},
                competition_network_fingerprint TEXT
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS payments (
                id {id_col},
                telegram_id {int_id} NOT NULL,
                purpose TEXT NOT NULL,
                amount_ton {real} NOT NULL,
                wallet TEXT,
                tx_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at {real} NOT NULL,
                decided_at {real}
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id {id_col},
                telegram_id {int_id} NOT NULL,
                amount {real} NOT NULL,
                wallet TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at {real} NOT NULL,
                decided_at {real}
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS tasks (
                id {id_col},
                title TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                reward {real} NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS ad_views (
                telegram_id {int_id} NOT NULL,
                "day" TEXT NOT NULL,
                "count" INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (telegram_id, "day")
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS ad_views_by_source (
                telegram_id {int_id} NOT NULL,
                "day" TEXT NOT NULL,
                source TEXT NOT NULL,
                "count" INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (telegram_id, "day", source)
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS user_tasks (
                telegram_id {int_id} NOT NULL,
                task_id {int_id} NOT NULL,
                completed_at {real} NOT NULL,
                PRIMARY KEY (telegram_id, task_id)
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS business_connections (
                connection_id TEXT PRIMARY KEY,
                user_chat_id {int_id},
                is_enabled INTEGER NOT NULL DEFAULT 0,
                can_reply INTEGER,
                updated_at {real} NOT NULL
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS business_auto_replies (
                business_connection_id TEXT NOT NULL,
                chat_id {int_id} NOT NULL,
                user_id {int_id},
                last_reply_at {real} NOT NULL,
                PRIMARY KEY (business_connection_id, chat_id)
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS broadcast_deliveries (
                broadcast_key TEXT NOT NULL,
                telegram_id {int_id} NOT NULL,
                status TEXT NOT NULL DEFAULT 'sending',
                attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at {real},
                sent_at {real},
                last_error TEXT,
                PRIMARY KEY (broadcast_key, telegram_id)
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS competition_payouts (
                telegram_id {int_id} PRIMARY KEY,
                rank INTEGER NOT NULL UNIQUE,
                prize {real} NOT NULL,
                spins INTEGER NOT NULL DEFAULT 0,
                points INTEGER NOT NULL,
                paid_at {real} NOT NULL,
                notified_at {real},
                notify_attempts INTEGER NOT NULL DEFAULT 0,
                last_notify_attempt_at {real}
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS competition_notifications (
                telegram_id {int_id} NOT NULL,
                kind TEXT NOT NULL,
                created_at {real} NOT NULL,
                sent_at {real},
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at {real},
                PRIMARY KEY (telegram_id, kind)
            )""",
            f"""
            CREATE TABLE IF NOT EXISTS competition_meta (
                key TEXT PRIMARY KEY,
                value {real}
            )""",
        ]

    def _init_db(self) -> None:
        with self._connect() as conn:
            for stmt in self._schema_statements():
                conn.execute(stmt)
            # ترحيل قواعد قديمة: إضافة الأعمدة الناقصة إن وجدت
            if self.is_postgres:
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'users'"
                ).fetchall()
                cols = {r["column_name"] for r in rows}
            else:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            real = "DOUBLE PRECISION" if self.is_postgres else "REAL"
            new_columns = {
                "wheel_spins": "INTEGER NOT NULL DEFAULT 0",
                "daily_streak": "INTEGER NOT NULL DEFAULT 0",
                "is_banned": "INTEGER NOT NULL DEFAULT 0",
                "is_flagged": "INTEGER NOT NULL DEFAULT 0",
                "flag_reason": "TEXT",
                "banned_at": real,
                "flagged_at": real,
                "verified_at": real,
                "username": "TEXT",
                "first_name": "TEXT",
                "new_user_alerted_at": real,
                "verify_request_alerted_at": real,
                "network_fingerprint": "TEXT",
                "network_seen_at": real,
                "first_ad_at": real,
                "competition_first_ad_at": real,
                "competition_channel_joined_at": real,
                "competition_network_fingerprint": "TEXT",
            }
            for col, definition in new_columns.items():
                if col not in cols:
                    conn.execute(
                        f"ALTER TABLE users ADD COLUMN {col} {definition}"
                    )
            # عمود لفّات جوائز المسابقة لقواعد أُنشئت قبل إضافته
            if self.is_postgres:
                payout_cols = {
                    r["column_name"] for r in conn.execute(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'competition_payouts'"
                    ).fetchall()
                }
            else:
                payout_cols = {
                    r[1] for r in conn.execute(
                        "PRAGMA table_info(competition_payouts)"
                    )
                }
            if "spins" not in payout_cols:
                conn.execute(
                    "ALTER TABLE competition_payouts"
                    " ADD COLUMN spins INTEGER NOT NULL DEFAULT 0"
                )
            if "new_user_alerted_at" not in cols:
                # قاعدة سبقت عمود التنبيه: المستخدمون القدامى لا
                # يُنبَّه عنهم بأثر رجعي، والمسجلون حديثًا يبقى
                # تنبيههم معلّقًا ليصل عند أول دخول تالٍ.
                conn.execute(
                    "UPDATE users SET new_user_alerted_at = created_at"
                    " WHERE new_user_alerted_at IS NULL"
                    " AND created_at < ?",
                    (time.time() - NEW_USER_ALERT_BACKFILL_GRACE_SECONDS,),
                )

    # ---------- Telegram Business auto-reply ----------

    def save_business_connection(
        self,
        connection_id: str,
        user_chat_id: int | None,
        is_enabled: bool,
        can_reply: bool | None = None,
        now: float | None = None,
    ) -> None:
        """يحفظ/يحدّث حالة ربط Telegram Business."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO business_connections"
                " (connection_id, user_chat_id, is_enabled, can_reply, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (connection_id) DO UPDATE SET"
                " user_chat_id = excluded.user_chat_id,"
                " is_enabled = excluded.is_enabled,"
                " can_reply = excluded.can_reply,"
                " updated_at = excluded.updated_at",
                (
                    connection_id,
                    user_chat_id,
                    1 if is_enabled else 0,
                    None if can_reply is None else (1 if can_reply else 0),
                    now,
                ),
            )

    def get_business_connection(self, connection_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM business_connections WHERE connection_id = ?",
                (connection_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "connection_id": row["connection_id"],
            "user_chat_id": row["user_chat_id"],
            "is_enabled": bool(row["is_enabled"]),
            "can_reply": (
                None if row["can_reply"] is None else bool(row["can_reply"])
            ),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _business_auto_reply_key(
        business_connection_id: str, reply_type: str
    ) -> str:
        """مفتاح منفصل لكل نوع رد داخل جدول business_auto_replies.

        يبقى مفتاح الرد الترحيبي كما هو توافقًا مع البيانات الحالية،
        بينما يحصل رد المشاكل على مفتاحه الخاص حتى لا تحجبه فترة
        تهدئة الترحيب ولا يحجبها.
        """
        if reply_type == "welcome":
            return business_connection_id
        return f"{business_connection_id}#{reply_type}"

    def claim_business_auto_reply(
        self,
        business_connection_id: str,
        chat_id: int,
        user_id: int | None,
        cooldown_seconds: float = 6 * 3600,
        now: float | None = None,
        reply_type: str = "welcome",
    ) -> bool:
        """يحجز حق الرد التلقائي مرة واحدة كل فترة تهدئة (افتراضيًا 6 ساعات).

        الحجز ذرّي داخل معاملة الكتابة، فلا يرد طلبان متزامنان مرتين،
        ولكل نوع رد (ترحيب/مشكلة) تهدئته المستقلة.
        """
        now = time.time() if now is None else now
        key = self._business_auto_reply_key(business_connection_id, reply_type)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT last_reply_at FROM business_auto_replies"
                " WHERE business_connection_id = ? AND chat_id = ?",
                (key, chat_id),
            ).fetchone()
            if row is not None and now - row["last_reply_at"] < cooldown_seconds:
                return False
            conn.execute(
                "INSERT INTO business_auto_replies"
                " (business_connection_id, chat_id, user_id, last_reply_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT (business_connection_id, chat_id) DO UPDATE SET"
                " user_id = excluded.user_id,"
                " last_reply_at = excluded.last_reply_at",
                (key, chat_id, user_id, now),
            )
        return True

    def release_business_auto_reply(
        self,
        business_connection_id: str,
        chat_id: int,
        claimed_at: float,
        reply_type: str = "welcome",
    ) -> None:
        """يلغي حجز الرد إذا فشل الإرسال فعليًا حتى لا تضيع الفرصة 6 ساعات."""
        key = self._business_auto_reply_key(business_connection_id, reply_type)
        with self._tx() as conn:
            conn.execute(
                "UPDATE business_auto_replies SET last_reply_at = 0"
                " WHERE business_connection_id = ? AND chat_id = ?"
                " AND last_reply_at = ?",
                (key, chat_id, claimed_at),
            )

    # ---------- admin broadcast (teaser video) ----------

    def broadcast_recipients(self) -> list[int]:
        """كل المستخدمين المسجلين غير المحظورين، بترتيب ثابت."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT telegram_id FROM users WHERE is_banned = 0"
                " ORDER BY telegram_id"
            ).fetchall()
        return [int(row["telegram_id"]) for row in rows]

    def claim_broadcast_delivery(
        self, broadcast_key: str, telegram_id: int,
        now: float | None = None, stale_seconds: float = 3600,
    ) -> bool:
        """يحجز إرسال بث لمستخدم واحد ذريًا قبل الإرسال الفعلي.

        يرجع False إذا وصله البث من قبل أو إرساله جارٍ حديثًا، فلا
        يتكرر الإرسال عند إعادة الأمر أو تزامن تشغيلين. الفاشل، أو
        حجز عالق أقدم من stale_seconds (عملية ماتت بنص الإرسال)،
        يمكن إعادة محاولته.
        """
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT status, claimed_at FROM broadcast_deliveries"
                " WHERE broadcast_key = ? AND telegram_id = ?",
                (broadcast_key, telegram_id),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO broadcast_deliveries"
                    " (broadcast_key, telegram_id, status, attempts, claimed_at)"
                    " VALUES (?, ?, 'sending', 1, ?)",
                    (broadcast_key, telegram_id, now),
                )
                return True
            if row["status"] == "sent":
                return False
            if row["status"] == "sending" and row["claimed_at"] is not None \
                    and now - row["claimed_at"] < stale_seconds:
                return False
            conn.execute(
                "UPDATE broadcast_deliveries SET status = 'sending',"
                " attempts = attempts + 1, claimed_at = ?, last_error = NULL"
                " WHERE broadcast_key = ? AND telegram_id = ?",
                (now, broadcast_key, telegram_id),
            )
        return True

    def mark_broadcast_delivery(
        self, broadcast_key: str, telegram_id: int, sent: bool,
        error: str | None = None, now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "UPDATE broadcast_deliveries SET status = ?,"
                " sent_at = CASE WHEN ? = 1 THEN ? ELSE sent_at END,"
                " last_error = ?"
                " WHERE broadcast_key = ? AND telegram_id = ?",
                (
                    "sent" if sent else "failed",
                    1 if sent else 0, now,
                    None if sent else (error or "send_failed")[:300],
                    broadcast_key, telegram_id,
                ),
            )

    def broadcast_report(self, broadcast_key: str) -> dict:
        """عدّادات حالة بث واحد: وصل/فشل/جارٍ، من جدول التسليم."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM broadcast_deliveries"
                " WHERE broadcast_key = ? GROUP BY status",
                (broadcast_key,),
            ).fetchall()
        report = {"sent": 0, "failed": 0, "sending": 0}
        for row in rows:
            if row["status"] in report:
                report[row["status"]] = int(row["n"])
        return report

    # ---------- economics ----------

    def reward_for_level(self, level: int) -> float:
        level = max(1, min(level, self.max_level))
        return self.base_reward + (level - 1) * self.level_reward_step

    @staticmethod
    def tier_for_level(level: int) -> tuple[str, str]:
        tiers = [("برونز", "🥉"), ("فضة", "🥈"), ("ذهب", "🥇"), ("بلاتين", "💠"), ("ألماس", "💎")]
        return tiers[min(4, max(0, (level - 1) // 20))]

    @staticmethod
    def tier_for_level_en(level: int) -> tuple[str, str]:
        tiers = [
            ("Bronze", "🥉"), ("Silver", "🥈"), ("Gold", "🥇"),
            ("Platinum", "💠"), ("Diamond", "💎"),
        ]
        return tiers[min(4, max(0, (level - 1) // 20))]

    def price_for_next_level(self, current_level: int) -> float | None:
        """TON price to upgrade from current_level to the next one.

        With the approved defaults this is 0.5 TON for level 1 -> 2,
        then +0.5 TON per level, up to 49.5 TON for 99 -> 100.
        """
        if current_level >= self.max_level:
            return None
        upgrades = self.max_level - 1  # level 1 -> 2 ... 99 -> 100
        if upgrades <= 1:
            return self.level_price_start_ton
        step = (self.level_price_max_ton - self.level_price_start_ton) / (upgrades - 1)
        return round(self.level_price_start_ton + (current_level - 1) * step, 4)

    def coin_price_for_next_level(self, current_level: int) -> float | None:
        """Coin (NIC) price to upgrade: the next level's daily reward.

        Level 1 -> 2 costs 12 NIC, level 10 costs 28 NIC, and
        99 -> 100 costs 208 NIC.
        """
        if current_level >= self.max_level:
            return None
        return round(self.reward_for_level(current_level + 1), 6)

    def valid_target_level(self, current_level: int, target_level) -> bool:
        return (
            isinstance(target_level, int) and not isinstance(target_level, bool)
            and current_level < target_level <= self.max_level
        )

    def coin_price_to_level(self, current_level: int, target_level: int) -> float | None:
        """سعر المستوى الهدف نفسه فقط بـNIC = مكافأته اليومية (10 = 28، 100 = 208)."""
        if not self.valid_target_level(current_level, target_level):
            return None
        return round(self.reward_for_level(target_level), 6)

    def ton_price_to_level(self, current_level: int, target_level: int) -> float | None:
        """سعر المستوى الهدف نفسه فقط بـTON: 0.5 + (الهدف - 2) × 0.5
        (2 = 0.5، 3 = 1، 10 = 4.5، 100 = 49.5)."""
        if not self.valid_target_level(current_level, target_level):
            return None
        return round(self.price_for_next_level(target_level - 1), 6)

    def upgrade_with_coins(
        self, telegram_id: int, target_level: int | None = None,
        now: float | None = None,
    ) -> tuple[bool, str, UserState]:
        """Upgrade to target_level (default: next) paying that level's NIC price; verified only."""
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            target = row["level"] + 1 if target_level is None else target_level
            cost = self.coin_price_to_level(row["level"], target)
            if self._row_banned(row):
                result = (False, "banned")
            elif not row["verified_wallet"]:
                result = (False, "not_verified")
            elif row["level"] >= self.max_level:
                result = (False, "max_level")
            elif cost is None:
                result = (False, "invalid_target")
            elif row["balance"] < cost:
                result = (False, "insufficient_balance")
            else:
                conn.execute(
                    "UPDATE users SET balance = balance - ?, level = ?"
                    " WHERE telegram_id = ?",
                    (cost, target, telegram_id),
                )
                result = (True, "upgraded")
        return result[0], result[1], self.get_user(telegram_id)

    # ---------- users ----------

    def _burst_reason(self, referral_rows) -> str | None:
        """سبب اشتباه رشق من صفوف إحالات (created_at, verified_wallet).

        النمط: إحالات غير موثقة كثيرة خلال نافذة قصيرة (ساعة/يوم)،
        بأي وقت تاريخي (نافذة منزلقة). الإحالات الموثقة لا تُحسب،
        فالنمو الحقيقي السريع لا يُعاقَب. تعليم فقط، لا حظر تلقائي.
        """
        times = sorted(
            float(r["created_at"]) for r in referral_rows
            if not r["verified_wallet"] and r["created_at"] is not None
        )
        for window, limit, label in (
            (3600.0, self.referral_burst_hour_limit, "ساعة واحدة"),
            (24 * 3600.0, self.referral_burst_day_limit, "24 ساعة"),
        ):
            j = 0
            for i, t in enumerate(times):
                while times[j] <= t - window:
                    j += 1
                count = i - j + 1
                if count >= limit:
                    return (
                        f"رشق إحالات محتمل: {count} إحالة غير موثقة"
                        f" خلال {label}"
                    )
        return None

    def _detect_referral_burst(self, conn, referrer_id: int, now: float) -> bool:
        """يفحص داعيًا واحدًا ويعلّمه مشتبهًا عند نمط رشق. True إن عُلّم الآن."""
        if referrer_id in self.protected_ids:
            return False
        row = conn.execute(
            "SELECT is_banned, is_flagged FROM users WHERE telegram_id = ?",
            (referrer_id,),
        ).fetchone()
        if row is None or row["is_banned"] or row["is_flagged"]:
            return False
        rows = conn.execute(
            "SELECT created_at, verified_wallet FROM users"
            " WHERE referred_by = ?",
            (referrer_id,),
        ).fetchall()
        reason = self._burst_reason(rows)
        if not reason:
            return False
        self._flag_user(conn, referrer_id, reason, now)
        return True

    def ensure_user(
        self,
        telegram_id: int,
        referred_by: int | None = None,
        now: float | None = None,
        username: str | None = None,
        first_name: str | None = None,
    ) -> UserState:
        state, _created = self.ensure_user_with_created(
            telegram_id,
            referred_by=referred_by,
            now=now,
            username=username,
            first_name=first_name,
        )
        return state

    def ensure_user_with_created(
        self,
        telegram_id: int,
        referred_by: int | None = None,
        now: float | None = None,
        username: str | None = None,
        first_name: str | None = None,
    ) -> tuple[UserState, bool]:
        """مثل ensure_user مع إرجاع هل أُنشئ الحساب الآن فعلًا.

        فحص الوجود والإنشاء داخل نفس المعاملة المسلسلة، فلا يظهر
        مستخدم «جديدًا» مرتين عند وصول طلبين متزامنين. لا يطالب
        بتنبيه الإدارة؛ لذلك مسارات الدخول الفعلية تستخدم
        ensure_user_with_alert_claim حتى لا يضيع التنبيه إن سبق
        التسجيلُ /start (فتح التطبيق المصغّر أو أمر آخر أولًا).
        """
        state, created, _should_alert = self._ensure_user(
            telegram_id,
            referred_by=referred_by,
            now=now,
            username=username,
            first_name=first_name,
            claim_alert=False,
        )
        return state, created

    def ensure_user_with_alert_claim(
        self,
        telegram_id: int,
        referred_by: int | None = None,
        now: float | None = None,
        username: str | None = None,
        first_name: str | None = None,
    ) -> tuple[UserState, bool, bool]:
        """تسجيل/جلب مستخدم عند دخول فعلي مع مطالبة تنبيه الإدارة.

        ترجع (الحالة، هل أُنشئ الآن، هل يجب إرسال تنبيه الدخول).
        المطالبة ذرية داخل نفس المعاملة المسلسلة: أول دخول فعلي
        من أي مسار (/start، أي أمر، أو التطبيق المصغّر) يطالب
        بالتنبيه مرة واحدة فقط، حتى لو كان الحساب قد سُجّل قبلها
        بمسار داخلي لم يُرسل تنبيهًا. من طُولب بتنبيهه سابقًا أو
        عُلّم منجزًا عند الترحيل لا يطالب به مجددًا.
        """
        return self._ensure_user(
            telegram_id,
            referred_by=referred_by,
            now=now,
            username=username,
            first_name=first_name,
            claim_alert=True,
        )

    def _ensure_user(
        self,
        telegram_id: int,
        referred_by: int | None = None,
        now: float | None = None,
        username: str | None = None,
        first_name: str | None = None,
        claim_alert: bool = False,
    ) -> tuple[UserState, bool, bool]:
        now = time.time() if now is None else now
        if referred_by == telegram_id:
            referred_by = None
        # مسار سريع للمستخدم الموجود: كل طلب API موثّق يمرّ من هنا،
        # فلا داعي لمعاملة كتابة مقفلة إن لم يتغيّر الاسم/اليوزرنيم
        # وتنبيه الدخول مطالب به أصلًا. أي حالة أخرى (جديد، تنبيه
        # معلّق، أو ملف تغيّر) تأخذ مسار المعاملة المسلسلة الكامل،
        # فتبقى المطالبة بالتنبيه ذرية ومرة واحدة.
        existing = self._get_user_or_none(telegram_id)
        if (
            existing is not None
            and (not claim_alert or existing.new_user_alerted_at is not None)
            and (username is None or existing.username == username)
            and (first_name is None or existing.first_name == first_name)
        ):
            return existing, False, False
        should_alert = False
        with self._tx() as conn:
            if referred_by is not None:
                exists = conn.execute(
                    "SELECT 1 FROM users WHERE telegram_id = ?", (referred_by,)
                ).fetchone()
                if not exists:
                    referred_by = None
            already = conn.execute(
                "SELECT 1 FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            conn.execute(
                "INSERT OR IGNORE INTO users"
                " (telegram_id, referred_by, username, first_name, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (telegram_id, referred_by, username, first_name, now),
            )
            if already is None and referred_by is not None:
                # حساب جديد عبر إحالة: افحص نمط رشق عند الداعي فورًا
                # (تعليم مشتبه وتجميد مكافآت، دون حظر تلقائي).
                self._detect_referral_burst(conn, referred_by, now)
            if username is not None or first_name is not None:
                conn.execute(
                    "UPDATE users SET username = COALESCE(?, username),"
                    " first_name = COALESCE(?, first_name)"
                    " WHERE telegram_id = ?",
                    (username, first_name, telegram_id),
                )
            if claim_alert:
                cursor = conn.execute(
                    "UPDATE users SET new_user_alerted_at = ?"
                    " WHERE telegram_id = ?"
                    " AND new_user_alerted_at IS NULL",
                    (now, telegram_id),
                )
                should_alert = cursor.rowcount == 1
            # الحالة النهائية من نفس المعاملة، دون جلب إضافي بعدها.
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
        state = self._apply_session_reward_fix(self._state(row))
        return state, already is None, should_alert

    @staticmethod
    def _state(row) -> UserState:
        return UserState(
            telegram_id=row["telegram_id"],
            balance=row["balance"],
            level=row["level"],
            verified_wallet=row["verified_wallet"],
            session_started_at=row["session_started_at"],
            session_ends_at=row["session_ends_at"],
            session_reward=row["session_reward"],
            referred_by=row["referred_by"],
            referral_bonus_paid=bool(row["referral_bonus_paid"]),
            total_claims=row["total_claims"],
            last_daily_at=row["last_daily_at"],
            last_wheel_at=row["last_wheel_at"],
            wheel_spins=row["wheel_spins"] if "wheel_spins" in row.keys() else 0,
            daily_streak=row["daily_streak"] if "daily_streak" in row.keys() else 0,
            is_banned=bool(row["is_banned"]) if "is_banned" in row.keys() else False,
            is_flagged=bool(row["is_flagged"]) if "is_flagged" in row.keys() else False,
            flag_reason=row["flag_reason"] if "flag_reason" in row.keys() else None,
            first_name=row["first_name"] if "first_name" in row.keys() else None,
            username=row["username"] if "username" in row.keys() else None,
            created_at=row["created_at"] if "created_at" in row.keys() else None,
            new_user_alerted_at=(
                row["new_user_alerted_at"]
                if "new_user_alerted_at" in row.keys() else None
            ),
        )

    @staticmethod
    def _row_banned(row) -> bool:
        return bool(row["is_banned"]) if "is_banned" in row.keys() else False

    @staticmethod
    def _flag_user(conn, telegram_id: int, reason: str, now: float) -> None:
        """تعليم حساب كمشتبه به لمراجعة الإدارة (لا حظر تلقائي)."""
        conn.execute(
            "UPDATE users SET is_flagged = 1, flag_reason = ?, flagged_at = ?"
            " WHERE telegram_id = ? AND is_flagged = 0",
            (reason, now, telegram_id),
        )

    def _apply_session_reward_fix(self, state: UserState) -> UserState:
        # جلسة بدأت قبل رفع مكافأة المستوى (مثلاً 7.5 ثم صارت 10):
        # ارفع مكافأة الجلسة الجارية لقيمة المستوى الحالية حتى يتطابق
        # المعروض في الواجهة مع ما سيُستلم فعلياً.
        if state.session_ends_at is not None:
            current = self.reward_for_level(state.level)
            if (state.session_reward or 0) < current:
                with self._tx() as conn:
                    conn.execute(
                        "UPDATE users SET session_reward = ?"
                        " WHERE telegram_id = ? AND session_ends_at IS NOT NULL"
                        " AND COALESCE(session_reward, 0) < ?",
                        (current, state.telegram_id, current),
                    )
                state = replace(state, session_reward=current)
        return state

    def _get_user_or_none(self, telegram_id: int) -> UserState | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
        if row is None:
            return None
        return self._apply_session_reward_fix(self._state(row))

    def get_user(self, telegram_id: int) -> UserState:
        state = self._get_user_or_none(telegram_id)
        if state is None:
            raise KeyError(f"Unknown user: {telegram_id}")
        return state

    @staticmethod
    def _task_dicts(rows) -> list[dict]:
        tasks = [dict(r) for r in rows]
        for task in tasks:
            # مهمة قناة قديمة برابط فارغ تظهر بالرابط الافتراضي
            if task["title"] == "انضم إلى القناة" and not (
                task["url"] or ""
            ).strip():
                task["url"] = DEFAULT_CHANNEL_URL
        return tasks

    def user_snapshot(
        self, telegram_id: int, now: float | None = None
    ) -> dict:
        """حالة المستخدم وكل عدّادات الواجهة باتصال واحد واستعلامين.

        كانت حالة الواجهة تُبنى بثمانية استعلامات منفصلة، كل واحد
        باتصال PostgreSQL جديد؛ على Neon بعيدة عن Render هذا وحده
        كان يضيف ثواني لردّ كل عملية، ومنها استلام مكافأة القناة.
        """
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.*,
                    (SELECT COALESCE(SUM(a."count"), 0) FROM ad_views a
                     WHERE a.telegram_id = u.telegram_id) AS ads_total,
                    (SELECT COALESCE(MAX(CASE WHEN a."day" = ?
                        THEN a."count" ELSE 0 END), 0) FROM ad_views a
                     WHERE a.telegram_id = u.telegram_id) AS ads_today,
                    (SELECT COUNT(*) FROM users r
                     WHERE r.referred_by = u.telegram_id) AS referrals,
                    (SELECT COUNT(*) FROM users r
                     WHERE r.referred_by = u.telegram_id
                       AND r.verified_wallet IS NOT NULL)
                        AS verified_referrals,
                    (SELECT COUNT(*) FROM users r
                     WHERE r.referred_by = u.telegram_id
                       AND r.referral_bonus_paid = 1) AS paid_bonuses,
                    (SELECT COUNT(*) FROM users r
                     WHERE r.referred_by = u.telegram_id
                       AND r.verified_wallet IS NOT NULL
                       AND r.verified_at IS NOT NULL
                       AND r.verified_at > ?)
                        AS verified_referrals_today
                FROM users u WHERE u.telegram_id = ?
                """,
                (self._day_key(now), now - 24 * 3600.0, telegram_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown user: {telegram_id}")
            task_rows = conn.execute(
                """
                SELECT t.id, t.title, t.url, t.reward,
                       (ut.task_id IS NOT NULL) AS done
                FROM tasks t
                LEFT JOIN user_tasks ut
                  ON ut.task_id = t.id AND ut.telegram_id = ?
                WHERE t.active = 1 ORDER BY t.id
                """,
                (telegram_id,),
            ).fetchall()
        ads_total = int(row["ads_total"] or 0)
        return {
            "state": self._apply_session_reward_fix(self._state(row)),
            "ads_today": int(row["ads_today"] or 0),
            "ads_total": ads_total,
            "ads_until_next_spin": (
                self.ad_spin_every - (ads_total % self.ad_spin_every)
            ),
            "referrals": int(row["referrals"] or 0),
            "verified_referrals": int(row["verified_referrals"] or 0),
            "referral_spins_earned": (
                int(row["paid_bonuses"] or 0) * self.referral_wheel_spins
            ),
            "verified_referrals_today": int(
                row["verified_referrals_today"] or 0
            ),
            "tasks": self._task_dicts(task_rows),
        }

    def referral_count(self, telegram_id: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE referred_by = ?",
                (telegram_id,),
            ).fetchone()
        return int(row["n"])

    def total_users(self) -> int:
        """عدد كل المستخدمين المسجلين (يشمل من أُنشئ للتو)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM users"
            ).fetchone()
        return int(row["n"])

    def verified_referrals_today(
        self, telegram_id: int, now: float | None = None
    ) -> int:
        """عدد الأصدقاء الموثّقين خلال آخر 24 ساعة (نافذة متدحرجة)."""
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM users"
                " WHERE referred_by = ?"
                " AND verified_wallet IS NOT NULL"
                " AND verified_at IS NOT NULL AND verified_at > ?",
                (telegram_id, now - 24 * 3600.0),
            ).fetchone()
        return int(row["n"])

    def referral_stats(self, telegram_id: int) -> dict:
        """إجمالي الإحالات الموثقة ولفّات العجلة المكتسبة منها.

        اللفّات المكتسبة تُحسب من المكافآت المصروفة فعلاً
        (referral_bonus_paid) × لفات كل صديق موثق، فلا تشمل
        المكافآت المحجوزة بانتظار مراجعة الإدارة.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT"
                " COALESCE(SUM(CASE WHEN verified_wallet IS NOT NULL"
                " THEN 1 ELSE 0 END), 0) AS verified_referrals,"
                " COALESCE(SUM(CASE WHEN referral_bonus_paid = 1"
                " THEN 1 ELSE 0 END), 0) AS paid_bonuses"
                " FROM users WHERE referred_by = ?",
                (telegram_id,),
            ).fetchone()
        return {
            "verified_referrals": int(row["verified_referrals"]),
            "referral_spins_earned": int(row["paid_bonuses"])
            * self.referral_wheel_spins,
        }

    # ---------- مسابقة إحالات Nicotine ----------

    @staticmethod
    def competition_status(now: float | None = None) -> str:
        now = time.time() if now is None else now
        if now < COMPETITION_START_AT:
            return "upcoming"
        if now < COMPETITION_END_AT:
            return "active"
        return "ended"

    def record_network_fingerprint(
        self, telegram_id: int, fingerprint: str | None,
        now: float | None = None,
    ) -> None:
        """يحفظ بصمة شبكة مشفّرة فقط (لا IP خام) ويثبّتها عند التأهل."""
        if not fingerprint:
            return
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT network_fingerprint, verified_at,"
                " competition_first_ad_at, competition_channel_joined_at,"
                " competition_network_fingerprint"
                " FROM users WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
            if row is None:
                return
            qualified = (
                row["verified_at"] is not None
                and COMPETITION_START_AT <= float(row["verified_at"]) < COMPETITION_END_AT
                and row["competition_first_ad_at"] is not None
                and COMPETITION_START_AT <= float(row["competition_first_ad_at"]) < COMPETITION_END_AT
                and row["competition_channel_joined_at"] is not None
                and COMPETITION_START_AT <= float(row["competition_channel_joined_at"]) < COMPETITION_END_AT
            )
            conn.execute(
                "UPDATE users SET network_fingerprint = ?, network_seen_at = ?,"
                " competition_network_fingerprint = CASE"
                " WHEN competition_network_fingerprint IS NULL AND ? = 1"
                " THEN ? ELSE competition_network_fingerprint END"
                " WHERE telegram_id = ?",
                (fingerprint, now, 1 if qualified else 0, fingerprint, telegram_id),
            )

    def _competition_leaderboard(self, conn, limit: int | None = 10) -> list[dict]:
        rows = conn.execute(
            """
            SELECT f.telegram_id AS friend_id, f.referred_by AS inviter_id,
                   f.verified_at, f.competition_first_ad_at,
                   f.competition_channel_joined_at,
                   f.competition_network_fingerprint,
                   r.first_name, r.username
            FROM users f
            JOIN users r ON r.telegram_id = f.referred_by
            WHERE f.referred_by IS NOT NULL
              AND f.verified_wallet IS NOT NULL
              AND f.verified_at >= ? AND f.verified_at < ?
              AND f.competition_first_ad_at >= ?
              AND f.competition_first_ad_at < ?
              AND f.competition_channel_joined_at >= ?
              AND f.competition_channel_joined_at < ?
              AND f.is_banned = 0 AND f.is_flagged = 0
              AND r.is_banned = 0 AND r.is_flagged = 0
            """,
            (
                COMPETITION_START_AT, COMPETITION_END_AT,
                COMPETITION_START_AT, COMPETITION_END_AT,
                COMPETITION_START_AT, COMPETITION_END_AT,
            ),
        ).fetchall()
        qualified = []
        for row in rows:
            qualified_at = max(
                float(row["verified_at"]),
                float(row["competition_first_ad_at"]),
                float(row["competition_channel_joined_at"]),
            )
            qualified.append((qualified_at, int(row["friend_id"]), row))
        qualified.sort(key=lambda item: (item[0], item[1]))

        by_inviter: dict[int, dict] = {}
        network_counts: dict[tuple[int, str], int] = {}
        for qualified_at, friend_id, row in qualified:
            inviter_id = int(row["inviter_id"])
            fingerprint = row["competition_network_fingerprint"]
            # بصمة مجهولة لا تجمع غرباء معًا؛ الخادم يلتقطها عند
            # التوثيق/الإعلان، وهذا احتياط للبيانات القديمة فقط.
            network_key = fingerprint or f"unknown:{friend_id}"
            count_key = (inviter_id, network_key)
            if network_counts.get(count_key, 0) >= COMPETITION_SAME_NETWORK_CAP:
                # الثالث من نفس الشبكة: لا نقطة، ويُعلَّم مشتبهًا
                # لمراجعة الإدارة (بلا حظر تلقائي، وحسابات الإدارة محمية).
                if fingerprint and friend_id not in self.protected_ids:
                    self._flag_user(
                        conn, friend_id,
                        "مسابقة: أكثر من إحالتين من نفس الشبكة",
                        qualified_at,
                    )
                continue
            network_counts[count_key] = network_counts.get(count_key, 0) + 1
            entry = by_inviter.setdefault(inviter_id, {
                "telegram_id": inviter_id,
                "first_name": row["first_name"],
                "username": row["username"],
                "points": 0,
                "last_qualified_at": qualified_at,
            })
            entry["points"] += 1
            entry["last_qualified_at"] = qualified_at

        leaderboard = sorted(
            by_inviter.values(),
            key=lambda e: (-e["points"], e["last_qualified_at"], e["telegram_id"]),
        )
        for index, entry in enumerate(leaderboard, start=1):
            entry["rank"] = index
            entry["prize"] = (
                COMPETITION_PRIZES[index - 1]
                if index <= len(COMPETITION_PRIZES) else 0.0
            )
            entry["prize_spins"] = (
                COMPETITION_PRIZE_SPINS[index - 1]
                if index <= len(COMPETITION_PRIZE_SPINS) else 0
            )
        return leaderboard if limit is None else leaderboard[:limit]

    def competition_leaderboard(self, limit: int | None = 10) -> list[dict]:
        with self._connect() as conn:
            return self._competition_leaderboard(conn, limit=limit)

    def competition_for_user(
        self, telegram_id: int, now: float | None = None
    ) -> dict:
        now = time.time() if now is None else now
        leaderboard = self.competition_leaderboard(limit=None)
        mine = next(
            (e for e in leaderboard if e["telegram_id"] == telegram_id), None
        )
        return {
            "status": self.competition_status(now),
            "starts_at": COMPETITION_START_AT,
            "ends_at": COMPETITION_END_AT,
            "reminder_at": COMPETITION_REMINDER_AT,
            "prizes": list(COMPETITION_PRIZES),
            "prize_spins": list(COMPETITION_PRIZE_SPINS),
            "same_network_cap": COMPETITION_SAME_NETWORK_CAP,
            "my_points": int(mine["points"]) if mine else 0,
            "my_rank": int(mine["rank"]) if mine else None,
            "my_prize": float(mine["prize"]) if mine else 0.0,
            "my_prize_spins": int(mine["prize_spins"]) if mine else 0,
        }

    def competition_admin(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._connect() as conn:
            leaderboard = self._competition_leaderboard(conn, limit=10)
            payouts = conn.execute(
                "SELECT telegram_id, rank, prize, spins, points, paid_at, notified_at"
                " FROM competition_payouts ORDER BY rank"
            ).fetchall()
            finalized = conn.execute(
                "SELECT value FROM competition_meta WHERE key = 'finalized_at'"
            ).fetchone()
        return {
            "status": self.competition_status(now),
            "starts_at": COMPETITION_START_AT,
            "ends_at": COMPETITION_END_AT,
            "prizes": list(COMPETITION_PRIZES),
            "prize_spins": list(COMPETITION_PRIZE_SPINS),
            "same_network_cap": COMPETITION_SAME_NETWORK_CAP,
            "leaderboard": leaderboard,
            "finalized_at": float(finalized["value"]) if finalized else None,
            "payouts": [dict(row) for row in payouts],
        }

    def claim_competition_reminders(
        self, now: float | None = None, limit: int = 500
    ) -> list[int]:
        """يطالب بتنبيه قبل النهاية بـ6 ساعات مرة واحدة لكل مستخدم."""
        now = time.time() if now is None else now
        if now < COMPETITION_REMINDER_AT or now >= COMPETITION_END_AT:
            return []
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO competition_notifications"
                " (telegram_id, kind, created_at)"
                " SELECT telegram_id, 'reminder_6h', ? FROM users"
                " WHERE is_banned = 0 AND created_at <= ?",
                (now, COMPETITION_REMINDER_AT),
            )
            rows = conn.execute(
                "SELECT telegram_id FROM competition_notifications"
                " WHERE kind = 'reminder_6h' AND sent_at IS NULL"
                " AND attempts < 5"
                " AND (last_attempt_at IS NULL OR last_attempt_at <= ?)"
                " ORDER BY telegram_id LIMIT ?",
                (now - 3600, int(limit)),
            ).fetchall()
        return [int(row["telegram_id"]) for row in rows]

    def mark_competition_reminder(
        self, telegram_id: int, sent: bool, now: float | None = None
    ) -> None:
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "UPDATE competition_notifications SET"
                " attempts = attempts + 1, last_attempt_at = ?,"
                " sent_at = CASE WHEN ? = 1 THEN ? ELSE sent_at END"
                " WHERE telegram_id = ? AND kind = 'reminder_6h'",
                (now, 1 if sent else 0, now, telegram_id),
            )

    def finalize_competition(
        self, now: float | None = None
    ) -> list[dict]:
        """يدفع جوائز أول 10 مرة واحدة ذريًا ويرجع إشعارات معلّقة."""
        now = time.time() if now is None else now
        if now < COMPETITION_END_AT:
            return []
        with self._tx() as conn:
            finalized = conn.execute(
                "SELECT value FROM competition_meta WHERE key = 'finalized_at'"
            ).fetchone()
            if finalized is None:
                leaderboard = self._competition_leaderboard(conn, limit=10)
                for entry in leaderboard:
                    conn.execute(
                        "INSERT INTO competition_payouts"
                        " (telegram_id, rank, prize, spins, points, paid_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            entry["telegram_id"], entry["rank"],
                            entry["prize"], entry["prize_spins"],
                            entry["points"], now,
                        ),
                    )
                    conn.execute(
                        "UPDATE users SET balance = balance + ?,"
                        " wheel_spins = wheel_spins + ?"
                        " WHERE telegram_id = ?",
                        (
                            entry["prize"], entry["prize_spins"],
                            entry["telegram_id"],
                        ),
                    )
                conn.execute(
                    "INSERT INTO competition_meta (key, value)"
                    " VALUES ('finalized_at', ?)",
                    (now,),
                )
            rows = conn.execute(
                "SELECT p.telegram_id, p.rank, p.prize, p.spins, p.points,"
                " u.first_name, u.username"
                " FROM competition_payouts p"
                " JOIN users u ON u.telegram_id = p.telegram_id"
                " WHERE p.notified_at IS NULL AND p.notify_attempts < 5"
                " AND (p.last_notify_attempt_at IS NULL"
                "      OR p.last_notify_attempt_at <= ?)"
                " ORDER BY p.rank",
                (now - 3600,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_competition_payout_notified(
        self, telegram_id: int, sent: bool, now: float | None = None
    ) -> None:
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "UPDATE competition_payouts SET"
                " notify_attempts = notify_attempts + 1,"
                " last_notify_attempt_at = ?,"
                " notified_at = CASE WHEN ? = 1 THEN ? ELSE notified_at END"
                " WHERE telegram_id = ?",
                (now, 1 if sent else 0, now, telegram_id),
            )

    def admin_stats(self, now: float | None = None) -> dict:
        """إحصائيات عامة للإدارة: المستخدمون والأرصدة والطلبات والإعلانات."""
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM users) AS total_users,
                    (SELECT COUNT(*) FROM users
                     WHERE verified_wallet IS NOT NULL) AS verified_users,
                    (SELECT COALESCE(SUM(balance), 0) FROM users)
                        AS total_balance,
                    (SELECT COUNT(*) FROM withdrawals
                     WHERE status = 'pending') AS pending_withdrawals,
                    (SELECT COUNT(*) FROM payments
                     WHERE status = 'pending' AND purpose = 'verify')
                        AS pending_verifications,
                    (SELECT COUNT(*) FROM users
                     WHERE is_banned = 1) AS banned_users,
                    (SELECT COUNT(*) FROM users
                     WHERE is_flagged = 1 AND is_banned = 0) AS flagged_users,
                    (SELECT COALESCE(SUM("count"), 0) FROM ad_views
                     WHERE "day" = ?) AS ads_today,
                    (SELECT COALESCE(SUM("count"), 0) FROM ad_views)
                        AS ads_total,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE "day" = ? AND source = 'tads') AS tads_today,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE source = 'tads') AS tads_total,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE "day" = ? AND source = 'onclicka') AS onclicka_today,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE source = 'onclicka') AS onclicka_total,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE "day" = ? AND source = 'gigapub') AS gigapub_today,
                    (SELECT COALESCE(SUM("count"), 0)
                     FROM ad_views_by_source
                     WHERE source = 'gigapub') AS gigapub_total,
                    (SELECT COUNT(*) FROM users f
                     JOIN users r ON r.telegram_id = f.referred_by
                     WHERE f.verified_wallet IS NOT NULL
                       AND f.referral_bonus_paid = 0
                       AND (r.is_flagged = 1 OR r.is_banned = 1
                            OR f.is_flagged = 1 OR f.is_banned = 1))
                        AS held_referral_bonuses,
                    (SELECT COUNT(*) FROM users
                     WHERE referred_by IS NOT NULL
                       AND verified_wallet IS NULL)
                        AS unverified_referrals
                """,
                (self._day_key(now), self._day_key(now), self._day_key(now), self._day_key(now)),
            ).fetchone()
        return {
            "total_users": int(row["total_users"]),
            "verified_users": int(row["verified_users"]),
            "total_balance": float(row["total_balance"]),
            "pending_withdrawals": int(row["pending_withdrawals"]),
            "pending_verifications": int(row["pending_verifications"]),
            "banned_users": int(row["banned_users"]),
            "flagged_users": int(row["flagged_users"]),
            "ads_today": int(row["ads_today"] or 0),
            "ads_total": int(row["ads_total"] or 0),
            "tads_today": int(row["tads_today"] or 0),
            "tads_total": int(row["tads_total"] or 0),
            "onclicka_today": int(row["onclicka_today"] or 0),
            "onclicka_total": int(row["onclicka_total"] or 0),
            "gigapub_today": int(row["gigapub_today"] or 0),
            "gigapub_total": int(row["gigapub_total"] or 0),
            "adsgram_today": max(0, int(row["ads_today"] or 0) - int(row["tads_today"] or 0) - int(row["onclicka_today"] or 0) - int(row["gigapub_today"] or 0)),
            "adsgram_total": max(0, int(row["ads_total"] or 0) - int(row["tads_total"] or 0) - int(row["onclicka_total"] or 0) - int(row["gigapub_total"] or 0)),
            "held_referral_bonuses": int(row["held_referral_bonuses"] or 0),
            "frozen_spins": int(row["held_referral_bonuses"] or 0)
            * self.referral_wheel_spins,
            "unverified_referrals": int(row["unverified_referrals"] or 0),
            "competition": self.competition_admin(now=now),
            # درع الحماية: ملخص واحد تعرضه الإدارة
            "shield": {
                "flagged_users": int(row["flagged_users"]),
                "banned_users": int(row["banned_users"]),
                "held_referral_bonuses": int(row["held_referral_bonuses"] or 0),
                "frozen_spins": int(row["held_referral_bonuses"] or 0)
                * self.referral_wheel_spins,
                "unverified_referrals": int(row["unverified_referrals"] or 0),
                "burst_hour_limit": self.referral_burst_hour_limit,
                "burst_day_limit": self.referral_burst_day_limit,
            },
        }

    # ---------- الحظر والاشتباه (إحالات وهمية) ----------

    def _release_held_referral_bonuses(self, conn, referrer_id: int) -> int:
        """صرف مكافآت إحالة محجوزة بعد إلغاء الاشتباه/الحظر عن الداعي."""
        rows = conn.execute(
            "SELECT telegram_id FROM users WHERE referred_by = ?"
            " AND verified_wallet IS NOT NULL AND referral_bonus_paid = 0"
            " AND is_flagged = 0 AND is_banned = 0",
            (referrer_id,),
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE users SET referral_bonus_paid = 1 WHERE telegram_id = ?",
                (r["telegram_id"],),
            )
        if rows:
            conn.execute(
                "UPDATE users SET wheel_spins = wheel_spins + ?"
                " WHERE telegram_id = ?",
                (self.referral_wheel_spins * len(rows), referrer_id),
            )
        return len(rows)

    def _release_bonus_for_friend(self, conn, friend_id: int) -> bool:
        """صرف مكافأة صديق موثّق بعد إلغاء اشتباهه إن كان الداعي سليمًا."""
        friend = conn.execute(
            "SELECT referred_by, referral_bonus_paid, verified_wallet,"
            " is_flagged, is_banned FROM users WHERE telegram_id = ?",
            (friend_id,),
        ).fetchone()
        if (
            friend is None or not friend["referred_by"]
            or friend["referral_bonus_paid"] or not friend["verified_wallet"]
            or friend["is_flagged"] or friend["is_banned"]
        ):
            return False
        referrer = conn.execute(
            "SELECT is_flagged, is_banned FROM users WHERE telegram_id = ?",
            (friend["referred_by"],),
        ).fetchone()
        if referrer is None or referrer["is_flagged"] or referrer["is_banned"]:
            return False
        conn.execute(
            "UPDATE users SET referral_bonus_paid = 1 WHERE telegram_id = ?",
            (friend_id,),
        )
        conn.execute(
            "UPDATE users SET wheel_spins = wheel_spins + ?"
            " WHERE telegram_id = ?",
            (self.referral_wheel_spins, friend["referred_by"]),
        )
        return True

    def scan_fake_referrals(self, now: float | None = None) -> dict:
        """فحص شامل بطلب الإدارة: رشق إحالات + محفظة موحدة مكررة.

        يعلّم المشتبهين فقط (لا حظر تلقائي أبدًا)، فتتجمّد مكافآت
        إحالتهم ويُمنع سحبهم حتى مراجعة الإدارة. حسابات الإدارة
        المحمية والمحظورون أصلًا لا يُعلَّمون من جديد.
        """
        now = time.time() if now is None else now
        newly: list[dict] = []
        with self._tx() as conn:
            referrers = conn.execute(
                "SELECT DISTINCT referred_by AS rid FROM users"
                " WHERE referred_by IS NOT NULL"
            ).fetchall()
            for r in referrers:
                rid = int(r["rid"])
                if self._detect_referral_burst(conn, rid, now):
                    row = conn.execute(
                        "SELECT flag_reason FROM users WHERE telegram_id = ?",
                        (rid,),
                    ).fetchone()
                    newly.append({
                        "telegram_id": rid, "id": rid,
                        "reason": row["flag_reason"] if row else "",
                    })
            # محفظة موحدة مربوطة بأكثر من حساب (بيانات قديمة)
            wallets: dict[str, list[int]] = {}
            for r in conn.execute(
                "SELECT telegram_id, verified_wallet, referred_by,"
                " is_banned, is_flagged FROM users"
                " WHERE verified_wallet IS NOT NULL"
            ).fetchall():
                key = normalize_ton_address(r["verified_wallet"]) or r["verified_wallet"]
                wallets.setdefault(key, []).append(r)
            for rows in wallets.values():
                if len(rows) < 2:
                    continue
                for r in rows:
                    tid = int(r["telegram_id"])
                    if (
                        tid in self.protected_ids
                        or r["is_banned"] or r["is_flagged"]
                    ):
                        continue
                    reason = "محفظة موثّقة مربوطة بأكثر من حساب"
                    self._flag_user(conn, tid, reason, now)
                    newly.append({"telegram_id": tid, "id": tid, "reason": reason})
                    if r["referred_by"] and int(r["referred_by"]) not in self.protected_ids:
                        self._flag_user(
                            conn, int(r["referred_by"]),
                            "صديق مدعو: " + reason, now,
                        )
        stats = self.admin_stats(now=now)
        return {
            "newly_flagged": newly,
            "newly_flagged_count": len(newly),
            "flagged_users": stats["flagged_users"],
            "banned_users": stats["banned_users"],
            "held_referral_bonuses": stats["held_referral_bonuses"],
            "frozen_spins": stats["frozen_spins"],
            "unverified_referrals": stats["unverified_referrals"],
        }

    def set_banned(
        self, telegram_id: int, banned: bool, now: float | None = None
    ) -> tuple[bool, str]:
        """حظر/فك حظر مستخدم بقرار الإدارة."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT telegram_id FROM users WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
            if row is None:
                return False, "no_user"
            conn.execute(
                "UPDATE users SET is_banned = ?, banned_at = ?"
                " WHERE telegram_id = ?",
                (1 if banned else 0, now if banned else None, telegram_id),
            )
            if not banned:
                # فك الحظر يلغي الاشتباه أيضًا ويصرف المكافآت المحجوزة
                conn.execute(
                    "UPDATE users SET is_flagged = 0, flag_reason = NULL,"
                    " flagged_at = NULL WHERE telegram_id = ?",
                    (telegram_id,),
                )
                self._release_held_referral_bonuses(conn, telegram_id)
                self._release_bonus_for_friend(conn, telegram_id)
            return True, "banned" if banned else "unbanned"

    def set_flagged(
        self, telegram_id: int, flagged: bool, reason: str = "",
        now: float | None = None,
    ) -> tuple[bool, str]:
        """تعليم/إلغاء اشتباه بقرار الإدارة؛ الإلغاء يصرف المحجوز."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT telegram_id FROM users WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
            if row is None:
                return False, "no_user"
            if flagged:
                conn.execute(
                    "UPDATE users SET is_flagged = 1, flag_reason = ?,"
                    " flagged_at = ? WHERE telegram_id = ?",
                    (reason or "اشتباه يدوي من الإدارة", now, telegram_id),
                )
                return True, "flagged"
            conn.execute(
                "UPDATE users SET is_flagged = 0, flag_reason = NULL,"
                " flagged_at = NULL WHERE telegram_id = ?",
                (telegram_id,),
            )
            self._release_held_referral_bonuses(conn, telegram_id)
            self._release_bonus_for_friend(conn, telegram_id)
            return True, "unflagged"

    def _list_admin_users(self, where: str, order: str, limit: int | None,
                          now: float | None = None,
                          where_params: tuple = ()) -> list[dict]:
        now = time.time() if now is None else now
        limit_sql = " LIMIT ?" if limit is not None else ""
        params: tuple = (self._day_key(now), self._day_key(now), now - 24 * 3600.0) + tuple(where_params) + (
            (limit,) if limit is not None else ()
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT u.telegram_id, u.username, u.first_name, u.balance,
                       u.level, u.verified_wallet, u.referred_by,
                       u.is_banned, u.is_flagged, u.flag_reason, u.created_at,
                       (SELECT COUNT(*) FROM users r
                        WHERE r.referred_by = u.telegram_id) AS referrals,
                       (SELECT COUNT(*) FROM users r
                        WHERE r.referred_by = u.telegram_id
                          AND r.verified_wallet IS NOT NULL)
                           AS verified_referrals,
                       COALESCE((SELECT a."count" FROM ad_views a
                                 WHERE a.telegram_id = u.telegram_id
                                   AND a."day" = ?), 0) AS ads_today,
                       COALESCE((SELECT SUM(a."count") FROM ad_views a
                                 WHERE a.telegram_id = u.telegram_id), 0)
                           AS ads_total,
                       COALESCE((SELECT s."count" FROM ad_views_by_source s
                                 WHERE s.telegram_id = u.telegram_id
                                   AND s."day" = ? AND s.source = 'tads'), 0)
                           AS tads_today,
                       COALESCE((SELECT SUM(s."count") FROM ad_views_by_source s
                                 WHERE s.telegram_id = u.telegram_id
                                   AND s.source = 'tads'), 0)
                           AS tads_total,
                       (SELECT COUNT(*) FROM users r
                        WHERE r.referred_by = u.telegram_id
                          AND r.verified_wallet IS NULL)
                           AS unverified_referrals,
                       (SELECT COUNT(*) FROM users r
                        WHERE r.referred_by = u.telegram_id
                          AND r.verified_wallet IS NULL
                          AND r.created_at > ?)
                           AS unverified_referrals_24h,
                       (SELECT COUNT(*) FROM users r
                        WHERE r.referred_by = u.telegram_id
                          AND r.verified_wallet IS NOT NULL
                          AND r.referral_bonus_paid = 0
                          AND (u.is_flagged = 1 OR u.is_banned = 1
                               OR r.is_flagged = 1 OR r.is_banned = 1))
                           AS held_referral_bonuses
                FROM users u
                {where}
                ORDER BY {order}
                {limit_sql}
                """,
                params,
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["verified"] = bool(d.pop("verified_wallet"))
            d["is_banned"] = bool(d["is_banned"])
            d["is_flagged"] = bool(d["is_flagged"])
            d["ads_today"] = int(d.get("ads_today") or 0)
            d["ads_total"] = int(d.get("ads_total") or 0)
            d["tads_today"] = int(d.get("tads_today") or 0)
            d["tads_total"] = int(d.get("tads_total") or 0)
            d["adsgram_today"] = max(0, d["ads_today"] - d["tads_today"])
            d["adsgram_total"] = max(0, d["ads_total"] - d["tads_total"])
            d["id"] = d["telegram_id"]
            d["unverified_referrals"] = int(d.get("unverified_referrals") or 0)
            d["unverified_referrals_24h"] = int(
                d.get("unverified_referrals_24h") or 0
            )
            d["held_referral_bonuses"] = int(d.get("held_referral_bonuses") or 0)
            d["frozen_spins"] = (
                d["held_referral_bonuses"] * self.referral_wheel_spins
            )
            # درجة خطورة تقريبية لترتيب مراجعة الإدارة فقط
            if d["is_banned"]:
                risk = 100
            elif d["is_flagged"]:
                reason = d.get("flag_reason") or ""
                risk = 90 if "محفظة" in reason or "معاملة" in reason else 70
                risk = min(99, risk + min(20, d["unverified_referrals_24h"]))
            else:
                risk = min(40, d["unverified_referrals_24h"] * 2)
            d["risk_score"] = int(risk)
            d["risk_level"] = (
                "high" if risk >= 70 else "medium" if risk >= 30 else "low"
            )
            d["status"] = (
                "banned" if d["is_banned"]
                else "flagged" if d["is_flagged"] else "normal"
            )
            result.append(d)
        return result

    def list_flagged_users(self, now: float | None = None) -> list[dict]:
        """المشتبهون فقط لمراجعة الإدارة (المحظورون في قائمة مستقلة)."""
        return self._list_admin_users(
            "WHERE u.is_flagged = 1 AND u.is_banned = 0",
            "u.flagged_at DESC", None, now=now,
        )

    def list_banned_users(self, now: float | None = None) -> list[dict]:
        """المحظورون فقط، في خانة مستقلة عن المستخدمين والمشتبهين."""
        return self._list_admin_users(
            "WHERE u.is_banned = 1",
            "u.banned_at DESC, u.telegram_id DESC", None, now=now,
        )

    def list_clean_users(self, now: float | None = None) -> list[dict]:
        """الحسابات السليمة: غير محظورة وبلا اشتباه."""
        return self._list_admin_users(
            "WHERE u.is_banned = 0 AND u.is_flagged = 0",
            "u.created_at DESC, u.telegram_id DESC", None, now=now,
        )

    def list_verified_users(self, now: float | None = None) -> list[dict]:
        """الحسابات الموثّقة المحفظة فقط."""
        return self._list_admin_users(
            "WHERE u.verified_wallet IS NOT NULL",
            "u.created_at DESC, u.telegram_id DESC", None, now=now,
        )

    def list_users(self, limit: int = 200, now: float | None = None) -> list[dict]:
        """أحدث المستخدمين لمراجعة الإدارة (اسم/معرّف وحالة وإحالات وإعلانات)."""
        limit = max(1, min(int(limit), 200))
        return self._list_admin_users(
            "", "u.created_at DESC, u.telegram_id DESC", limit, now=now,
        )

    def get_admin_user(self, telegram_id: int,
                       now: float | None = None) -> dict | None:
        """بطاقة مستخدم واحد للإدارة بالـID، بنفس حقول قوائم الإدارة.

        None إن لم يوجد مستخدم بهذا المعرّف. لا ينشئ مستخدمًا جديدًا.
        """
        rows = self._list_admin_users(
            "WHERE u.telegram_id = ?", "u.telegram_id", 1, now=now,
            where_params=(int(telegram_id),),
        )
        return rows[0] if rows else None

    # ---------- mining ----------

    def start_session(
        self, telegram_id: int, now: float | None = None
    ) -> tuple[bool, str, UserState]:
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        result: tuple[bool, str] | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                result = (False, "banned")
            elif row["session_ends_at"] is not None:
                result = (False, "already_mining" if now < row["session_ends_at"] else "claim_first")
            else:
                # Snapshot the reward so a mid-session upgrade cannot
                # inflate the session that is already running.
                conn.execute(
                    "UPDATE users SET session_started_at = ?, session_ends_at = ?,"
                    " session_reward = ? WHERE telegram_id = ?",
                    (now, now + self.session_seconds,
                     self.reward_for_level(row["level"]), telegram_id),
                )
                result = (True, "started")
        return result[0], result[1], self.get_user(telegram_id)

    def claim(
        self, telegram_id: int, now: float | None = None
    ) -> tuple[bool, str, UserState]:
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        result: tuple[bool, str] | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                result = (False, "banned")
            elif row["session_ends_at"] is None:
                result = (False, "no_session")
            elif now < row["session_ends_at"]:
                result = (False, "not_ready")
            else:
                conn.execute(
                    "UPDATE users SET balance = balance + ?,"
                    " session_started_at = NULL, session_ends_at = NULL,"
                    " session_reward = NULL, total_claims = total_claims + 1"
                    " WHERE telegram_id = ?",
                    (row["session_reward"] or 0, telegram_id),
                )
                result = (True, "claimed")
        return result[0], result[1], self.get_user(telegram_id)

    @staticmethod
    def seconds_left(state: UserState, now: float | None = None) -> float | None:
        if state.session_ends_at is None:
            return None
        now = time.time() if now is None else now
        return max(0.0, state.session_ends_at - now)

    # ---------- daily login & wheel ----------

    def daily_login(
        self, telegram_id: int, now: float | None = None
    ) -> tuple[bool, str, UserState]:
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        result: tuple[bool, str] | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                result = (False, "banned")
            elif row["last_daily_at"] is not None and now - row["last_daily_at"] < 86400:
                result = (False, "too_soon")
            else:
                # Streak: +0.1 coin each consecutive day (day 1 = 0.1, day 2 = 0.2, ...).
                streak = row["daily_streak"] if "daily_streak" in row.keys() else 0
                if row["last_daily_at"] is not None and now - row["last_daily_at"] < 2 * 86400:
                    streak += 1
                else:
                    streak = 1
                reward = self.daily_login_reward * streak
                conn.execute(
                    "UPDATE users SET balance = balance + ?, last_daily_at = ?,"
                    " daily_streak = ? WHERE telegram_id = ?",
                    (reward, now, streak, telegram_id),
                )
                result = (True, "claimed")
        return result[0], result[1], self.get_user(telegram_id)

    def spin_wheel(
        self, telegram_id: int, now: float | None = None,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, float, UserState]:
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        rng = rng or random.Random()
        result: tuple[bool, str, float] | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            daily_ready = (
                row["last_wheel_at"] is None
                or now - row["last_wheel_at"] >= self.wheel_cooldown_seconds
            )
            if self._row_banned(row):
                result = (False, "banned", 0.0)
            elif not daily_ready and not row["wheel_spins"]:
                result = (False, "too_soon", 0.0)
            else:
                prize = float(rng.choices(self.wheel_prizes, weights=self.wheel_weights)[0])
                if daily_ready:
                    conn.execute(
                        "UPDATE users SET balance = balance + ?, last_wheel_at = ?"
                        " WHERE telegram_id = ?",
                        (prize, now, telegram_id),
                    )
                    result = (True, "won", prize)
                else:
                    # Extra spin earned from a verified referral.
                    conn.execute(
                        "UPDATE users SET balance = balance + ?,"
                        " wheel_spins = wheel_spins - 1 WHERE telegram_id = ?",
                        (prize, telegram_id),
                    )
                    result = (True, "won_extra", prize)
        return result[0], result[1], result[2], self.get_user(telegram_id)

    # ---------- ads (unlimited, 0.05 NIC each, spin every 5) ----------

    @staticmethod
    def _day_key(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    def ads_watched_today(self, telegram_id: int, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                'SELECT "count" FROM ad_views WHERE telegram_id = ? AND "day" = ?',
                (telegram_id, self._day_key(now)),
            ).fetchone()
        return int(row["count"]) if row else 0

    def ads_watched_total(self, telegram_id: int) -> int:
        """مجموع الإعلانات المشاهدة تاريخيًا (تقدّم لفّة كل 5 إعلانات)."""
        with self._connect() as conn:
            row = conn.execute(
                'SELECT COALESCE(SUM("count"), 0) AS total FROM ad_views'
                ' WHERE telegram_id = ?',
                (telegram_id,),
            ).fetchone()
        return int(row["total"]) if row else 0

    def ads_until_next_spin(self, telegram_id: int) -> int:
        total = self.ads_watched_total(telegram_id)
        return self.ad_spin_every - (total % self.ad_spin_every)

    def watch_ad(
        self, telegram_id: int, now: float | None = None,
        source: str = "adsgram", network_fingerprint: str | None = None,
    ) -> tuple[bool, str, int, UserState]:
        """Credit 0.05 coin for an ad view; ads are unlimited.

        Every ``ad_spin_every`` cumulative ad views also grants one extra
        wheel spin (code ``credited_spin``), on top of the 0.05 reward.
        Returns (ok, code, ads_watched_today, state). Verifying that the
        ad was really watched needs an ad network (e.g. Adsgram) callback;
        this records the claim. There is no daily cap.
        """
        now = time.time() if now is None else now
        source = source if source in ("adsgram", "tads", "onclicka", "gigapub") else "adsgram"
        self.ensure_user(telegram_id, now=now)
        result: tuple[bool, str, int] | None = None
        with self._tx() as conn:
            user_row = conn.execute(
                "SELECT is_banned, verified_at, network_fingerprint,"
                " competition_channel_joined_at"
                " FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            row = conn.execute(
                'SELECT "count" FROM ad_views WHERE telegram_id = ? AND "day" = ?',
                (telegram_id, self._day_key(now)),
            ).fetchone()
            watched = int(row["count"]) if row else 0
            total_row = conn.execute(
                'SELECT COALESCE(SUM("count"), 0) AS total FROM ad_views'
                ' WHERE telegram_id = ?',
                (telegram_id,),
            ).fetchone()
            watched_total = int(total_row["total"]) if total_row else 0
            if user_row is not None and self._row_banned(user_row):
                result = (False, "banned", watched)
            else:
                conn.execute(
                    'INSERT INTO ad_views (telegram_id, "day", "count") VALUES (?, ?, 1)'
                    ' ON CONFLICT(telegram_id, "day") DO UPDATE SET "count" = ad_views."count" + 1',
                    (telegram_id, self._day_key(now)),
                )
                conn.execute(
                    'INSERT INTO ad_views_by_source'
                    ' (telegram_id, "day", source, "count") VALUES (?, ?, ?, 1)'
                    ' ON CONFLICT(telegram_id, "day", source)'
                    ' DO UPDATE SET "count" = ad_views_by_source."count" + 1',
                    (telegram_id, self._day_key(now), source),
                )
                spin_awarded = (watched_total + 1) % self.ad_spin_every == 0
                fingerprint = network_fingerprint or (
                    user_row["network_fingerprint"] if user_row else None
                )
                in_competition = (
                    COMPETITION_START_AT <= now < COMPETITION_END_AT
                )
                verified_in_competition = bool(
                    user_row is not None
                    and user_row["verified_at"] is not None
                    and COMPETITION_START_AT
                    <= float(user_row["verified_at"]) < COMPETITION_END_AT
                )
                channel_in_competition = bool(
                    user_row is not None
                    and user_row["competition_channel_joined_at"] is not None
                    and COMPETITION_START_AT
                    <= float(user_row["competition_channel_joined_at"])
                    < COMPETITION_END_AT
                )
                conn.execute(
                    "UPDATE users SET balance = balance + ?,"
                    " wheel_spins = wheel_spins + ?,"
                    " first_ad_at = COALESCE(first_ad_at, ?),"
                    " competition_first_ad_at = CASE"
                    " WHEN competition_first_ad_at IS NULL AND ? = 1"
                    " THEN ? ELSE competition_first_ad_at END,"
                    " network_fingerprint = COALESCE(?, network_fingerprint),"
                    " network_seen_at = CASE WHEN ? IS NOT NULL"
                    " THEN ? ELSE network_seen_at END,"
                    " competition_network_fingerprint = CASE"
                    " WHEN competition_network_fingerprint IS NULL"
                    " AND ? = 1 AND ? = 1 AND ? = 1 THEN ?"
                    " ELSE competition_network_fingerprint END"
                    " WHERE telegram_id = ?",
                    (
                        self.ad_reward, 1 if spin_awarded else 0,
                        now, 1 if in_competition else 0, now,
                        fingerprint, fingerprint, now,
                        1 if in_competition else 0,
                        1 if verified_in_competition else 0,
                        1 if channel_in_competition else 0,
                        fingerprint, telegram_id,
                    ),
                )
                result = (
                    True,
                    "credited_spin" if spin_awarded else "credited",
                    watched + 1,
                )
        return result[0], result[1], result[2], self.get_user(telegram_id)

    # ---------- ad tasks ----------

    def ensure_default_tasks(
        self, channel_url: str = DEFAULT_CHANNEL_URL
    ) -> None:
        # رابط فارغ (غياب CHANNEL_URL) يعني الافتراضي، لا مهمة بلا رابط:
        # هكذا تُصلَح أيضًا مهمة قديمة أُنشئت برابط فارغ.
        channel_url = (channel_url or "").strip() or DEFAULT_CHANNEL_URL
        with self._tx() as conn:
            exists = conn.execute(
                "SELECT id FROM tasks WHERE title = ?", ("انضم إلى القناة",)
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO tasks (title, url, reward) VALUES (?, ?, ?)",
                    ("انضم إلى القناة", channel_url, self.channel_task_reward),
                )
            else:
                # تحديث المكافأة والرابط إن تغيّرا (مثل تخفيف الاقتصاد)،
                # بما فيه إصلاح رابط فارغ من إنشاء قديم بلا CHANNEL_URL
                conn.execute(
                    "UPDATE tasks SET url = ?, reward = ? WHERE title = ?",
                    (channel_url, self.channel_task_reward, "انضم إلى القناة"),
                )

    def add_task(self, title: str, url: str, reward: float) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (title, url, reward) VALUES (?, ?, ?)",
                (title, url, reward),
            )
            return int(cur.lastrowid)

    def list_tasks(self, telegram_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.id, t.title, t.url, t.reward,
                       (ut.task_id IS NOT NULL) AS done
                FROM tasks t
                LEFT JOIN user_tasks ut
                  ON ut.task_id = t.id AND ut.telegram_id = ?
                WHERE t.active = 1 ORDER BY t.id
                """,
                (telegram_id,),
            ).fetchall()
        return self._task_dicts(rows)

    def complete_task(
        self, telegram_id: int, task_id: int, now: float | None = None
    ) -> tuple[bool, str, UserState]:
        """إكمال مهمة ومنح مكافأتها مرة واحدة، بمعاملة واحدة.

        الحماية كما هي: الحظر يُفحص، والمهمة يجب أن تكون فعالة،
        وقيد (telegram_id, task_id) مع INSERT OR IGNORE يمنع منح
        المكافأة مرتين حتى عند ضغطين متزامنين داخل المعاملة
        المسلسلة. الجديد فقط تقليل الرحلات: لا ensure_user منفصل
        قبلها ولا get_user بعدها.
        """
        now = time.time() if now is None else now
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (telegram_id, created_at)"
                " VALUES (?, ?)",
                (telegram_id, now),
            )
            row = conn.execute(
                """
                SELECT u.*, t.id AS task_pk, t.title AS task_title,
                       t.url AS task_url, t.reward AS task_reward
                FROM users u
                LEFT JOIN tasks t ON t.id = ? AND t.active = 1
                WHERE u.telegram_id = ?
                """,
                (task_id, telegram_id),
            ).fetchone()
            state = self._state(row)
            if self._row_banned(row):
                result = (False, "banned")
            elif row["task_pk"] is None:
                result = (False, "no_task")
            else:
                if row["task_title"] == "انضم إلى القناة" and not (
                    row["task_url"] or ""
                ).strip():
                    # مهمة قديمة برابط فارغ: تُصلَح للافتراضي وتُمنح المكافأة
                    conn.execute(
                        "UPDATE tasks SET url = ? WHERE id = ?",
                        (DEFAULT_CHANNEL_URL, task_id),
                    )
                cur = conn.execute(
                    "INSERT OR IGNORE INTO user_tasks"
                    " (telegram_id, task_id, completed_at) VALUES (?, ?, ?)",
                    (telegram_id, task_id, now),
                )
                if row["task_title"] == "انضم إلى القناة" and (
                    COMPETITION_START_AT <= now < COMPETITION_END_AT
                ):
                    # شرط المسابقة الثالث: ختم وقت إكمال مهمة القناة
                    # داخل الفترة، حتى لو أُكملت قبلها (يُختم عند
                    # المطالبة بها داخل الفترة). لا تحقق حقيقي من
                    # عضوية القناة؛ مهمة القناة نفسها بلا فحص عضوية.
                    comp_ad = (
                        row["competition_first_ad_at"]
                        if "competition_first_ad_at" in row.keys() else None
                    )
                    freeze = bool(
                        row["verified_at"] is not None
                        and COMPETITION_START_AT
                        <= float(row["verified_at"]) < COMPETITION_END_AT
                        and comp_ad is not None
                        and COMPETITION_START_AT
                        <= float(comp_ad) < COMPETITION_END_AT
                    )
                    conn.execute(
                        "UPDATE users SET"
                        " competition_channel_joined_at = COALESCE("
                        "competition_channel_joined_at, ?),"
                        " competition_network_fingerprint = CASE"
                        " WHEN competition_network_fingerprint IS NULL"
                        " AND ? = 1 THEN network_fingerprint"
                        " ELSE competition_network_fingerprint END"
                        " WHERE telegram_id = ?",
                        (now, 1 if freeze else 0, telegram_id),
                    )
                if cur.rowcount == 0:
                    result = (False, "already_done")
                else:
                    conn.execute(
                        "UPDATE users SET balance = balance + ?"
                        " WHERE telegram_id = ?",
                        (row["task_reward"], telegram_id),
                    )
                    state = replace(
                        state, balance=state.balance + row["task_reward"]
                    )
                    result = (True, "claimed")
        return (
            result[0],
            result[1],
            self._apply_session_reward_fix(state),
        )

    # ---------- payments (verification & level upgrades) ----------

    @staticmethod
    def _wallet_used_by_other(conn, wallet: str, telegram_id: int) -> bool:
        """هل المحفظة مربوطة بحساب آخر؟ المقارنة بالصيغة الموحدة."""
        target = normalize_ton_address(wallet) or wallet
        rows = conn.execute(
            "SELECT verified_wallet FROM users"
            " WHERE verified_wallet IS NOT NULL AND telegram_id != ?",
            (telegram_id,),
        ).fetchall()
        return any(
            (normalize_ton_address(r["verified_wallet"]) or r["verified_wallet"]) == target
            for r in rows
        )

    def _flag_duplicate(self, conn, user, reason: str, now: float) -> None:
        self._flag_user(conn, user["telegram_id"], reason, now)
        if user["referred_by"]:
            self._flag_user(
                conn, user["referred_by"],
                "صديق مدعو: " + reason, now,
            )

    def _apply_verification(self, conn, user, wallet: str, now: float) -> None:
        """توثيق + مكافأة 1 NIC مرة واحدة + لفتا عجلة للداعي.

        تُحجز مكافأة الإحالة (لا تُصرف ولا تُلغى) إذا كان الداعي
        محظورًا/مشتبهًا أصلًا حتى تراجع الإدارة؛ إلغاء الاشتباه يصرفها.
        الإحالات مفتوحة بلا حد عددي.
        """
        competition_ad = (
            user["competition_first_ad_at"]
            if "competition_first_ad_at" in user.keys() else None
        )
        competition_channel = (
            user["competition_channel_joined_at"]
            if "competition_channel_joined_at" in user.keys() else None
        )
        freeze_network = bool(
            COMPETITION_START_AT <= now < COMPETITION_END_AT
            and competition_ad is not None
            and COMPETITION_START_AT <= float(competition_ad) < COMPETITION_END_AT
            and competition_channel is not None
            and COMPETITION_START_AT
            <= float(competition_channel) < COMPETITION_END_AT
        )
        conn.execute(
            "UPDATE users SET verified_wallet = ?, verified_at = ?,"
            " balance = balance + ?,"
            " competition_network_fingerprint = CASE"
            " WHEN competition_network_fingerprint IS NULL AND ? = 1"
            " THEN network_fingerprint"
            " ELSE competition_network_fingerprint END"
            " WHERE telegram_id = ?",
            (
                wallet, now, self.verification_reward,
                1 if freeze_network else 0, user["telegram_id"],
            ),
        )
        if user["referred_by"] and not user["referral_bonus_paid"]:
            referrer = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?",
                (user["referred_by"],),
            ).fetchone()
            friend_flagged = bool(
                "is_flagged" in user.keys() and user["is_flagged"]
            )
            hold = friend_flagged or bool(
                referrer is not None and (
                    self._row_banned(referrer)
                    or ("is_flagged" in referrer.keys() and referrer["is_flagged"])
                )
            )
            if not hold:
                conn.execute(
                    "UPDATE users SET wheel_spins = wheel_spins + ?"
                    " WHERE telegram_id = ?",
                    (self.referral_wheel_spins, user["referred_by"]),
                )
                conn.execute(
                    "UPDATE users SET referral_bonus_paid = 1"
                    " WHERE telegram_id = ?",
                    (user["telegram_id"],),
                )

    def reject_wallet_reuse(
        self, telegram_id: int, wallet: str, now: float | None = None
    ) -> bool:
        """True إن كانت المحفظة مربوطة بحساب آخر (مع تعليم الاشتباه)."""
        now = time.time() if now is None else now
        wallet = normalize_ton_address(wallet) or wallet.strip()
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if row["verified_wallet"]:
                return False
            if not self._wallet_used_by_other(conn, wallet, telegram_id):
                return False
            self._flag_duplicate(
                conn, row, "حاول توثيق محفظة مربوطة بحساب آخر", now)
            return True

    def manual_verify_user(
        self, telegram_id: int, now: float | None = None
    ) -> tuple[bool, str]:
        """توثيق يدوي من الإدارة بلا دفعة، مرة واحدة فقط.

        نفس آثار التوثيق العادي عبر _apply_verification: مكافأة
        1 NIC مرة واحدة ولفتا الداعي مع احترام التجميد. المحفظة
        تُحفظ بصيغة manual:<id> الفريدة لتمييز التوثيق اليدوي عن
        توثيق محفظة حقيقية؛ كبسة ثانية ترجع already_verified
        بلا أي مكافأة ثانية.
        """
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if row is None:
                return False, "no_user"
            if self._row_banned(row):
                return False, "banned"
            if row["verified_wallet"]:
                return False, "already_verified"
            self._apply_verification(
                conn, row, f"manual:{telegram_id}", now)
            return True, "verified"

    def claim_verify_request_alert(
        self, telegram_id: int, now: float | None = None,
        cooldown_seconds: float = 6 * 3600,
    ) -> bool:
        """حجز ذري لإشعار طلب توثيق: مرة كل 6 ساعات لكل مستخدم.

        True فقط لمستخدم موجود غير موثّق وغير محظور مرّت التهدئة
        على آخر إشعار عنه (أو لم يُنبَّه عنه قط)؛ ويُختم وقت
        الإشعار في نفس المعاملة حتى لا يتكرر عند الكبس المتكرر.
        """
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if row is None or row["verified_wallet"] or self._row_banned(row):
                return False
            last = (
                row["verify_request_alerted_at"]
                if "verify_request_alerted_at" in row.keys() else None
            )
            if last is not None and now - float(last) < cooldown_seconds:
                return False
            conn.execute(
                "UPDATE users SET verify_request_alerted_at = ?"
                " WHERE telegram_id = ?",
                (now, telegram_id),
            )
            return True

    def auto_verify_wallet(
        self, telegram_id: int, wallet: str, payment_key: str,
        now: float | None = None,
    ) -> tuple[bool, str, int | None]:
        """تطبيق توثيق تحقق الخادم منه على الشبكة، ذريًا.

        payment_key هو هاش رسالة TON الموحد (نفسه عند المرسل والمستلم)
        فيمنع إعادة استخدام الدفعة نفسها بأي صيغة هاش. المحفظة تُحفظ
        بصيغتها الخام الموحدة. المحفظة/الدفعة المكررة تعلّم الحساب
        وداعيه كمشتبهين ولا تمنح أي مكافأة.
        """
        now = time.time() if now is None else now
        wallet = normalize_ton_address(wallet) or wallet.strip()
        payment_key = normalize_ton_hash(payment_key) or payment_key.strip()
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                return False, "banned", None
            if row["verified_wallet"]:
                return False, "already_verified", None
            if self._wallet_used_by_other(conn, wallet, telegram_id):
                self._flag_duplicate(
                    conn, row, "حاول توثيق محفظة مربوطة بحساب آخر", now)
                return False, "wallet_used", None
            existing = conn.execute(
                "SELECT tx_hash FROM payments WHERE purpose = 'verify'"
            ).fetchall()
            if any(
                (normalize_ton_hash(r["tx_hash"]) or r["tx_hash"]) == payment_key
                for r in existing
            ):
                self._flag_duplicate(
                    conn, row, "حاول استخدام دفعة توثيق مستخدمة من قبل", now)
                return False, "tx_used", None
            try:
                cur = conn.execute(
                    "INSERT INTO payments"
                    " (telegram_id, purpose, amount_ton, wallet, tx_hash,"
                    "  status, created_at, decided_at)"
                    " VALUES (?, 'verify', ?, ?, ?, 'approved', ?, ?)",
                    (telegram_id, self.verification_ton, wallet,
                     payment_key, now, now),
                )
            except INTEGRITY_ERRORS:
                referred_by = row["referred_by"]
                conn.rollback()
                with self._tx() as flag_conn:
                    self._flag_user(
                        flag_conn, telegram_id,
                        "حاول استخدام دفعة توثيق مستخدمة من قبل", now)
                    if referred_by:
                        self._flag_user(
                            flag_conn, referred_by,
                            "صديق مدعو حاول استخدام دفعة توثيق مكررة", now)
                return False, "tx_used", None
            self._apply_verification(conn, row, wallet, now)
            return True, "verified", int(cur.lastrowid)

    def payment_key_used(self, payment_key: str) -> bool:
        """هل هاش رسالة TON مستخدم أصلًا لأي دفعة (توثيق/مستوى)؟"""
        key = normalize_ton_hash(payment_key)
        if not key:
            return False
        with self._connect() as conn:
            rows = conn.execute("SELECT tx_hash FROM payments").fetchall()
        return any(
            (normalize_ton_hash(r["tx_hash"]) or r["tx_hash"]) == key
            for r in rows
        )

    def auto_upgrade_with_ton(
        self, telegram_id: int, payment_key: str, expected_level: int,
        target_level: int | None = None, now: float | None = None,
    ) -> tuple[bool, str, int | None]:
        """ترقية مستوى بدفعة TON تحقق الخادم منها على الشبكة، ذريًا.

        للمستخدم الموثّق فقط، وبشرط أن يكون مستواه الحالي هو نفسه
        expected_level الذي دُفع عنه (حتى لا تُحتسب دفعة مستوى قديم
        لترقية أغلى). payment_key هاش رسالة TON الموحد؛ تُرفض إعادة
        استخدامه لأي غرض (توثيق أو مستوى) مهما كانت صيغة الهاش.
        """
        now = time.time() if now is None else now
        payment_key = normalize_ton_hash(payment_key) or payment_key.strip()
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                return False, "banned", None
            if not row["verified_wallet"]:
                return False, "not_verified", None
            if row["level"] >= self.max_level:
                return False, "max_level", None
            if row["level"] != expected_level:
                return False, "level_changed", None
            target = expected_level + 1 if target_level is None else target_level
            price = self.ton_price_to_level(row["level"], target)
            if price is None:
                return False, "invalid_target", None
            existing = conn.execute("SELECT tx_hash FROM payments").fetchall()
            if any(
                (normalize_ton_hash(r["tx_hash"]) or r["tx_hash"]) == payment_key
                for r in existing
            ):
                return False, "tx_used", None
            try:
                cur = conn.execute(
                    "INSERT INTO payments"
                    " (telegram_id, purpose, amount_ton, wallet, tx_hash,"
                    "  status, created_at, decided_at)"
                    " VALUES (?, 'level', ?, ?, ?, 'approved', ?, ?)",
                    (telegram_id, price, row["verified_wallet"],
                     payment_key, now, now),
                )
            except INTEGRITY_ERRORS:
                conn.rollback()
                return False, "tx_used", None
            conn.execute(
                "UPDATE users SET level = ? WHERE telegram_id = ?",
                (target, telegram_id),
            )
            return True, "upgraded", int(cur.lastrowid)

    def submit_verification(
        self, telegram_id: int, wallet: str, tx_hash: str,
        now: float | None = None,
    ) -> tuple[bool, str, int | None]:
        now = time.time() if now is None else now
        wallet = normalize_ton_address(wallet) or wallet.strip()
        tx_hash = tx_hash.strip()
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                return False, "banned", None
            if row["verified_wallet"]:
                return False, "already_verified", None
            if self._wallet_used_by_other(conn, wallet, telegram_id):
                # محفظة واحدة لحسابين: إشارة قوية على إحالة وهمية.
                # نعلّم الحساب الجديد وداعيه كمشتبهين لمراجعة الإدارة،
                # ولا تُمنح أي مكافأة إحالة (التوثيق مرفوض أصلًا).
                reason = "حاول توثيق محفظة مربوطة بحساب آخر"
                self._flag_user(conn, telegram_id, reason, now)
                if row["referred_by"]:
                    self._flag_user(
                        conn, row["referred_by"],
                        "صديق مدعو حاول توثيق محفظة مربوطة بحساب آخر", now,
                    )
                return False, "wallet_used", None
            try:
                cur = conn.execute(
                    "INSERT INTO payments"
                    " (telegram_id, purpose, amount_ton, wallet, tx_hash, created_at)"
                    " VALUES (?, 'verify', ?, ?, ?, ?)",
                    (telegram_id, self.verification_ton, wallet, tx_hash, now),
                )
            except INTEGRITY_ERRORS:
                # إعادة استخدام رقم معاملة: إشارة قوية، تعليم فقط.
                # التعليم بمعاملة منفصلة لأن خطأ القيود يجهض معاملة
                # PostgreSQL الحالية.
                referred_by = row["referred_by"]
                conn.rollback()
                with self._tx() as flag_conn:
                    self._flag_user(
                        flag_conn, telegram_id,
                        "حاول استخدام رقم معاملة مستخدم من قبل", now,
                    )
                    if referred_by:
                        self._flag_user(
                            flag_conn, referred_by,
                            "صديق مدعو حاول استخدام رقم معاملة مكرر", now,
                        )
                return False, "tx_used", None
            return True, "pending", int(cur.lastrowid)

    def submit_level_purchase(
        self, telegram_id: int, tx_hash: str,
        target_level: int | None = None, now: float | None = None,
    ) -> tuple[bool, str, int | None]:
        now = time.time() if now is None else now
        tx_hash = tx_hash.strip()
        self.ensure_user(telegram_id, now=now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                return False, "banned", None
            if not row["verified_wallet"]:
                return False, "not_verified", None
            if row["level"] >= self.max_level:
                return False, "max_level", None
            target = row["level"] + 1 if target_level is None else target_level
            price = self.ton_price_to_level(row["level"], target)
            if price is None:
                return False, "invalid_target", None
            try:
                cur = conn.execute(
                    "INSERT INTO payments"
                    " (telegram_id, purpose, amount_ton, wallet, tx_hash, created_at)"
                    " VALUES (?, 'level', ?, ?, ?, ?)",
                    (telegram_id, price, row["verified_wallet"], tx_hash, now),
                )
            except INTEGRITY_ERRORS:
                return False, "tx_used", None
            return True, "pending", int(cur.lastrowid)

    def list_pending_payments(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM payments WHERE status = 'pending' ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def approve_payment(
        self, payment_id: int, now: float | None = None
    ) -> tuple[bool, str]:
        """Apply a payment after an admin checked the TON transaction."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            pay = conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment_id,)
            ).fetchone()
            if pay is None:
                return False, "no_payment"
            if pay["status"] != "pending":
                return False, "already_decided"
            user = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (pay["telegram_id"],)
            ).fetchone()
            if self._row_banned(user):
                return False, "banned"
            if pay["purpose"] == "verify":
                if user["verified_wallet"]:
                    return False, "already_verified"
                wallet = normalize_ton_address(pay["wallet"]) or pay["wallet"]
                if self._wallet_used_by_other(conn, wallet, pay["telegram_id"]):
                    # محفظة مكررة عند الاعتماد: تعليم الحساب وداعيه،
                    # ولا توثيق ولا مكافأة إحالة.
                    self._flag_duplicate(
                        conn, user, "محفظة التوثيق مربوطة بحساب آخر", now)
                    return False, "wallet_used"
                self._apply_verification(conn, user, wallet, now)
            elif pay["purpose"] == "level":
                if user["level"] >= self.max_level:
                    return False, "max_level"
                # المبلغ المسجل هو سعر المستوى الهدف نفسه؛ استنتج الهدف منه
                target = user["level"] + 1
                for cand in range(user["level"] + 1, self.max_level + 1):
                    price = self.ton_price_to_level(user["level"], cand)
                    if price is not None and abs(price - (pay["amount_ton"] or 0)) < 1e-9:
                        target = cand
                conn.execute(
                    "UPDATE users SET level = ? WHERE telegram_id = ?",
                    (target, pay["telegram_id"]),
                )
            conn.execute(
                "UPDATE payments SET status = 'approved', decided_at = ? WHERE id = ?",
                (now, payment_id),
            )
            return True, "approved"

    def reject_payment(
        self, payment_id: int, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE payments SET status = 'rejected', decided_at = ?"
                " WHERE id = ? AND status = 'pending'",
                (now, payment_id),
            )
            return (cur.rowcount > 0), ("rejected" if cur.rowcount else "not_pending")

    # ---------- withdrawals ----------

    def request_withdrawal(
        self, telegram_id: int, amount: float, now: float | None = None
    ) -> tuple[bool, str, int | None, UserState]:
        now = time.time() if now is None else now
        self.ensure_user(telegram_id, now=now)
        result: tuple[bool, str, int | None] | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if self._row_banned(row):
                result = (False, "banned", None)
            elif "is_flagged" in row.keys() and row["is_flagged"]:
                # مشتبه: السحب مجمّد حتى مراجعة الإدارة (لا حظر تلقائي)
                result = (False, "withdrawal_frozen", None)
            elif now < self.withdrawal_open_at:
                result = (False, "withdrawal_not_open", None)
            elif not row["verified_wallet"]:
                result = (False, "not_verified", None)
            elif amount < self.min_withdrawal:
                result = (False, "below_minimum", None)
            elif amount > row["balance"]:
                result = (False, "insufficient_balance", None)
            else:
                conn.execute(
                    "UPDATE users SET balance = balance - ? WHERE telegram_id = ?",
                    (amount, telegram_id),
                )
                cur = conn.execute(
                    "INSERT INTO withdrawals"
                    " (telegram_id, amount, wallet, created_at) VALUES (?, ?, ?, ?)",
                    (telegram_id, amount, row["verified_wallet"], now),
                )
                result = (True, "pending", int(cur.lastrowid))
        return result[0], result[1], result[2], self.get_user(telegram_id)

    def list_pending_withdrawals(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM withdrawals WHERE status = 'pending' ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def decide_withdrawal(
        self, withdrawal_id: int, approve: bool, now: float | None = None
    ) -> tuple[bool, str]:
        now = time.time() if now is None else now
        with self._tx() as conn:
            wd = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
            ).fetchone()
            if wd is None:
                return False, "no_withdrawal"
            if wd["status"] != "pending":
                return False, "already_decided"
            if approve:
                owner = conn.execute(
                    "SELECT is_banned, is_flagged FROM users"
                    " WHERE telegram_id = ?",
                    (wd["telegram_id"],),
                ).fetchone()
                if owner is not None and self._row_banned(owner):
                    return False, "banned"
                if owner is not None and owner["is_flagged"]:
                    return False, "withdrawal_frozen"
                conn.execute(
                    "UPDATE withdrawals SET status = 'approved', decided_at = ?"
                    " WHERE id = ?",
                    (now, withdrawal_id),
                )
                return True, "approved"
            # Rejection refunds the deducted balance.
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE telegram_id = ?",
                (wd["amount"], wd["telegram_id"]),
            )
            conn.execute(
                "UPDATE withdrawals SET status = 'rejected', decided_at = ?"
                " WHERE id = ?",
                (now, withdrawal_id),
            )
            return True, "rejected"


def format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} ساعة و{minutes} دقيقة"
    if minutes:
        return f"{minutes} دقيقة و{secs} ثانية"
    return f"{secs} ثانية"


def format_amount(amount: float) -> str:
    """تنسيق نظيف: بلا أصفار زائدة وبلا بقايا عشرية (7.5، 0.01، 0.3)."""
    rounded = round(float(amount), 6)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.6f}".rstrip("0").rstrip(".")


def format_duration_en(seconds: float) -> str:
    """English duration for bot command replies (e.g. 23h 15m)."""
    seconds = int(max(0, seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def friend_verified_message(
    store: MiningStore,
    inviter_id: int,
    bonus_paid: bool,
    friend_name: str | None = None,
) -> str:
    """English bot-chat message for the inviter when their friend verifies.

    Built after verification is applied so it shows the final account
    details: level, mining reward, balance, verified referrals, and
    extra wheel spins. Only the friend's name is shown, never username.
    """
    name = str(friend_name or "").strip()
    headline = (
        f"🎉 Your friend {name} has verified their account!"
        if name
        else "🎉 Your friend has verified their account!"
    )
    inviter = store.get_user(inviter_id)
    tier_name, tier_icon = store.tier_for_level_en(inviter.level)
    stats = store.referral_stats(inviter_id)
    if bonus_paid:
        bonus_line = (
            f"🎡 Referral bonus: +{store.referral_wheel_spins} "
            "extra wheel spins"
        )
    else:
        bonus_line = (
            "🎡 Referral bonus is temporarily frozen for admin review "
            "due to suspected fake referrals"
        )
    return (
        f"{headline}\n\n"
        "Your account details:\n"
        f"📈 Level: {inviter.level} of {store.max_level} "
        f"({tier_icon} {tier_name})\n"
        f"⛏️ Mining reward: "
        f"{format_amount(store.reward_for_level(inviter.level))} NIC "
        "every 24 hours\n"
        f"💰 Balance: {format_amount(inviter.balance)} NIC\n"
        f"👥 Verified referrals: {stats['verified_referrals']}\n"
        f"🎡 Extra wheel spins: {inviter.wheel_spins}\n"
        f"{bonus_line}"
    )


def _clean_display_text(value: str | None) -> str:
    """اسم/يوزر بسطر واحد حتى لا يكسر تنسيق رسالة الإدارة."""
    return " ".join(str(value or "").split()).strip()


def new_user_admin_message(
    store: MiningStore,
    user_id: int,
    *,
    name: str | None = None,
    username: str | None = None,
    joined_at: float | None = None,
) -> str:
    """English bot-chat alert sent to admins when a new user joins.

    Shows the new user's name, username, ID, join time in Damascus
    time, source (referral with the inviter, or direct), and the
    total registered-user count including this user.
    """
    user = store.get_user(user_id)
    display_name = (
        _clean_display_text(name)
        or _clean_display_text(user.first_name)
        or "—"
    )
    clean_username = _clean_display_text(
        username if username is not None else user.username
    ).lstrip("@")
    username_line = f"@{clean_username}" if clean_username else "No username"

    stamp = joined_at if joined_at is not None else user.created_at
    if stamp is None:
        stamp = time.time()
    try:
        tz = ZoneInfo("Asia/Damascus")
        tz_label = "Asia/Damascus"
    except ZoneInfoNotFoundError:  # بيئة بلا قاعدة مناطق زمنية
        tz = timezone(timedelta(hours=3))
        tz_label = "UTC+3"
    joined_line = (
        datetime.fromtimestamp(float(stamp), tz).strftime("%Y-%m-%d %H:%M")
        + f" ({tz_label})"
    )

    if user.referred_by:
        inviter_label = f"ID {user.referred_by}"
        try:
            inviter = store.get_user(user.referred_by)
        except KeyError:
            inviter = None
        if inviter is not None:
            inviter_name = _clean_display_text(inviter.first_name)
            inviter_username = _clean_display_text(
                inviter.username
            ).lstrip("@")
            parts = [
                part
                for part in (
                    inviter_name,
                    f"@{inviter_username}" if inviter_username else "",
                    inviter_label,
                )
                if part
            ]
            inviter_label = " · ".join(parts)
        source_line = f"Referral (invited by {inviter_label})"
    else:
        source_line = "Direct"

    return (
        "🆕 New user joined NICO Mining!\n\n"
        f"👤 Name: {display_name}\n"
        f"🔗 Username: {username_line}\n"
        f"🆔 ID: {user_id}\n"
        f"🕐 Joined: {joined_line}\n"
        f"📥 Source: {source_line}\n"
        f"👥 Total users: {store.total_users()}"
    )
