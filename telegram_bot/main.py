import os
import sys
import json
import hmac
import time
import hashlib
import math
import logging
import asyncio
import urllib.parse
import html
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from contextlib import suppress
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeDefault
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
import aiohttp
from aiohttp import web

# إضافة المجلد الجذري للمشروع إلى مسار بايثون
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, project_root)

WEBAPP_DIR = os.path.join(project_root, "webapp")
EMOJI_ASSETS_DIR = os.path.join(WEBAPP_DIR, "emoji_assets")

# إعداد مجلد السجلات
log_dir = os.path.join(project_root, "logs")
os.makedirs(log_dir, exist_ok=True)
log_file_path = os.path.join(log_dir, "caesar_bot.log")

# إعداد التسجيل
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file_path, encoding="utf-8")
    ]
)
logger = logging.getLogger(__name__)

# استيراد المكونات
from config import settings
from database.connection import DatabaseManager
from telegram_bot.middlewares.terms_check import TermsCheckMiddleware, invalidate_user_status_cache
from telegram_bot.middlewares.performance import SlowUpdateMiddleware
from telegram_bot.handlers import start, menu, admin, onboarding
from telegram_bot.deposit_notice import deposit_notice, mark_deposit_prompt, deliver_wallet_receipts
from telegram_bot.keyboards.inline import get_deposit_followup_keyboard
from telegram_bot import leaderboard as lb_engine
from telegram_bot import button_editor
from telegram_bot.backup import run_backup_and_send
from ichancy_api.client import ichancy_api_client
import database.repository as repo
from neon_metrics import get_neon_metrics
from render_metrics import get_render_metrics
from integrations import oxapay
from integrations.syriatel_cash import get_shamcash_balance, get_syriatel_cash_balance
from integrations.sptoday import SPtodayRateError
from telegram_bot.exchange_rates import refresh_usd_rates_from_sptoday
from telegram_bot.game_logs import format_game_daily_report, send_game_log_message
from telegram_bot.daily_reports import next_syria_midnight, report_period

RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://ichancy100.onrender.com")
WEBHOOK_PATH = "/webhook"
WEBHOOK_URL = f"{RENDER_EXTERNAL_URL}{WEBHOOK_PATH}"
WEBAPP_HOST = "0.0.0.0"
WEBAPP_PORT = int(os.getenv("PORT", 8080))

watchdog_task = None
ensure_webhook_task = None
daily_report_task = None
leaderboard_task = None
button_link_cache_task = None
backup_task = None
usd_rate_auto_task = None
routers_registered = False
last_ichancy_auth_warning_sent = None
SERVER_START_TS = time.time()
ROBERT_VIP_API_BASE = "https://api.robert.vip/api/v1"
ROBERT_PUBLIC_CACHE = {'data': None, 'expires_at': 0.0, 'updated_at': 0.0}
last_agent_balance_db_update_ts = 0
last_agent_balance_db_value = None

# مفاتيح فلاش البونص المسموح بها وتسمياتها الموحدة للواجهات.
FLASH_PAYMENT_METHOD_LABELS = {
    'all': 'كل طرق الإيداع',
    'syriatel': 'سيريتل كاش',
    'sham_syp': 'شام كاش (ليرة)',
    'sham_usd': 'شام كاش (دولار)',
    'usdt_polygon': 'USDT (Polygon)',
    'usdt_trc': 'USDT (TRC20)',
    'usdt_bep': 'USDT (BEP20)',
}
FLASH_PAYMENT_METHODS = frozenset(FLASH_PAYMENT_METHOD_LABELS)
FLASH_PAYMENT_METHOD_ALIASES = {
    'syriatel_cash': 'syriatel',
    'sham_cash_syp': 'sham_syp',
    'sham_cash_usd': 'sham_usd',
    'usdt_polygon20': 'usdt_polygon',
    'usdt_trc20': 'usdt_trc',
    'usdt_bep20': 'usdt_bep',
}


def _normalize_flash_payment_method(value):
    method = str(value or 'all').strip().lower()
    method = FLASH_PAYMENT_METHOD_ALIASES.get(method, method)
    return method if method in FLASH_PAYMENT_METHODS else None


def _flash_method_label(value):
    method = _normalize_flash_payment_method(value)
    return FLASH_PAYMENT_METHOD_LABELS.get(method, 'طريقة دفع غير معروفة')


def _serialize_flash_bonus(record):
    """Build the canonical Flash Bonus payload shared by user/admin APIs."""
    if not record:
        return None
    raw_method = str(record.get('payment_method') or 'all').strip().lower()
    method = _normalize_flash_payment_method(raw_method) or 'unknown'
    ends_at = record.get('ends_at')
    return {
        'id': record.get('id'),
        'percent': float(record.get('percent') or 0),
        'payment_method': method,
        'method_label': _flash_method_label(raw_method),
        'ends_at': ends_at.isoformat() if ends_at else None,
    }


def _should_update_agent_balance_cache(new_balance):
    """تقليل الكتابة على Neon: لا نحدّث رصيد الكاشيرة إلا إذا تغير أو مر وقت كافٍ."""
    global last_agent_balance_db_update_ts, last_agent_balance_db_value
    try:
        new_balance = int(new_balance)
    except Exception:
        return False
    now = time.time()
    min_interval = int(getattr(settings, 'WATCHDOG_AGENT_BALANCE_DB_UPDATE_SECONDS', 3600) or 3600)
    if last_agent_balance_db_value is None:
        last_agent_balance_db_value = new_balance
        last_agent_balance_db_update_ts = now
        return True
    if new_balance != last_agent_balance_db_value:
        last_agent_balance_db_value = new_balance
        last_agent_balance_db_update_ts = now
        return True
    if now - last_agent_balance_db_update_ts >= min_interval:
        last_agent_balance_db_update_ts = now
        return True
    return False


async def official_api_watchdog_task(bot: Bot):
    """Check the webhook and official iChancy API token session periodically."""
    interval = max(300, int(getattr(settings, 'WATCHDOG_INTERVAL_SECONDS', 1800) or 1800))
    logger.info(f"🔐 Official API watchdog started (interval: {interval} sec).")
    while True:
        try:
            admin_balance = None
            try:
                webhook_info = await bot.get_webhook_info()
                if not webhook_info.url:
                    logger.warning("🚧 Watchdog: Webhook is missing! Re-setting...")
                    await bot.delete_webhook(drop_pending_updates=True)
                    await bot.set_webhook(WEBHOOK_URL)
                    logger.info("✔️ Watchdog: Webhook re-set.")
            except Exception as e:
                logger.error(f"Watchdog webhook check error: {e}")

            logger.info("🔍 Watchdog: checking official API token validity...")
            is_valid = await ichancy_api_client.check_session_validity()
            _ICHANCY_API_STATUS_CACHE['alive'] = bool(is_valid)
            _ICHANCY_API_STATUS_CACHE['checked_at'] = time.time()
            if not is_valid:
                logger.warning("⛔ Watchdog: official API auth failed. Attempting token recovery...")
                success = await ichancy_api_client.login_agent()
                _ICHANCY_API_STATUS_CACHE['alive'] = bool(success)
                _ICHANCY_API_STATUS_CACHE['checked_at'] = time.time()
                if success:
                    logger.info("✔️ Watchdog: official API tokens recovered.")
                    admin_balance = await ichancy_api_client.get_admin_balance()
                    if admin_balance is not None and _should_update_agent_balance_cache(admin_balance):
                        await asyncio.to_thread(repo.update_bot_settings, agent_balance=admin_balance)
                else:
                    logger.error("⛔ Watchdog: automatic token recovery failed.")
            else:
                logger.info("🔹 Watchdog: official API auth healthy.")
                admin_balance = await ichancy_api_client.get_admin_balance()
                if admin_balance is not None:
                    if _should_update_agent_balance_cache(admin_balance):
                        await asyncio.to_thread(repo.update_bot_settings, agent_balance=admin_balance)
                        logger.info(f"🪙 Watchdog: cached agent balance = {admin_balance:,} ل.س جديدة")
                    else:
                        logger.info(f"🪙 Watchdog: agent balance unchanged/skipped DB write = {admin_balance:,} ل.س جديدة")

            # 🌟 فحص رصيد الكاشيرة فقط إذا حصلنا على قراءة صالحة من iChancy.
            # هذا يمنع إطلاق تنبيه كاذب إذا انتهت الجلسة أو رجع API برد فارغ.
            if admin_balance is not None:
                await check_agent_balance_periodic(bot)
            else:
                logger.info("Skipping periodic agent balance alert: no valid live balance was fetched.")

            global last_ichancy_auth_warning_sent
            if not is_valid:
                warning_bucket = int(time.time() // 1800)  # كل 30 دقيقة كحد أقصى عند التعطل فقط
                if last_ichancy_auth_warning_sent != warning_bucket:
                    last_ichancy_auth_warning_sent = warning_bucket
                    admin_ids = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]
                    alerts = getattr(settings, 'ALERTS_GROUP_ID', None)
                    if alerts and alerts not in admin_ids:
                        admin_ids.append(alerts)
                    warn_text = "⚠️ تعذّر الاتصال بـ iChancy. افحص البروكسي وجلسة الوكيل."
                    for admin_id in admin_ids:
                        try:
                            await bot.send_message(chat_id=admin_id, text=warn_text, parse_mode="HTML")
                        except Exception as e:
                            logger.warning(f"API auth failure notification failed for {admin_id}: {e}")

            # نُبقي Pool قاعدة البيانات دافئاً؛ إغلاقه بعد الخمول كان يجبر أول أمر
            # لاحق على انتظار إيقاظ Neon وإنشاء اتصال جديد، ما يسبب تأخيراً محسوساً.
        except asyncio.CancelledError:
            logger.info("⛔ Watchdog task cancelled.")
            raise
        except Exception as e:
            logger.error(f"🚧 Watchdog error: {e}")

        await asyncio.sleep(interval)


async def ensure_webhook(bot: Bot):
    """تنتظر 15 ثانية ثم تحاول تعيين الويبهوك لأول مرة."""
    await asyncio.sleep(15)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_webhook(WEBHOOK_URL)
        logger.info(f"🧭 Initial webhook set to {WEBHOOK_URL}")
        webhook_info = await bot.get_webhook_info()
        if webhook_info.url == WEBHOOK_URL:
            logger.info("✔️ Initial webhook verified.")
        else:
            logger.warning(f"🚧 Initial webhook URL mismatch: {webhook_info.url}")
    except asyncio.CancelledError:
        logger.info("⛔ Initial webhook task cancelled.")
        raise
    except Exception as e:
        logger.error(f"⛔ Initial webhook attempt failed: {e}")


# ================================================================
# 🌟 التقرير المالي اليومي + تنبيه رصيد الكاشيرة
# ================================================================

async def _daily_transaction_summary(transaction_type, period_start, period_end):
    query = """
        SELECT
            COUNT(*) AS request_count,
            COUNT(*) FILTER (WHERE status IN ('approved', 'completed', 'settled')) AS successful_count,
            COALESCE(SUM(amount) FILTER (WHERE status IN ('approved', 'completed', 'settled')), 0) AS successful_amount,
            COUNT(*) FILTER (WHERE status = 'pending') AS pending_count,
            COALESCE(SUM(amount) FILTER (WHERE status = 'pending'), 0) AS pending_amount,
            COUNT(*) FILTER (WHERE status IN ('rejected', 'failed', 'cancelled')) AS unsuccessful_count,
            COALESCE(SUM(amount) FILTER (WHERE status IN ('rejected', 'failed', 'cancelled')), 0) AS unsuccessful_amount
        FROM transactions
        WHERE type = %s AND created_at >= %s AND created_at < %s
    """
    result = await asyncio.to_thread(
        DatabaseManager.execute_query_dict, query,
        (transaction_type, period_start, period_end), fetch='one'
    )
    if result is None:
        raise RuntimeError(f"Database returned no result for {transaction_type} daily statistics")
    return result


async def generate_daily_report(bot: Bot, report_date=None):
    """إرسال تقرير اليوم السوري المكتمل (00:00 إلى 00:00) إلى المشرفين."""
    try:
        report_date, period_start, period_end = report_period(report_date)
        admin_ids = [item.strip() for item in str(
            getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)
        ).split(",") if item.strip()]

        users_stats = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """SELECT
                (SELECT COUNT(*) FROM users) AS total_users,
                (SELECT COUNT(*) FROM users WHERE created_at >= %s AND created_at < %s) AS new_users,
                (SELECT COUNT(*) FROM users WHERE ichancy_created_at >= %s AND ichancy_created_at < %s) AS new_game_accounts,
                (SELECT COUNT(*) FROM users WHERE NULLIF(TRIM(COALESCE(player_id, '')), '') IS NOT NULL
                    OR NULLIF(TRIM(COALESCE(ichancy_username, '')), '') IS NOT NULL) AS linked_game_accounts""",
            (period_start, period_end, period_start, period_end), fetch='one'
        )
        if users_stats is None:
            raise RuntimeError('Database returned no user statistics row for daily report')

        deposit_stats, withdrawal_stats = await asyncio.gather(
            _daily_transaction_summary('deposit_bot', period_start, period_end),
            _daily_transaction_summary('withdraw_bot', period_start, period_end),
        )

        tx_count = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            "SELECT COUNT(*) AS count FROM transactions WHERE created_at >= %s AND created_at < %s",
            (period_start, period_end), fetch='one'
        )
        if tx_count is None:
            raise RuntimeError('Database returned no transaction count row for daily report')

        # كل أنواع العمليات غير الإيداع والسحب النقديين وحركة اللعبة، حسب النوع والحالة.
        other_activity = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """SELECT type, status, COUNT(*) AS count
                FROM transactions
                WHERE created_at >= %s AND created_at < %s
                  AND type NOT IN ('deposit_bot', 'withdraw_bot', 'deposit_to_game', 'withdraw_from_game')
                GROUP BY type, status ORDER BY type, status""",
            (period_start, period_end), fetch='all'
        )
        if other_activity is None:
            raise RuntimeError('Database returned no other-activity result for daily report')

        review_activity = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """SELECT type, status, COUNT(*) AS count
                FROM transactions
                WHERE reviewed_at >= %s AND reviewed_at < %s
                GROUP BY type, status ORDER BY type, status""",
            (period_start, period_end), fetch='all'
        )
        if review_activity is None:
            raise RuntimeError('Database returned no review-activity result for daily report')

        payment_methods = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """SELECT type, COALESCE(payment_method, 'غير محدد') AS method,
                    COUNT(*) AS count,
                    COUNT(*) FILTER (WHERE status IN ('approved', 'completed', 'settled')) AS successful_count,
                    COALESCE(SUM(amount) FILTER (WHERE status IN ('approved', 'completed', 'settled')), 0) AS successful_amount
                FROM transactions
                WHERE type IN ('deposit_bot', 'withdraw_bot') AND created_at >= %s AND created_at < %s
                GROUP BY type, payment_method ORDER BY type, payment_method""",
            (period_start, period_end), fetch='all'
        )
        if payment_methods is None:
            raise RuntimeError('Database returned no payment-method result for daily report')

        current_pending = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """SELECT type, COUNT(*) AS count, COALESCE(SUM(amount), 0) AS amount
                FROM transactions WHERE status = 'pending' AND type IN ('deposit_bot', 'withdraw_bot')
                GROUP BY type""",
            fetch='all'
        )
        if current_pending is None:
            raise RuntimeError('Database returned no pending-queue result for daily report')
        current_pending = {row.get('type'): row for row in current_pending}

        game_stats = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            """WITH bounds AS (SELECT %s::timestamptz AS start_at, %s::timestamptz AS end_at)
                SELECT
                  (SELECT COUNT(*) FROM users u, bounds b WHERE u.created_at >= b.start_at AND u.created_at < b.end_at) AS new_players,
                  (SELECT COUNT(DISTINCT t.user_telegram_id) FROM transactions t, bounds b
                    WHERE t.type IN ('deposit_to_game', 'withdraw_from_game')
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS active_players,
                  (SELECT COUNT(*) FROM users u, bounds b WHERE u.ichancy_created_at >= b.start_at AND u.ichancy_created_at < b.end_at) AS accounts_created_today,
                  (SELECT COUNT(*) FROM users WHERE NULLIF(TRIM(COALESCE(player_id, '')), '') IS NOT NULL
                    OR NULLIF(TRIM(COALESCE(ichancy_username, '')), '') IS NOT NULL) AS accounts_total,
                  (SELECT COUNT(*) FROM transactions t, bounds b WHERE t.type = 'deposit_to_game'
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS game_load_count,
                  (SELECT COALESCE(SUM(t.amount), 0) FROM transactions t, bounds b WHERE t.type = 'deposit_to_game'
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS game_load_amount,
                  (SELECT COUNT(*) FROM transactions t, bounds b WHERE t.type = 'withdraw_from_game'
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS game_withdraw_count,
                  (SELECT COALESCE(SUM(t.amount), 0) FROM transactions t, bounds b WHERE t.type = 'withdraw_from_game'
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS game_withdraw_amount,
                  (SELECT COUNT(*) FROM transactions t, bounds b WHERE t.type IN ('deposit_to_game', 'withdraw_from_game')
                    AND t.status IN ('completed', 'approved') AND t.created_at >= b.start_at AND t.created_at < b.end_at
                    AND t.amount >= 1000000) AS large_game_operations,
                  (SELECT COUNT(*) FROM transactions t, bounds b WHERE t.type = 'deposit_to_game'
                    AND t.status = 'pending' AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS pending_game_load_count,
                  (SELECT COALESCE(SUM(t.amount), 0) FROM transactions t, bounds b WHERE t.type = 'deposit_to_game'
                    AND t.status = 'pending' AND t.created_at >= b.start_at AND t.created_at < b.end_at) AS pending_game_load_amount,
                  (SELECT COALESCE(SUM(bot_balance), 0) FROM users) AS player_wallet_balance,
                  (SELECT COALESCE(SUM(game_balance), 0) FROM users) AS game_wallet_balance""",
            (period_start, period_end), fetch='one'
        )
        if game_stats is None:
            raise RuntimeError('Database returned no game statistics row for daily report')

        bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
        agent_balance = bot_settings.get('agent_balance')
        try:
            game_stats['agent_balance'] = await ichancy_api_client.get_admin_balance()
        except Exception as balance_error:
            game_stats['agent_balance'] = None
            logger.warning("Could not read live iChancy balance for game report: %s", balance_error)

        bot_balance_row = await asyncio.to_thread(
            DatabaseManager.execute_query_dict,
            "SELECT COALESCE(SUM(bot_balance), 0) AS total_balance FROM users",
            fetch='one'
        )
        if bot_balance_row is None:
            raise RuntimeError('Database returned no current bot-balance row for daily report')
        total_bot_balance = bot_balance_row.get('total_balance')

        def num(value):
            try:
                return f"{int(value or 0):,}"
            except (TypeError, ValueError, OverflowError):
                return "0"

        def money(value):
            try:
                amount = Decimal(str(value or 0))
                return f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
            except (InvalidOperation, TypeError, ValueError, OverflowError):
                return "0"

        def label_type(value):
            labels = {
                'deposit_bot': 'إيداع نقدي', 'withdraw_bot': 'سحب نقدي',
                'deposit_to_game': 'شحن اللعبة', 'withdraw_from_game': 'سحب من اللعبة',
                'bonus_to_game': 'تحويل بونص للعبة', 'affiliate_to_bot': 'تحويل أرباح إحالة',
                'admin_balance_adjustment': 'تعديل رصيد إداري',
            }
            return labels.get(str(value), html.escape(str(value or 'غير معروف')))

        status_labels = {
            'approved': 'مقبولة', 'completed': 'مكتملة', 'settled': 'مسوّاة',
            'pending': 'معلّقة', 'rejected': 'مرفوضة', 'failed': 'فاشلة',
            'cancelled': 'ملغاة', 'processing': 'قيد التنفيذ',
        }
        deposit_amount = Decimal(str(deposit_stats.get('successful_amount') or 0))
        withdrawal_amount = Decimal(str(withdrawal_stats.get('successful_amount') or 0))
        net_cash_flow = deposit_amount - withdrawal_amount

        deposit_line = (
            f"├─ الطلبات المنشأة: <code>{num(deposit_stats.get('request_count'))}</code>\n"
            f"├─ المقبولة: <code>{num(deposit_stats.get('successful_count'))}</code>\n    المبلغ: <code>{money(deposit_stats.get('successful_amount'))} ل.س</code>\n"
            f"├─ قيد المراجعة: <code>{num(deposit_stats.get('pending_count'))}</code>\n    المبلغ: <code>{money(deposit_stats.get('pending_amount'))} ل.س</code>\n"
            f"└─ مرفوضة/فاشلة/ملغاة: <code>{num(deposit_stats.get('unsuccessful_count'))}</code>\n    المبلغ: <code>{money(deposit_stats.get('unsuccessful_amount'))} ل.س</code>"
        )
        withdrawal_line = (
            f"├─ الطلبات المنشأة: <code>{num(withdrawal_stats.get('request_count'))}</code>\n"
            f"├─ المقبولة: <code>{num(withdrawal_stats.get('successful_count'))}</code>\n    المبلغ: <code>{money(withdrawal_stats.get('successful_amount'))} ل.س</code>\n"
            f"├─ قيد المراجعة: <code>{num(withdrawal_stats.get('pending_count'))}</code>\n    المبلغ: <code>{money(withdrawal_stats.get('pending_amount'))} ل.س</code>\n"
            f"└─ مرفوضة/فاشلة/ملغاة: <code>{num(withdrawal_stats.get('unsuccessful_count'))}</code>\n    المبلغ: <code>{money(withdrawal_stats.get('unsuccessful_amount'))} ل.س</code>"
        )

        payment_lines = []
        for row in payment_methods:
            transaction_name = 'إيداع' if row.get('type') == 'deposit_bot' else 'سحب'
            payment_lines.append(
                f"• {transaction_name} / {html.escape(str(row.get('method') or 'غير محدد'))}: "
                f"{num(row.get('count'))} طلب، {num(row.get('successful_count'))} مقبول، "
                f"{money(row.get('successful_amount'))} ل.س"
            )
        review_lines = [
            f"• {label_type(row.get('type'))} — {status_labels.get(str(row.get('status')), html.escape(str(row.get('status') or 'غير معروف')))}: "
            f"{num(row.get('count'))} عملية"
            for row in review_activity
        ]
        other_lines = [
            f"• {label_type(row.get('type'))} — {status_labels.get(str(row.get('status')), html.escape(str(row.get('status') or 'غير معروف')))}: "
            f"{num(row.get('count'))} عملية"
            for row in other_activity
        ]
        payment_section = "\n".join(payment_lines) if payment_lines else "• لا توجد طلبات إيداع أو سحب خلال الفترة."
        review_section = "\n".join(review_lines) if review_lines else "• لا توجد قرارات مسجلة خلال الفترة."
        other_section = "\n".join(other_lines) if other_lines else "• لا توجد أنواع عمليات أخرى خلال الفترة."

        current_deposit_count = current_pending.get('deposit_bot', {}).get('count', 0)
        current_withdrawal_count = current_pending.get('withdraw_bot', {}).get('count', 0)
        report_text = (
            "📊 <b>التقرير المالي اليومي — اليوم السوري المكتمل</b>\n"
            f"🗓️ الفترة: <code>{report_date} 00:00 → {report_date + timedelta(days=1)} 00:00</code> بتوقيت <code>Asia/Damascus</code>\n"
            "(النهاية غير مشمولة؛ كل الأرقام التالية تخص الفترة أعلاه ما لم يُذكر أنها رصيد حالي.)\n\n"
            "👥 <b>المستخدمون والحسابات</b>\n"
            f"├─ مستخدمو البوت المفعّلون حاليًا (غير المحظورين): <code>{num(users_stats.get('total_users'))}</code>\n"
            f"├─ مفعّلون جدد خلال اليوم السوري: <code>{num(users_stats.get('new_users'))}</code>\n"
            f"├─ حسابات iChancy الجديدة: <code>{num(users_stats.get('new_game_accounts'))}</code>\n"
            f"└─ إجمالي الحسابات المرتبطة: <code>{num(users_stats.get('linked_game_accounts'))}</code>\n\n"
            "💳 <b>طلبات الإيداع النقدي المنشأة خلال اليوم</b>\n" + deposit_line + "\n\n"
            "📤 <b>طلبات السحب النقدي المنشأة خلال اليوم</b>\n" + withdrawal_line + "\n\n"
            "📈 <b>صافي التدفق النقدي المقبول</b>\n"
            f"• الإيداعات المقبولة ناقص السحوبات المقبولة: <code>{money(net_cash_flow)} ل.س</code>\n"
            f"• إجمالي سجلات المعاملات المنشأة اليوم (كل الأنواع والحالات): <code>{num(tx_count.get('count'))}</code>\n\n"
            "💱 <b>تفصيل الإيداع والسحب حسب طريقة الدفع</b>\n" + payment_section + "\n\n"
            "🎮 <b>حركة اللعبة خلال اليوم</b>\n"
            f"├─ اللاعبون النشطون على اللعبة: <code>{num(game_stats.get('active_players'))}</code>\n"
            f"├─ شحن اللعبة المكتمل: <code>{num(game_stats.get('game_load_count'))} عملية</code>\n    المبلغ: <code>{money(game_stats.get('game_load_amount'))} ل.س</code>\n"
            f"├─ السحب من اللعبة المكتمل: <code>{num(game_stats.get('game_withdraw_count'))} عملية</code>\n    المبلغ: <code>{money(game_stats.get('game_withdraw_amount'))} ل.س</code>\n"
            f"├─ شحن لعبة معلّق أُنشئ اليوم: <code>{num(game_stats.get('pending_game_load_count'))}</code>\n    المبلغ: <code>{money(game_stats.get('pending_game_load_amount'))} ل.س</code>\n"
            f"└─ عمليات لعبة كبيرة (≥ 1,000,000): <code>{num(game_stats.get('large_game_operations'))}</code>\n\n"
            "🧾 <b>قرارات المراجعة التي نُفذت اليوم</b>\n" + review_section + "\n\n"
            "🧩 <b>بقية أنواع العمليات وحالاتها</b>\n" + other_section + "\n\n"
            "⏳ <b>طلبات الإيداع والسحب المعلّقة الآن (رصيد قائمة الانتظار)</b>\n"
            f"├─ إيداعات معلّقة حاليًا: <code>{num(current_deposit_count)}</code>\n    المبلغ: <code>{money(current_pending.get('deposit_bot', {}).get('amount'))} ل.س</code>\n"
            f"└─ سحوبات معلّقة حاليًا: <code>{num(current_withdrawal_count)}</code>\n    المبلغ: <code>{money(current_pending.get('withdraw_bot', {}).get('amount'))} ل.س</code>\n\n"
            "🏦 <b>الأرصدة الحالية وقت إعداد التقرير — ليست حركة اليوم</b>\n"
            f"├─ مجموع أرصدة المستخدمين في البوت: <code>{money(total_bot_balance)} ل.س</code>\n"
            f"├─ مجموع أرصدة اللعبة المسجلة للمستخدمين: <code>{money(game_stats.get('game_wallet_balance'))} ل.س</code>\n"
            f"└─ رصيد وكيل الكاشيرة المحفوظ: <code>{money(agent_balance) if agent_balance is not None else 'غير متاح'} ل.س</code>\n\n"
            f"✨ <i>تقرير تلقائي من {html.escape('Jude Robert')}</i>"
        )

        # Telegram محدود بـ 4096 حرفاً؛ نقسم على حدود الأسطر مع ترك هامش آمن لـ UTF-16.
        chunks = []
        current_chunk = ""
        for line in report_text.splitlines():
            candidate = f"{current_chunk}\n{line}" if current_chunk else line
            if len(candidate) > 3800 and current_chunk:
                chunks.append(current_chunk)
                current_chunk = line
            else:
                current_chunk = candidate
        if current_chunk:
            chunks.append(current_chunk)

        reports = getattr(settings, 'REPORTS_GROUP_ID', None)
        if reports and reports not in admin_ids:
            admin_ids.append(reports)
        for admin_id in admin_ids:
            for chunk_index, chunk in enumerate(chunks, start=1):
                try:
                    await bot.send_message(chat_id=admin_id, text=chunk, parse_mode="HTML")
                    logger.info("Daily report part %s/%s sent to admin %s", chunk_index, len(chunks), admin_id)
                except Exception as exc:
                    logger.warning("Failed to send daily report to admin %s: %s", admin_id, exc)

        game_report = format_game_daily_report(game_stats, report_date.isoformat())
        if not reports:
            await send_game_log_message(bot, game_report, destination="REPORTS_GROUP_ID")

    except Exception as e:
        logger.error("⛔ Daily report generation error: %s", e, exc_info=True)

async def check_agent_balance_and_alert(bot: Bot):
    """فحص رصيد الكاشيرة وإرسال تنبيه إذا كان منخفضاً."""
    try:
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        agent_balance = Decimal(str(bot_settings.get('agent_balance') if bot_settings.get('agent_balance') is not None else 0))
        ichancy_threshold = Decimal(str(bot_settings.get('agent_balance_alert_threshold') if bot_settings.get('agent_balance_alert_threshold') is not None else getattr(settings, 'AGENT_BALANCE_ALERT_THRESHOLD', 100000)))
        sham_threshold = Decimal(str(bot_settings.get('shamcash_balance_alert_threshold') if bot_settings.get('shamcash_balance_alert_threshold') is not None else 5000))
        syriatel_threshold = Decimal(str(bot_settings.get('syriatel_balance_alert_threshold') if bot_settings.get('syriatel_balance_alert_threshold') is not None else 5000))

        sham_route, syriatel_route = await asyncio.gather(
            asyncio.to_thread(repo.get_payment_address, 'sham_syp'),
            asyncio.to_thread(repo.get_payment_address, 'syriatel'),
        )
        sham_result, syriatel_result = await asyncio.gather(
            get_shamcash_balance(sham_route or None, currency='SYP'),
            get_syriatel_cash_balance(getattr(settings, 'SYRIATEL_API_QUERY', None) or syriatel_route or None),
            return_exceptions=True,
        )
        if isinstance(sham_result, Exception):
            logger.warning("ShamCash balance lookup failed: %s", type(sham_result).__name__)
            sham_result = {"ok": False, "reason": "request_error"}
        if isinstance(syriatel_result, Exception):
            logger.warning("Syriatel balance lookup failed: %s", type(syriatel_result).__name__)
            syriatel_result = {"ok": False, "reason": "request_error"}

        sham_balance = Decimal(str(sham_result['balance'])) if sham_result.get('ok') else None
        syriatel_balance = Decimal(str(syriatel_result['balance'])) if syriatel_result.get('ok') else None
        if sham_balance is None:
            logger.info("ShamCash balance unavailable: %s", sham_result.get('reason', 'unknown'))
        if syriatel_balance is None:
            logger.info("Syriatel balance unavailable: %s", syriatel_result.get('reason', 'unknown'))

        def format_wallet_balance(value):
            if value == value.to_integral_value():
                return f"{value:,.0f}"
            return f"{value:,.2f}"

        low_balances = []
        if agent_balance < ichancy_threshold:
            low_balances.append(f"• رصيد وكيل iChancy: {format_wallet_balance(agent_balance)} (الحد الأدنى {format_wallet_balance(ichancy_threshold)})")
        if sham_balance is not None and sham_balance < sham_threshold:
            low_balances.append(f"• رصيد شام كاش: {format_wallet_balance(sham_balance)} (الحد الأدنى {format_wallet_balance(sham_threshold)})")
        if syriatel_balance is not None and syriatel_balance < syriatel_threshold:
            low_balances.append(f"• رصيد سيريتيل كاش: {format_wallet_balance(syriatel_balance)} (الحد الأدنى {format_wallet_balance(syriatel_threshold)})")
        if not low_balances:
            return False

        agent_wallet_line = f"🎰 iChancy: {format_wallet_balance(agent_balance)}"
        alert_text = (
            "🪫 <b>رصيد منخفض عند الكاشير</b>\n"
            + "\n".join(low_balances)
            + "\n\n💼 <b>أرصدة الوكلاء الآن</b>\n"
            + f"{agent_wallet_line}\n"
            + "عبّئ الرصيد حتى لا تتأخر عمليات اللاعبين."
        )

        # تنبيه السيولة يُرسل إلى مجموعة العمليات فقط، ولا يُرسل للمشرفين على الخاص.
        log_channel_id = getattr(settings, "ALERTS_GROUP_ID", getattr(settings, "GAME_LOG_GROUP_ID", None))
        if log_channel_id:
            try:
                await bot.send_message(chat_id=log_channel_id, text=alert_text, parse_mode="HTML")
                logger.info("✔️ Low liquidity alert sent to operations group")
                return True
            except Exception as e:
                logger.warning(f"Failed to send liquidity alert to operations group: {e}")
        return False

    except Exception as e:
        logger.error(f"⛔ Agent balance check error: {e}", exc_info=True)


async def daily_report_scheduler(bot: Bot):
    """إرسال تقرير اليوم السوري المكتمل عند منتصف الليل بتوقيت دمشق."""
    logger.info("📈 Daily report scheduler initialized for Asia/Damascus midnight.")

    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            next_report_local = next_syria_midnight(now_utc)
            wait_seconds = (next_report_local.astimezone(timezone.utc) - now_utc).total_seconds()
            report_enabled = getattr(settings, 'DAILY_REPORT_ENABLED', True)
            logger.info(
                "📈 Next daily report at %s Asia/Damascus (in %.2f hours)",
                next_report_local.strftime('%Y-%m-%d %H:%M'), max(0, wait_seconds) / 3600
            )
            await asyncio.sleep(max(1, wait_seconds))

            if report_enabled:
                logger.info("📈 Generating completed Syria-day financial report...")
                await generate_daily_report(bot)
            else:
                logger.info("Daily report is disabled by DAILY_REPORT_ENABLED.")

            await check_agent_balance_and_alert(bot)

        except asyncio.CancelledError:
            logger.info("⛔ Daily report scheduler cancelled.")
            raise
        except Exception as e:
            logger.error("⛔ Daily report scheduler error: %s", e, exc_info=True)
            await asyncio.sleep(60)

async def database_backup_scheduler(bot: Bot):
    """ينفذ النسخ الدوري المحفوظ في bot_settings دون الحاجة إلى Mini App."""
    logger.info("🗄️ Database backup scheduler initialized.")
    while True:
        try:
            current = datetime.now(timezone.utc)
            backup_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
            enabled = bool(backup_settings.get('backup_schedule_enabled'))
            next_run = backup_settings.get('backup_next_run_at')
            if enabled and next_run:
                if next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=timezone.utc)
                if next_run <= current:
                    interval_days = max(1, int(backup_settings.get('backup_schedule_interval_days') or 1))
                    success = await run_backup_and_send(bot, trigger=f"جدولة تلقائية كل {interval_days} يوم")
                    now_after = datetime.now(timezone.utc)
                    # حتى عند فشل الإرسال لا نكرر العملية كل دقيقة؛ تتم المحاولة في الدورة التالية.
                    retry_or_next = now_after + (timedelta(days=interval_days) if success else timedelta(hours=1))
                    await asyncio.to_thread(repo.update_bot_settings, backup_last_run_at=now_after if success else None, backup_next_run_at=retry_or_next)
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("⛔ Database backup scheduler cancelled.")
            raise
        except Exception as exc:
            logger.error(f"⛔ Database backup scheduler error: {exc}", exc_info=True)
            await asyncio.sleep(60)


async def usd_rate_auto_scheduler():
    """Refresh SP Today rates every five hours while automatic mode is enabled."""
    interval = timedelta(hours=5)
    retry_interval = timedelta(hours=1)
    logger.info("💱 SP Today automatic exchange-rate scheduler initialized.")
    while True:
        try:
            current_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
            if bool(current_settings.get("usd_rate_auto_enabled")):
                now = datetime.now(timezone.utc)
                last_success = current_settings.get("usd_rate_auto_updated_at")
                last_attempt = current_settings.get("usd_rate_auto_last_attempt_at")
                if last_success and last_success.tzinfo is None:
                    last_success = last_success.replace(tzinfo=timezone.utc)
                if last_attempt and last_attempt.tzinfo is None:
                    last_attempt = last_attempt.replace(tzinfo=timezone.utc)
                update_due = last_success is None or now - last_success >= interval
                retry_due = last_attempt is None or now - last_attempt >= retry_interval
                if update_due and retry_due:
                    try:
                        rates = await refresh_usd_rates_from_sptoday(require_auto=True)
                        if rates["applied"]:
                            await asyncio.to_thread(
                                repo.update_usd_rate_auto_state, clear_error=True
                            )
                            logger.info(
                                "SP Today exchange rates refreshed: buy=%s sell=%s",
                                rates["buy"], rates["sell"],
                            )
                        else:
                            logger.info("SP Today refresh skipped because automatic mode was disabled while the request was in flight.")
                    except SPtodayRateError as exc:
                        await asyncio.to_thread(
                            repo.update_usd_rate_auto_state, last_error=str(exc)
                        )
                        logger.warning("SP Today rate refresh failed: %s", exc)
                    except Exception as exc:
                        await asyncio.to_thread(
                            repo.update_usd_rate_auto_state,
                            last_error="تعذر تحديث الأسعار بسبب خطأ داخلي؛ بقي السعر السابق كما هو.",
                        )
                        logger.exception("Unexpected SP Today rate refresh error: %s", exc)
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            logger.info("💱 SP Today automatic exchange-rate scheduler cancelled.")
            raise
        except Exception as exc:
            logger.exception("SP Today rate scheduler failed: %s", exc)
            await asyncio.sleep(60)


# ================================================================
# 🌟 (Update 18) لوحة المتصدرين الأسبوعية — تحديث الإحصائيات والتسوية
# ================================================================
# الوضع الأسبوعي يُفعّل من لوحة الميزات (leaderboard_type = 'weekly').
# هذا النظام يزوّده ببيانات "دوران المراهنات" الحقيقية من iChancy ويصرف
# جوائز المراكز الثلاثة آلياً كل أسبوع (اثنين 00:05 بتوقيت سوريا).

LEADERBOARD_REFRESH_MINUTES = max(30, int(os.getenv('LEADERBOARD_REFRESH_MINUTES', '180')))
LEADERBOARD_REFRESH_SECONDS = LEADERBOARD_REFRESH_MINUTES * 60


async def refresh_turnover_leaderboard():
    """جلب إجمالي مراهنات اللاعبين من iChancy وتحديث لقطات الدوران.
    يعيد عدد السجلات المحدّثة، أو 0 عند الفشل (لا شيء يُمسح عند الفشل)."""
    try:
        users = await asyncio.to_thread(repo.get_users_with_player_ids)
        if not users:
            logger.info("🏅 Leaderboard refresh: no linked players yet.")
            return 0
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        field_name = str(bot_settings.get('turnover_field_name') or 'totalBet')
        bulk = await ichancy_api_client.get_all_players_stats_bulk(
            field_name=field_name,
        )
        if not bulk:
            logger.warning("🏅 Leaderboard refresh: bulk stats empty — skipped (بيانات البارحة تبقى سارية).")
            return 0
        cycle = lb_engine.week_monday()
        records = []
        for u in users:
            pid = str(u.get('player_id') or '').strip()
            if not pid or pid not in bulk:
                continue
            records.append({
                'player_id': pid,
                'telegram_id': str(u.get('telegram_id')),
                'username': u.get('ichancy_username') or bulk[pid].get('username') or 'لاعب',
                'turnover': bulk[pid].get('turnover', 0),
            })
        updated = await asyncio.to_thread(repo.upsert_leaderboard_snapshot_records, records, cycle)
        logger.info(f"🏅 Leaderboard refresh: {updated} records updated.")
        return updated
    except Exception as e:
        logger.error(f"🏅 Leaderboard refresh error: {e}", exc_info=True)
        return 0


async def _notify_leaderboard_winners(bot: Bot, credited_credits):
    """إشعار الفائزين الذين أُضيفت جوائزهم."""
    if not bot:
        return
    rank_emoji = {1: '🏆', 2: '🎖️', 3: '🏵️'}
    for c in credited_credits:
        try:
            await bot.send_message(
                chat_id=c['telegram_id'],
                text=(
                    f"🏆 <b>مبروك، إلك المركز {rank_emoji.get(c['rank'], c['rank'])} بلوحة المتصدرين الأسبوعية</b>\n\n"
                    "هاي تفاصيل نتيجتك وجائزتك: \n\n"
                    f"• 🎲 دورانك هالأسبوع: <code>{c['weekly_turnover']:,}</code>\n"
                    f"• 🪙 جائزتك: <code>{c['prize_syp']:,} SYP</code>\n\n"
                    "✅ انضافت الجائزة تلقائياً لرصيدك بالبوت.\n"
                    "✨ تابع لعبك لتحافظ على ترتيبك!"
                ),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"🏅 Failed to notify winner {c.get('telegram_id')}: {e}")


async def _notify_admins_leaderboard(bot: Bot, text):
    """إشعار المشرفين بملخص التسوية (نفس نمط التقرير اليومي)."""
    if not bot:
        return
    admin_ids = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]
    targets = list(admin_ids)
    log_channel_id = getattr(settings, "REPORTS_GROUP_ID", getattr(settings, "GAME_LOG_GROUP_ID", None))
    if log_channel_id:
        targets.append(str(log_channel_id))
    for target in targets:
        try:
            await bot.send_message(chat_id=target, text=text, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"🏅 Failed to send leaderboard summary to {target}: {e}")


async def settle_weekly_leaderboard(bot: Bot = None, manual=False):
    """تسوية الأسبوع الـمنصرم: أرشفة النتائج + صرف الجوائز + تدوير خطوط الأساس.

    مُصمّمة لتكون آمنة عند إعادة التشغيل الجزئي:
      - lb_last_settled_week يمنع تسوية نفس الأسبوع مرتين.
      - ON CONFLICT في الأرشفة يحمي من تكرار السجلات.
      - claim_lb_result_credit يمنع الدفع المزدوج حتى لو حدث انقطاع وسط التسوية.
    تعيد dict بنتيجة العملية لعرضها في لوحة الأدمن عند التشغيل اليدوي.
    """
    try:
        now = await asyncio.to_thread(repo.get_syria_now)
        settled_monday = lb_engine.week_monday(now) - timedelta(days=7)
        settled_label = lb_engine.week_label(settled_monday)
        new_cycle = lb_engine.week_monday(now)
        cfg = await asyncio.to_thread(repo.get_lb_config)

        if not manual and str(cfg.get('last_settled_week') or '') == settled_label:
            return {'ok': True, 'skipped': 'already_settled', 'week_start': settled_label}

        refreshed = await refresh_turnover_leaderboard()
        if refreshed == 0:
            logger.warning(f"🏅 Weekly settlement aborted ({settled_label}): refresh failed.")
            return {'ok': False, 'reason': 'refresh_failed', 'week_start': settled_label}

        snapshots = await asyncio.to_thread(repo.get_leaderboard_snapshots, cycle_start=settled_monday)
        if not snapshots:
            logger.info(f"🏅 Weekly settlement ({settled_label}): no participants, skipping rollover.")
            return {'ok': False, 'reason': 'no_participants', 'week_start': settled_label}

        standings = lb_engine.compute_standings(snapshots, min_weekly_turnover=cfg['min_weekly_turnover'], limit=50)
        winners = lb_engine.assign_prizes(standings, cfg['prize_1'], cfg['prize_2'], cfg['prize_3'])

        # 1) الأرشفة أولاً (محمية بـ ON CONFLICT → إعادة المحاولة آمنة)
        for w in winners:
            await asyncio.to_thread(repo.insert_leaderboard_result, week_start=settled_monday,
                rank=w['rank'],
                player_id=w['player_id'],
                telegram_id=w['telegram_id'],
                username=w['username'],
                weekly_turnover=w['weekly_turnover'],
                prize_syp=w['prize_syp'],
            )

        # 2) الصرف عند الطلب، مع حارس الدفع المزدوج على مستوى الصف
        credited = []
        if cfg.get('auto_credit', True):
            for row in await asyncio.to_thread(repo.get_uncredited_lb_results, settled_monday):
                if not await asyncio.to_thread(repo.claim_lb_result_credit, row['id']):
                    continue  # مسوّاة بالفعل في معاملة منافسة
                new_balance = await asyncio.to_thread(repo.credit_balance_atomic, row['telegram_id'], row['prize_syp'])
                if new_balance is None:
                    # فشل الصرف: نتراجع عن التعليم ليُعاد المحاولة لاحقاً بلا فقدان
                    await asyncio.to_thread(DatabaseManager.execute_query, "UPDATE turnover_leaderboard_results SET credited = FALSE WHERE id = %s",
                        (int(row['id']),)
                    )
                    logger.error(f"🏅 Prize credit FAILED for user {row.get('telegram_id')} (result {row['id']})")
                    continue
                row['new_balance'] = new_balance
                credited.append(row)
                logger.info(f"🏅 Prize credited: user={row['telegram_id']} rank={row['rank']} prize={row['prize_syp']:,}")
        else:
            logger.info(f"🏅 Auto credit disabled — winners archived only ({settled_label}).")

        # 3) تدوير خطوط الأساس + تثبيت التسوية (بعد نجاح الأرشفة/الصرف فقط)
        await asyncio.to_thread(repo.rollover_leaderboard_baselines, new_cycle)
        await asyncio.to_thread(repo.mark_lb_week_settled, settled_label)

        # 4) الإشعارات
        await _notify_leaderboard_winners(bot, credited)
        rank_emoji = {1: '🏆', 2: '🎖️', 3: '🏵️'}
        lines = []
        for w in winners:
            prize_txt = f" — 🪙 {w['prize_syp']:,} SYP" if w['prize_syp'] else ""
            lines.append(f"• {rank_emoji.get(w['rank'], w['rank'])} {html.escape(str(w['username']))}: <code>{w['weekly_turnover']:,}</code>{prize_txt}")
        summary = (
            "📊 <b>ملخّص تسوية لوحة المتصدرين الأسبوعية</b>\n\n"
            f"• 🗓️ الأسبوع المنتهي: <code>{html.escape(str(settled_label))}</code>\n"
            f"• 👥 المتأهلون: <code>{len(standings)}</code>\n"
            f"• 🔎 اللاعبون المتتبَّعون: <code>{len(snapshots)}</code>\n\n"
            + ("\n".join(lines) if lines else "لا فائزين هذا الأسبوع (لم يتجاوز أحد الحد الأدنى).")
            + (f"\n\n🧠 القيد التلقائي: {'مفعّل — أُضيفت الجوائز ✔️' if cfg.get('auto_credit', True) else 'موقّف — أرشفة فقط'}")
        )
        await _notify_admins_leaderboard(bot, summary)

        return {'ok': True, 'week_start': settled_label, 'winners': len(winners), 'credited': len(credited)}
    except Exception as e:
        logger.error(f"🏅 Weekly settlement error: {e}", exc_info=True)
        return {'ok': False, 'reason': 'exception', 'error': str(e)}


async def weekly_leaderboard_task(bot: Bot):
    """مجدول لوحة المتصدرين الأسبوعية (خفيف على Neon):
    - تنبيه كل 10 دقائق فقط، بدون عمل DB بالوضع الخامل.
    - تحديث الإحصائيات كل LEADERBOARD_REFRESH_MINUTES (افتراضي 180 دقيقة) عند تفعيل الوضع الأسبوعي.
    - تسوية الجوائز بتوقيت سوريا بعد منتصف ليل الأحد (اثنين 00:05) مع تعويض انقطاع حتى 48 ساعة.
    """
    await asyncio.sleep(45)  # اترك الإقلاع ومسبح الاتصالات يكتملان
    last_refresh_ts = 0.0
    logger.info(f"🏅 Weekly leaderboard scheduler started (refresh: {LEADERBOARD_REFRESH_MINUTES} min).")
    while True:
        try:
            now_ts = time.time()
            refresh_due = (now_ts - last_refresh_ts) >= LEADERBOARD_REFRESH_SECONDS

            cfg = await asyncio.to_thread(repo.get_lb_config)
            settle_due = lb_engine.settlement_due(cfg.get('last_settled_week'))

            # لا نقرأ إعدادات الميزات إلا عند الحاجة لتخفيف الحمل على Neon المجاني
            if refresh_due or settle_due:
                feats = await asyncio.to_thread(repo.get_user_features_settings)
                weekly_on = bool(feats.get('leaderboard_enabled', True)) and str(feats.get('leaderboard_type') or 'all_time') == 'weekly'
            else:
                weekly_on = False

            if weekly_on and settle_due:
                await settle_weekly_leaderboard(bot)
                last_refresh_ts = time.time()
            elif weekly_on and refresh_due:
                await refresh_turnover_leaderboard()
                last_refresh_ts = time.time()

            await asyncio.sleep(600)  # فحص خفيف كل 10 دقائق
        except asyncio.CancelledError:
            logger.info("🏅 Weekly leaderboard task cancelled.")
            raise
        except Exception as e:
            logger.error(f"🏅 Weekly leaderboard task error: {e}", exc_info=True)
            await asyncio.sleep(120)


# مراقب رصيد الكاشيرة (يتم فحصه مع الـ watchdog الرئيسي كل 5 دقائق)
last_agent_balance_alert_sent = None
last_agent_balance_value = None  # 🌟 لتخزين آخر رصيد معروف


async def check_agent_balance_periodic(bot: Bot):
    """فحص رصيد الكاشيرة بشكل دوري (يُستدعى من الـ watchdog).
    
    يقوم بـ:
    1. فحص الزيادة في الرصيد وإرسال إشعار
    2. فحص النقص عن الحد الأدنى وإرسال تنبيه
    """
    global last_agent_balance_alert_sent, last_agent_balance_value

    try:
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        current_balance = int(bot_settings.get('agent_balance', 0))

        # 🌟 فحص تغيّر الرصيد (زيادة)
        if last_agent_balance_value is not None and current_balance > last_agent_balance_value:
            # تم إضافة رصيد جديد!
            added_amount = current_balance - last_agent_balance_value
            await notify_agent_balance_increase(bot, last_agent_balance_value, current_balance, added_amount)
        elif last_agent_balance_value is not None and current_balance < last_agent_balance_value:
            # تم خصم رصيد (شحن للاعبين)
            decreased_amount = last_agent_balance_value - current_balance
            logger.info(f"📈 Agent balance decreased: {last_agent_balance_value:,} → {current_balance:,} (-{decreased_amount:,} ل.س جديدة)")

        # تحديث آخر رصيد معروف
        last_agent_balance_value = current_balance

        # فحص أرصدة كل المزودين مرة واحدة فقط كل 6 ساعات عند وجود رصيد منخفض.
        warning_bucket = int(time.time() // 21600)
        if last_agent_balance_alert_sent != warning_bucket:
            if await check_agent_balance_and_alert(bot):
                last_agent_balance_alert_sent = warning_bucket
    except Exception as e:
        logger.warning(f"Periodic agent balance check failed: {e}")


async def notify_agent_balance_increase(bot: Bot, old_balance: int, new_balance: int, added_amount: int):
    """إرسال إشعار عند زيادة رصيد الكاشيرة."""
    try:
        log_channel_id = getattr(settings, "ALERTS_GROUP_ID", getattr(settings, "GAME_LOG_GROUP_ID", None))

        notification_text = (
            "🪙 <b>تحديث رصيد الكاشيرة</b>\n\n"
            "تمت إضافة رصيد جديد إلى رصيد الكاشيرة.\n\n"
            f"• 📈 الرصيد السابق: <code>{old_balance:,} ل.س جديدة</code>\n"
            f"• ➕ القيمة المضافة: <code>+{added_amount:,} ل.س جديدة</code>\n"
            f"• 🪙 الرصيد الحالي: <code>{new_balance:,} ل.س جديدة</code>\n"
            f"• ⏰ الوقت: <code>{datetime.now().strftime('%Y-%m-%d %H:%M')}</code>\n\n"
            "✅ <i>تم تحديث الرصيد</i>"
        )

        # إرسال إلى قناة السجلات
        if log_channel_id:
            try:
                await bot.send_message(chat_id=log_channel_id, text=notification_text, parse_mode="HTML")
                logger.info("✔️ Agent balance increase notification sent to log channel")
            except Exception as e:
                logger.warning(f"Failed to send agent balance increase notification to log channel: {e}")

        # إرسال إلى المشرفين
        admin_ids = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]
        for admin_id in admin_ids:
            try:
                await bot.send_message(chat_id=admin_id, text=notification_text, parse_mode="HTML")
                logger.info(f"✔️ Agent balance increase notification sent to admin {admin_id}")
            except Exception as e:
                logger.warning(f"Failed to send agent balance increase notification to {admin_id}: {e}")

    except Exception as e:
        logger.error(f"⛔ Failed to notify agent balance increase: {e}", exc_info=True)


async def button_link_cache_refresh_task():
    """Refresh the shared menu-link cache without blocking Telegram updates."""
    while True:
        try:
            count = await asyncio.to_thread(repo.refresh_button_link_cache)
            logger.debug("Refreshed %s custom button links.", count)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not refresh custom button links; cached/fallback links remain active.")
        await asyncio.sleep(300)


cashback_tasks = []


async def daily_spin_loop():
    while True:
        try:
            count = await asyncio.to_thread(repo.grant_daily_spins)
            await asyncio.sleep(1 if count == 500 else 60)
        except Exception:
            logger.exception("Could not grant daily wheel spins")
            await asyncio.sleep(60)


async def on_startup(dispatcher: Dispatcher, bot: Bot):
    """تهيئة البوت عند بدء التشغيل."""
    global watchdog_task, ensure_webhook_task, daily_report_task, leaderboard_task, button_link_cache_task, backup_task, usd_rate_auto_task, routers_registered

    logger.info("🛫 Jude Robert is starting...")

    # ✔️ فحص الإعدادات بدون قتل العملية (المنفذ مربوط قبل هاد الكود)
    try:
        settings.validate_config()
    except ValueError as e:
        logger.critical(f"FATAL Configuration error: {e}")
        return  # منترك on_startup يخلص، المنفذ مفتوح، والمشكلة ظاهرة بلوغات

    try:
        await asyncio.to_thread(DatabaseManager.initialize_pool)
    except Exception as e:
        logger.critical(f"FATAL Failed to connect to database: {e}")
        return  # منترك on_startup يخلص، والصحة تعمل، المشكلة بلوغات

    await asyncio.to_thread(button_editor.load_config_from_db)
    await asyncio.to_thread(button_editor.seed_common_catalog)

    if not routers_registered:
        dispatcher.update.outer_middleware(SlowUpdateMiddleware())
        dispatcher.message.outer_middleware(TermsCheckMiddleware())
        dispatcher.callback_query.outer_middleware(TermsCheckMiddleware())
        from telegram_bot import group_setup
        await asyncio.to_thread(group_setup.load)
        dispatcher.include_router(group_setup.router)
        dispatcher.include_router(start.router)
        dispatcher.include_router(onboarding.router)
        dispatcher.include_router(menu.router)
        dispatcher.include_router(admin.router)
        # A free-text reply must never consume a payment, support or admin input.
        from telegram_bot.handlers import chat_replies
        dispatcher.include_router(chat_replies.router)
        routers_registered = True

    from telegram_bot import jude_cashback
    if not cashback_tasks:
        cashback_tasks.extend([
            asyncio.create_task(jude_cashback.schedule(bot)),
            asyncio.create_task(jude_cashback.deliver(bot)),
            asyncio.create_task(deliver_wallet_receipts(bot)),
            asyncio.create_task(daily_spin_loop()),
        ])

    commands = [
        BotCommand(command="start", description="🏡 القائمة الرئيسية"),
        BotCommand(command="cancel", description="⛔ إلغاء العملية الحالية"),
        BotCommand(command="home", description="↩️ العودة للقائمة الرئيسية"),
        BotCommand(command="delete", description="🧹 فكّ ربط حساب iChancy"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())

    if getattr(settings, 'WATCHDOG_ENABLED', True):
        if watchdog_task is None or watchdog_task.done():
            watchdog_task = asyncio.create_task(official_api_watchdog_task(bot))
    else:
        logger.warning("🔐 Watchdog disabled by WATCHDOG_ENABLED=false (Neon free optimization).")

    if ensure_webhook_task is None or ensure_webhook_task.done():
        ensure_webhook_task = asyncio.create_task(ensure_webhook(bot))

    # 🌟 بدء مهمة التقرير المالي اليومي
    if daily_report_task is None or daily_report_task.done():
        daily_report_task = asyncio.create_task(daily_report_scheduler(bot))
        logger.info("📈 Daily financial report scheduler started.")

    # 🌟 (Update 18) بدء مهمة لوحة المتصدرين الأسبوعية
    if leaderboard_task is None or leaderboard_task.done():
        leaderboard_task = asyncio.create_task(weekly_leaderboard_task(bot))
        logger.info("🏅 Weekly leaderboard task started.")

    if button_link_cache_task is None or button_link_cache_task.done():
        button_link_cache_task = asyncio.create_task(button_link_cache_refresh_task())

    if backup_task is None or backup_task.done():
        backup_task = asyncio.create_task(database_backup_scheduler(bot))
        logger.info("🗄️ Database backup scheduler started.")

    if usd_rate_auto_task is None or usd_rate_auto_task.done():
        usd_rate_auto_task = asyncio.create_task(usd_rate_auto_scheduler())
        logger.info("💱 SP Today exchange-rate scheduler started.")


async def on_shutdown(dispatcher: Dispatcher, bot: Bot):
    """تنظيف الموارد عند إيقاف البوت."""
    logger.info("⛔ Shutting down...")

    for task in [*cashback_tasks, watchdog_task, ensure_webhook_task, daily_report_task, leaderboard_task, button_link_cache_task, backup_task, usd_rate_auto_task]:
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    cashback_tasks.clear()
    # Do not delete the webhook during shutdown. During a rolling Render
    # deploy, the old instance can shut down after the new instance has
    # registered the same webhook and would otherwise remove the new instance's
    # webhook, leaving Telegram with queued updates and no delivery target.
    with suppress(Exception):
        await bot.session.close()


def _verify_telegram_init_data(init_data_raw):
    """🔐 التحقق الرسمي من توقيع initData المرسل من Mini App (HMAC-SHA256).

    يتبع خوارزمية Telegram الرسمية لضمان أن الطلب صادر فعلاً من تيليجرام
    وغير مُزوّر. التزوير مستحيل رياضياً لأنه يتطلب BOT_TOKEN (سرّي).

    تعيد dict بيانات المستخدم (user) إذا كان التوقيع صحيحاً، أو None إذا كان مزوّراً/منتهي الصلاحية.
    مرجع: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data_raw:
        return None

    bot_token = settings.BOT_TOKEN
    if not bot_token:
        logger.error("BOT_TOKEN missing — cannot verify Mini App initData")
        return None

    try:
        # فكّ السلسلة إلى أزواج (مفتاح=قيمة)
        parsed = urllib.parse.parse_qs(init_data_raw, keep_blank_values=True)

        # استخراج التوقيع المُرسل من تيليجرام
        received_hash = parsed.get('hash', [None])[0]
        if not received_hash:
            return None

        # بناء data_check_string: كل المفاتيح (عدا hash) مرتّبة أبجدياً، كل مفتاح على سطر "key=value"
        # ملاحظة: يجب أن تكون القيمة غير مشفّرة URL (parse_qs يفك الترميز تلقائياً) كما تشترط تيليجرام
        vk_pairs = []
        for key in parsed:
            if key == 'hash':
                continue
            vk_pairs.append(f"{key}={parsed[key][0]}")
        vk_pairs.sort()
        data_check_string = '\n'.join(vk_pairs)

        # حساب secret_key = HMAC-SHA256(key="WebAppData", message=BOT_TOKEN)
        secret_key = hmac.new(
            key=b"WebAppData",
            msg=bot_token.encode('utf-8'),
            digestmod=hashlib.sha256
        ).digest()

        # حساب التوقيع = HMAC-SHA256(key=secret_key, message=data_check_string)
        calculated_hash = hmac.new(
            key=secret_key,
            msg=data_check_string.encode('utf-8'),
            digestmod=hashlib.sha256
        ).hexdigest()

        # مقارنة آمنة ضد هجمات التوقيت (timing attack)
        if not hmac.compare_digest(calculated_hash, received_hash):
            logger.warning("🔐 Mini App initData hash mismatch — possible forgery attempt rejected.")
            return None

        # فحص إضافي: منع إعادة استخدام الطلبات القديمة (replay attack)
        # نرفض أي طلب أقدم من 24 ساعة
        auth_date_str = parsed.get('auth_date', [None])[0]
        if auth_date_str:
            try:
                auth_date = int(auth_date_str)
                if abs(time.time() - auth_date) > 86400:  # 24 ساعة
                    logger.warning(f"🔐 Mini App initData expired (auth_date={auth_date}) — rejected.")
                    return None
            except (ValueError, TypeError):
                logger.warning("🔐 Invalid auth_date in Mini App initData — rejected.")
                return None

        # استخراج بيانات المستخدم من الحقل user (JSON)
        user_json = parsed.get('user', [None])[0]
        if user_json:
            return json.loads(user_json)
        return {}
    except Exception as e:
        logger.warning(f"🔐 Mini App initData verification failed: {e}")
        return None


def _is_admin(init_data_raw):
    """🔐 التحقق من أن مستخدم Mini App هو أدمن — عبر التحقق الرسمي من توقيع Telegram أولاً."""
    user_obj = _verify_telegram_init_data(init_data_raw)
    if not user_obj:
        return False
    admin_ids = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]
    return str(user_obj.get('id', '')) in admin_ids



# ================================================================
# 🌟 (Update 20 / Perf) كاشات اللوحات والحالة — فتح الميني آب خلال ميلي ثوانٍ
# ================================================================
_DASHBOARD_CACHE = {'data': None, 'expires_at': 0.0}
DASHBOARD_CACHE_TTL = 30.0
_ICHANCY_API_STATUS_CACHE = {'alive': None, 'checked_at': 0.0}
_BOT_USERNAME_CACHE = {'username': None}
_TOTAL_BALANCE_MEMO = {'value': 0, 'expires_at': 0.0}


def _sum_bot_balance_sync():
    """مجموع أرصدة البوت مع مذكّرة 60 ثانية (الاسم القديم '_get_total_bot_balance_cached' كان بلا كاش فعلي)."""
    now = time.time()
    if _TOTAL_BALANCE_MEMO['expires_at'] > now:
        return _TOTAL_BALANCE_MEMO['value']
    conn = None
    cur = None
    total = 0
    try:
        conn = DatabaseManager.get_connection()
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(SUM(bot_balance), 0) FROM users")
        result = cur.fetchone()
        total = int(result[0]) if result else 0
    except Exception as e:
        logger.error(f"Bot balance query error: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            DatabaseManager.put_connection(conn)
    _TOTAL_BALANCE_MEMO['value'] = total
    _TOTAL_BALANCE_MEMO['expires_at'] = now + 60
    return total


async def _get_total_bot_balance_cached():
    return _sum_bot_balance_sync()


def _collect_dashboard_payload_sync():
    """جمع حمولة لوحة تحكم الأدمن — استعلامات DB فقط (صفر شبكة iChancy).
    يُستدعى عبر asyncio.to_thread حتى لا يجمّد الـ event loop طوال الجمع.
    🌟 استعلامات «اليوم» الأربعة دمجت في مسح واحد، وعداد التذاكر COUNT خفيف."""
    bot_settings = repo.get_bot_settings()
    pending = repo.get_pending_requests()
    recent = repo.get_all_transactions(10)

    pending_deposits = [{
        'id': t['id'], 'amount': float(t['amount']),
        'created_at_str': t['created_at'].strftime('%m-%d %H:%M') if t.get('created_at') else ''
    } for t in pending if t['type'] == 'deposit_bot']
    pending_withdraws = [{
        'id': t['id'], 'amount': float(t['amount']),
        'created_at_str': t['created_at'].strftime('%m-%d %H:%M') if t.get('created_at') else ''
    } for t in pending if t['type'] == 'withdraw_bot']
    oldest_pending = None
    if pending:
        candidates = [t for t in pending if t.get('created_at')]
        if candidates:
            oldest = min(candidates, key=lambda x: x.get('created_at'))
            age_minutes = max(0, int((datetime.now(oldest['created_at'].tzinfo) - oldest['created_at']).total_seconds() / 60))
            oldest_pending = {
                'id': oldest.get('id'),
                'type': oldest.get('type'),
                'age_minutes': age_minutes,
            }
    open_support_count = repo.get_open_support_tickets_count()
    active_cashier = repo.get_active_cashier_profile()
    service_gates = repo.get_service_gates()
    recent_transactions = [{
        'id': t['id'], 'type': t['type'], 'amount': float(t['amount']), 'status': t['status']
    } for t in recent[:5]]

    # 🌟 (Update 20) مجاميع «اليوم» في مسح واحد مفهرس بدل 4 مسحات —
    # مسند نطاقي SARGable يستفيد من idx_tx_created_at (نفس دلالة created_at::date = CURRENT_DATE تماماً)
    today_agg = DatabaseManager.execute_query_dict(
        """SELECT
             COALESCE(SUM(CASE WHEN type = 'deposit_bot' AND status = 'approved' THEN amount END), 0) as today_deposits,
             COALESCE(SUM(CASE WHEN type = 'withdraw_bot' AND status = 'approved' THEN amount END), 0) as today_withdraws,
             COALESCE(SUM(CASE WHEN type = 'deposit_to_game' AND status IN ('completed', 'approved') THEN amount END), 0) as today_game_deposits,
             COALESCE(SUM(CASE WHEN type IN ('deposit_to_game', 'deposit_bot') AND status IN ('completed', 'approved') AND transfer_number LIKE '%%Bonus%%' THEN amount END), 0) as today_bonus_paid
           FROM transactions
           WHERE created_at >= CURRENT_DATE AND created_at < (CURRENT_DATE + INTERVAL '1 day')""",
        fetch='one'
    ) or {}
    dep_total = float(today_agg.get('today_deposits', 0))
    wd_total = float(today_agg.get('today_withdraws', 0))
    game_dep = float(today_agg.get('today_game_deposits', 0))
    bonus_paid = float(today_agg.get('today_bonus_paid', 0))
    agent_rev_pct = float(bot_settings.get('agent_revenue_percent') or 30)
    estimated_burn = game_dep * 0.70
    estimated_revenue = estimated_burn * (agent_rev_pct / 100.0)
    net_profit = dep_total - wd_total - bonus_paid + estimated_revenue

    withdraw_raw = bot_settings.get('withdraw_commission')
    withdraw_comm_pct = float(withdraw_raw if withdraw_raw is not None else 10)
    chart_data = DatabaseManager.execute_query_dict(
        """SELECT
            d::date as date,
            COALESCE(SUM(CASE WHEN t.type = 'deposit_bot' AND t.status = 'approved' THEN t.amount ELSE 0 END), 0) as deposits,
            COALESCE(SUM(CASE WHEN t.type = 'withdraw_bot' AND t.status = 'approved' THEN t.amount ELSE 0 END), 0) as withdraws,
            COALESCE(SUM(CASE WHEN t.type = 'deposit_to_game' AND t.status IN ('completed', 'approved') THEN COALESCE(t.original_amount, t.amount) ELSE 0 END), 0) as game_dep,
            COALESCE(SUM(CASE WHEN t.type = 'withdraw_bot' AND t.status = 'approved' THEN t.amount * %s / 100.0 ELSE 0 END), 0) as withdraw_comm
           FROM generate_series(CURRENT_DATE - INTERVAL '6 days', CURRENT_DATE, '1 day') as d
           LEFT JOIN transactions t ON t.created_at >= d::date AND t.created_at < (d::date + INTERVAL '1 day')
           GROUP BY d::date ORDER BY d::date""",
        (withdraw_comm_pct,),
        fetch='all'
    ) or []
    chart_labels = [r.get('date', '').strftime('%m-%d') if hasattr(r.get('date'), 'strftime') else str(r.get('date', '')) for r in chart_data]
    chart_deposits = [float(r.get('deposits') or 0) for r in chart_data]
    chart_withdraws = [float(r.get('withdraws') or 0) for r in chart_data]
    chart_burn_rev = [float(r.get('game_dep') or 0) * 0.70 * (agent_rev_pct / 100.0) for r in chart_data]
    chart_comm_rev = [float(r.get('withdraw_comm') or 0) for r in chart_data]

    wheel_stats = {}
    try:
        wheel_stats = repo.get_wheel_stats()
    except Exception:
        pass

    cashback_stats = {}
    try:
        cashback_stats = repo.get_cashback_stats()
    except Exception:
        pass

    checkin_stats = {}
    try:
        checkin_stats = repo.get_checkin_stats()
    except Exception:
        pass

    inactive_users = DatabaseManager.execute_query(
        """SELECT COUNT(*) FROM users
           WHERE terms_accepted = TRUE
           AND telegram_id NOT IN (
               SELECT DISTINCT user_telegram_id FROM transactions
               WHERE created_at >= CURRENT_DATE - INTERVAL '7 days'
           )""",
        fetch='one'
    )
    inactive_count = int(inactive_users[0]) if inactive_users else 0

    # 🌟 (Update 20) رصيد الوكيل من الإعداد المحدَّث خلفياً من الـ watchdog (لا شبكة داخل الطلب).
    # التحديث الحي يدوياً متاح بزر «تحديث السيولة» في لوحة البوت.
    agent_balance_val = int(bot_settings.get('agent_balance', 0))
    agent_threshold = int(bot_settings.get('agent_balance_alert_threshold') if bot_settings.get('agent_balance_alert_threshold') is not None else getattr(settings, 'AGENT_BALANCE_ALERT_THRESHOLD', 100000))
    agent_balance_alert = agent_balance_val < agent_threshold

    return {
        'total_users': repo.get_total_users_count(),
        'new_users_today': repo.get_new_users_today(),
        'today_tx_count': repo.get_today_transactions_count(),
        'approved_volume': repo.get_transactions_volume('approved'),
        'total_bot_balance': _sum_bot_balance_sync(),
        'agent_balance': agent_balance_val,
        'agent_balance_alert_threshold': agent_threshold,
        'usd_buy_rate': float(bot_settings['usd_buy_rate']),
        'usd_sell_rate': float(bot_settings['usd_sell_rate']),
        'exchange_rate': int(bot_settings['exchange_rate']),
        'withdraw_commission': float(bot_settings['withdraw_commission']),
        'game_min_deposit_syp': int(bot_settings.get('game_min_deposit_syp') or 20000),
        'agent_revenue_percent': agent_rev_pct,
        'min_deposit_syp': int(bot_settings.get('min_deposit_syp') or 20000),
        'min_deposit_usd': int(bot_settings.get('min_deposit_usd') or 5),
        'min_withdraw_syp': int(bot_settings.get('min_withdraw_syp') or 25000),
        'min_withdraw_usd': int(bot_settings.get('min_withdraw_usd') or 10),
        'syp_version': 'new',
        'is_ichancy_api_alive': None,  # injected from the watchdog cache
        'pending_deposits': pending_deposits,
        'pending_withdraws': pending_withdraws,
        'recent_transactions': recent_transactions,
        'today_deposits': dep_total,
        'today_withdraws': wd_total,
        'today_game_deposits': game_dep,
        'today_bonus_paid': bonus_paid,
        'estimated_burn': estimated_burn,
        'estimated_revenue': estimated_revenue,
        'net_profit': net_profit,
        'chart_labels': chart_labels,
        'chart_deposits': chart_deposits,
        'chart_withdraws': chart_withdraws,
        'chart_burn_rev': chart_burn_rev,
        'chart_comm_rev': chart_comm_rev,
        'wheel_stats': wheel_stats,
        'cashback_stats': cashback_stats,
        'checkin_stats': checkin_stats,
        'inactive_users': inactive_count,
        'agent_balance_alert': agent_balance_alert,
        'pending_count': len(pending_deposits) + len(pending_withdraws),
        'open_support_count': open_support_count,
        'oldest_pending': oldest_pending,
        'service_gates': service_gates,
        'active_cashier_profile': _cashier_profile_json(active_cashier),
    }


async def dashboard_api_handler(request):
    """🌟 API لوحة التحكم — مكاشن 30 ثانية، وعند الفقد يجمّع بخيط جانبي غير حاجز للبوت."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)

    now = time.time()
    cached = _DASHBOARD_CACHE['data']
    if cached is not None and _DASHBOARD_CACHE['expires_at'] > now:
        return web.json_response(cached)

    try:
        data = await asyncio.to_thread(_collect_dashboard_payload_sync)
    except Exception as e:
        logger.error(f"Dashboard API error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)

    # Cached official API auth status; dashboard requests do not trigger extra network calls.
    data['is_ichancy_api_alive'] = _ICHANCY_API_STATUS_CACHE['alive']
    data['ichancy_api_checked_at'] = (
        time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_ICHANCY_API_STATUS_CACHE['checked_at']))
        if _ICHANCY_API_STATUS_CACHE['checked_at'] else None
    )

    _DASHBOARD_CACHE['data'] = data
    _DASHBOARD_CACHE['expires_at'] = time.time() + DASHBOARD_CACHE_TTL
    return web.json_response(data)



def _cashier_profile_json(profile):
    if not profile:
        return None
    return {
        'id': int(profile.get('id')),
        'name': profile.get('name') or '',
        'telegram_id': str(profile.get('telegram_id') or ''),
        'sham_syp_address': profile.get('sham_syp_address') or '',
        'sham_usd_address': profile.get('sham_usd_address') or '',
        'syriatel_address': profile.get('syriatel_address') or '',
        'is_enabled': bool(profile.get('is_enabled')),
        'created_at': profile.get('created_at').strftime('%Y-%m-%d %H:%M') if profile.get('created_at') else '',
        'updated_at': profile.get('updated_at').strftime('%Y-%m-%d %H:%M') if profile.get('updated_at') else '',
    }


def _cashier_audit_json(item):
    return {
        'id': int(item.get('id')),
        'previous_profile_id': int(item.get('previous_profile_id')) if item.get('previous_profile_id') is not None else None,
        'previous_profile_name': item.get('previous_profile_name'),
        'new_profile_id': int(item.get('new_profile_id')) if item.get('new_profile_id') is not None else None,
        'new_profile_name': item.get('new_profile_name'),
        'switched_by': str(item.get('switched_by') or ''),
        'switched_at': item.get('switched_at').strftime('%Y-%m-%d %H:%M') if item.get('switched_at') else '',
    }


def _coerce_bool(value, default=False):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_cashier_profile_payload(payload):
    data = {
        'name': str(payload.get('name') or '').strip(),
        'telegram_id': str(payload.get('telegram_id') or '').strip(),
        'sham_syp_address': str(payload.get('sham_syp_address') or '').strip(),
        'sham_usd_address': str(payload.get('sham_usd_address') or '').strip(),
        'syriatel_address': str(payload.get('syriatel_address') or '').strip(),
    }
    if not data['name'] or len(data['name']) > 120:
        return None, 'اسم المشرف غير صالح'
    for key in ('sham_syp_address', 'sham_usd_address', 'syriatel_address'):
        if not data[key] or len(data[key]) > 900:
            return None, 'يجب إدخال عناوين شام وسيريتل بصورة صحيحة'
    if data['telegram_id'] and (not data['telegram_id'].lstrip('-').isdigit() or len(data['telegram_id']) > 30):
        return None, 'Telegram ID غير صالح'
    return data, None


async def admin_settings_get_handler(request):
    """API إعدادات الأدمن للـ Mini App."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        global last_agent_balance_db_update_ts, last_agent_balance_db_value
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        agent_bal = int(bot_settings.get('agent_balance', 0) or 0)
        if agent_bal == 0 or (time.time() - last_agent_balance_db_update_ts > 120):
            try:
                live_bal = await ichancy_api_client.get_admin_balance()
                if live_bal is not None:
                    agent_bal = int(live_bal)
                    await asyncio.to_thread(repo.update_bot_settings, agent_balance=agent_bal)
                    last_agent_balance_db_value = agent_bal
                    last_agent_balance_db_update_ts = time.time()
                    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
            except Exception as e:
                logger.warning(f"Could not live refresh agent balance in settings API: {e}")

        cashier_profiles = await asyncio.to_thread(repo.list_cashier_profiles, include_disabled=True)
        active_cashier = await asyncio.to_thread(repo.get_active_cashier_profile)
        cashier_audit = await asyncio.to_thread(repo.get_cashier_switch_audit, limit=10)
        service_gates = await asyncio.to_thread(repo.get_service_gates)

        return web.json_response({
            'agent_balance': agent_bal,
            'exchange_rate': 1,
            'usd_buy_rate': float(bot_settings.get('usd_buy_rate') or 0),
            'usd_sell_rate': float(bot_settings.get('usd_sell_rate') or 0),
            'withdraw_commission': float(bot_settings.get('withdraw_commission') if bot_settings.get('withdraw_commission') is not None else 0),
            'game_min_deposit_syp': int(bot_settings.get('game_min_deposit_syp') or 20000),
            'agent_revenue_percent': float(bot_settings.get('agent_revenue_percent') or 30),
            'game_bonus_enabled': bool(bot_settings.get('game_bonus_enabled', True)),
            'game_bonus_apply_percent': float(bot_settings.get('game_bonus_apply_percent') if bot_settings.get('game_bonus_apply_percent') is not None else 10),
            'syriatel_auto_mode': str(bot_settings.get('syriatel_auto_mode') or getattr(settings, 'SYRIATEL_AUTO_MODE', 'off') or 'off'),
            'syriatel_auto_channel_id': str(getattr(settings, 'SYRIATEL_REVIEW_GROUP_ID', '') or bot_settings.get('syriatel_auto_channel_id') or ''),
            'shamcash_auto_mode': str(bot_settings.get('shamcash_auto_mode') or getattr(settings, 'SHAM_CASH_AUTO_MODE', 'off') or 'off'),
            'shamcash_auto_channel_id': str(getattr(settings, 'SHAM_CASH_REVIEW_GROUP_ID', '') or bot_settings.get('shamcash_auto_channel_id') or ''),
            'min_deposit_syp': int(bot_settings.get('min_deposit_syp') or 20000),
            'min_deposit_usd': int(bot_settings.get('min_deposit_usd') or 5),
            'min_withdraw_syp': int(bot_settings.get('min_withdraw_syp') or 25000),
            'min_withdraw_usd': int(bot_settings.get('min_withdraw_usd') or 10),
            'syp_version': 'new',
            'referrals_enabled': bool(bot_settings.get('referrals_enabled', True)),
            'agent_balance_alert_threshold': int(bot_settings.get('agent_balance_alert_threshold') if bot_settings.get('agent_balance_alert_threshold') is not None else getattr(settings, 'AGENT_BALANCE_ALERT_THRESHOLD', 100000)),
            'shamcash_balance_alert_threshold': float(bot_settings.get('shamcash_balance_alert_threshold') if bot_settings.get('shamcash_balance_alert_threshold') is not None else 5000),
            'syriatel_balance_alert_threshold': float(bot_settings.get('syriatel_balance_alert_threshold') if bot_settings.get('syriatel_balance_alert_threshold') is not None else 5000),
            'payment_addresses': await asyncio.to_thread(repo.get_all_payment_addresses),
            'button_links': await asyncio.to_thread(repo.get_all_button_links),
            'service_gates': service_gates,
            'cashier_profiles': [_cashier_profile_json(x) for x in cashier_profiles],
            'active_cashier_profile': _cashier_profile_json(active_cashier),
            'cashier_switch_audit': [_cashier_audit_json(x) for x in cashier_audit],
        })
    except Exception as e:
        logger.error(f"Admin settings GET error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def admin_settings_post_handler(request):
    """حفظ إعدادات الأدمن من الـ Mini App."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    admin_obj = _verify_telegram_init_data(init_data_raw) or {}
    admin_id = str(admin_obj.get('id') or '')
    try:
        payload = await request.json()
        action = payload.get('action')

        if action == 'update_service_gates':
            current = await asyncio.to_thread(repo.get_service_gates)
            updated = await asyncio.to_thread(repo.update_service_gates, maintenance_mode=_coerce_bool(payload.get('maintenance_mode'), current['maintenance_mode']),
                deposits_enabled=_coerce_bool(payload.get('deposits_enabled'), current['deposits_enabled']),
                withdrawals_enabled=_coerce_bool(payload.get('withdrawals_enabled'), current['withdrawals_enabled']),
                game_transfers_enabled=_coerce_bool(payload.get('game_transfers_enabled'), current['game_transfers_enabled']),
            )
            return web.json_response({'ok': True, 'service_gates': updated})

        if action == 'create_cashier_profile':
            data, error = _parse_cashier_profile_payload(payload)
            if error:
                return web.json_response({'error': error}, status=400)
            profile_id = await asyncio.to_thread(repo.create_cashier_profile, **data, created_by=admin_id)
            if not profile_id:
                return web.json_response({'error': 'تعذر إنشاء ملف المشرف'}, status=400)
            return web.json_response({'ok': True, 'profile': _cashier_profile_json(await asyncio.to_thread(repo.get_cashier_profile, profile_id))})

        if action == 'update_cashier_profile':
            profile_id = int(payload.get('profile_id'))
            data, error = _parse_cashier_profile_payload(payload)
            if error:
                return web.json_response({'error': error}, status=400)
            ok = await asyncio.to_thread(repo.update_cashier_profile, profile_id=profile_id,
                **data,
                updated_by=admin_id,
                is_enabled=_coerce_bool(payload.get('is_enabled'), True),
            )
            return web.json_response({'ok': bool(ok), 'profile': _cashier_profile_json(await asyncio.to_thread(repo.get_cashier_profile, profile_id))})

        if action == 'activate_cashier_profile':
            profile_id = int(payload.get('profile_id'))
            result = await asyncio.to_thread(repo.activate_cashier_profile, profile_id, switched_by=admin_id)
            if not result.get('ok'):
                return web.json_response({'error': 'الملف غير مكتمل أو غير صالح للتفعيل'}, status=400)
            return web.json_response({'ok': True, **result, 'active_profile': _cashier_profile_json(await asyncio.to_thread(repo.get_active_cashier_profile))})

        if action == 'delete_cashier_profile':
            profile_id = int(payload.get('profile_id'))
            result = await asyncio.to_thread(repo.delete_cashier_profile, profile_id)
            if not result.get('ok'):
                return web.json_response({'error': 'لا يمكن حذف ملف المشرف النشط'}, status=400)
            return web.json_response({'ok': True})

        if action == 'update_alert_threshold':
            try:
                thresh = int(str(payload.get('agent_balance_alert_threshold', '100000')).replace(',', ''))
                sham_thresh = Decimal(str(payload.get('shamcash_balance_alert_threshold', '5000')).replace(',', ''))
                syriatel_thresh = Decimal(str(payload.get('syriatel_balance_alert_threshold', '5000')).replace(',', ''))
            except (TypeError, ValueError, ArithmeticError):
                return web.json_response({'error': 'أدخل حدوداً رقمية صحيحة'}, status=400)
            if thresh < 0 or not sham_thresh.is_finite() or not syriatel_thresh.is_finite() or sham_thresh < 0 or syriatel_thresh < 0:
                return web.json_response({'error': 'قيمة غير صالحة'}, status=400)
            await asyncio.to_thread(
                repo.update_bot_settings,
                agent_balance_alert_threshold=thresh,
                shamcash_balance_alert_threshold=sham_thresh,
                syriatel_balance_alert_threshold=syriatel_thresh,
            )
            return web.json_response({'ok': True})

        if action == 'update_payment_limits':
            # حفظ حدود الدفع بشكل مستقل عن أسعار شراء/بيع الدولار؛
            # تعديل الحدود لا يجب أن يفشل بسبب شرط الـ spread الخاص بالأسعار.
            game_min_deposit_syp = int(str(payload.get('game_min_deposit_syp', '')).replace(',', ''))
            min_deposit_syp = int(str(payload.get('min_deposit_syp', '')).replace(',', ''))
            min_deposit_usd = int(str(payload.get('min_deposit_usd', '')).replace(',', ''))
            min_withdraw_syp = int(str(payload.get('min_withdraw_syp', '')).replace(',', ''))
            min_withdraw_usd = int(str(payload.get('min_withdraw_usd', '')).replace(',', ''))
            syp_version = 'new'
            if min_deposit_syp < 1 or min_deposit_usd < 1 or min_withdraw_syp < 1 or min_withdraw_usd < 1 or game_min_deposit_syp < 1:
                return web.json_response({'error': 'يجب أن تكون الحدود أرقاماً موجبة'}, status=400)
            await asyncio.to_thread(
                repo.update_bot_settings,
                game_min_deposit_syp=game_min_deposit_syp,
                min_deposit_syp=min_deposit_syp,
                min_deposit_usd=min_deposit_usd,
                min_withdraw_syp=min_withdraw_syp,
                min_withdraw_usd=min_withdraw_usd,
                syp_version=syp_version,
            )
            return web.json_response({'ok': True})

        if action == 'update_rates':
            exchange_rate = int(str(payload.get('exchange_rate', '')).replace(',', ''))
            usd_buy_rate = float(str(payload.get('usd_buy_rate', '')).replace(',', ''))
            usd_sell_rate = float(str(payload.get('usd_sell_rate', '')).replace(',', ''))
            withdraw_commission = float(str(payload.get('withdraw_commission', '')).replace('%', '').replace(',', ''))
            game_min_deposit_syp = int(str(payload.get('game_min_deposit_syp', '')).replace(',', ''))
            agent_revenue_percent = float(str(payload.get('agent_revenue_percent', '30')).replace('%', '').replace(',', ''))
            game_bonus_enabled_raw = payload.get('game_bonus_enabled', True)
            game_bonus_enabled = str(game_bonus_enabled_raw).lower() in ('1', 'true', 'yes', 'on') if not isinstance(game_bonus_enabled_raw, bool) else game_bonus_enabled_raw
            game_bonus_apply_percent = float(str(payload.get('game_bonus_apply_percent', '10')).replace('%', '').replace(',', '.'))
            syriatel_auto_mode = str(payload.get('syriatel_auto_mode', 'off')).strip()
            if syriatel_auto_mode not in ('off', 'verify_only', 'auto_approve'):
                syriatel_auto_mode = 'off'
            syriatel_auto_channel_id = str(payload.get('syriatel_auto_channel_id') or '').strip()
            shamcash_auto_mode = str(payload.get('shamcash_auto_mode', 'off')).strip()
            if shamcash_auto_mode not in ('off', 'verify_only', 'auto_approve'):
                shamcash_auto_mode = 'off'
            shamcash_auto_channel_id = str(payload.get('shamcash_auto_channel_id') or '').strip()
            # 🌟 حدود الإيداع والسحب الدنيا
            min_deposit_syp = int(str(payload.get('min_deposit_syp', '')).replace(',', ''))
            min_deposit_usd = int(str(payload.get('min_deposit_usd', '')).replace(',', ''))
            min_withdraw_syp = int(str(payload.get('min_withdraw_syp', '')).replace(',', ''))
            min_withdraw_usd = int(str(payload.get('min_withdraw_usd', '')).replace(',', ''))
            syp_version = 'new'
            referrals_enabled_raw = payload.get('referrals_enabled', True)
            referrals_enabled = str(referrals_enabled_raw).lower() in ('1', 'true', 'yes', 'on') if not isinstance(referrals_enabled_raw, bool) else referrals_enabled_raw
            if exchange_rate <= 0 or usd_buy_rate <= 0 or usd_sell_rate <= 0 or withdraw_commission < 0 or game_min_deposit_syp < 1 or agent_revenue_percent < 0 or game_bonus_apply_percent < 0 or game_bonus_apply_percent > 100 or min_deposit_syp < 1 or min_deposit_usd < 1 or min_withdraw_syp < 1 or min_withdraw_usd < 1:
                return web.json_response({'error': 'قيم غير صالحة'}, status=400)
            current_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
            current_buy_rate = float(current_settings.get('usd_buy_rate') or usd_buy_rate)
            current_sell_rate = float(current_settings.get('usd_sell_rate') or usd_sell_rate)
            rates_changed = (
                usd_buy_rate != current_buy_rate or usd_sell_rate != current_sell_rate
            )
            # 🔐 حماية السبريد (Update 9): سعر الإيداع يجب أن يكون أقل من سعر السحب
            # لمنع المراجحة المالية (المستخدم يودع دولار ثم يسحبه بربح).
            if rates_changed and usd_buy_rate >= usd_sell_rate:
                return web.json_response({'error': '🚧 سعر الإيداع يجب أن يكون أقل من سعر السحب لتجنب المراجحة المالية. راجع الأسعار.'}, status=400)
            await asyncio.to_thread(repo.update_bot_settings, exchange_rate=exchange_rate,
                usd_buy_rate=usd_buy_rate,
                usd_sell_rate=usd_sell_rate,
                withdraw_commission=withdraw_commission,
                game_min_deposit_syp=game_min_deposit_syp,
                agent_revenue_percent=agent_revenue_percent,
                game_bonus_enabled=game_bonus_enabled,
                game_bonus_apply_percent=game_bonus_apply_percent,
                syriatel_auto_mode=syriatel_auto_mode,
                syriatel_auto_channel_id=syriatel_auto_channel_id,
                shamcash_auto_mode=shamcash_auto_mode,
                shamcash_auto_channel_id=shamcash_auto_channel_id,
                referrals_enabled=referrals_enabled,
                min_deposit_syp=min_deposit_syp,
                min_deposit_usd=min_deposit_usd,
                min_withdraw_syp=min_withdraw_syp,
                min_withdraw_usd=min_withdraw_usd,
                syp_version=syp_version,
                disable_usd_rate_auto=rates_changed,
            )
            return web.json_response({'ok': True})

        if action == 'update_payment_address':
            method = payload.get('method')
            address = (payload.get('address') or '').strip()
            if method not in repo.PAYMENT_METHOD_LABELS:
                return web.json_response({'error': 'طريقة دفع غير معروفة'}, status=400)
            if not address:
                return web.json_response({'error': 'العنوان فارغ'}, status=400)
            if len(address) > 900:
                return web.json_response({'error': 'العنوان طويل جداً'}, status=400)
            await asyncio.to_thread(repo.set_payment_address, method, address, updated_by='miniapp')
            return web.json_response({'ok': True})

        if action == 'reset_payment_address':
            method = payload.get('method')
            if method not in repo.PAYMENT_METHOD_LABELS:
                return web.json_response({'error': 'طريقة دفع غير معروفة'}, status=400)
            await asyncio.to_thread(repo.reset_payment_address, method)
            return web.json_response({'ok': True})


        if action == 'update_button_link':
            key = payload.get('key')
            url = (payload.get('url') or '').strip()
            if key not in repo.BUTTON_LINK_LABELS:
                return web.json_response({'error': 'زر غير معروف'}, status=400)
            if not url:
                return web.json_response({'error': 'الرابط فارغ'}, status=400)
            if len(url) > 900 or not (url.startswith('http://') or url.startswith('https://')):
                return web.json_response({'error': 'الرابط غير صالح'}, status=400)
            await asyncio.to_thread(repo.set_button_link, key, url, updated_by='miniapp')
            return web.json_response({'ok': True})

        if action == 'reset_button_link':
            key = payload.get('key')
            if key not in repo.BUTTON_LINK_LABELS:
                return web.json_response({'error': 'زر غير معروف'}, status=400)
            await asyncio.to_thread(repo.reset_button_link, key)
            return web.json_response({'ok': True})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'صيغة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin settings POST error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)



def _parse_ichancy_date(value):
    if not value:
        return None
    text = str(value).replace('\xa0', ' ').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y/%m/%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt)
        except Exception:
            pass
    return None


def _money(value):
    try:
        return Decimal(str(value).replace(',', '').strip())
    except Exception:
        return Decimal('0')


def _summarize_agent_transactions(records):
    players = {}
    total_to_players = Decimal('0')
    total_from_players = Decimal('0')
    bot_to_players = Decimal('0')
    bot_from_players = Decimal('0')
    manual_to_players = Decimal('0')
    manual_from_players = Decimal('0')
    latest = []

    for r in records or []:
        if str(r.get('transferStatus', '')).lower() != 'success':
            continue
        amount = _money(r.get('amount'))
        abs_amount = abs(amount)
        username = r.get('toUserName') or 'unknown'
        user_id = str(r.get('toUserId') or '')
        key = user_id or username
        comment = r.get('transferComment') or ''
        is_bot = 'Caesar_Bot' in comment
        direction = 'to_player' if amount > 0 else 'from_player'

        p = players.setdefault(key, {
            'key': key,
            'toUserName': username,
            'toUserId': user_id,
            'deposit_to_player': 0.0,
            'withdraw_from_player': 0.0,
            'net': 0.0,
            'operations_count': 0,
            'bot_operations_count': 0,
            'manual_operations_count': 0,
            'last_operation_at': '',
        })
        if direction == 'to_player':
            total_to_players += abs_amount
            p['deposit_to_player'] += float(abs_amount)
            if is_bot:
                bot_to_players += abs_amount
            else:
                manual_to_players += abs_amount
        else:
            total_from_players += abs_amount
            p['withdraw_from_player'] += float(abs_amount)
            if is_bot:
                bot_from_players += abs_amount
            else:
                manual_from_players += abs_amount
        p['net'] = p['withdraw_from_player'] - p['deposit_to_player']
        p['operations_count'] += 1
        if is_bot:
            p['bot_operations_count'] += 1
        else:
            p['manual_operations_count'] += 1
        dt = _parse_ichancy_date(r.get('date'))
        if dt and (not p['last_operation_at'] or dt > _parse_ichancy_date(p['last_operation_at'])):
            p['last_operation_at'] = dt.strftime('%Y-%m-%d %H:%M:%S')

        latest.append({
            'transactionId': r.get('transactionId'),
            'toUserName': username,
            'toUserId': user_id,
            'type': 'شحن للّاعب' if direction == 'to_player' else 'سحب من اللاعب',
            'amount': float(abs_amount),
            'signed_amount': float(amount),
            'date': str(r.get('date') or '').replace('\xa0', ' '),
            'source': 'bot' if is_bot else 'manual',
            'comment': comment,
            'beforeBalance': r.get('beforeBalance'),
            'afterBalance': r.get('afterBalance'),
        })

    players_list = sorted(players.values(), key=lambda x: x['operations_count'], reverse=True)
    latest.sort(key=lambda x: _parse_ichancy_date(x.get('date')) or datetime.min, reverse=True)
    return {
        'summary': {
            'total_deposit_to_players': float(total_to_players),
            'total_withdraw_from_players': float(total_from_players),
            'net_movement': float(total_from_players - total_to_players),
            'bot_deposit_to_players': float(bot_to_players),
            'bot_withdraw_from_players': float(bot_from_players),
            'manual_deposit_to_players': float(manual_to_players),
            'manual_withdraw_from_players': float(manual_from_players),
            'operations_count': len(latest),
            'players_count': len(players_list),
        },
        'players': players_list,
        'latest_transactions': latest[:50],
    }


async def admin_agent_finance_handler(request):
    """تقرير حركات الكاشيرة/الوكيل للـ Mini App."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    try:
        now = datetime.now()
        default_from = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        from_date = payload.get('from') or default_from.strftime('%Y/%m/%d %H:%M:%S')
        to_date = payload.get('to') or now.strftime('%Y/%m/%d %H:%M:%S')
        limit = min(int(payload.get('limit') or 1000), 1000)
        raw = await ichancy_api_client.get_agent_transaction_list(
            from_date,
            to_date,
            limit=limit,
            start=0,
            is_to_me=False,
        )
        result = raw.get('result') if isinstance(raw, dict) else {}
        records = result.get('records', []) if isinstance(result, dict) else []
        data = _summarize_agent_transactions(records)
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        revenue_percent = float(bot_settings.get('agent_revenue_percent') or 30)

        # مطابقة لاعبي الكاشيرة مع مستخدمي البوت ثم جلب الرصيد الحالي لحساب الحرق و Revenue.
        matched_count = 0
        unmatched_count = 0
        current_balance_total = Decimal('0')
        burn_positive_total = Decimal('0')
        player_profit_total = Decimal('0')
        revenue_total = Decimal('0')

        # حد أمان حتى لا نضغط على iChancy إذا كان التقرير كبيراً جداً.
        max_balance_fetch = min(int(payload.get('balance_limit') or 60), 100)
        fetched_balances = 0

        for p in data.get('players', []):
            matched_user = await asyncio.to_thread(repo.get_user_by_ichancy_identity, player_id=p.get('toUserId'),
                ichancy_username=p.get('toUserName')
            )
            if not matched_user:
                p['matched'] = False
                p['current_balance'] = None
                p['burn'] = None
                p['revenue'] = None
                unmatched_count += 1
                continue

            p['matched'] = True
            p['telegram_id'] = str(matched_user.get('telegram_id'))
            p['telegram_username'] = matched_user.get('telegram_username')
            p['bot_player_id'] = matched_user.get('player_id')
            matched_count += 1

            if fetched_balances >= max_balance_fetch:
                p['current_balance'] = int(matched_user.get('game_balance') or 0)
                p['balance_source'] = 'cached'
            else:
                current_balance = await ichancy_api_client.get_player_balance(
                    matched_user.get('player_id'),
                )
                if current_balance is not None:
                    await asyncio.to_thread(repo.update_user_game_balance, matched_user.get('telegram_id'), current_balance)
                    p['current_balance'] = int(current_balance)
                    p['balance_source'] = 'live'
                else:
                    p['current_balance'] = int(matched_user.get('game_balance') or 0)
                    p['balance_source'] = 'cached'
                fetched_balances += 1

            deposit = Decimal(str(p.get('deposit_to_player') or 0))
            withdraw = Decimal(str(p.get('withdraw_from_player') or 0))
            balance = Decimal(str(p.get('current_balance') or 0))
            burn = deposit - withdraw - balance
            revenue = (burn * Decimal(str(revenue_percent)) / Decimal('100')) if burn > 0 else Decimal('0')

            p['burn'] = float(burn)
            p['revenue'] = float(revenue)

            current_balance_total += balance
            if burn > 0:
                burn_positive_total += burn
                revenue_total += revenue
            elif burn < 0:
                player_profit_total += abs(burn)

        data['agent_revenue_percent'] = revenue_percent
        data['burn_summary'] = {
            'matched_players': matched_count,
            'unmatched_players': unmatched_count,
            'balances_fetched_live': fetched_balances,
            'current_balance_total': float(current_balance_total),
            'burn_positive_total': float(burn_positive_total),
            'player_profit_total': float(player_profit_total),
            'net_burn': float(burn_positive_total - player_profit_total),
            'estimated_revenue': float(revenue_total),
        }
        data['from'] = from_date
        data['to'] = to_date
        data['total_records_count'] = int(result.get('totalRecordsCount') or len(records)) if isinstance(result, dict) else len(records)
        data['note'] = 'الحرق = الشحن - السحب - الرصيد الحالي. Revenue = الحرق الموجب × نسبة الوكيل.'
        return web.json_response(data)
    except Exception as e:
        logger.error(f"Admin agent finance error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)



def _format_uptime(seconds):
    seconds = int(seconds or 0)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days} يوم و {hours} ساعة"
    if hours:
        return f"{hours} ساعة و {minutes} دقيقة"
    return f"{minutes} دقيقة"


async def admin_health_handler(request):
    """حالة النظام: السيرفر، Neon، Webhook، iChancy، والكاشيرة."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)

    bot = request.app.get('bot')
    checks = {}

    # Server
    checks['server'] = {
        'ok': True,
        'uptime_seconds': int(time.time() - SERVER_START_TS),
        'uptime_text': _format_uptime(time.time() - SERVER_START_TS),
        'server_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }

    # Database latency
    conn = None
    cur = None
    try:
        t0 = time.perf_counter()
        conn = await asyncio.to_thread(DatabaseManager.get_connection)
        cur = conn.cursor()
        cur.execute('SELECT 1')
        cur.fetchone()
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        checks['database'] = {'ok': True, 'latency_ms': latency_ms}
    except Exception as e:
        checks['database'] = {'ok': False, 'error': str(e)[:300]}
    finally:
        if cur:
            cur.close()
        if conn:
            await asyncio.to_thread(DatabaseManager.put_connection, conn)

    # Webhook
    try:
        if bot:
            wh = await bot.get_webhook_info()
            checks['webhook'] = {
                'ok': bool(wh.url),
                'url': wh.url,
                'pending_update_count': wh.pending_update_count,
                'last_error_date': wh.last_error_date,
                'last_error_message': wh.last_error_message,
            }
        else:
            checks['webhook'] = {'ok': False, 'error': 'bot unavailable'}
    except Exception as e:
        checks['webhook'] = {'ok': False, 'error': str(e)[:300]}

    # iChancy official API token session
    try:
        is_valid = await ichancy_api_client.check_session_validity()
        checks['ichancy'] = {
            'ok': bool(is_valid),
            'message': 'رموز API نشطة والتجديد تلقائي.' if is_valid else 'تعذّر تجديد الرمز؛ تحقق من بيانات دخول الوكيل وصلاحياته.',
        }
    except Exception as e:
        checks['ichancy'] = {'ok': False, 'error': str(e)[:300]}

    # Cashier endpoint quick ping
    try:
        now = datetime.now()
        from_date = (now - timedelta(days=1)).strftime('%Y/%m/%d %H:%M:%S')
        to_date = now.strftime('%Y/%m/%d %H:%M:%S')
        raw = await ichancy_api_client.get_agent_transaction_list(
            from_date,
            to_date,
            limit=1,
            start=0,
            is_to_me=False,
        )
        result = raw.get('result') if isinstance(raw, dict) else {}
        checks['cashier'] = {
            'ok': bool(raw.get('status')) if isinstance(raw, dict) else False,
            'total_records_count': int(result.get('totalRecordsCount') or 0) if isinstance(result, dict) else 0,
        }
    except Exception as e:
        checks['cashier'] = {'ok': False, 'error': str(e)[:300]}

    # Quick DB stats
    try:
        checks['stats'] = {
            'total_users': await asyncio.to_thread(repo.get_total_users_count),
            'pending_requests': len(await asyncio.to_thread(repo.get_pending_transactions)),
            'today_tx': await asyncio.to_thread(repo.get_today_transactions_count),
        }
    except Exception as e:
        checks['stats'] = {'error': str(e)[:300]}

    return web.json_response(checks)


async def admin_neon_handler(request):
    """📈 مقاييس Neon (الخطة المجانية) — endpoint منفصل بكاش 15 دقيقة.

    مفصول عمداً عن admin_health_handler كي لا يتسبّب بطء/تعطّل Neon الخارجي
    في إبطاء أو تعطيل فحص الصحة المحلي السريع.
    """
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)

    try:
        # نمرّر جلسة aiohttp المشتركة (يديرها aiogram) إن وُجدت لتفادي فتح جلسة لكل طلب
        session = request.app.get('neon_session')
        data = await get_neon_metrics(session=session)
        status = 200 if data.get('ok') else 502
        return web.json_response(data, status=status)
    except Exception as e:
        logger.error(f"Neon metrics handler error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': 'خطأ داخلي'}, status=500)


async def admin_render_handler(request):
    """📈 حالة خدمة Render (الخطة المجانية) — endpoint منفصل بكاش 60 ثانية."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)

    try:
        # نعيد استخدام نفس جلسة aiohttp المشتركة (المُستخدمة لـ Neon)
        session = request.app.get('neon_session')
        data = await get_render_metrics(session=session)
        status = 200 if data.get('ok') else 502
        return web.json_response(data, status=status)
    except Exception as e:
        logger.error(f"Render metrics handler error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': 'خطأ داخلي'}, status=500)


def _broadcast_text(title, message, message_type='announcement'):
    icons = {
        'announcement': '📣',
        'alert': '🚧',
        'maintenance': '🛠️',
        'offer': '🧧',
        'update': '✨',
    }
    icon = icons.get(message_type, '📣')
    title = (title or 'تنبيه من الإدارة').strip()
    message = (message or '').strip()
    return f"{icon} <b>{html.escape(title)}</b>\n\n{html.escape(message)}"


async def admin_broadcast_handler(request):
    """إرسال جماعي آمن من لوحة الأدمن."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    bot = request.app.get('bot')
    if not bot:
        return web.json_response({'error': 'bot unavailable'}, status=500)
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    action = payload.get('action') or 'count'
    audience = payload.get('audience') or 'all'
    title = (payload.get('title') or '').strip()
    message = (payload.get('message') or '').strip()
    message_type = payload.get('message_type') or 'announcement'

    if action == 'count':
        targets = await asyncio.to_thread(repo.get_broadcast_targets, audience=audience, limit=20000)
        return web.json_response({'ok': True, 'count': len(targets)})

    if not message:
        return web.json_response({'error': 'نص الرسالة فارغ'}, status=400)
    if len(message) > 3500:
        return web.json_response({'error': 'الرسالة طويلة جداً'}, status=400)

    text = _broadcast_text(title, message, message_type)
    admin_ids = [item.strip() for item in str(getattr(settings, 'ADMIN_IDS', settings.ADMIN_ID)).split(',') if item.strip()]

    if action == 'test':
        sent = 0
        failed = 0
        errors = []
        for admin_id in admin_ids:
            try:
                await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
                sent += 1
            except Exception as e:
                failed += 1
                errors.append(str(e)[:200])
        return web.json_response({'ok': True, 'sent': sent, 'failed': failed, 'errors': errors[:3]})

    if action != 'send':
        return web.json_response({'error': 'إجراء غير معروف'}, status=400)

    targets = await asyncio.to_thread(repo.get_broadcast_targets, audience=audience, limit=20000)
    broadcast_id = await asyncio.to_thread(repo.create_broadcast, title, message, audience, message_type, created_by='miniapp', total_targets=len(targets))
    await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'sending', started=True)

    sent = 0
    failed = 0
    last_error = None
    # إرسال تدريجي لتفادي حدود Telegram
    for telegram_id in targets:
        try:
            await bot.send_message(chat_id=telegram_id, text=text, parse_mode="HTML")
            sent += 1
        except Exception as e:
            failed += 1
            last_error = str(e)[:300]
        if (sent + failed) % 25 == 0:
            await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'sending', sent_count=sent, failed_count=failed, last_error=last_error)
        await asyncio.sleep(0.18)

    await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'finished', sent_count=sent, failed_count=failed, last_error=last_error, finished=True)
    return web.json_response({'ok': True, 'broadcast_id': broadcast_id, 'total': len(targets), 'sent': sent, 'failed': failed, 'last_error': last_error})


async def admin_broadcasts_recent_handler(request):
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    rows = await asyncio.to_thread(repo.get_recent_broadcasts, 10)
    out = []
    for r in rows:
        out.append({
            'id': r.get('id'), 'title': r.get('title'), 'audience': r.get('audience'),
            'message_type': r.get('message_type'), 'status': r.get('status'),
            'total_targets': r.get('total_targets'), 'sent_count': r.get('sent_count'),
            'failed_count': r.get('failed_count'),
            'created_at': r.get('created_at').strftime('%Y-%m-%d %H:%M') if r.get('created_at') else '',
            'last_error': r.get('last_error')
        })
    return web.json_response({'items': out})



def _tx_to_json(tx):
    return {
        'id': tx.get('id'),
        'type': tx.get('type'),
        'payment_method': tx.get('payment_method'),
        'amount': float(tx.get('amount') or 0),
        'status': tx.get('status'),
        'created_at': tx.get('created_at').strftime('%Y-%m-%d %H:%M') if tx.get('created_at') else '',
        'original_amount': float(tx.get('original_amount') or 0) if tx.get('original_amount') is not None else None,
        'original_currency': tx.get('original_currency'),
        'description': tx.get('transfer_number'),
    }


def _user_to_json(user):
    if not user:
        return None
    return {
        'telegram_id': str(user.get('telegram_id')),
        'telegram_username': user.get('telegram_username'),
        'ichancy_username': user.get('ichancy_username'),
        'player_id': user.get('player_id'),
        'bot_balance': int(user.get('bot_balance') or 0),
        'game_balance': int(user.get('game_balance') or 0),
        'terms_accepted': bool(user.get('terms_accepted')),
        'is_banned': bool(user.get('is_banned')),
        'created_at': user.get('created_at').strftime('%Y-%m-%d %H:%M') if user.get('created_at') else '',
    }


async def admin_users_handler(request):
    """مركز المستخدمين في Mini App: بحث، تفاصيل، رسالة، تعديل رصيد، تحديث رصيد اللعبة."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    bot = request.app.get('bot')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'search'

    try:
        if action == 'search':
            query = (payload.get('query') or '').strip()
            if not query:
                return web.json_response({'users': []})
            users = await asyncio.to_thread(repo.search_user, query)
            return web.json_response({'users': [_user_to_json(u) for u in users]})

        if action == 'detail':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            user = await asyncio.to_thread(repo.get_user, telegram_id)
            if not user:
                return web.json_response({'error': 'المستخدم غير موجود'}, status=404)
            history = await asyncio.to_thread(repo.get_user_transactions_history, telegram_id, limit=20)
            stats = await asyncio.to_thread(repo.get_transaction_stats_for_user, telegram_id)
            return web.json_response({
                'user': _user_to_json(user),
                'stats': stats,
                'history': [_tx_to_json(tx) for tx in history],
            })

        if action == 'message':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            text = (payload.get('message') or '').strip()
            if not telegram_id or not text:
                return web.json_response({'error': 'بيانات ناقصة'}, status=400)
            if len(text) > 3500:
                return web.json_response({'error': 'الرسالة طويلة جداً'}, status=400)
            await bot.send_message(chat_id=telegram_id, text=f"📨 <b>رسالة من الإدارة</b>\n\n{html.escape(text)}", parse_mode="HTML")
            return web.json_response({'ok': True})

        if action in ('adjust_balance', 'add_balance', 'remove_balance'):
            telegram_id = str(payload.get('telegram_id') or '').strip()
            raw_delta = int(str(payload.get('amount') if action != 'adjust_balance' else payload.get('delta') or '0').replace(',', ''))
            delta = abs(raw_delta) if action == 'add_balance' else (-abs(raw_delta) if action == 'remove_balance' else raw_delta)
            if not telegram_id or delta == 0:
                return web.json_response({'error': 'أدخل قيمة موجبة'} if action != 'adjust_balance' else {'error': 'أدخل قيمة موجبة أو سالبة'}, status=400)
            admin_obj = _verify_telegram_init_data(init_data_raw) or {}
            result = await asyncio.to_thread(repo.admin_adjust_user_balance, telegram_id, delta, admin_obj.get('id'))
            if not result:
                return web.json_response({'error': 'فشل تعديل الرصيد. قد يصبح الرصيد سالباً أو المستخدم غير موجود.'}, status=400)
            user = await asyncio.to_thread(repo.get_user, telegram_id)
            try:
                sign = '+' if delta > 0 else ''
                await bot.send_message(chat_id=telegram_id, text=(
                    "💳 <b>تم تحديث رصيدك بالبوت</b>\n\n"
                    f"• التغيير: <code>{sign}{delta:,} SYP</code>\n"
                    f"• رصيدك الحالي: <code>{int(user.get('bot_balance') or 0):,} ل.س جديدة</code>"
                ), parse_mode="HTML")
            except Exception:
                pass
            return web.json_response({'ok': True, 'user': _user_to_json(user), 'delta': delta})

        if action in ('ban', 'unban'):
            telegram_id = str(payload.get('telegram_id') or '').strip()
            if not telegram_id:
                return web.json_response({'error': 'معرف المستخدم ناقص'}, status=400)
            banned = action == 'ban'
            if not await asyncio.to_thread(repo.set_user_banned, telegram_id, banned):
                return web.json_response({'error': 'المستخدم غير موجود'}, status=404)
            invalidate_user_status_cache(telegram_id)
            try:
                await bot.send_message(chat_id=telegram_id, text=(
                "🚫 <b>تم إيقاف حسابك عن استخدام البوت</b>\n\n"
                "ما عاد فيك تستخدم خدمات البوت حالياً."
                if banned else
                "✅ <b>تم رفع الإيقاف عن حسابك</b>\n\n"
                "فينيك ترجع تستخدم خدمات البوت من جديد."
            ), parse_mode="HTML")
            except Exception:
                pass
            return web.json_response({'ok': True, 'is_banned': banned, 'user': _user_to_json(await asyncio.to_thread(repo.get_user, telegram_id))})

        if action == 'history':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            user = await asyncio.to_thread(repo.get_user, telegram_id)
            if not user:
                return web.json_response({'error': 'المستخدم غير موجود'}, status=404)
            limit = min(max(int(payload.get('limit') or 100), 1), 200)
            history = await asyncio.to_thread(repo.get_user_transactions_history, telegram_id, limit=limit)
            return web.json_response({'user': _user_to_json(user), 'history': [_tx_to_json(tx) for tx in history]})

        if action == 'set_balance':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            new_balance = int(str(payload.get('new_balance') or '0').replace(',', ''))
            if new_balance < 0:
                return web.json_response({'error': 'الرصيد لا يمكن أن يكون سالباً'}, status=400)
            ok = await asyncio.to_thread(repo.set_user_balance, telegram_id, new_balance)
            if not ok:
                return web.json_response({'error': 'فشل تعيين الرصيد'}, status=400)
            return web.json_response({'ok': True, 'user': _user_to_json(await asyncio.to_thread(repo.get_user, telegram_id))})

        if action == 'refresh_game_balance':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            user = await asyncio.to_thread(repo.get_user, telegram_id)
            if not user or not user.get('player_id'):
                return web.json_response({'error': 'المستخدم غير مرتبط بحساب iChancy'}, status=400)
            balance = await ichancy_api_client.get_player_balance(
                user.get('player_id'),
            )
            if balance is not None:
                await asyncio.to_thread(repo.update_user_game_balance, telegram_id, balance)
                cached_bal = int(balance)
            else:
                cached_bal = int(user.get('game_balance') or 0)
            user = await asyncio.to_thread(repo.get_user, telegram_id)
            return web.json_response({'ok': True, 'game_balance': cached_bal, 'user': _user_to_json(user)})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin users center error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)



def _request_tx_to_json(tx):
    user = repo.get_user(tx.get('user_telegram_id')) if tx and tx.get('user_telegram_id') else None
    return {
        'id': tx.get('id'),
        'user_telegram_id': str(tx.get('user_telegram_id')),
        'telegram_username': user.get('telegram_username') if user else None,
        'ichancy_username': user.get('ichancy_username') if user else None,
        'player_id': user.get('player_id') if user else None,
        'type': tx.get('type'),
        'payment_method': tx.get('payment_method'),
        'amount': float(tx.get('amount') or 0),
        'status': tx.get('status'),
        'transfer_number': tx.get('transfer_number'),
        'rejection_reason': tx.get('rejection_reason'),
        'reviewed_by': tx.get('reviewed_by'),
        'reviewed_at': tx.get('reviewed_at').strftime('%Y-%m-%d %H:%M') if tx.get('reviewed_at') else '',
        'created_at': tx.get('created_at').strftime('%Y-%m-%d %H:%M') if tx.get('created_at') else '',
        'original_amount': float(tx.get('original_amount') or 0) if tx.get('original_amount') is not None else None,
        'original_currency': tx.get('original_currency'),
        'converted_amount_syp': float(tx.get('converted_amount_syp') or 0) if tx.get('converted_amount_syp') is not None else None,
        'cashier_profile_id': int(tx.get('cashier_profile_id')) if tx.get('cashier_profile_id') is not None else None,
        'cashier_profile_name': tx.get('cashier_profile_name'),
        'payment_destination': tx.get('payment_destination'),
    }


async def admin_requests_handler(request):
    """مركز الطلبات في Mini App: عرض وبحث ومراسلة المستخدم. الاعتماد/الرفض يبقى من قناة المراجعة حالياً للأمان."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    bot = request.app.get('bot')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'list'

    try:
        if action == 'list':
            pending = await asyncio.to_thread(repo.get_pending_transactions)
            recent = await asyncio.to_thread(repo.get_all_transactions, int(payload.get('limit') or 30))
            pending_deposits = [t for t in pending if t.get('type') == 'deposit_bot']
            pending_withdraws = [t for t in pending if t.get('type') == 'withdraw_bot']
            return web.json_response({
                'summary': {
                    'pending_total': len(pending),
                    'pending_deposits': len(pending_deposits),
                    'pending_withdraws': len(pending_withdraws),
                    'today_tx': await asyncio.to_thread(repo.get_today_transactions_count),
                    'approved_volume': await asyncio.to_thread(repo.get_transactions_volume, 'approved'),
                },
                'pending': [_request_tx_to_json(t) for t in pending[:50]],
                'recent': [_request_tx_to_json(t) for t in recent[:50]],
            })

        if action == 'detail':
            tx_id = int(payload.get('tx_id'))
            tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
            if not tx:
                return web.json_response({'error': 'الطلب غير موجود'}, status=404)
            user = await asyncio.to_thread(repo.get_user, tx.get('user_telegram_id'))
            history = await asyncio.to_thread(repo.get_user_transactions_history, tx.get('user_telegram_id'), limit=10) if user else []
            return web.json_response({
                'transaction': _request_tx_to_json(tx),
                'user': _user_to_json(user) if user else None,
                'history': [_tx_to_json(h) for h in history],
            })

        if action == 'search':
            q = str(payload.get('query') or '').strip().lstrip('#')
            if not q:
                return web.json_response({'items': []})
            try:
                tx_id = int(q)
                tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
                return web.json_response({'items': [_request_tx_to_json(tx)] if tx else []})
            except ValueError:
                users = await asyncio.to_thread(repo.search_user, q)
                items = []
                for u in users[:5]:
                    items.extend(await asyncio.to_thread(repo.get_user_transactions_history, u['telegram_id'], limit=10) or [])
                return web.json_response({'items': [_request_tx_to_json(t) for t in items[:30]]})

        if action == 'message_user':
            telegram_id = str(payload.get('telegram_id') or '').strip()
            text = (payload.get('message') or '').strip()
            if not telegram_id or not text:
                return web.json_response({'error': 'بيانات ناقصة'}, status=400)
            await bot.send_message(chat_id=telegram_id, text=(
                "📨 <b>رسالة من الإدارة بخصوص طلبك</b>\n\n"
                "في تحديث أو توضيح بخصوص طلبك: \n\n"
                f"{html.escape(text)}"
            ), parse_mode="HTML")
            return web.json_response({'ok': True})

        if action == 'delete_transaction':
            tx_id = int(payload.get('tx_id'))
            refund_raw = payload.get('refund', False)
            refund = str(refund_raw).lower() in ('1', 'true', 'yes', 'on') if not isinstance(refund_raw, bool) else refund_raw
            result = await asyncio.to_thread(repo.delete_transaction_safe, tx_id, refund=refund)
            if not result.get('ok'):
                return web.json_response({'error': 'تعذر حذف الطلب'}, status=400)
            return web.json_response({'ok': True, 'refunded': result.get('refunded', 0)})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin requests center error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)



def _bonus_rule_to_json(rule):
    return {
        'id': rule.get('id'),
        'title': rule.get('title'),
        'percent': float(rule.get('percent') or 0),
        'payment_method': rule.get('payment_method'),
        'min_amount_syp': float(rule.get('min_amount_syp') or 0),
        'max_bonus_syp': float(rule.get('max_bonus_syp') or 0),
        'first_deposit_only': bool(rule.get('first_deposit_only', False)),
        'is_active': bool(rule.get('is_active')),
        'created_by': rule.get('created_by'),
        'created_at': rule.get('created_at').strftime('%Y-%m-%d %H:%M') if rule.get('created_at') else '',
        'disabled_at': rule.get('disabled_at').strftime('%Y-%m-%d %H:%M') if rule.get('disabled_at') else '',
    }


def _ref_commission_to_json(item):
    return {
        'id': item.get('id'),
        'referrer_telegram_id': str(item.get('referrer_telegram_id')),
        'referrer_username': item.get('referrer_username'),
        'referrer_ichancy_username': item.get('referrer_ichancy_username'),
        'referred_telegram_id': str(item.get('referred_telegram_id')),
        'referred_username': item.get('referred_username'),
        'referred_ichancy_username': item.get('referred_ichancy_username'),
        'transaction_id': item.get('transaction_id'),
        'deposit_amount_syp': int(item.get('deposit_amount_syp') or 0),
        'active_referrals_count': int(item.get('active_referrals_count') or 0),
        'commission_percent': float(item.get('commission_percent') or 0),
        'commission_amount': int(item.get('commission_amount') or 0),
        'status': item.get('status'),
        'created_at': item.get('created_at').strftime('%Y-%m-%d %H:%M') if item.get('created_at') else '',
    }


async def admin_bonuses_handler(request):
    """إدارة البونصات والإحالات من Mini App."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'summary'

    try:
        if action == 'summary':
            bot_settings = await asyncio.to_thread(repo.get_bot_settings)
            rules = await asyncio.to_thread(repo.get_all_bonus_rules, limit=100)
            active_rules = [r for r in rules if r.get('is_active')]
            referral_summary = await asyncio.to_thread(repo.get_referral_summary)
            top_referrers = await asyncio.to_thread(repo.get_top_referrers, limit=int(payload.get('limit') or 10))
            recent_commissions = await asyncio.to_thread(repo.get_recent_referral_commissions, limit=20)
            affiliate_summary = await asyncio.to_thread(repo.get_affiliate_commissions_summary, limit=10)
            return web.json_response({
                'settings': {
                    'referrals_enabled': bool(bot_settings.get('referrals_enabled', True)),
                },
                'bonus_summary': {
                    'total_rules': len(rules),
                    'active_rules': len(active_rules),
                },
                'referral_summary': {
                    'total_referrals': int(referral_summary.get('total_referrals') or 0),
                    'active_referrals': int(referral_summary.get('active_referrals') or 0),
                    'top_percent_now': await asyncio.to_thread(repo.get_referral_percent_by_active_count, int(referral_summary.get('active_referrals') or 0)),
                    'total_commissions_paid': await asyncio.to_thread(repo.get_total_referral_commissions_sum),
                    'affiliate_total_paid': int(affiliate_summary.get('total_paid') or 0),
                    'affiliate_pending_active_referrals': int(affiliate_summary.get('pending_active_referrals') or 0),
                },
                'affiliate_summary': {
                    'total_paid': int(affiliate_summary.get('total_paid') or 0),
                    'pending_active_referrals': int(affiliate_summary.get('pending_active_referrals') or 0),
                    'recent': [{
                        'referrer_telegram_id': str(x.get('referrer_telegram_id')),
                        'referrer_username': x.get('referrer_username'),
                        'referred_telegram_id': str(x.get('referred_telegram_id')),
                        'referred_username': x.get('referred_username'),
                        'week_start': str(x.get('week_start')),
                        'net_loss': int(x.get('net_loss') or 0),
                        'commission_percent': float(x.get('commission_percent') or 0),
                        'commission_amount': int(x.get('commission_amount') or 0),
                    } for x in (affiliate_summary.get('recent') or [])],
                },
                'bonus_rules': [_bonus_rule_to_json(r) for r in rules],
                'top_referrers': [{
                    'referrer_telegram_id': str(r.get('referrer_telegram_id')),
                    'telegram_username': r.get('telegram_username'),
                    'ichancy_username': r.get('ichancy_username'),
                    'player_id': r.get('player_id'),
                    'total_referrals': int(r.get('total_referrals') or 0),
                    'active_referrals': int(r.get('active_referrals') or 0),
                    'total_earnings': int(r.get('total_earnings') or 0),
                    'current_percent': await asyncio.to_thread(repo.get_affiliate_percent_by_active_count, int(r.get('active_referrals') or 0)),
                } for r in top_referrers],
                'recent_commissions': [_ref_commission_to_json(r) for r in recent_commissions],
            })

        if action == 'create_bonus':
            title = (payload.get('title') or '').strip()
            percent = float(str(payload.get('percent') or '0').replace('%', '').replace(',', '.'))
            payment_method = (payload.get('payment_method') or 'all').strip()
            min_amount_syp = int(str(payload.get('min_amount_syp') or '0').replace(',', ''))
            max_bonus_syp = int(str(payload.get('max_bonus_syp') or '0').replace(',', ''))
            first_deposit_only = str(payload.get('first_deposit_only', False)).lower() in ('1', 'true', 'yes', 'on')
            if len(title) < 3:
                return web.json_response({'error': 'اسم العرض قصير جداً'}, status=400)
            if percent <= 0 or percent > 100:
                return web.json_response({'error': 'نسبة البونص غير صالحة'}, status=400)
            if payment_method not in {'all','syriatel','sham_syp','sham_usd','usdt_trc','usdt_bep'}:
                return web.json_response({'error': 'طريقة دفع غير معروفة'}, status=400)
            if min_amount_syp < 0 or max_bonus_syp < 0:
                return web.json_response({'error': 'القيم المالية غير صالحة'}, status=400)
            rule_id = await asyncio.to_thread(repo.create_bonus_rule, title, percent, payment_method, min_amount_syp, max_bonus_syp, first_deposit_only, created_by='miniapp')
            return web.json_response({'ok': True, 'rule_id': rule_id})

        if action == 'disable_bonus':
            rule_id = int(payload.get('rule_id'))
            await asyncio.to_thread(repo.disable_bonus_rule, rule_id)
            return web.json_response({'ok': True})

        if action == 'enable_bonus':
            rule_id = int(payload.get('rule_id'))
            await asyncio.to_thread(repo.enable_bonus_rule, rule_id)
            return web.json_response({'ok': True})

        if action == 'delete_bonus':
            rule_id = int(payload.get('rule_id'))
            await asyncio.to_thread(repo.delete_bonus_rule, rule_id)
            return web.json_response({'ok': True})

        if action == 'update_bonus':
            rule_id = int(payload.get('rule_id'))
            title = (payload.get('title') or '').strip()
            percent = float(str(payload.get('percent') or '0').replace('%', '').replace(',', '.'))
            payment_method = (payload.get('payment_method') or 'all').strip()
            min_amount_syp = int(str(payload.get('min_amount_syp') or '0').replace(',', ''))
            max_bonus_syp = int(str(payload.get('max_bonus_syp') or '0').replace(',', ''))
            first_deposit_only = str(payload.get('first_deposit_only', False)).lower() in ('1', 'true', 'yes', 'on')
            if len(title) < 3:
                return web.json_response({'error': 'اسم العرض قصير جداً'}, status=400)
            if percent <= 0 or percent > 100:
                return web.json_response({'error': 'نسبة البونص غير صالحة'}, status=400)
            if payment_method not in {'all','syriatel','sham_syp','sham_usd','usdt_trc','usdt_bep'}:
                return web.json_response({'error': 'طريقة دفع غير معروفة'}, status=400)
            if min_amount_syp < 0 or max_bonus_syp < 0:
                return web.json_response({'error': 'القيم المالية غير صالحة'}, status=400)
            await asyncio.to_thread(repo.update_bonus_rule, rule_id, title=title, percent=percent, payment_method=payment_method, min_amount_syp=min_amount_syp, max_bonus_syp=max_bonus_syp, first_deposit_only=first_deposit_only)
            return web.json_response({'ok': True})

        if action == 'process_affiliate_commissions':
            bot = request.app.get('bot')
            result = await repo.process_weekly_affiliate_commissions(bot=bot)
            return web.json_response(result)

        if action == 'toggle_referrals':
            enabled_raw = payload.get('enabled', True)
            enabled = str(enabled_raw).lower() in ('1', 'true', 'yes', 'on') if not isinstance(enabled_raw, bool) else enabled_raw
            await asyncio.to_thread(repo.set_referrals_enabled, enabled)
            return web.json_response({'ok': True, 'referrals_enabled': enabled})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin bonuses/referrals error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)




def _prediction_card_to_json(card):
    import json
    options = []
    try:
        options = json.loads(card.get('options_json') or '[]')
    except Exception:
        options = []
    summary = repo.get_prediction_card_summary(card.get('id'))
    return {
        'id': card.get('id'),
        'title': card.get('title'),
        'match_code': card.get('match_code'),
        'team_a': card.get('team_a'),
        'team_b': card.get('team_b'),
        'options': options,
        'max_predictions': int(card.get('max_predictions') or 0),
        'reward_syp': int(card.get('reward_syp') or 0),
        'status': card.get('status'),
        'closes_at': card.get('closes_at').strftime('%Y-%m-%d %H:%M') if card.get('closes_at') else '',
        'created_at': card.get('created_at').strftime('%Y-%m-%d %H:%M') if card.get('created_at') else '',
        'closed_at': card.get('closed_at').strftime('%Y-%m-%d %H:%M') if card.get('closed_at') else '',
        'settled_at': card.get('settled_at').strftime('%Y-%m-%d %H:%M') if card.get('settled_at') else '',
        'winning_option': card.get('winning_option'),
        'summary': [{'selected_option': x.get('selected_option'), 'count': int(x.get('count') or 0)} for x in summary],
        'entries_count': sum(int(x.get('count') or 0) for x in summary),
    }


def _prediction_entry_to_json(item):
    return {
        'id': item.get('id'),
        'user_telegram_id': str(item.get('user_telegram_id')),
        'telegram_username': item.get('telegram_username'),
        'ichancy_username': item.get('ichancy_username'),
        'player_id': item.get('player_id'),
        'selected_option': item.get('selected_option'),
        'reward_amount': int(item.get('reward_amount') or 0),
        'is_winner': bool(item.get('is_winner')),
        'created_at': item.get('created_at').strftime('%Y-%m-%d %H:%M') if item.get('created_at') else '',
    }


async def admin_predictions_handler(request):
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    app_bot = request.app.get('bot')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'list'
    try:
        if action == 'list':
            status = payload.get('status') or 'all'
            cards = await asyncio.to_thread(repo.get_prediction_cards, status=status, limit=int(payload.get('limit') or 50))
            return web.json_response({'cards': [_prediction_card_to_json(c) for c in cards]})

        if action == 'create':
            import json
            title = (payload.get('title') or '').strip()
            team_a = (payload.get('team_a') or '').strip()
            team_b = (payload.get('team_b') or '').strip()
            match_code = (payload.get('match_code') or '').strip()
            closes_at = (payload.get('closes_at') or '').strip() or None
            reward_syp = int(str(payload.get('reward_syp') or '0').replace(',', ''))
            max_predictions = int(str(payload.get('max_predictions') or '0').replace(',', ''))
            raw_options = payload.get('options') or []
            if isinstance(raw_options, str):
                options = [x.strip() for x in raw_options.splitlines() if x.strip()]
            else:
                options = [str(x).strip() for x in raw_options if str(x).strip()]
            if len(title) < 3 or not team_a or not team_b or len(options) < 2:
                return web.json_response({'error': 'بيانات البطاقة غير مكتملة'}, status=400)
            card_id = await asyncio.to_thread(repo.create_prediction_card, title=title,
                team_a=team_a,
                team_b=team_b,
                options_json=json.dumps(options, ensure_ascii=False),
                max_predictions=max_predictions,
                reward_syp=reward_syp,
                closes_at=closes_at,
                created_by='miniapp',
                match_code=match_code,
            )
            return web.json_response({'ok': True, 'card_id': card_id})

        if action == 'detail':
            card_id = int(payload.get('card_id'))
            card = await asyncio.to_thread(repo.get_prediction_card, card_id)
            if not card:
                return web.json_response({'error': 'البطاقة غير موجودة'}, status=404)
            entries = await asyncio.to_thread(repo.get_prediction_entries, card_id)
            return web.json_response({'card': _prediction_card_to_json(card), 'entries': [_prediction_entry_to_json(e) for e in entries]})

        if action == 'close':
            card_id = int(payload.get('card_id'))
            await asyncio.to_thread(repo.close_prediction_card, card_id)
            return web.json_response({'ok': True})

        if action == 'settle':
            card_id = int(payload.get('card_id'))
            winning_option = (payload.get('winning_option') or '').strip()
            if not winning_option:
                return web.json_response({'error': 'اختر النتيجة الفائزة'}, status=400)
            result = await asyncio.to_thread(repo.settle_prediction_card, card_id, winning_option)
            if not result.get('ok'):
                return web.json_response({'error': 'تعذر تسوية البطاقة'}, status=400)
            card = await asyncio.to_thread(repo.get_prediction_card, card_id)
            entries = await asyncio.to_thread(repo.get_prediction_entries, card_id)
            for e in entries:
                if e.get('selected_option') == winning_option:
                    try:
                        if app_bot:
                            msg = (
                                f"🎉 <b>مبروك! ربحت ببطاقة التوقع رقم #{card_id}</b>\n\n"
                                f"• 🏅 النتيجة الصحيحة: {html.escape(str(winning_option))}\n"
                                f"• 🪙 جائزتك: <code>{int(card.get('reward_syp') or 0):,} SYP</code>"
                            )
                            await app_bot.send_message(chat_id=e.get('user_telegram_id'), text=msg, parse_mode="HTML")
                    except Exception:
                        pass
            return web.json_response({'ok': True, 'result': result})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin predictions error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)




def _contest_to_json(c):
    return {
        'id': c.get('id'),
        'title': c.get('title'),
        'description': c.get('description'),
        'contest_type': c.get('contest_type'),
        'reward_type': c.get('reward_type'),
        'reward_amount': int(c.get('reward_amount') or 0),
        'winners_limit': int(c.get('winners_limit') or 1),
        'requires_proof': bool(c.get('requires_proof')),
        'status': c.get('status'),
        'created_at': c.get('created_at').strftime('%Y-%m-%d %H:%M') if c.get('created_at') else '',
        'closed_at': c.get('closed_at').strftime('%Y-%m-%d %H:%M') if c.get('closed_at') else '',
    }


def _contest_entry_to_json(e):
    return {
        'id': e.get('id'),
        'contest_id': e.get('contest_id'),
        'user_telegram_id': str(e.get('user_telegram_id')),
        'telegram_username': e.get('telegram_username'),
        'ichancy_username': e.get('ichancy_username'),
        'player_id': e.get('player_id'),
        'proof_text': e.get('proof_text'),
        'proof_type': e.get('proof_type'),
        'status': e.get('status'),
        'gift_code': e.get('gift_code'),
        'reward_amount': int(e.get('reward_amount') or 0),
        'created_at': e.get('created_at').strftime('%Y-%m-%d %H:%M') if e.get('created_at') else '',
        'reviewed_at': e.get('reviewed_at').strftime('%Y-%m-%d %H:%M') if e.get('reviewed_at') else '',
    }


async def admin_contests_handler(request):
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    bot = request.app.get('bot')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'list'
    try:
        if action == 'list':
            status = payload.get('status') or 'all'
            contests = await asyncio.to_thread(repo.get_contests, status=status, limit=int(payload.get('limit') or 50))
            return web.json_response({'contests': [_contest_to_json(c) for c in contests]})

        if action == 'create':
            title = (payload.get('title') or '').strip()
            description = (payload.get('description') or '').strip()
            contest_type = (payload.get('contest_type') or 'first_approved').strip()
            reward_type = (payload.get('reward_type') or 'bonus_code').strip()
            reward_amount = int(str(payload.get('reward_amount') or '0').replace(',', ''))
            winners_limit = int(str(payload.get('winners_limit') or '1').replace(',', ''))
            requires_proof_raw = payload.get('requires_proof', True)
            requires_proof = str(requires_proof_raw).lower() in ('1', 'true', 'yes', 'on') if not isinstance(requires_proof_raw, bool) else requires_proof_raw
            if contest_type not in {'first_approved', 'manual_review', 'random_draw'}:
                return web.json_response({'error': 'نوع المسابقة غير معروف'}, status=400)
            if reward_type not in {'bonus_code', 'cash_code', 'gift_code', 'bot_balance', 'bonus_balance'}:
                return web.json_response({'error': 'نوع الجائزة غير معروف'}, status=400)
            if len(title) < 3 or winners_limit < 1 or reward_amount < 0:
                return web.json_response({'error': 'بيانات المسابقة غير صالحة'}, status=400)
            contest_id = await asyncio.to_thread(repo.create_contest, title, description, contest_type, reward_type, reward_amount, winners_limit, requires_proof, created_by='miniapp')
            return web.json_response({'ok': True, 'contest_id': contest_id})

        if action == 'detail':
            contest_id = int(payload.get('contest_id'))
            contest = await asyncio.to_thread(repo.get_contest, contest_id)
            if not contest:
                return web.json_response({'error': 'المسابقة غير موجودة'}, status=404)
            entries = await asyncio.to_thread(repo.get_contest_entries, contest_id, status=payload.get('entries_status') or 'all')
            return web.json_response({'contest': _contest_to_json(contest), 'entries': [_contest_entry_to_json(e) for e in entries]})

        if action == 'approve_entry':
            entry_id = int(payload.get('entry_id'))
            result = await asyncio.to_thread(repo.approve_contest_entry, entry_id, reviewed_by='miniapp')
            if not result.get('ok'):
                return web.json_response({'error': 'تعذر اعتماد المشاركة'}, status=400)
            try:
                reward_amount = int(result.get('reward_amount') or 0)
                gift_code = result.get('gift_code')
                text = "✅ <b>مبروك! تمت مراجعة مشاركتك واعتمادها بمسابقة Jude Robert.</b>\n\n"
                if gift_code:
                    text += f"• 🎟️ كود هديتك: <code>{html.escape(str(gift_code))}</code>\n• 🪙 القيمة: <code>{reward_amount:,} SYP</code>"
                else:
                    text += f"• 🪙 تمت إضافة الجائزة لرصيدك: <code>{reward_amount:,} SYP</code>"
                await bot.send_message(chat_id=result.get('user_telegram_id'), text=text, parse_mode='HTML')
            except Exception:
                pass
            return web.json_response({'ok': True, 'result': result})

        if action == 'reject_entry':
            entry_id = int(payload.get('entry_id'))
            await asyncio.to_thread(repo.reject_contest_entry, entry_id, reviewed_by='miniapp')
            return web.json_response({'ok': True})

        if action == 'random_pick':
            contest_id = int(payload.get('contest_id'))
            winners_count = int(str(payload.get('winners_count') or '1').replace(',', ''))
            winners = await asyncio.to_thread(repo.pick_random_contest_winners, contest_id, winners_count)
            return web.json_response({'ok': True, 'winners': [_contest_entry_to_json(w) for w in winners]})

        if action == 'close':
            contest_id = int(payload.get('contest_id'))
            await asyncio.to_thread(repo.close_contest, contest_id)
            return web.json_response({'ok': True})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin contests error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


def _support_ticket_to_json(t):
    return {
        'id': t.get('id'),
        'user_telegram_id': str(t.get('user_telegram_id')),
        'telegram_username': t.get('telegram_username'),
        'ichancy_username': t.get('ichancy_username'),
        'player_id': t.get('player_id'),
        'bot_balance': int(t.get('bot_balance') or 0),
        'status': t.get('status'),
        'last_message': t.get('last_message'),
        'last_message_at': t.get('last_message_at').strftime('%Y-%m-%d %H:%M') if t.get('last_message_at') else '',
        'created_at': t.get('created_at').strftime('%Y-%m-%d %H:%M') if t.get('created_at') else '',
        'closed_at': t.get('closed_at').strftime('%Y-%m-%d %H:%M') if t.get('closed_at') else '',
    }


def _support_message_to_json(m):
    return {
        'id': m.get('id'),
        'ticket_id': m.get('ticket_id'),
        'sender_type': m.get('sender_type'),
        'sender_id': m.get('sender_id'),
        'message_text': m.get('message_text'),
        'content_type': m.get('content_type'),
        'created_at': m.get('created_at').strftime('%Y-%m-%d %H:%M') if m.get('created_at') else '',
    }


async def admin_support_handler(request):
    """مركز الدعم Tickets في Mini App."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    bot = request.app.get('bot')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'list'
    try:
        if action == 'list':
            status = payload.get('status') or 'open'
            tickets = await asyncio.to_thread(repo.get_support_tickets, status=status, limit=int(payload.get('limit') or 50))
            return web.json_response({'tickets': [_support_ticket_to_json(t) for t in tickets]})

        if action == 'detail':
            ticket_id = int(payload.get('ticket_id'))
            ticket = await asyncio.to_thread(repo.get_support_ticket, ticket_id)
            if not ticket:
                return web.json_response({'error': 'التذكرة غير موجودة'}, status=404)
            user = await asyncio.to_thread(repo.get_user, ticket.get('user_telegram_id'))
            messages = await asyncio.to_thread(repo.get_support_messages, ticket_id, limit=100)

            # مهم: لا ندمج dict التذكرة مع dict المستخدم مباشرة، لأن حقل id في users
            # كان يطغى على id التذكرة، فيرسل الـ Mini App ticket_id خاطئ عند الرد.
            ticket_json = _support_ticket_to_json(ticket)
            if user:
                ticket_json.update({
                    'telegram_username': user.get('telegram_username'),
                    'ichancy_username': user.get('ichancy_username'),
                    'player_id': user.get('player_id'),
                    'bot_balance': int(user.get('bot_balance') or 0),
                })

            return web.json_response({
                'ticket': ticket_json,
                'user': _user_to_json(user) if user else None,
                'messages': [_support_message_to_json(m) for m in messages]
            })

        if action == 'reply':
            ticket_id = int(payload.get('ticket_id'))
            text = (payload.get('message') or '').strip()
            if not text:
                return web.json_response({'error': 'نص الرد فارغ'}, status=400)
            ticket = await asyncio.to_thread(repo.get_support_ticket, ticket_id)
            if not ticket:
                return web.json_response({'error': 'التذكرة غير موجودة'}, status=404)
            await bot.send_message(chat_id=ticket['user_telegram_id'], text=f"📨 <b>رد من الإدارة</b>\n\n{html.escape(text)}", parse_mode="HTML")
            await asyncio.to_thread(repo.add_support_message, ticket_id, 'admin', 'miniapp', text, 'text', None)
            return web.json_response({'ok': True})

        if action == 'close':
            ticket_id = int(payload.get('ticket_id'))
            await asyncio.to_thread(repo.close_support_ticket, ticket_id)
            ticket = await asyncio.to_thread(repo.get_support_ticket, ticket_id)
            with suppress(Exception):
                await bot.send_message(chat_id=ticket['user_telegram_id'], text="✅ <b>تم إغلاق تذكرة الدعم.</b>\n\nفينيك تفتح محادثة جديدة بأي وقت من زر «رسالة للإدارة».", parse_mode="HTML")
            return web.json_response({'ok': True})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"Admin support center error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


# (الدالة القديمة حُذفت — البديل المكاشن يعرف في قسم الكاشات أعلاه)



async def serve_guides_html(request):
    html_path = os.path.join(WEBAPP_DIR, "guides.html")
    if not os.path.exists(html_path):
        return web.Response(text="Guides not found", status=404)
    return _no_cache_file_response(html_path)


async def serve_games_hub_html(request):
    html_path = os.path.join(WEBAPP_DIR, "games_hub.html")
    if not os.path.exists(html_path):
        return web.Response(text="Games hub not found", status=404)
    return web.FileResponse(html_path)


async def serve_site_hub_html(request):
    html_path = os.path.join(WEBAPP_DIR, "site_hub.html")
    if not os.path.exists(html_path):
        return web.Response(text="Site hub not found", status=404)
    return web.FileResponse(html_path)


async def serve_robert_vip_hub_html(request):
    html_path = os.path.join(WEBAPP_DIR, "robert_vip_hub.html")
    if not os.path.exists(html_path):
        return web.Response(text="Robert VIP Hub not found", status=404)
    return _no_cache_file_response(html_path)


def _safe_robert_public_item(item, kind):
    if not isinstance(item, dict):
        return None
    def safe_url(value):
        text = str(value or '').strip()
        if text.startswith('/'):
            text = urllib.parse.urljoin('https://robert.vip', text)
        try:
            parsed = urllib.parse.urlparse(text)
            if parsed.scheme == 'https' and (parsed.hostname == 'robert.vip' or str(parsed.hostname or '').endswith('.robert.vip')):
                return text
        except Exception:
            pass
        return ''
    if kind == 'banner':
        return {
            'ref_id': str(item.get('ref_id') or ''),
            'title': str(item.get('title') or '')[:200],
            'title_ar': str(item.get('title_ar') or '')[:200],
            'description': str(item.get('description') or '')[:500],
            'description_ar': str(item.get('description_ar') or '')[:500],
            'image_url': safe_url(item.get('image_url')),
            'mobile_image_url': safe_url(item.get('mobile_image_url')),
            'link_url': safe_url(item.get('link_url')),
        }
    return {
        'ref_id': str(item.get('ref_id') or ''),
        'title': str(item.get('title') or '')[:200],
        'title_ar': str(item.get('title_ar') or '')[:200],
        'thumbnail_url': safe_url(item.get('thumbnail_url')),
        'media_url': safe_url(item.get('media_url')),
        'webp_url': safe_url(item.get('webp_url')),
        'link_url': safe_url(item.get('link_url')),
    }


async def robert_vip_public_handler(request):
    """Cached proxy for Robert.vip public banners/stories; no user token involved."""
    now = time.time()
    cached = ROBERT_PUBLIC_CACHE.get('data')
    if cached is not None and now < float(ROBERT_PUBLIC_CACHE.get('expires_at') or 0):
        return web.json_response({**cached, 'cached': True}, headers={'Cache-Control': 'public, max-age=120'})
    session = request.app.get('neon_session')
    if not session:
        return web.json_response(cached or {'banners': [], 'stories': [], 'available': False})
    async def fetch_list(path):
        async with session.get(ROBERT_VIP_API_BASE + path, headers={'Accept': 'application/json'}) as response:
            if response.status != 200:
                return []
            payload = await response.json(content_type=None)
            data = payload.get('data', payload) if isinstance(payload, dict) else payload
            return data if isinstance(data, list) else []
    try:
        banners_raw, stories_raw = await asyncio.gather(fetch_list('/banners'), fetch_list('/stories'))
        data = {
            'banners': [x for x in (_safe_robert_public_item(i, 'banner') for i in banners_raw[:8]) if x],
            'stories': [x for x in (_safe_robert_public_item(i, 'story') for i in stories_raw[:10]) if x],
            'available': True,
            'updated_at': int(now),
        }
        ROBERT_PUBLIC_CACHE.update({'data': data, 'expires_at': now + 300, 'updated_at': now})
        return web.json_response({**data, 'cached': False}, headers={'Cache-Control': 'public, max-age=120'})
    except Exception as e:
        logger.warning(f"Robert VIP public content fetch failed: {e}")
        stale = cached or {'banners': [], 'stories': [], 'available': False, 'updated_at': 0}
        return web.json_response({**stale, 'cached': True}, headers={'Cache-Control': 'public, max-age=60'})


async def public_links_handler(request):
    return web.json_response({
        'website_url': await asyncio.to_thread(repo.get_button_link, 'website_url'),
        'app_download_url': await asyncio.to_thread(repo.get_button_link, 'app_download_url'),
        'betting_url': await asyncio.to_thread(repo.get_button_link, 'betting_url'),
        'games_url': await asyncio.to_thread(repo.get_button_link, 'games_url'),
        'robert_vip_url': await asyncio.to_thread(repo.get_button_link, 'robert_vip_url'),
        'robert_vip_register_url': await asyncio.to_thread(repo.get_button_link, 'robert_vip_register_url'),
        'robert_vip_login_url': await asyncio.to_thread(repo.get_button_link, 'robert_vip_login_url'),
        'robert_vip_bet_url': await asyncio.to_thread(repo.get_button_link, 'robert_vip_bet_url'),
        'robert_vip_predictions_url': await asyncio.to_thread(repo.get_button_link, 'robert_vip_predictions_url'),
    })


def _no_cache_file_response(path):
    response = web.FileResponse(path)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


async def serve_dashboard_html(request):
    """🌟 يقدّم صفحة HTML للوحة التحكم بدون كاش."""
    html_path = os.path.join(WEBAPP_DIR, "dashboard.html")
    if not os.path.exists(html_path):
        return web.Response(text="Dashboard not found", status=404)
    return _no_cache_file_response(html_path)


async def serve_user_app_html(request):
    """🌟 (Update 10) يقدّم Mini App للمستخدم العادي بدون كاش."""
    html_path = os.path.join(WEBAPP_DIR, "user_app.html")
    if not os.path.exists(html_path):
        return web.Response(text="App not found", status=404)
    return _no_cache_file_response(html_path)


async def serve_user_app_pingo_html(request):
    """نسخة PINGO من Mini App عبر مسار جديد لكسر كاش Telegram."""
    html_path = os.path.join(WEBAPP_DIR, "user_app_pingo.html")
    if not os.path.exists(html_path):
        return web.Response(text="Pingo app not found", status=404)
    return _no_cache_file_response(html_path)


async def serve_wheel_html(request):
    html_path = os.path.join(WEBAPP_DIR, "wheel.html")
    if not os.path.exists(html_path):
        return web.Response(text="Wheel app not found", status=404)
    return _no_cache_file_response(html_path)


def _collect_user_me_payload_sync(telegram_id, bot_username):
    """جمع حمولة لوحة Jude Robert للمستخدم — يعمل بخيط جانبي، وبقراءة واحدة لكل كيان.
    🌟 (Update 20) كان user_me ينفذ ~25 استعلاماً بلا تزامن: get_user_features_settings
    4 مرات + get_user 3 مرات + get_me من تيليجرام. الآن كلها مرة واحدة (ومكاشنة)."""
    user = repo.get_user(telegram_id)
    if not user:
        return {'_http_status': 404, 'error': 'المستخدم غير موجود. استخدم /start أولاً.'}

    bot_balance = int(user.get('bot_balance') or 0)
    game_balance = int(user['game_balance']) if user.get('game_balance') is not None else 0

    history = repo.get_user_transactions_history(telegram_id, limit=30)
    recent_transactions = []
    for tx in history:
        recent_transactions.append({
            'id': tx.get('id'),
            'type': tx.get('type'),
            'amount': float(tx.get('amount') or 0),
            'status': tx.get('status'),
            'payment_method': tx.get('payment_method'),
            'created_at': tx.get('created_at').strftime('%Y-%m-%d %H:%M') if tx.get('created_at') else '',
        })

    active_offers = []
    try:
        method_labels = {'all':'كل الطرق','syriatel':'سيريتل','sham_syp':'شام SYP','sham_usd':'شام USD','usdt_trc':'USDT','usdt_bep':'USDT BEP'}
        for rule in repo.get_active_bonus_rules()[:5]:
            active_offers.append({
                'title': rule.get('title'),
                'percent': float(rule.get('percent') or 0),
                'payment_method': rule.get('payment_method') or 'all',
                'method_label': method_labels.get(rule.get('payment_method'), 'كل الطرق'),
            })
    except Exception:
        pass

    open_contests = []
    try:
        for c in repo.get_open_contests(limit=5):
            open_contests.append({
                'id': c.get('id'),
                'title': c.get('title'),
                'reward_type': c.get('reward_type'),
                'reward_amount': int(c.get('reward_amount') or 0),
            })
    except Exception:
        pass

    # 🌟 قراءة واحدة لإعدادات الميزات تعوّض 4 قراءات كانت مكررة في هذا المعالج
    fs = repo.get_user_features_settings()

    referral = {}
    try:
        active_refs = repo.get_active_referrals_count(telegram_id)
        total_refs = repo.get_referrals_count(telegram_id)
        earnings = repo.get_total_referral_earnings(telegram_id)
        affiliate_balance = int((user or {}).get('affiliate_balance') or 0)
        pct = repo.get_affiliate_percent_by_active_count(active_refs)
        ref_link = f"https://t.me/{bot_username}?start=ref_{telegram_id}" if bot_username else ""
        referral = {
            'active_referrals': active_refs,
            'total_referrals': total_refs,
            'percent': pct,
            'total_earnings': earnings,
            'affiliate_balance': affiliate_balance,
            'ref_link': ref_link,
        }
    except Exception as e:
        logger.warning(f"user_me referral error: {e}")

    checkin = {}
    try:
        info = repo.get_checkin_info(telegram_id)
        _min_dep = int(fs.get('checkin_min_deposit') or 50000)
        _cycle_days = int(fs.get('checkin_cycle_days') or 30)
        _completion_reward = int(fs.get('checkin_completion_reward') or 20000)
        _recent = repo.get_user_recent_deposits_total(telegram_id, 30) if _min_dep > 0 else 0
        _eligible = (_min_dep <= 0) or (_recent >= _min_dep)
        _has_deposit = bool(DatabaseManager.execute_query(
            "SELECT id FROM transactions WHERE user_telegram_id = %s AND type = 'deposit_bot' AND status = 'approved' LIMIT 1",
            (telegram_id,), fetch='one'
        ))
        checkin = {
            'can_checkin': repo.can_checkin_today(telegram_id) and _has_deposit,
            'has_deposit': _has_deposit,
            'eligible': _eligible,
            'min_deposit': _min_dep,
            'recent_deposits': _recent,
            'cycle_days': _cycle_days,
            'completion_reward': _completion_reward,
            'pending_balance': int(user.get('checkin_pending_balance') or 0),
            'current_streak': info['current_streak'],
            'total_checkins': info['total_checkins'],
            'total_rewards': info['total_rewards'],
        }
    except Exception as e:
        logger.warning(f"user_me checkin error: {e}")

    flash = None
    try:
        fb = repo.get_active_flash_bonus()
        if fb:
            flash = _serialize_flash_bonus(fb)
    except Exception as e:
        logger.warning(f"user_me flash error: {e}")

    leaderboard = {}
    try:
        weekly_mode = (
            fs.get('leaderboard_type') == 'weekly'
            and fs.get('leaderboard_enabled', True)
        )
        if weekly_mode and repo.get_lb_tracked_count() > 0:
            leaderboard = repo.get_weekly_turnover_leaderboard(limit=5, telegram_id=telegram_id)
            leaderboard['mode'] = 'weekly_turnover'
        else:
            leaderboard = repo.get_leaderboard(limit=5, telegram_id=telegram_id)
    except Exception as e:
        logger.warning(f"user_me leaderboard error: {e}")

    feat_settings = {
        'checkin_enabled': fs.get('checkin_enabled', True),
        'leaderboard_enabled': fs.get('leaderboard_enabled', True),
    }

    bonus_balance = 0
    try:
        bonus_balance = repo.get_user_bonus_balance(telegram_id)
    except Exception:
        pass

    try:
        ws = repo.get_wheel_settings()
        feat_settings['wheel_enabled'] = ws.get('wheel_enabled', True)
        feat_settings['wheel_segments'] = ws.get('segments', [])
    except Exception as e:
        logger.warning(f"user_me wheel error: {e}")

    bonus_eligibility = {}
    try:
        bonus_eligibility = repo.check_bonus_eligibility(telegram_id)
    except Exception as e:
        logger.warning(f"user_me bonus_eligibility error: {e}")

    spun_ids = []
    try:
        spun_ids = repo.get_spun_deposit_ids(telegram_id)
        _bot_settings = repo.get_bot_settings()
        _wheel_min = int(_bot_settings.get('min_deposit_syp') or 20000)
        for tx in recent_transactions:
            if tx.get('type') == 'deposit_bot' and tx.get('status') == 'approved':
                tx_amount = int(float(tx.get('amount') or 0))
                tx['can_spin_wheel'] = (tx.get('id') not in spun_ids) and (tx_amount >= _wheel_min)
            else:
                tx['can_spin_wheel'] = False
    except Exception as e:
        logger.warning(f"user_me wheel eligibility error: {e}")

    vip_info = {}
    try:
        vip_settings = repo.get_vip_settings()
        feat_settings['vip_enabled'] = vip_settings.get('vip_enabled', True)
        feat_settings['vip_tiers'] = vip_settings.get('tiers', [])
        total_deposits = repo.get_user_total_deposits(telegram_id)
        vip_tier = repo.get_vip_tier_info(total_deposits, vip_settings.get('tiers', []))
        vip_info = {
            'total_deposits': total_deposits,
            'tier_name': vip_tier['tier_names'][vip_tier['current_index']],
            'tier_index': vip_tier['current_index'],
            'current_bonus_pct': vip_tier['current_bonus_pct'],
            'next_tier': vip_tier['next_tier'],
            'tier_names': vip_tier['tier_names'],
        }
    except Exception as e:
        logger.warning(f"user_me vip error: {e}")

    cashback_info = {}
    try:
        from database.jude_cashback import weekly_card
        cashback_info = weekly_card(telegram_id)
        feat_settings.update(cashback_enabled=cashback_info['enabled'],cashback_pct=cashback_info['pct'],
                             cashback_min_loss=cashback_info['minimum'])
    except Exception as e:
        logger.warning(f"user_me cashback error: {e}")

    return {
        'telegram_id': telegram_id,
        'username': user.get('telegram_username'),
        'bot_balance': bot_balance,
        'bonus_balance': bonus_balance,
        'cashback_pending_balance': int(user.get('cashback_pending_balance') or 0),
        'checkin_pending_balance': int(user.get('checkin_pending_balance') or 0),
        'active_game_bonus': int(user.get('game_bonus_amount') or 0),
        'game_balance': game_balance,
        'recent_transactions': recent_transactions,
        'active_offers': active_offers,
        'open_contests': open_contests,
        'referral': referral,
        'checkin': checkin,
        'flash_bonus': flash,
        'leaderboard': leaderboard,
        'features': feat_settings,
        'bonus_eligibility': bonus_eligibility,
        'vip': vip_info,
        'cashback': cashback_info,
        'service_gates': repo.get_service_gates(),
    }


async def user_me_api_handler(request):
    """🌟 API لوحة Jude Robert للمستخدم — جمع كامل بخيط جانبي واحد غير حاجز للبوت."""
    user_obj = _verify_telegram_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    if not user_obj:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    telegram_id = str(user_obj.get('id', ''))
    if not telegram_id:
        return web.json_response({'error': 'مستخدم غير صالح'}, status=400)

    # username البوت لم يعد يُجلب من تيليجرام مع كل فتح — مرة واحدة فقط ثم مكاشن دائم
    if not _BOT_USERNAME_CACHE['username']:
        try:
            me = await request.app['bot'].get_me()
            if me and me.username:
                _BOT_USERNAME_CACHE['username'] = me.username
        except Exception as e:
            logger.warning(f"user_me get_me cache failed: {e}")

    try:
        data = await asyncio.to_thread(_collect_user_me_payload_sync, telegram_id, _BOT_USERNAME_CACHE['username'])
    except Exception as e:
        logger.error(f"user_me_api error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)

    status = data.pop('_http_status', 200)
    return web.json_response(data, status=status)


def _miniapp_user_id(request):
    user_obj = _verify_telegram_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    return str(user_obj.get('id', '')) if user_obj else None


async def user_wheel_api_handler(request):
    telegram_id = _miniapp_user_id(request)
    if not telegram_id:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        state = await asyncio.to_thread(repo.get_wheel_user_state, telegram_id, True)
        if not state:
            return web.json_response({'error': 'المستخدم غير موجود'}, status=404)
        return web.json_response(state)
    except Exception as exc:
        logger.error(f"user_wheel_api error: {exc}", exc_info=True)
        return web.json_response({'error': 'تعذّر تحميل بيانات العجلة'}, status=500)


async def user_buy_wheel_spin_handler(request):
    telegram_id = _miniapp_user_id(request)
    if not telegram_id:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        result = await asyncio.to_thread(repo.buy_wheel_spin_atomic, telegram_id)
        if result.get('ok'):
            from telegram_bot.game_logs import wheel_event
            await wheel_event(request.app['bot'],telegram_id,result)
        if not result.get('ok'):
            messages = {
                'insufficient_balance': 'رصيدك غير كافٍ. سعر اللفة 250 ل.س جديدة.',
                'user_not_found': 'المستخدم غير موجود.',
                'disabled': 'عجلة الحظ متوقفة حالياً من لوحة الإدارة.',
                'deposit_required': 'تُفتح العجلة بعد أن يتجاوز مجموع إيداعاتك المؤكدة 500 ل.س.',
            }
            return web.json_response({'error': messages.get(result.get('reason'), 'تعذّر شراء اللفة.')}, status=400)
        return web.json_response(result)
    except Exception as exc:
        logger.error(f"user_buy_wheel_spin error: {exc}", exc_info=True)
        return web.json_response({'error': 'تعذّر شراء اللفة الآن'}, status=500)


async def user_wallet_spin_handler(request):
    telegram_id = _miniapp_user_id(request)
    if not telegram_id:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        result = await asyncio.to_thread(repo.spin_wheel_wallet_atomic, telegram_id)
        if result.get('ok'):
            from telegram_bot.game_logs import wheel_event
            await wheel_event(request.app['bot'],telegram_id,result)
        if not result.get('ok'):
            messages = {'no_spins': 'لا توجد لفات حالياً. احصل على لفة من إيداع مؤهل أو اشترِ لفة.',
                        'deposit_required': 'تُفتح العجلة بعد أن يتجاوز مجموع إيداعاتك المؤكدة 500 ل.س.',
                        'no_prizes': 'لا توجد جوائز مفعّلة حالياً.',
                        'disabled': 'عجلة الحظ متوقفة حالياً من لوحة الإدارة.'}
            return web.json_response({'error': messages.get(result.get('reason'), 'تعذّر تدوير العجلة.')}, status=400)
        return web.json_response(result)
    except Exception as exc:
        logger.error(f"user_wallet_spin error: {exc}", exc_info=True)
        return web.json_response({'error': 'تعذّر تدوير العجلة الآن'}, status=500)


async def user_checkin_handler(request):
    """🌟 (Update 12) تسجيل الحضور اليومي."""
    user_obj = _verify_telegram_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    if not user_obj:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    telegram_id = str(user_obj.get('id', ''))
    try:
        allowed, reason = await asyncio.to_thread(repo.service_gate_status, None)
        if not allowed:
            return web.json_response({'error': reason}, status=503)
        result = await asyncio.to_thread(repo.do_daily_checkin, telegram_id)
        if not result.get('ok'):
            if result.get('reason') == 'already_checked_in':
                return web.json_response({'error': 'لقد سجّلت حضورك اليوم بالفعل! عُد غداً.'}, status=400)
            if result.get('reason') == 'first_deposit_required':
                return web.json_response({'error': 'الحضور اليومي يتفعل بعد أول إيداع مقبول لك.'}, status=403)
            return web.json_response({'error': 'تعذّر تسجيل الحضور'}, status=500)
        return web.json_response(result)
    except Exception as e:
        logger.error(f"user_checkin error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def user_bonus_to_game_handler(request):
    """تم تعطيل تحويل البونص المستقل: البونص يُرفق تلقائياً عند شحن اللعبة فقط."""
    user_obj = _verify_telegram_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    if not user_obj:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    return web.json_response({
        'error': 'تم تحديث نظام البونص: لا يمكن تحويل البونص وحده. سيتم إرفاق بونص اللعب تلقائياً عند شحن حساب اللعبة من رصيدك.'
    }, status=400)


def _campaign_json(item):
    return {
        'id': int(item.get('id')),
        'name': item.get('name') or '',
        'reward_type': item.get('reward_type') or 'bonus',
        'code_mode': item.get('code_mode') or 'unique',
        'reward_amount': int(item.get('reward_amount') or 0),
        'max_redemptions': int(item.get('max_redemptions') or 0),
        'redeemed_count': int(item.get('redeemed_count') or 0),
        'codes_count': int(item.get('codes_count') or 0),
        'requires_ichancy': bool(item.get('requires_ichancy')),
        'status': item.get('status') or 'active',
        'starts_at': item.get('starts_at').isoformat() if item.get('starts_at') else None,
        'ends_at': item.get('ends_at').isoformat() if item.get('ends_at') else None,
        'created_by': str(item.get('created_by') or ''),
        'created_at': item.get('created_at').isoformat() if item.get('created_at') else None,
        'total_budget': int(item.get('reward_amount') or 0) * int(item.get('max_redemptions') or 0),
    }


async def admin_gift_campaigns_handler(request):
    """Create and manage social marketing gift-code campaigns."""
    init_data_raw = request.headers.get('X-Telegram-Init-Data', '')
    if not _is_admin(init_data_raw):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    admin_obj = _verify_telegram_init_data(init_data_raw) or {}
    admin_id = str(admin_obj.get('id') or '')
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'list'
    try:
        if action == 'list':
            return web.json_response({'campaigns': [_campaign_json(x) for x in await asyncio.to_thread(repo.get_gift_campaigns, limit=100)]})
        if action == 'create':
            name = str(payload.get('name') or '').strip()
            count = int(payload.get('max_redemptions') or 0)
            input_mode = str(payload.get('input_mode') or 'per_code')
            input_value = int(str(payload.get('input_value') or '0').replace(',', ''))
            distribution = await asyncio.to_thread(repo.calculate_campaign_distribution, input_mode, input_value, count)
            if len(name) < 3 or not distribution.get('ok') or distribution['reward_amount'] < 1000:
                return web.json_response({'error': 'تحقق من الاسم والعدد والقيمة؛ الحد الأدنى لكل استفادة 1,000 SYP'}, status=400)
            if distribution['total_budget'] > 1_000_000_000_000:
                return web.json_response({'error': 'ميزانية الحملة كبيرة جدًا'}, status=400)
            result = await asyncio.to_thread(repo.create_gift_campaign, name=name,
                reward_type=str(payload.get('reward_type') or 'bonus'),
                code_mode=str(payload.get('code_mode') or 'unique'),
                reward_amount=distribution['reward_amount'],
                max_redemptions=count,
                duration_hours=int(payload.get('duration_hours') or 24),
                requires_ichancy=_coerce_bool(payload.get('requires_ichancy'), True),
                created_by=admin_id,
            )
            if not result.get('ok'):
                return web.json_response({'error': 'تعذر إنشاء الحملة أو أن القيم غير صالحة'}, status=400)
            return web.json_response({'ok': True, **result, 'remainder': distribution['remainder']})
        if action == 'detail':
            campaign_id = int(payload.get('campaign_id'))
            campaign = await asyncio.to_thread(repo.get_gift_campaign, campaign_id)
            if not campaign:
                return web.json_response({'error': 'الحملة غير موجودة'}, status=404)
            codes = await asyncio.to_thread(repo.get_gift_campaign_codes, campaign_id)
            redemptions = await asyncio.to_thread(repo.get_gift_campaign_redemptions, campaign_id, limit=200)
            return web.json_response({
                'campaign': _campaign_json(campaign),
                'codes': [{
                    'id': int(c.get('id')), 'code': c.get('code'),
                    'max_redemptions': int(c.get('max_redemptions') or 0),
                    'redemptions_count': int(c.get('redemptions_count') or 0),
                    'is_active': bool(c.get('is_active')),
                } for c in codes],
                'redemptions': [{
                    'user_telegram_id': str(r.get('user_telegram_id')),
                    'telegram_username': r.get('telegram_username'),
                    'reward_type': r.get('reward_type'),
                    'reward_amount': int(r.get('reward_amount') or 0),
                    'redeemed_at': r.get('redeemed_at').isoformat() if r.get('redeemed_at') else None,
                } for r in redemptions],
            })
        if action == 'set_status':
            campaign_id = int(payload.get('campaign_id'))
            status = str(payload.get('status') or '')
            if not await asyncio.to_thread(repo.set_gift_campaign_status, campaign_id, status):
                return web.json_response({'error': 'حالة غير صالحة'}, status=400)
            return web.json_response({'ok': True})
        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"admin_gift_campaigns error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def admin_flash_handler(request):
    """🌟 (Update 12) إدارة فلاش البونص من الداشبورد."""
    if not _is_admin(request.headers.get('X-Telegram-Init-Data', '')):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action') or 'status'
    try:
        if action == 'create':
            percent = float(str(payload.get('percent') or '0').replace('%', '').replace(',', '.'))
            duration = int(payload.get('duration_minutes') or 30)
            payment_method = _normalize_flash_payment_method(payload.get('payment_method'))
            if not payment_method:
                return web.json_response({'error': 'طريقة الدفع غير صالحة لفلاش البونص'}, status=400)
            if percent <= 0 or percent > 100:
                return web.json_response({'error': 'نسبة الفلاش يجب أن تكون أكبر من 0 وألا تتجاوز 100%'}, status=400)
            if duration < 1 or duration > 1440:
                return web.json_response({'error': 'المدة غير صالحة (1-1440 دقيقة)'}, status=400)
            await asyncio.to_thread(repo.stop_flash_bonus)  # إيقاف أي فلاش نشط سابق
            fb_id = await asyncio.to_thread(repo.create_flash_bonus, percent, payment_method, duration, created_by='miniapp')
            return web.json_response({'ok': True, 'id': fb_id})

        if action == 'stop':
            await asyncio.to_thread(repo.stop_flash_bonus)
            return web.json_response({'ok': True})

        if action == 'status':
            fb = await asyncio.to_thread(repo.get_active_flash_bonus)
            if fb:
                return web.json_response({'active': True, **_serialize_flash_bonus(fb)})
            return web.json_response({'active': False})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except ValueError:
        return web.json_response({'error': 'قيمة رقمية غير صحيحة'}, status=400)
    except Exception as e:
        logger.error(f"admin_flash error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def user_spin_wheel_handler(request):
    """🌟 (Update 15) دوران عجلة الحظ على إيداع محدد."""
    user_obj = _verify_telegram_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    if not user_obj:
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    telegram_id = str(user_obj.get('id', ''))
    try:
        allowed, reason = await asyncio.to_thread(repo.service_gate_status, None)
        if not allowed:
            return web.json_response({'error': reason}, status=503)
        payload = await request.json()
        # توافق خلفي مع Mini App القديمة: كل دوران يمر الآن عبر محفظة
        # اللفات الجديدة، ولا يعود الإيداع الواحد يمنح لفة مستقلة.
        if payload.get('deposit_tx_id'):
            result = await asyncio.to_thread(repo.spin_wheel_wallet_atomic, telegram_id)
            if result.get('ok'):
                from telegram_bot.game_logs import wheel_event
                await wheel_event(request.app['bot'],telegram_id,result)
            if not result.get('ok'):
                message = ('تُفتح العجلة بعد أن يتجاوز مجموع إيداعاتك المؤكدة 500 ل.س.'
                           if result.get('reason') == 'deposit_required'
                           else 'لا توجد لفة متاحة حالياً. احصل على لفة من إيداع مؤهل أو اشترِ لفة.')
                return web.json_response({'error': message}, status=400)
            return web.json_response(result)
        deposit_tx_id = int(payload.get('deposit_tx_id') or 0)
        if not deposit_tx_id:
            return web.json_response({'error': 'رقم الإيداع مطلوب'}, status=400)

        # التأكد أن العجلة مفعّلة
        ws = await asyncio.to_thread(repo.get_wheel_settings)
        if not ws.get('wheel_enabled', True):
            return web.json_response({'error': 'عجلة الحظ متوقفة حالياً'}, status=403)

        # التأكد أن الإيداع مقبول وينتمي للمستخدم
        tx = await asyncio.to_thread(repo.get_transaction_by_id, deposit_tx_id)
        if not tx or tx.get('user_telegram_id') != telegram_id:
            return web.json_response({'error': 'الإيداع غير صالح'}, status=400)
        if tx.get('status') != 'approved' or tx.get('type') != 'deposit_bot':
            return web.json_response({'error': 'هذا الإيداع غير مؤهل للعجلة'}, status=400)

        deposit_amount = int(float(tx.get('amount') or 0))

        # أهلية العجلة = أي إيداع يطابق الحد الأدنى للإيداع في البوت
        bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        wheel_min = int(bot_settings.get('min_deposit_syp') or 20000)
        if wheel_min > 0 and deposit_amount < wheel_min:
            return web.json_response(
                {'error': f'عجلة الحظ متاحة للإيداعات من {wheel_min:,} ل.س فأكثر.'},
                status=403
            )

        # التأكد من عدم الدوران المزدوج
        if not await asyncio.to_thread(repo.can_spin_wheel_for_deposit, telegram_id, deposit_tx_id):
            return web.json_response({'error': 'لقد دوّرت العجلة على هذا الإيداع بالفعل!'}, status=400)

        # تنفيذ الدوران
        result = await asyncio.to_thread(repo.spin_wheel_atomic, telegram_id, deposit_tx_id, deposit_amount)
        if not result.get('ok'):
            return web.json_response({'error': 'تعذّر تنفيذ الدوران'}, status=500)

        # 🧿 PINGO: لا يضيف رصيداً تلقائياً، بل يرسل تنبيهاً للإدارة للتواصل مع اللاعب.
        if str(result.get('label') or '').upper() == 'PINGO':
            try:
                bot = request.app.get('bot')
                user = await asyncio.to_thread(repo.get_user, telegram_id) or {}
                username = user.get('telegram_username') or user_obj.get('username') or '—'
                pingo_text = (
                    "🧿 <b>PINGO في عجلة الحظ!</b>\n\n"
                    f"• 🧑‍💼 المستخدم: @{html.escape(str(username))}\n"
                    f"• 🔖 Telegram ID: <code>{html.escape(str(telegram_id))}</code>\n"
                    f"• 📍 رقم الإيداع: <code>#{deposit_tx_id}</code>\n"
                    f"• 🪙 مبلغ الإيداع: <code>{deposit_amount:,} SYP</code>\n\n"
                    "🧧 <b>الإجراء المقترح</b>\n"
                    "• تواصل مع المستخدم وأرسل كود هدية مناسب."
                )
                targets = []
                log_channel_id = getattr(settings, 'MISC_LOG_GROUP_ID', None)
                if log_channel_id:
                    targets.append(log_channel_id)
                targets += [item.strip() for item in str(getattr(settings, 'ADMIN_IDS', settings.ADMIN_ID)).split(',') if item.strip()]
                sent_to = set()
                for chat_id in targets:
                    if chat_id in sent_to:
                        continue
                    sent_to.add(chat_id)
                    try:
                        await bot.send_message(chat_id=chat_id, text=pingo_text, parse_mode='HTML')
                    except Exception as send_err:
                        logger.warning(f"PINGO notification failed for {chat_id}: {send_err}")
            except Exception as notify_err:
                logger.warning(f"PINGO notification error: {notify_err}")

        return web.json_response(result)
    except Exception as e:
        logger.error(f"user_spin_wheel error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def admin_features_get_handler(request):
    """🌟 (Update 13) جلب إعدادات ميزات المستخدم وإحصائياتها."""
    if not _is_admin(request.headers.get('X-Telegram-Init-Data', '')):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        settings = await asyncio.to_thread(repo.get_user_features_settings)
        stats = await asyncio.to_thread(repo.get_checkin_stats)
        
        # 🌟 (Update 15) إعدادات وإحصائيات العجلة
        wheel_settings = await asyncio.to_thread(repo.get_wheel_settings)
        settings['wheel_enabled'] = wheel_settings.get('wheel_enabled', True)
        settings['wheel_segments'] = wheel_settings.get('segments', [])
        wheel_stats = await asyncio.to_thread(repo.get_wheel_stats)
        wheel_prizes = await asyncio.to_thread(repo.list_wheel_prizes, True)
        settings['wheel_prizes'] = [{k: p.get(k) for k in ('id','config_key','prize_type','label','is_active')} | {'prize_value': float(p.get('prize_value') or 0), 'weight': float(p.get('weight') or 0)} for p in wheel_prizes]

        # 🌟 (Update 16) إعدادات VIP
        vip_settings = await asyncio.to_thread(repo.get_vip_settings)
        settings['vip_enabled'] = vip_settings.get('vip_enabled', True)
        settings['vip_tiers'] = vip_settings.get('tiers', [])

        # 🌟 (Update 17) إعدادات الكاش باك
        cb_settings = await asyncio.to_thread(repo.get_cashback_settings)
        settings['cashback_enabled'] = cb_settings.get('cashback_enabled', True)
        settings['cashback_pct'] = cb_settings.get('cashback_pct', 5)
        settings['cashback_min_loss'] = cb_settings.get('cashback_min_loss', 50000)
        cashback_stats = await asyncio.to_thread(repo.get_cashback_stats)

        # جلب حالة فلاش البونص الحالي
        flash = await asyncio.to_thread(repo.get_active_flash_bonus)
        flash_info = _serialize_flash_bonus(flash)
        recent_flashes = await asyncio.to_thread(repo.get_recent_flash_bonuses, limit=5)
        recent = []
        for f in recent_flashes:
            raw_flash_method = str(f.get('payment_method') or 'all').strip().lower()
            flash_method = _normalize_flash_payment_method(raw_flash_method) or 'unknown'
            recent.append({
                'id': f.get('id'),
                'percent': float(f.get('percent') or 0),
                'payment_method': flash_method,
                'method_label': _flash_method_label(raw_flash_method),
                'ends_at': f.get('ends_at').strftime('%Y-%m-%d %H:%M') if f.get('ends_at') else '',
                'is_active': f.get('is_active'),
            })
        return web.json_response({
            'settings': settings,
            'checkin_stats': stats,
            'wheel_stats': wheel_stats,
            'cashback_stats': cashback_stats,
            'active_flash': flash_info,
            'recent_flashes': recent,
        })
    except Exception as e:
        logger.error(f"admin_features_get error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def admin_features_post_handler(request):
    """🌟 (Update 13) تحديث إعدادات ميزات المستخدم."""
    if not _is_admin(request.headers.get('X-Telegram-Init-Data', '')):
        return web.json_response({'error': 'غير مصرّح'}, status=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = payload.get('action')
    
    # 🌟 (Update 15 Fix) دالة مساعدة لتحويل القيم لـ boolean (تم نقلها لأعلى)
    def parse_bool(val):
        if val is None: return None
        if isinstance(val, bool): return val
        return str(val).lower() in ('1', 'true', 'yes', 'on')
        
    try:
        if action == 'update_cashback':
            try:
                pct=float(payload['cashback_pct']) if 'cashback_pct' in payload else None
                minimum=int(payload['cashback_min_loss']) if 'cashback_min_loss' in payload else None
                await asyncio.to_thread(repo.update_cashback_settings,parse_bool(payload.get('cashback_enabled')),pct,minimum)
            except (TypeError,ValueError,OverflowError):
                return web.json_response({'error':'راجع النسبة والحد الأدنى'},status=400)
            return web.json_response({'ok':True})
        if action == 'update_features':
            # 🌟 (Update 14 Fix) تحويل القيم النصية لـ boolean بشكل صحيح
            checkin_enabled = parse_bool(payload.get('checkin_enabled'))
            checkin_rewards = payload.get('checkin_rewards')
            checkin_min_deposit = payload.get('checkin_min_deposit')
            checkin_cycle_days = payload.get('checkin_cycle_days')
            checkin_completion_reward = payload.get('checkin_completion_reward')
            leaderboard_enabled = parse_bool(payload.get('leaderboard_enabled'))
            leaderboard_type = payload.get('leaderboard_type')
            bonus_min_transfer = payload.get('bonus_min_transfer')
            bonus_deposit_threshold = payload.get('bonus_deposit_threshold')
            bonus_deposit_days = payload.get('bonus_deposit_days')

            # تحقق من نوع leaderboard_type
            if leaderboard_type and leaderboard_type not in ('all_time', 'weekly', 'monthly'):
                leaderboard_type = 'all_time'

            # تحقق من قيم المكافآت
            if checkin_rewards is not None:
                if not isinstance(checkin_rewards, list) or len(checkin_rewards) != 8:
                    return web.json_response({'error': 'قيم المكافآت يجب أن تكون 8 أرقام (0 + 7 أيام)'}, status=400)
                try:
                    checkin_rewards = [int(float(x)) for x in checkin_rewards]
                except (ValueError, TypeError):
                    return web.json_response({'error': 'قيم المكافآت غير صالحة'}, status=400)

            await asyncio.to_thread(repo.update_user_features_settings, checkin_enabled=checkin_enabled,
                checkin_rewards=checkin_rewards,
                checkin_min_deposit=checkin_min_deposit,
                checkin_cycle_days=checkin_cycle_days,
                checkin_completion_reward=checkin_completion_reward,
                leaderboard_enabled=leaderboard_enabled,
                leaderboard_type=leaderboard_type,
                bonus_min_transfer=bonus_min_transfer,
                bonus_deposit_threshold=bonus_deposit_threshold,
                bonus_deposit_days=bonus_deposit_days,
            )
            return web.json_response({'ok': True})

        if action == 'update_wheel':
            wheel_enabled = parse_bool(payload.get('wheel_enabled'))
            segments = payload.get('segments')
            if segments is not None:
                if not isinstance(segments, list) or len(segments) != 8:
                    return web.json_response({'error': 'يجب أن تكون 8 قطاعات'}, status=400)
                try:
                    normalized = []
                    for i, item in enumerate(segments):
                        weight = item[1] if isinstance(item, (list, tuple)) and len(item) > 1 else item
                        normalized.append([0, float(weight)])
                    total_weight = sum(max(0, s[1]) for s in normalized)
                    if total_weight <= 0:
                        return web.json_response({'error': 'مجموع الاحتمالات يجب أن يكون أكبر من صفر'}, status=400)
                    segments = normalized
                except (ValueError, TypeError):
                    return web.json_response({'error': 'قيم الاحتمالات غير صالحة'}, status=400)
            await asyncio.to_thread(repo.update_wheel_settings, wheel_enabled=wheel_enabled, segments=segments)
            return web.json_response({'ok': True})

        if action == 'delete_wheel_prize':
            try:
                prize_id = int(payload.get('id') or 0)
            except (TypeError, ValueError):
                return web.json_response({'error': 'معرّف الجائزة غير صالح'}, status=400)
            if prize_id <= 0:
                return web.json_response({'error': 'معرّف الجائزة غير صالح'}, status=400)
            current_prizes = await asyncio.to_thread(repo.list_wheel_prizes, True)
            prize = next((p for p in current_prizes if int(p.get('id') or 0) == prize_id), None)
            if not prize:
                return web.json_response({'error': 'الجائزة غير موجودة'}, status=404)
            ok = await asyncio.to_thread(repo.delete_wheel_prize, prize_id)
            return web.json_response({'ok': bool(ok)})

        if action == 'update_wheel_prize':
            prize_id = int(payload.get('id') or 0)
            if prize_id <= 0:
                return web.json_response({'error': 'معرّف الجائزة غير صالح'}, status=400)
            weight = float(payload['weight']) if payload.get('weight') is not None else None
            value = float(payload['prize_value']) if payload.get('prize_value') is not None else None
            if weight is not None and (not math.isfinite(weight) or weight < 0 or weight > 100):
                return web.json_response({'error': 'الاحتمال يجب أن يكون بين 0 و100'}, status=400)
            if value is not None and (not math.isfinite(value) or value < 0):
                return web.json_response({'error': 'قيمة الجائزة غير صالحة'}, status=400)
            active = parse_bool(payload.get('is_active'))
            current_prizes = await asyncio.to_thread(repo.list_wheel_prizes, True)
            current_prize = next((p for p in current_prizes if int(p.get('id') or 0) == prize_id), None)
            if not current_prize:
                return web.json_response({'error': 'الجائزة غير موجودة'}, status=404)
            ok = await asyncio.to_thread(repo.update_wheel_prize, prize_id, payload.get('label'), value, weight, active)
            return web.json_response({'ok': bool(ok)})

        if action == 'update_vip':
            vip_enabled = parse_bool(payload.get('vip_enabled'))
            tiers = payload.get('tiers')
            if tiers is not None:
                if not isinstance(tiers, list) or len(tiers) != 4:
                    return web.json_response({'error': 'يجب أن تكون 4 طبقات'}, status=400)
                try:
                    tiers = [[int(a), float(b), int(c)] for a, b, c in tiers]
                except (ValueError, TypeError):
                    return web.json_response({'error': 'قيم الطبقات غير صالحة'}, status=400)
            await asyncio.to_thread(repo.update_vip_settings, vip_enabled=vip_enabled, tiers=tiers)
            return web.json_response({'ok': True})

        return web.json_response({'error': 'إجراء غير معروف'}, status=400)
    except Exception as e:
        logger.error(f"admin_features_post error: {e}", exc_info=True)
        return web.json_response({'error': 'خطأ داخلي'}, status=500)


async def oxapay_webhook_handler(request):
    """Receive OxaPay IPN, validate HMAC, and credit the user exactly once."""
    try:
        raw_body = await request.read()
        payload = oxapay.parse_callback(raw_body, request.headers.get('HMAC'))
        result = await asyncio.to_thread(repo.complete_oxapay_payment_atomic, payload)
        tx = await asyncio.to_thread(repo.get_oxapay_transaction_by_ref, payload.get('track_id'), payload.get('order_id'))
        await send_oxapay_deposit_log(request.app['bot'], payload, tx, result, event='webhook')
        if result.get('ok') and result.get('deposit_added') and not result.get('already_processed'):
            try:
                await request.app['bot'].send_message(
                    chat_id=result['telegram_id'],
                    text=deposit_notice(result, result.get('tx_hash') or payload.get('track_id')),
                    reply_markup=get_deposit_followup_keyboard(), parse_mode="HTML",
                )
                await mark_deposit_prompt(request.app['bot'], result['telegram_id'])
            except Exception as notify_error:
                logger.warning(f"OxaPay user notification failed: {notify_error}")
        if result.get('ok'):
            return web.Response(status=200, text='ok')
        logger.warning(f"OxaPay callback was not applied: {result}")
        return web.Response(status=400, text='rejected')
    except PermissionError:
        logger.warning("Rejected OxaPay callback with invalid HMAC")
        return web.Response(status=401, text='invalid signature')
    except Exception as exc:
        logger.error(f"OxaPay webhook error: {exc}", exc_info=True)
        return web.Response(status=400, text='invalid callback')


async def send_oxapay_deposit_log(bot, payload, tx=None, result=None, event='created'):
    """Send a complete, private-channel audit entry for every OxaPay lifecycle event."""
    channel_id = oxapay.DEPOSIT_GROUP_ID or getattr(settings, 'DEPOSIT_GROUP_ID', None)
    if not channel_id:
        return False
    tx = tx or {}
    result = result or {}
    txs = payload.get('txs') or []
    first_tx = txs[0] if txs else {}
    status = str(payload.get('status') or result.get('status') or event).upper()
    def esc(value):
        return html.escape(str(value if value is not None else '—'))
    text = (
        "🧮 <b>سجل إيداع USDT — OxaPay</b>\n\n"
        f"• 📍 الحدث: <code>{esc(event)}</code>\n"
        f"• 📈 الحالة: <code>{esc(status)}</code>\n"
        f"• 🔖 رقم طلب البوت: <code>#{esc(tx.get('id'))}</code>\n"
        f"• 🧑‍💼 Telegram ID: <code>{esc(tx.get('user_telegram_id'))}</code>\n"
        f"• 💳 مبلغ USDT: <code>{esc(payload.get('amount') or tx.get('original_amount'))}</code>\n"
        f"• 🪙 المضاف بالليرة: <code>{esc(tx.get('converted_amount_syp') or tx.get('amount'))}</code> SYP\n"
        f"• 💹 سعر الصرف/طريقة الدفع: <code>{esc(tx.get('payment_method'))}</code>\n"
        f"• 🧭 الشبكة: <code>{esc(first_tx.get('network') or tx.get('payment_network'))}</code>\n"
        f"• 📨 عنوان الاستلام: <code>{esc(first_tx.get('address') or tx.get('payment_address'))}</code>\n"
        f"• 🧷 Tx Hash: <code>{esc(first_tx.get('tx_hash') or tx.get('payment_tx_hash'))}</code>\n"
        f"• 🔍 Track ID: <code>{esc(payload.get('track_id') or tx.get('oxapay_track_id'))}</code>\n"
        f"• 🧷 Order ID: <code>{esc(payload.get('order_id') or tx.get('oxapay_order_id'))}</code>\n"
        f"• ✔️ نتيجة المعالجة: <code>{esc(result.get('reason') or ('credited' if result.get('deposit_added') else 'logged'))}</code>"
    )
    try:
        await bot.send_message(chat_id=channel_id, text=text, parse_mode='HTML')
        return True
    except Exception as exc:
        logger.error(f"OxaPay deposit log channel send failed: {exc}")
        return False


def main():
    bot = Bot(token=settings.BOT_TOKEN)
    dp = Dispatcher()
    bot.deposit_fsm = dp.fsm
    app = web.Application()
    app['bot'] = bot

    # 🌟 (Update 20 / Perf) إبطال كاش لوحة الأدمن فور أي تعديل إداري مسموح له بتغيير بياناتها
    @web.middleware
    async def admin_mutation_cache_buster(request, handler):
        response = await handler(request)
        if request.method == 'POST' and request.path.startswith('/api/admin/'):
            _DASHBOARD_CACHE['data'] = None
        return response
    app.middlewares.append(admin_mutation_cache_buster)

    # Return HTTP 200 immediately; a slow user update must not hold Telegram's
    # webhook connection while the handler continues in the background.
    webhook_requests_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        handle_in_background=True,
    )
    webhook_requests_handler.register(app, path=WEBHOOK_PATH)

    async def health_check(request):
        return web.Response(text="Jude Robert Alive")

    app.router.add_get("/", health_check)
    app.router.add_post("/oxapay/webhook", oxapay_webhook_handler)
    # 🌟 مسارات Mini App
    app.router.add_get("/dashboard", serve_dashboard_html)
    button_editor.add_routes(app, WEBAPP_DIR)
    app.router.add_get("/user-app", serve_user_app_html)
    app.router.add_get("/user-app-pingo", serve_user_app_pingo_html)
    app.router.add_get("/wheel", serve_wheel_html)
    # Premium visual assets are read-only and additive; original routes/content remain unchanged.
    app.router.add_static("/emoji-assets", EMOJI_ASSETS_DIR, show_index=False)
    app.router.add_get("/api/user/me", user_me_api_handler)
    app.router.add_post("/api/user/checkin", user_checkin_handler)
    app.router.add_post("/api/user/bonus-to-game", user_bonus_to_game_handler)
    app.router.add_post("/api/user/spin-wheel", user_spin_wheel_handler)
    app.router.add_get("/api/user/wheel", user_wheel_api_handler)
    app.router.add_post("/api/user/wheel/buy", user_buy_wheel_spin_handler)
    app.router.add_post("/api/user/wheel/spin", user_wallet_spin_handler)
    app.router.add_post("/api/admin/flash", admin_flash_handler)
    app.router.add_post("/api/admin/gift-campaigns", admin_gift_campaigns_handler)
    app.router.add_get("/api/admin/features", admin_features_get_handler)
    app.router.add_post("/api/admin/features", admin_features_post_handler)
    app.router.add_get("/guides.html", serve_guides_html)
    app.router.add_get("/games-hub", serve_games_hub_html)
    app.router.add_get("/site-hub", serve_site_hub_html)
    app.router.add_get("/api/public/links", public_links_handler)
    app.router.add_get("/api/dashboard", dashboard_api_handler)
    app.router.add_get("/api/admin/settings", admin_settings_get_handler)
    app.router.add_post("/api/admin/settings", admin_settings_post_handler)
    app.router.add_post("/api/admin/agent-finance", admin_agent_finance_handler)
    app.router.add_get("/api/admin/health", admin_health_handler)
    app.router.add_get("/api/admin/neon", admin_neon_handler)
    app.router.add_get("/api/admin/render", admin_render_handler)
    app.router.add_post("/api/admin/broadcast", admin_broadcast_handler)
    app.router.add_get("/api/admin/broadcasts", admin_broadcasts_recent_handler)
    app.router.add_post("/api/admin/users", admin_users_handler)
    app.router.add_post("/api/admin/requests", admin_requests_handler)
    app.router.add_post("/api/admin/support", admin_support_handler)
    app.router.add_post("/api/admin/contests", admin_contests_handler)
    app.router.add_post("/api/admin/bonuses", admin_bonuses_handler)
    app.router.add_post("/api/admin/predictions", admin_predictions_handler)

    setup_application(app, dp, bot=bot)

    # 🌟 جلسة aiohttp مشتركة لطلبات Neon (تُنشأ مرة واحدة وتُغلق عند الإيقاف)
    async def _neon_session_startup(app):
        app['neon_session'] = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=6, connect=3)
        )

    async def _neon_session_cleanup(app):
        sess = app.get('neon_session')
        if sess:
            await sess.close()

    app.on_startup.append(_neon_session_startup)
    app.on_cleanup.append(_neon_session_cleanup)

    app.on_startup.append(lambda app: on_startup(dp, bot))
    app.on_shutdown.append(lambda app: on_shutdown(dp, bot))

    logger.info(f"Starting web server on {WEBAPP_HOST}:{WEBAPP_PORT}")
    web.run_app(app, host=WEBAPP_HOST, port=WEBAPP_PORT)


if __name__ == "__main__":
    main()
