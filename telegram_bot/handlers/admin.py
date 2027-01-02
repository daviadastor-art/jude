from telegram_bot.keyboards.premium import premium_button
import logging
import asyncio
from telegram_bot.deposit_notice import deposit_notice, mark_deposit_prompt
from telegram_bot.keyboards.inline import get_deposit_followup_keyboard
import time
import random
import string
import html
import re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton
from aiogram.filters import Command, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from config import settings
from config.currency import format_new
import database.repository as repo
from telegram_bot.gift_code_messages import format_single_code_announcement, format_game_code_batch_announcements
from ichancy_api.client import ichancy_api_client
from database.connection import DatabaseManager
from integrations.syriatel_cash import (
    verify_incoming_deposit,
    verify_shamcash_deposit,
    get_shamcash_balance,
    get_syriatel_cash_balance,
    transfer_shamcash,
    friendly_verification_reason,
)
from integrations import oxapay
from telegram_bot.middlewares.terms_check import invalidate_user_status_cache
from telegram_bot.backup import run_backup_and_send
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup
from integrations.sptoday import SPtodayRateError
from telegram_bot.exchange_rates import refresh_usd_rates_from_sptoday
from telegram_bot.deposit_audit import build_deposit_audit_block

router = Router()
logger = logging.getLogger(__name__)
_GAME_BALANCE_WITHDRAW_LOCK = asyncio.Lock()
_ICHANCY_ACCOUNTS_DELETE_LOCK = asyncio.Lock()
_ICHANCY_DELETE_BATCH_SIZE = 50

ADMIN_IDS = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]


# 🌟 العملة الموحدة: الليرة السورية الجديدة فقط.
def _fmt_syp_dual(amount_new):
    return f"<code>{format_new(amount_new)} ل.س جديدة</code>"


def is_admin_user(user_id) -> bool:
    return str(user_id) in ADMIN_IDS


async def _send_with_retry(send_coro, label="send", max_retries=2, delay=1.0):
    """🌟 إرسال آمن مع إعادة محاولة لمعالجة تقطّعات شبكة Render المؤقتة."""
    for attempt in range(1, max_retries + 2):
        try:
            return await send_coro
        except Exception as e:
            if attempt <= max_retries:
                logger.warning(f"{label} failed (attempt {attempt}/{max_retries + 1}): {e} - retrying in {delay}s")
                await asyncio.sleep(delay)
            else:
                logger.error(f"{label} failed after {max_retries + 1} attempts: {e}")
                return None


async def safe_edit_text(target_message, text, reply_markup=None, parse_mode="HTML"):
    try:
        await target_message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return True
    except Exception as e:
        logger.warning(f"admin safe_edit_text fallback triggered: {e}")
        try:
            await target_message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
            return True
        except Exception as inner_e:
            logger.error(f"admin safe_edit_text final fallback failed: {inner_e}")
            return False


async def safe_answer_callback(callback: CallbackQuery, text=None, show_alert=False):
    try:
        await callback.answer(text or "✔️", show_alert=show_alert)
        return True
    except Exception as e:
        logger.warning(f"admin safe_answer_callback ignored: {e}")
        return False


async def ensure_admin_callback(callback: CallbackQuery) -> bool:
    if not is_admin_user(callback.from_user.id):
        await safe_answer_callback(callback, "⛔ <b>لا تملك صلاحية الإدارة</b>\n\nلا يمكنك استخدام أدوات الإدارة بهذه الحساب.", show_alert=True)
        return False
    return True


async def ensure_admin_message(message: Message, state: FSMContext | None = None) -> bool:
    if not is_admin_user(message.from_user.id):
        if state:
            await state.clear()
        await message.answer("⛔ <b>لا تملك صلاحية الإدارة</b>\n\nلا يمكنك استخدام أدوات الإدارة بهذه الحساب.")
        return False
    return True


# 🌟 فلتر يطابق رسائل المشرف فقط عند وجود طلب رفض مخصص معلّق (مع استثناء الأوامر)
class HasPendingRejection(Filter):
    async def __call__(self, message: Message) -> bool:
        if not is_admin_user(message.from_user.id):
            return False
        # إذا كانت الرسالة أمراً يبدأ بـ / فإننا لا نعتبرها سبب رفض أبداً
        if message.text and message.text.strip().startswith('/'):
            if message.text.strip().lower() in ('/cancel', '/cancel_rejection', '/home', '/admin'):
                await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)
            return False
        return await asyncio.to_thread(repo.get_pending_rejection, message.from_user.id) is not None


@router.callback_query(F.data.startswith("user_details_"))
async def user_details_callback(callback: CallbackQuery):
    """Send user details to the admin privately or to the restricted request channel."""
    if not await ensure_admin_callback(callback):
        return
    telegram_id = callback.data.replace("user_details_", "")
    details = await asyncio.to_thread(repo.get_user_details, telegram_id)
    if not details:
        await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
        return

    terms = "نعم ✔️" if details.get('terms_accepted') else "لا ⛔"
    phone = html.escape(str(details.get('phone_number') or 'غير مشارك'))
    phone_verified_at = details.get('phone_verified_at')
    if hasattr(phone_verified_at, 'strftime'):
        phone_verified_at = phone_verified_at.strftime('%Y-%m-%d %H:%M')
    phone_verified_at = html.escape(str(phone_verified_at or '—'))
    text = (
        f"👤 <b>ملف المستخدم</b>\n\n"
        f"🔖 <b>Telegram ID:</b> <code>{details['telegram_id']}</code>\n"
        f"🏷️ <b>الاسم:</b> <code>{html.escape(str(details.get('telegram_username') or 'بدون معرف'))}</code>\n"
        f"🕹️ <b>اسم iChancy:</b> <code>{html.escape(str(details.get('ichancy_username') or 'غير مرتبط'))}</code>\n"
        f"🗝️ <b>Player ID:</b> <code>{html.escape(str(details.get('player_id') or 'غير متوفر'))}</code>\n"
        f"🔷 <b>رصيد البوت:</b> <code>{int(details.get('bot_balance', 0)):,} SYP</code>\n"
        f"🕹️ <b>رصيد اللعبة:</b> <code>{int(details.get('game_balance', 0)):,} ل.س جديدة</code>\n"
        f"📱 <b>رقم الهاتف:</b> <code>{phone}</code>\n"
        f"🕒 <b>وقت التحقق:</b> <code>{phone_verified_at}</code>\n"
        f"📃 <b>وافق على الشروط:</b> {terms}\n\n"
        f"📊 <b>ملخص المعاملات</b>\n"
        f"• الإجمالي: <code>{details['tx_count']}</code>\n"
        f"• معلّقة: <code>{details['pending_count']}</code>\n"
        f"• موافَق عليها: <code>{details['approved_count']}</code>\n"
        f"• مرفوضة: <code>{details['rejected_count']}</code>\n"
        f"🧑‍🤝‍🧑 <b>الإحالات النشطة:</b> <code>{details['ref_count']}</code>"
    )
    try:
        if callback.message and callback.message.chat.type in {"channel", "group", "supergroup"}:
            channel_text = "📩 <b>تفاصيل المستخدم المرتبط بطلب الشحن</b>\n\n" + text
            await callback.bot.send_message(
                chat_id=callback.message.chat.id,
                text=channel_text,
                parse_mode="HTML"
            )
            await safe_answer_callback(callback, "✔️ نُشرت التفاصيل في مجموعة/وجهة الطلبات.")
        else:
            await callback.bot.send_message(callback.from_user.id, text, parse_mode="HTML")
            await safe_answer_callback(callback, "✔️ أُرسلت التفاصيل إلى محادثتك الخاصة.")
    except Exception as e:
        logger.exception("Failed to send user details to the authorized destination: %s", e)
        await safe_answer_callback(callback, "تعذر إرسال التفاصيل. تحقق من صلاحيات البوت في المجموعة أو ابدأ محادثة خاصة معه.", show_alert=True)


def get_rejection_reason_keyboard(prefix: str, tx_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="الإيصال غير واضح", callback_data=f"{prefix}|receipt_unclear|{tx_id}"),
            premium_button(text="المبلغ غير مطابق", callback_data=f"{prefix}|amount_mismatch|{tx_id}")
        ],
        [
            premium_button(text="التحويل غير موجود", callback_data=f"{prefix}|transfer_missing|{tx_id}"),
            premium_button(text="بيانات ناقصة", callback_data=f"{prefix}|missing_data|{tx_id}")
        ],
        [premium_button(text="✍️ سبب مخصص", callback_data=f"{prefix}|custom|{tx_id}")],
        [premium_button(text="↩️ إلغاء", callback_data="caesar_control_panel")]
    ])


def map_reason_code(reason_code: str) -> str:
    return {
        'receipt_unclear': 'الإيصال غير واضح.',
        'amount_mismatch': 'المبلغ غير مطابق للطلب.',
        'transfer_missing': 'لم يتم العثور على التحويل.',
        'missing_data': 'البيانات المرسلة ناقصة أو غير كافية.',
    }.get(reason_code, 'تم رفض الطلب.')

class AdminStates(StatesGroup):
    entering_exchange_rate = State()
    entering_buy_rate = State()
    entering_sell_rate = State()
    entering_sptoday_api_key = State()
    entering_commission = State()
    entering_bot_gift_amount = State()
    entering_bonus_title = State()
    entering_bonus_percent = State()
    entering_bonus_min_amount = State()
    entering_bonus_max_amount = State()
    editing_payment_address = State()
    # 🌟 إدارة المستخدمين
    searching_user = State()
    setting_balance = State()
    user_amount = State()
    user_message = State()
    withdraw_user_message = State()
    withdraw_internal_note = State()
    # 📣 البث الجماعي من أزرار الأدمن
    broadcast_message = State()
    # 🌟 (Update 18) لوحة المتصدرين الأسبوعية
    entering_lb_prize_1 = State()
    entering_lb_prize_2 = State()
    entering_lb_prize_3 = State()
    entering_lb_min_turnover = State()
    entering_backup_interval = State()
    wheel_prize_value = State()
    wheel_prize_weight = State()
    wheel_photo = State()
    wheel_prize_label = State()
    cb_setting = State()
    wheel_edit_prize_value = State()
    wheel_edit_prize_weight = State()
    welcome_amount = State()
    wheel_gift_confirm = State()
    wheel_gift_user_id = State()
    wheel_gift_amount = State()
    game_codes_count = State()
    game_codes_amount = State()
    game_codes_users = State()
    game_codes_confirm = State()
    game_withdraw_users = State()
    game_withdraw_confirm = State()
    game_withdraw_completed = State()
    editing_payment_qr = State()



def get_admin_keyboard():
    gates = repo.get_service_gates()
    deposits_open = bool(gates.get('deposits_enabled', True) and gates.get('game_transfers_enabled', True))
    deposit_toggle_label = "⛔ إيقاف إيداعات البوت وiChancy" if deposits_open else "✅ تفعيل إيداعات البوت وiChancy"
    keyboard = [
        [premium_button(text="✨ لوحة التحكم الرئيسية", callback_data="caesar_control_panel")],
        [
            premium_button(text="🧪 فحص النظام والمحاكاة", callback_data="adm_system_probe"),
            premium_button(text="🔁 تصفير حسابي التجريبي", callback_data="adm_reset_my_test_balance")
        ],
        [premium_button(text="🧹 تصفير شامل للأرصدة والسجلات", callback_data="adm_reset_all_db")],
        [premium_button(text="💹 أسعار الصرف", callback_data="adm_rates_menu")],
        [premium_button(text="🏷️ عمولة السحب", callback_data="adm_comm_menu")],
        [premium_button(text="🕹️ رصيد محفظة الوكيل", callback_data="adm_agent_bal")],
        [premium_button(text="💸 سحب أرصدة iChancy للمستخدمين", callback_data="adm_game_balance_withdraw")],
        [premium_button(text="🗑️ حذف حسابات iChancy", callback_data="adm_ichancy_accounts_delete")],
        [premium_button(text="👤 بيانات الوكيل / الكاشيرة", callback_data="adm_agent_account_settings")],
        [premium_button(text="💳 عناوين الإيداع", callback_data="adm_payment_addresses")],
        [premium_button(text=deposit_toggle_label, callback_data="adm_toggle_all_deposits")],
        [premium_button(text="📣 إرسال رسالة للمستخدمين", callback_data="adm_broadcast")],
        [premium_button(text="🎟️ إنشاء أكواد", callback_data="adm_game_codes_create"), premium_button(text="📊 حالة الأكواد", callback_data="adm_game_codes_status")],
        [premium_button(text="🗄️ نسخ احتياطي", callback_data="adm_backup_menu")],
        [premium_button(text="🎁 الهدية الترحيبية", callback_data="adm_welcome")],
        [premium_button(text="🎡 عجلة الحظ", callback_data="adm_wheel_menu")],
        [
            premium_button(text="🎟️ إنشاء كود هدية", callback_data="adm_create_bot_gift"),
            premium_button(text="🧧 البونصات والعروض", callback_data="adm_bonus_menu")
        ],
        [premium_button(text="🤝 تفعيل/إيقاف الإحالات", callback_data="adm_referrals_toggle")],
        [premium_button(text="⛔ إغلاق لوحة التحكم", callback_data="adm_close_panel")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_admin_dashboard_keyboard(refresh_callback="caesar_control_panel"):
    base_url = getattr(settings, 'PUBLIC_APP_URL', getattr(settings, 'RENDER_EXTERNAL_URL', 'https://ichancy100.onrender.com')).rstrip('/')
    webapp_url = f"{base_url}/dashboard?v=admin-campaigns-v9-20260716"
    from aiogram.types import WebAppInfo
    gates = repo.get_service_gates()
    deposits_open = bool(gates.get('deposits_enabled', True) and gates.get('game_transfers_enabled', True))
    deposit_toggle_label = "⛔ إيقاف إيداعات البوت وiChancy" if deposits_open else "✅ تفعيل إيداعات البوت وiChancy"
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="💎 التعويض اليومي والأسبوعي", callback_data="adm_trigger_cashback")],
        [premium_button(text="🖌️ محرر الأزرار", url=f"{base_url}/button-editor")],
        [premium_button(text="📈 فتح لوحة التحكم المتقدمة", web_app=WebAppInfo(url=webapp_url))],
        [
            premium_button(text="🔍 إدارة المستخدمين", callback_data="adm_users_menu"),
            premium_button(text="💹 أسعار الصرف", callback_data="adm_rates_menu")
        ],
        [premium_button(text="🕹️ رصيد الوكيل", callback_data="adm_agent_bal")],
        [premium_button(text="👤 بيانات الوكيل / الكاشيرة", callback_data="adm_agent_account_settings")],
        [premium_button(text="💸 سحب أرصدة iChancy للمستخدمين", callback_data="adm_game_balance_withdraw")],
        [premium_button(text="🗑️ حذف حسابات iChancy", callback_data="adm_ichancy_accounts_delete")],
        [
            premium_button(text="💳 عناوين الإيداع", callback_data="adm_payment_addresses"),
            premium_button(text="📈 تحديث السيولة", callback_data="adm_sync_liquidity")
        ],
        [premium_button(text=deposit_toggle_label, callback_data="adm_toggle_all_deposits")],
        [premium_button(text="📣 إرسال رسالة للمستخدمين", callback_data="adm_broadcast")],
        [premium_button(text="🎟️ إنشاء أكواد", callback_data="adm_game_codes_create"), premium_button(text="📊 حالة الأكواد", callback_data="adm_game_codes_status")],
        [premium_button(text="🗄️ نسخ احتياطي", callback_data="adm_backup_menu")],
        [premium_button(text="🎁 الهدية الترحيبية", callback_data="adm_welcome")],
        [premium_button(text="🎡 عجلة الحظ", callback_data="adm_wheel_menu")],
        [
            premium_button(text="🧪 فحص النظام والمحاكاة", callback_data="adm_system_probe"),
            premium_button(text="🔁 تصفير حسابي التجريبي", callback_data="adm_reset_my_test_balance")
        ],
        [premium_button(text="🧹 تصفير شامل للأرصدة والسجلات", callback_data="adm_reset_all_db")],
        [
            premium_button(text="🎟️ إنشاء كود هدية", callback_data="adm_create_bot_gift"),
            premium_button(text="🧧 البونصات", callback_data="adm_bonus_menu")
        ],
        [premium_button(text="🤝 الإحالات", callback_data="adm_referrals_toggle")],
        [premium_button(text="🏅 لوحة المتصدرين الأسبوعية", callback_data="adm_lb_menu")],
        [premium_button(text="⛔ إغلاق", callback_data="back_to_main_menu")]
    ])


async def get_total_bot_balance() -> int:
    conn = None
    cur = None
    try:
        conn = await asyncio.to_thread(DatabaseManager.get_connection)
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(SUM(bot_balance), 0) FROM users")
        result = cur.fetchone()
        return int(result[0]) if result else 0
    except Exception as e:
        logger.error(f"Admin panel stats error: {e}")
        return 0
    finally:
        if cur:
            cur.close()
        if conn:
            await asyncio.to_thread(DatabaseManager.put_connection, conn)


def build_admin_dashboard_text(bot_settings, is_ichancy_api_alive, total_bot_balance, pending, recent, total_users, new_users, today_tx, approved_volume):
    agent_balance = bot_settings.get('agent_balance', 0)
    usd_buy_rate = float(bot_settings['usd_buy_rate'])
    usd_sell_rate = float(bot_settings['usd_sell_rate'])
    withdraw_commission = float(bot_settings['withdraw_commission'])

    dep_pending = [tx for tx in pending if tx['type'] == 'deposit_bot']
    wit_pending = [tx for tx in pending if tx['type'] == 'withdraw_bot']

    text = "📊 <b>لوحة الإدارة</b>\n\n"
    text += "ملخّص النشاط والأرصدة والطلبات في النظام.\n\n"
    text += "📈 <b>الإحصاءات العامة</b>\n"
    text += f"👥 <b>مستخدمو البوت المفعّلون (غير المحظورين):</b> <code>{total_users:,}</code>\n"
    text += f"🆕 <b>مفعّلون جدد اليوم السوري:</b> <code>{new_users}</code> | 🔁 <b>معاملات اليوم:</b> <code>{today_tx}</code>\n"
    text += f"✔️ <b>إجمالي قيمة المعاملات المعتمدة:</b> <code>{approved_volume:,} SYP</code>\n\n"

    text += "🪙 <b>══ الأرصدة المالية ══</b>\n"
    text += f"🔷 <b>أرصدة المستخدمين في البوت:</b> <code>{total_bot_balance:,} SYP</code>\n"
    text += f"🕹️ <b>محفظة الوكيل (iChancy):</b> <code>{agent_balance:,} ل.س جديدة</code>\n\n"

    text += "💱 <b>أسعار الصرف الحالية</b>\n"
    text += f"📈 <b>سعر شراء الدولار عند الإيداع:</b> <code>{usd_buy_rate:,.2f} ل.س</code>\n"
    text += f"📉 <b>سعر بيع الدولار عند السحب:</b> <code>{usd_sell_rate:,.2f} ل.س</code>\n"
    text += "🕹️ <b>سعر iChancy:</b> <code>1 ل.س جديدة = 1 ل.س جديدة</code>\n"
    text += f"🏷️ <b>عمولة السحب:</b> <code>{withdraw_commission:,.2f}%</code>\n\n"

    api_status = "🔹 متصل" if is_ichancy_api_alive else "🔻 غير متصل"
    text += "🔐 <b>حالة اتصال iChancy API</b>\n"
    text += f"<b>الحالة:</b> {api_status} | <b>تجديد الرموز:</b> تلقائي\n\n"

    text += "📋 <b>الطلبات المعلّقة</b>\n"
    text += f"📨 إيداع: <code>{len(dep_pending)}</code> | 📬 سحب: <code>{len(wit_pending)}</code>\n"
    if dep_pending:
        text += "<i>طلبات الإيداع:</i>\n"
        for tx in dep_pending[:5]:
            text += f"  • <code>#{tx['id']}</code> - {tx['amount']:,.0f} SYP\n"
    if wit_pending:
        text += "<i>طلبات السحب:</i>\n"
        for tx in wit_pending[:5]:
            text += f"  • <code>#{tx['id']}</code> - {tx['amount']:,.0f} SYP\n"

    text += "\n🕒 <b>أحدث العمليات</b>\n"
    for tx in recent[:5]:
        status_emoji = '🔹' if tx['status'] == 'approved' else '🔸' if tx['status'] == 'pending' else '🔻'
        text += f"{status_emoji} <code>#{tx['id']}</code> {tx['type']} - {tx['amount']:,.0f}\n"

    return text


async def send_deposit_result(bot, tx, updated_chat, text):
    if str(tx.get("payment_method") or "").strip().lower() in ("sham_syp", "sham_usd"):
        from telegram_bot.handlers.menu import get_shamcash_auto_config, send_shamcash_auto_message
        _, channel = get_shamcash_auto_config()
        if channel and str(updated_chat) == str(channel):
            return True  # The original review already shows the final decision.
        from telegram_bot.game_logs import group_text
        return await send_shamcash_auto_message(bot, group_text(text))
    return await send_log_message(bot, text)


async def send_log_message(bot, text, parse_mode="HTML"):
    log_channel_id = getattr(settings, "MISC_LOG_GROUP_ID", None)
    if not log_channel_id:
        return
    try:
        await bot.send_message(chat_id=log_channel_id, text=text, parse_mode=parse_mode)
    except Exception as e:
        logger.warning(f"send_log_message failed: {e}")


async def notify_user_about_transaction(bot, tx, text, *, deposit=False):
    try:
        extra = {"reply_markup": get_deposit_followup_keyboard()} if deposit else {}
        await bot.send_message(chat_id=tx['user_telegram_id'], text=text, parse_mode="HTML", **extra)
        if deposit:
            await mark_deposit_prompt(bot, tx['user_telegram_id'])
    except Exception as e:
        logger.warning(f"notify user failed: {e}")


async def safe_edit_status_message(message, text, parse_mode="HTML", reply_markup=None):
    """تحديث رسالة القناة مع الحفاظ على التفاصيل، ويدعم رسائل الصور/الكابتشن."""
    try:
        if getattr(message, 'photo', None):
            await message.edit_caption(caption=text, parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            await message.edit_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
        return True
    except Exception as e:
        logger.warning(f"safe_edit_status_message fallback triggered: {e}")
        try:
            await message.answer(text, parse_mode=parse_mode, reply_markup=reply_markup)
            return True
        except Exception as inner_e:
            logger.error(f"safe_edit_status_message final fallback failed: {inner_e}")
            return False


def append_final_status(original_text, status_text):
    base = (original_text or '').strip()
    if not base:
        return status_text
    return f"{base}\n\n{status_text}"


def get_withdraw_transfer_code(tx):
    raw = tx.get('transfer_number') or ''
    if raw.startswith('Code:'):
        return raw.split('|', 1)[0].replace('Code:', '').strip()
    return raw or '—'


def get_withdraw_recipient(tx):
    raw = tx.get('transfer_number') or ''
    if 'Recipient:' in raw:
        return raw.split('Recipient:', 1)[1].strip()
    return raw or '—'


def build_withdraw_approved_details(tx):
    user = repo.get_user(tx['user_telegram_id']) or {}
    bot_settings = repo.get_bot_settings()
    amount_syp = int(float(tx.get('amount') or 0))
    gateway = (tx.get('payment_method') or '').upper()
    recipient = get_withdraw_recipient(tx)
    code = get_withdraw_transfer_code(tx)
    commission_percent = float(bot_settings.get('withdraw_commission') or 0)

    if tx.get('payment_method') in ['sham_usd', 'wish_usd', 'usdt_trc', 'usdt_bep']:
        usd_sell_rate = float(bot_settings.get('usd_sell_rate') or 0)
        gross = (amount_syp / usd_sell_rate) if usd_sell_rate > 0 else 0
        commission = gross * (commission_percent / 100.0)
        net = gross - commission
        gross_label = f"{gross:,.2f} USD"
        commission_label = f"{commission:,.2f} USD"
        net_label = f"{net:,.2f} USD"
    else:
        commission = amount_syp * (commission_percent / 100.0)
        net = amount_syp - commission
        gross_label = f"{amount_syp:,.0f} SYP"
        commission_label = f"{commission:,.0f} SYP"
        net_label = f"{net:,.0f} SYP"

    username = user.get('telegram_username')
    username_text = html.escape(f"@{username}" if username else "@None")
    return (
        "📬 <b>طلب سحب جديد!</b>\n\n"
        f"🗝️ <b>رمز المعاملة:</b> <code>{code}</code>\n"
        f"🔖 <b>رقم الطلب:</b> <code>#{tx['id']}</code>\n"
        f"🧑‍💼 <b>العضو:</b> {username_text} (<code>{tx['user_telegram_id']}</code>)\n"
        f"💳 <b>بوابة السحب:</b> <code>{gateway}</code>\n"
        f"📲 <b>العنوان:</b> <code>{recipient}</code>\n"
        f"🪙 <b>المبلغ المخصوم:</b> <code>{amount_syp:,.0f} SYP</code>\n"
        f"📈 <b>القيمة قبل العمولة:</b> <code>{gross_label}</code>\n"
        f"🏷️ <b>العمولة:</b> <code>{commission_label}</code>\n"
        f"🧧 <b>الصافي المطلوب تحويله:</b> <code>{net_label}</code>\n\n"
        "✔️ <b>تم تأكيد التحويل.</b>"
    )


async def _gather_dashboard_stats():
    """جمع كل إحصائيات الداشبورد (مُختصرة لتفادي التكرار)."""
    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
    if int(bot_settings.get('agent_balance', 0) or 0) == 0:
        try:
            live_bal = await ichancy_api_client.get_admin_balance()
            if live_bal is not None:
                await asyncio.to_thread(repo.update_bot_settings, agent_balance=int(live_bal))
                bot_settings = await asyncio.to_thread(repo.get_bot_settings)
        except Exception:
            pass
    return {
        'bot_settings': bot_settings,
        'is_ichancy_api_alive': await ichancy_api_client.check_session_validity(),
        'total_bot_balance': await get_total_bot_balance(),
        'pending': await asyncio.to_thread(repo.get_pending_requests),
        'recent': await asyncio.to_thread(repo.get_all_transactions, 10),
        'total_users': await asyncio.to_thread(repo.get_total_users_count),
        'new_users': await asyncio.to_thread(repo.get_new_users_today),
        'today_tx': await asyncio.to_thread(repo.get_today_transactions_count),
        'approved_volume': await asyncio.to_thread(repo.get_transactions_volume, 'approved'),
    }


@router.callback_query(F.data == "caesar_control_panel")
async def caesar_control_panel(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    s = await _gather_dashboard_stats()
    text = build_admin_dashboard_text(
        s['bot_settings'], s['is_ichancy_api_alive'], s['total_bot_balance'],
        s['pending'], s['recent'], s['total_users'], s['new_users'],
        s['today_tx'], s['approved_volume']
    )
    keyboard = get_admin_dashboard_keyboard(refresh_callback="caesar_control_panel")
    await safe_edit_text(callback.message, text, reply_markup=keyboard, parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_toggle_all_deposits")
async def adm_toggle_all_deposits_callback(callback: CallbackQuery):
    """مفتاح طوارئ واحد لإيقاف/تفعيل إيداعات البوت وتحويلات iChancy معاً."""
    if not await ensure_admin_callback(callback):
        return

    gates = await asyncio.to_thread(repo.get_service_gates)
    currently_open = bool(
        gates.get('deposits_enabled', True)
        and gates.get('game_transfers_enabled', True)
    )
    new_enabled = not currently_open
    updated = await asyncio.to_thread(
        repo.update_service_gates,
        deposits_enabled=new_enabled,
        game_transfers_enabled=new_enabled,
    )

    if new_enabled:
        status_text = (
            "✅ <b>تم تفعيل الإيداعات</b>\n\n"
            "فُتحت إيداعات رصيد البوت وتحويلات الشحن إلى iChancy."
        )
        alert = "تم تفعيل إيداعات البوت وiChancy"
    else:
        status_text = (
            "⛔ <b>تم إيقاف الإيداعات بالكامل</b>\n\n"
            "توقف إنشاء إيداعات رصيد البوت وشحن حسابات iChancy للمستخدمين الجدد.\n"
            "لا يؤثر هذا المفتاح في طلبات السحب أو الطلبات المعلّقة."
        )
        alert = "تم إيقاف إيداعات البوت وiChancy"

    logger.info(
        "Admin %s changed all deposit gates: enabled=%s result=%s",
        callback.from_user.id,
        new_enabled,
        updated,
    )
    await safe_answer_callback(callback, alert, show_alert=True)
    await callback.message.answer(
        status_text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ لوحة الأدمن", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML",
    )


from database import jude_cashback as cbdb
from telegram_bot import jude_cashback as cb


def cb_btn(text,key):
    return premium_button(text=text,callback_data='jcb:'+key)


async def cb_panel(message,edit=True):
    prefs=await asyncio.to_thread(cbdb.config)
    waiting=await asyncio.to_thread(cbdb.history)
    rows=[]
    for a,b in [('enabled','auto'),('daily','weekly'),('d_pct','w_pct'),('d_min','w_min'),('d_max','w_max')]:
        row=[]
        for k in (a,b):
            val=prefs[k]
            shown=('✅' if val else '⛔') if isinstance(val,bool) else ('بلا حد' if k.endswith('max') and not val else str(val))
            row.append(cb_btn(f"{cb.LABELS[k]} • {shown}",k))
        rows.append(row)
    rows.append([cb_btn("🧮 حساب اليومي","calc_daily"),cb_btn("🧮 حساب الأسبوعي","calc_weekly")])
    rows.append([cb_btn("📒 سجل اللقطات","reads_0"),cb_btn("💸 سجل التوزيع","paid_0")])
    rows.append([cb_btn("📆 "+cb.DAYS[prefs['day']],"day"),cb_btn("📸 معاينة الأرصدة","preview")])
    lines=["💎 <b>إدارة التعويض</b>","تُقفل الدورة الساعة 11 مساءً بتوقيت دمشق. المعاينة لا تغيّرها.",
           "الحد الأدنى هو مبلغ التعويض. السقف صفر يعني بلا حد.","الأسبوعي يتطلب إيداعاً مؤكداً خلال الأسبوع ويُصرف بموافقتك."]
    for name,key in [('اليومي','daily'),('الأسبوعي','weekly')]:
        n,total=waiting.get(key,(0,0))
        lines.append(f"بانتظار صرف {name}: {n} مستخدم • {total:,} ل.س")
        rows.append([cb_btn(f"توزيع {name}",'ask_'+key)])
    rows.append([premium_button(text="↩️ لوحة الإدارة",callback_data="caesar_control_panel")])
    keyboard=InlineKeyboardMarkup(inline_keyboard=rows)
    if edit:
        await safe_edit_text(message,'\n'.join(lines),reply_markup=keyboard)
    else:
        await message.answer('\n'.join(lines),reply_markup=keyboard,parse_mode="HTML")


@router.callback_query((F.data=="adm_trigger_cashback") | F.data.startswith("jcb:"))
async def adm_trigger_cashback_callback(callback: CallbackQuery,state: FSMContext):
    if not await ensure_admin_callback(callback): return
    confirmation=(await state.get_data()).get('cb_confirm')
    await state.clear()
    await safe_answer_callback(callback)
    key=callback.data.split(':')[-1]
    prefs=await asyncio.to_thread(cbdb.config)
    if key in ('calc_daily','calc_weekly'):
        result=await asyncio.to_thread(cbdb.recalculate,key.split('_')[1])
        text="لا توجد دورة مغلقة مفعّلة." if result is None else f"إضافات جديدة من الدورة المغلقة: {result[0]} • {result[1]:,} ل.س"
        await callback.message.answer(text)
        return await cb_panel(callback.message)
    if key.startswith(('reads_','paid_')):
        which,page=key.split('_')
        offset=max(0,int(page))
        rows=await asyncio.to_thread(cbdb.archive,which=='paid',offset)
        lines=['💸 سجل التوزيع' if which=='paid' else '📒 سجل لقطات 23:00']
        for r in rows[:8]:
            lines.append(f"\n{r['day']} • {html.escape(str(r['ichancy_username'] or '—'))} • <code>{r['uid']}</code>")
            if which=='paid':
                lines.append(f"{cb.LABELS[r['program']]} • خسارة {r['loss']:,} • تعويض {r['amount']:,} ل.س")
                d=r['detail']
                if d:
                    lines.append(f"بداية {d['opening']:,} • شحن {d['charged']:,} • سحب {d['withdrawn']:,} • نهاية {d['closing']:,}")
            elif r['taken']:
                lines.append(f"رصيد {r['balance']:,} • وقت القراءة {r['taken'].astimezone(cbdb.TZ):%m-%d %H:%M:%S}")
            else:
                lines.append('⚠️ لم تصل قراءة')
        nav=[cb_btn("↩️ رجوع","menu")]
        if offset:
            nav.insert(0,cb_btn("السابق",f"{which}_{offset-8}"))
        if len(rows)>8:
            nav.append(cb_btn("التالي",f"{which}_{offset+8}"))
        return await safe_edit_text(callback.message,'\n'.join(lines),reply_markup=InlineKeyboardMarkup(inline_keyboard=[nav]))
    if key=='preview':
        await callback.message.answer("📸 بدأت المعاينة، من دون حفظ الأرصدة.")
        return await callback.message.answer(await cb.preview())
    if key.startswith('grant_'):
        kind=key[6:]
        if not confirmation or confirmation[0]!=kind:
            return await callback.message.answer("انتهت صلاحية التأكيد. أعد فتح التعويض.")
        result=await asyncio.to_thread(cbdb.pay,kind,expected=confirmation[1:])
        if result is None:
            return await callback.message.answer("تغيّر المجموع، راجع الاستحقاقات ثم أكّد مجدداً.")
        body=f"✅ توزيع {cb.LABELS[kind]} • {result[0]} مستحق • {result[1]:,} ل.س"
        cb.mail_ready.set()
        await cb.report(callback.bot,body)
        await callback.message.answer(body)
    if key.startswith('ask_'):
        action,kind=key.split('_',1)
        if kind not in ('daily','weekly'): return
        name=cb.LABELS[kind]
        if action=='ask':
            n,total=(await asyncio.to_thread(cbdb.history)).get(kind,(0,0))
            if not n:
                return await callback.message.answer("لا توجد تعويضات معلّقة.")
            await state.update_data(cb_confirm=(kind,n,int(total)))
            return await safe_edit_text(callback.message,f"تأكيد صرف {name} لـ {n} مستخدم بمجموع {total:,} ل.س؟",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[cb_btn('تأكيد','grant_'+kind),cb_btn('رجوع','menu')]]))
    if key=='day':
        return await safe_edit_text(callback.message,"اختر يوم احتساب الأسبوعي.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[cb_btn(name,'weekday_'+str(i))] for i,name in enumerate(cb.DAYS)]))
    if key.startswith('weekday_') and key[-1] in '0123456':
        await asyncio.to_thread(cbdb.config,'day',int(key[-1]))
    elif key in cbdb.DEFAULT:
        if isinstance(prefs[key],bool):
            await asyncio.to_thread(cbdb.config,key,not prefs[key])
        else:
            await state.set_state(AdminStates.cb_setting)
            await state.update_data(cb_field=key)
            return await safe_edit_text(callback.message,"أرسل "+cb.LABELS[key]+(" من 0 إلى 100." if key.endswith("pct") else " بالليرة كعدد صحيح."),reply_markup=InlineKeyboardMarkup(inline_keyboard=[[cb_btn("إلغاء","menu")]]))
    await cb_panel(callback.message)


@router.message(AdminStates.cb_setting)
async def change_cashback(message: Message,state: FSMContext):
    if not await ensure_admin_message(message,state): return
    key=(await state.get_data())['cb_field']
    try:
        number=Decimal((message.text or '').strip().rstrip('%٪').replace(',','.'))
        if not number.is_finite() or not 0<=number<=10**12: raise ValueError
        if key.endswith('pct'):
            if number>100 or number.as_tuple().exponent < -2: raise ValueError
            value=float(number)
        else:
            if number!=int(number): raise ValueError
            value=int(number)
    except (ValueError,InvalidOperation):
        return await message.answer("القيمة غير صالحة. أعد إرسال الرقم.")
    await asyncio.to_thread(cbdb.config,key,value)
    await state.clear()
    await cb_panel(message,False)


@router.callback_query(F.data == "adm_sync_liquidity")
async def adm_sync_liquidity_callback(callback: CallbackQuery):
    """تحديث جميع أرصدة اللاعبين من API iChancy وتوليد تقرير السيولة الشامل."""
    if not await ensure_admin_callback(callback):
        return
    
    await safe_answer_callback(callback, "⏳ جارٍ مزامنة الأرصدة وإعداد تقرير السيولة...", show_alert=True)
    
    status_msg = await callback.message.answer("🔁 <b>بدأت عملية مزامنة أرصدة اللاعبين...</b>\nيرجى الانتظار، يتم جلب البيانات على دفعات لتجنب الحظر.")
    
    try:
        players = await asyncio.to_thread(repo.get_all_player_ids)
        total_players = len(players)
        if total_players == 0:
            await status_msg.edit_text("⚠️ <b>لا يوجد لاعبون مرتبطون</b>\n\nلا يوجد حالياً لاعبون مرتبطون بالبوت.")
            return

        batch_size = 15
        for i in range(0, total_players, batch_size):
            batch = players[i : i + batch_size]
            for player in batch:
                tid, pid = player['telegram_id'], player['player_id']
                try:
                    # جلب الرصيد وتحديثه في قاعدة البيانات
                    balance = await ichancy_api_client.get_player_balance(pid)
                    if balance is not None:
                        await asyncio.to_thread(repo.update_user_game_balance, tid, balance)
                except Exception as e:
                    logger.warning(f"Failed to sync balance for {tid}: {e}")
            
            # تحديث رسالة التقدم كل دفعة
            processed = min(i + batch_size, total_players)
            await status_msg.edit_text(f"🔁 جارٍ تحديث الأرصدة: <code>{processed}/{total_players}</code> لاعب...")
            await asyncio.sleep(1) # فاصل زمني لتجنب Rate Limit

        # 📈 حساب الإجماليات للتقرير
        bot_liquidity = await asyncio.to_thread(repo.get_total_bot_balances)
        game_liquidity = await asyncio.to_thread(repo.get_total_game_balances)
        agent_wallet = await ichancy_api_client.get_admin_balance()
        
        # حساب المؤشرات المالية
        net_liabilities = bot_liquidity + game_liquidity
        coverage_ratio = (agent_wallet / game_liquidity * 100) if game_liquidity > 0 else 100.0
        
        # تحديد حالة الأمان
        security_status = "🔹 السيولة كافية" if agent_wallet >= game_liquidity else "🔻 عجز في السيولة"
        risk_note = "" if agent_wallet >= game_liquidity else f"🚧 تحتاج لشحن محفظة الوكيل بمبلغ <code>{game_liquidity - agent_wallet:,} ل.س جديدة</code> لتغطية كافة الأرصدة."

        report_text = (
            "━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📈 <b>تقرير السيولة الشامل</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🔷 <b>سيولة البوت (نقد):</b>\n<code>{bot_liquidity:,} SYP</code>\n"
            f"🕹️ <b>سيولة المنصة (أرصدة لاعبين):</b>\n<code>{game_liquidity:,} ل.س جديدة</code>\n"
            f"🏛️ <b>رصيد محفظة الوكيل (احتياطي):</b>\n<code>{agent_wallet:,} ل.س جديدة</code>\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📉 <b>صافي الالتزامات الإجمالية:</b>\n<code>{net_liabilities:,} SYP/ل.س جديدة</code>\n"
            f"🛡️ <b>نسبة التغطية:</b> <code>{coverage_ratio:.2f}%</code>\n"
            f"🚩 <b>حالة الأمان:</b> {security_status}\n"
            f"{risk_note}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"⏰ <i>تاريخ التقرير: {datetime.now().strftime('%Y-%m-%d %H:%M')}</i>"
        )
        
        await status_msg.delete()
        await callback.message.answer(report_text, parse_mode="HTML")
        
    except Exception as e:
        logger.error(f"Liquidity sync error: {e}", exc_info=True)
        await status_msg.edit_text(f"⛔ حدث خطأ أثناء إعداد التقرير:\n<code>{str(e)}</code>", parse_mode="HTML")


def _game_withdraw_progress(done, total, detail=""):
    total = max(1, int(total or 0))
    done = min(total, max(0, int(done or 0)))
    width = 14
    filled = int(width * done / total)
    bar = "█" * filled + "░" * (width - filled)
    suffix = f"\n{html.escape(str(detail))}" if detail else ""
    return f"<b>⏳ جارٍ التنفيذ</b>\n<code>[{bar}] {done * 100 // total}%</code>\n<code>{done}/{total}</code>{suffix}"


def _game_withdraw_keyboard(*, allow_confirm=False, allow_failures=False, failures_page=0, failures_pages=0):
    rows = []
    if allow_confirm:
        rows.append([premium_button(text="✅ تأكيد السحب الآن", callback_data="adm_gbw_confirm")])
    if allow_failures:
        rows.append([premium_button(text="⚠️ عرض العمليات الفاشلة / غير المؤكدة", callback_data=f"adm_gbw_fail:{failures_page}")])
    if failures_pages > 1:
        nav = []
        if failures_page > 0:
            nav.append(premium_button(text="⬅️ السابق", callback_data=f"adm_gbw_fail:{failures_page - 1}"))
        if failures_page + 1 < failures_pages:
            nav.append(premium_button(text="التالي ➡️", callback_data=f"adm_gbw_fail:{failures_page + 1}"))
        if nav:
            rows.append(nav)
    rows.append([premium_button(text="↩️ بدء عملية جديدة", callback_data="adm_game_balance_withdraw")])
    rows.append([premium_button(text="لوحة الأدمن", callback_data="caesar_control_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "adm_game_balance_withdraw")
async def adm_game_balance_withdraw_menu(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_answer_callback(callback)
    await callback.message.answer(
        "💸 <b>سحب رصيد اللاعبين من iChancy</b>\n\n"
        "سيُقرأ الرصيد الحالي مباشرةً من iChancy لكل حساب، وليس من الرصيد المحفوظ في البوت. "
        "ستظهر معاينة للمبالغ قبل أي سحب، وبعدها يلزم تأكيد منفصل.\n\n"
        "اختر النطاق:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="👥 فحص جميع الحسابات المرتبطة", callback_data="adm_gbw_all")],
            [premium_button(text="🎯 اختيار حسابات محددة", callback_data="adm_gbw_select")],
            [premium_button(text="إلغاء", callback_data="adm_gbw_cancel")],
        ]),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_gbw_all")
async def adm_game_balance_withdraw_all(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "⏳ سأقرأ الأرصدة الحية؛ لم يبدأ أي سحب بعد.")
    users = await asyncio.to_thread(repo.get_users_with_player_ids)
    await _scan_game_withdraw_candidates(callback.message, state, users, [], "جميع الحسابات المرتبطة")


@router.callback_query(F.data == "adm_gbw_select")
async def adm_game_balance_withdraw_select(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.set_state(AdminStates.game_withdraw_users)
    await safe_answer_callback(callback)
    await callback.message.answer(
        "أرسل معرّف تيليغرام أو <code>Player ID</code> أو اسم مستخدم iChancy لكل حساب.\n"
        "افصل بينها بمسافة أو فاصلة. مثال: <code>123456789, player_abc</code>\n\n"
        "رح أفحص الرصيد الحي لكل حساب وأعرض معاينة قبل ما يبدأ أي سحب. للإلغاء أرسل /cancel.",
        parse_mode="HTML",
    )


@router.message(AdminStates.game_withdraw_users)
async def adm_game_balance_withdraw_users_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    text = (message.text or "").strip()
    if text.lower() in {"/cancel", "إلغاء", "الغاء"}:
        await state.clear()
        await message.answer("تم إلغاء اختيار الحسابات، ولم يُنفّذ أي سحب.")
        return
    tokens = [part.strip().lstrip("@") for part in text.replace(",", " ").replace(";", " ").split() if part.strip()]
    if not tokens:
        await message.answer("ما وصلني أي معرّف. أرسل معرّفًا واحدًا أو أكثر، أو /cancel.")
        return

    users = await asyncio.to_thread(repo.get_users_with_player_ids)
    lookup = {}
    for row in users:
        for value in (row.get("telegram_id"), row.get("player_id"), row.get("ichancy_username")):
            key = str(value or "").strip().lower()
            if key:
                lookup.setdefault(key, row)
    selected, unmatched, seen_players = [], [], set()
    for token in tokens:
        row = lookup.get(token.lower())
        if not row:
            unmatched.append({"user": token, "player_id": "—", "reason": "لم يطابق معرّفًا مرتبطًا بحساب iChancy."})
            continue
        pid = str(row.get("player_id") or "").strip()
        if not pid:
            unmatched.append({"user": str(row.get("telegram_id") or token), "player_id": "—", "reason": "لا يوجد Player ID مرتبط بهذا المستخدم."})
            continue
        if pid in seen_players:
            continue
        seen_players.add(pid)
        selected.append(row)
    await _scan_game_withdraw_candidates(message, state, selected, unmatched, f"حسابات محددة ({len(selected)})")


async def _scan_game_withdraw_candidates(target, state, users, initial_failures, scope_label):
    """Read each candidate's live iChancy balance; never consult cached game_balance."""
    unique, seen = [], set()
    for row in users or []:
        pid = str(row.get("player_id") or "").strip()
        if not pid:
            initial_failures.append({"user": str(row.get("telegram_id") or "—"), "player_id": "—", "reason": "لا يوجد Player ID."})
            continue
        if pid not in seen:
            seen.add(pid)
            unique.append(row)
    status = await target.answer("🔎 <b>جارٍ فحص الأرصدة المباشرة من iChancy...</b>\nلم يبدأ أي تحويل.", parse_mode="HTML")
    candidates, failures, zero_count = [], list(initial_failures or []), 0
    total = len(unique)
    step = max(1, total // 20)
    for index, row in enumerate(unique, 1):
        tid = str(row.get("telegram_id") or "")
        pid = str(row.get("player_id") or "")
        try:
            live_balance = await ichancy_api_client.get_player_balance(pid)
            if live_balance is None:
                failures.append({"user": tid or "—", "player_id": pid, "reason": "تعذرت قراءة الرصيد الحي من iChancy."})
            else:
                live_balance = int(live_balance)
                if live_balance < 0:
                    failures.append({"user": tid or "—", "player_id": pid, "reason": f"قيمة رصيد غير متوقعة من iChancy: {live_balance}."})
                elif live_balance == 0:
                    zero_count += 1
                else:
                    candidates.append({
                        "telegram_id": tid,
                        "player_id": pid,
                        "username": str(row.get("ichancy_username") or ""),
                        "preview_balance": live_balance,
                    })
        except Exception as exc:
            failures.append({"user": tid or "—", "player_id": pid, "reason": f"خطأ أثناء قراءة iChancy: {type(exc).__name__}."})
        if index % step == 0 or index == total:
            try:
                await status.edit_text(_game_withdraw_progress(index, total, "فحص فقط؛ لم يبدأ أي سحب."), parse_mode="HTML")
            except Exception:
                pass
        if index % 10 == 0:
            await asyncio.sleep(0.15)

    preview_total = sum(int(item["preview_balance"]) for item in candidates)
    await state.update_data(
        game_withdraw_candidates=candidates,
        game_withdraw_failures=failures,
        game_withdraw_scope=scope_label,
        game_withdraw_zero_count=zero_count,
        game_withdraw_completed=False,
        game_withdraw_running=False,
    )
    await state.set_state(AdminStates.game_withdraw_confirm)
    keyboard = _game_withdraw_keyboard(allow_confirm=bool(candidates), allow_failures=bool(failures))
    preview = (
        "🔎 <b>اكتمل فحص iChancy — لم يبدأ أي سحب</b>\n\n"
        f"📌 النطاق: <code>{html.escape(scope_label)}</code>\n"
        f"👥 حسابات مفحوصة: <code>{len(unique):,}</code>\n"
        f"💰 أرصدة موجبة جاهزة للمعاينة: <code>{len(candidates):,}</code>\n"
        f"🪙 إجمالي الأرصدة المقروءة: <code>{preview_total:,} ل.س جديدة</code>\n"
        f"▫️ حسابات رصيدها صفر: <code>{zero_count:,}</code>\n"
        f"⚠️ تعذر التحقق/حسابات غير مطابقة: <code>{len(failures):,}</code>\n\n"
        "إذا أكدت، سيُعاد فحص رصيد كل لاعب مباشرةً قبل سحبه. قد يتغير الإجمالي إذا تحرك الرصيد بين المعاينة والتنفيذ. "
        "لن يُضاف رصيد للبوت إلا بعد تأكيد نجاح السحب وتسويته."
    )
    await status.edit_text(preview, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data == "adm_gbw_confirm")
async def adm_game_balance_withdraw_confirm(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    data = await state.get_data()
    if data.get("game_withdraw_running") or data.get("game_withdraw_completed"):
        await safe_answer_callback(callback, "هذه العملية بدأت أو اكتملت بالفعل.", show_alert=True)
        return
    candidates = data.get("game_withdraw_candidates") or []
    if not candidates:
        await safe_answer_callback(callback, "ما في أرصدة موجبة جاهزة للسحب.", show_alert=True)
        return
    if _GAME_BALANCE_WITHDRAW_LOCK.locked():
        await safe_answer_callback(callback, "في عملية سحب جماعية أخرى قيد التنفيذ. حاول بعد انتهائها.", show_alert=True)
        return
    await state.update_data(game_withdraw_running=True)
    await safe_answer_callback(callback, "بدأ التنفيذ بعد التأكيد. لا تعيد الضغط.")
    status = await callback.message.answer(_game_withdraw_progress(0, len(candidates), "نعيد قراءة الرصيد الحي قبل كل عملية."), parse_mode="HTML")

    async with _GAME_BALANCE_WITHDRAW_LOCK:
        from telegram_bot.handlers.menu import withdraw_from_player_game

        failures = list(data.get("game_withdraw_failures") or [])
        succeeded = skipped_zero = total_withdrawn = total_credited = 0
        total = len(candidates)
        step = max(1, total // 20)
        for index, item in enumerate(candidates, 1):
            tid, pid = str(item.get("telegram_id") or ""), str(item.get("player_id") or "")
            try:
                live_balance = await ichancy_api_client.get_player_balance(pid)
                if live_balance is None:
                    failures.append({"user": tid or "—", "player_id": pid, "reason": "تعذرت إعادة قراءة الرصيد الحي قبل السحب؛ لم يُرسل طلب سحب."})
                elif int(live_balance) <= 0:
                    skipped_zero += 1
                else:
                    amount = int(live_balance)
                    result = await withdraw_from_player_game(
                        int(tid), Decimal(amount), callback.bot,
                        player_balance_before=amount, audit_balances=False,
                    )
                    if isinstance(result, dict) and result.get("success"):
                        succeeded += 1
                        total_withdrawn += amount
                        total_credited += int(result.get("cash_credited") or 0)
                    else:
                        reason = "نتيجة السحب غير مؤكدة؛ لا تعِد المحاولة قبل مطابقة سجل iChancy." if isinstance(result, dict) and result.get("uncertain") else "رفض iChancy العملية أو تعذرت تسوية الرصيد."
                        if isinstance(result, dict):
                            if result.get("withdrawal_confirmed"):
                                total_withdrawn += amount
                                reason = "iChancy أكد السحب لكن إضافة الرصيد للبوت تحتاج استكمالًا يدويًا؛ لا تعِد سحب هذا الحساب."
                            else:
                                reason = str(result.get("message") or result.get("reason") or reason)
                            if result.get("tx_id"):
                                reason += f" (معاملة البوت #{result['tx_id']})"
                        failures.append({"user": tid or "—", "player_id": pid, "amount": amount, "reason": reason})
            except Exception as exc:
                failures.append({"user": tid or "—", "player_id": pid, "reason": f"استثناء أثناء العملية: {type(exc).__name__}. راجع سجل المعاملة قبل أي إعادة محاولة."})

            if index % step == 0 or index == total:
                try:
                    await status.edit_text(
                        _game_withdraw_progress(index, total, f"نجح {succeeded} • فشل/غير مؤكد {len(failures)} • تخطي صفر {skipped_zero}"),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            if index % 5 == 0:
                await asyncio.sleep(0.1)

    await state.update_data(
        game_withdraw_failures=failures,
        game_withdraw_succeeded=succeeded,
        game_withdraw_total_withdrawn=total_withdrawn,
        game_withdraw_total_credited=total_credited,
        game_withdraw_skipped_zero=skipped_zero,
        game_withdraw_running=False,
        game_withdraw_completed=True,
    )
    await state.set_state(AdminStates.game_withdraw_completed)
    report = (
        "✅ <b>اكتمل تنفيذ سحب أرصدة iChancy</b>\n\n"
        f"📌 النطاق: <code>{html.escape(str(data.get('game_withdraw_scope') or '—'))}</code>\n"
        f"✅ عمليات ناجحة: <code>{succeeded:,}</code>\n"
        f"⚠️ فاشلة أو تحتاج مطابقة: <code>{len(failures):,}</code>\n"
        f"▫️ تخطي لأن الرصيد صار صفرًا: <code>{skipped_zero:,}</code>\n"
        f"💸 إجمالي المسحوب المؤكد من iChancy: <code>{total_withdrawn:,} ل.س جديدة</code>\n"
        f"👛 إجمالي ما أُضيف فعليًا لرصيد البوت: <code>{total_credited:,} ل.س جديدة</code>\n\n"
        "النتائج غير المؤكدة لا تُعاد تلقائيًا؛ طابقها من سجل iChancy ومعاملات البوت قبل أي محاولة أخرى."
    )
    await status.edit_text(
        report,
        reply_markup=_game_withdraw_keyboard(allow_failures=bool(failures)),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm_gbw_fail:"))
async def adm_game_balance_withdraw_failures(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    try:
        page = max(0, int(callback.data.rsplit(":", 1)[1]))
    except (TypeError, ValueError):
        page = 0
    data = await state.get_data()
    failures = data.get("game_withdraw_failures") or []
    if not failures:
        await safe_answer_callback(callback, "ما في عمليات فاشلة مسجلة.", show_alert=True)
        return
    page_size = 4
    pages = max(1, (len(failures) + page_size - 1) // page_size)
    page = min(page, pages - 1)
    lines = []
    for number, failure in enumerate(failures[page * page_size:(page + 1) * page_size], page * page_size + 1):
        lines.append(
            f"<b>{number}.</b> Telegram <code>{html.escape(str(failure.get('user') or '—'))}</code> • "
            f"Player ID <code>{html.escape(str(failure.get('player_id') or '—'))}</code>\n"
            f"المبلغ: <code>{int(failure.get('amount') or 0):,}</code> • "
            f"التفصيل: {html.escape(str(failure.get('reason') or 'غير متوفر'))}"
        )
    text = f"⚠️ <b>تفاصيل الفشل/عدم التأكد ({page + 1}/{pages})</b>\n\n" + "\n\n".join(lines)
    await safe_answer_callback(callback)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=_game_withdraw_keyboard(allow_failures=True, failures_page=page, failures_pages=pages),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_gbw_cancel")
async def adm_game_balance_withdraw_cancel(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_answer_callback(callback, "تم الإلغاء؛ لم يُنفّذ أي سحب.", show_alert=True)
    await safe_edit_text(
        callback.message,
        "تم إلغاء تدفق سحب أرصدة iChancy. لم يُنفّذ أي تحويل.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ لوحة الأدمن", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_system_probe")
async def adm_system_probe_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "⏳ جارٍ فحص النظام ومحاكاة العمليات...")
    t0 = time.perf_counter()
    db_ok = False
    db_latency = 0
    try:
        cur = await asyncio.to_thread(DatabaseManager.execute_query_dict, "SELECT 1 as ping", fetch='one')
        if cur and cur.get('ping') == 1:
            db_ok = True
            db_latency = round((time.perf_counter() - t0) * 1000, 1)
    except Exception as e:
        logger.warning(f"Probe DB error: {e}")

    t1 = time.perf_counter()
    session_ok = False
    api_latency = 0
    try:
        session_ok = await ichancy_api_client.check_session_validity()
        api_latency = round((time.perf_counter() - t1) * 1000, 1)
    except Exception as e:
        logger.warning(f"Probe API error: {e}")

    dry_run_ok = False
    try:
        conn = await asyncio.to_thread(DatabaseManager.get_connection)
        c = conn.cursor()
        c.execute("SELECT bot_balance FROM users WHERE telegram_id = %s FOR UPDATE", (str(callback.from_user.id),))
        row = c.fetchone()
        if row is not None:
            c.execute("UPDATE users SET bot_balance = bot_balance + 10000 WHERE telegram_id = %s", (str(callback.from_user.id),))
            conn.rollback() # 🔐 تراجع فوري حتى لا يتغير الرقم الفعلي!
            dry_run_ok = True
        else:
            conn.rollback()
    except Exception as e:
        logger.warning(f"Probe Dry-Run error: {e}")

    report = (
        "🧪 <b>تقرير فحص النظام والمحاكاة</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"💿 <b>قاعدة البيانات (PostgreSQL):</b>\n"
        f"└ الحالة: {'🔹 متصل بكفاءة' if db_ok else '🔻 تعذر الاتصال'}\n"
        f"└ زمن الاستجابة: <code>{db_latency} ms</code>\n\n"
        f"🍪 <b>جلسة وكيل iChancy:</b>\n"
        f"└ الحالة: {'🔹 نشطة وفعالة' if session_ok else '🔻 تحتاج تحديث'}\n"
        f"└ زمن استجابة الواجهة البرمجية: <code>{api_latency} ms</code>\n\n"
        f"🧪 <b>اختبار محاكاة المعاملة:</b>\n"
        f"└ فحص القفل والتراجع: {'🔹 ناجح (بدون زيادة أرصدة)' if dry_run_ok else '🔸 يحتاج تحقق'}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🔆 <i>اكتمل فحص الاتصال والتزامن والمحاكاة دون تغيير الأرصدة الفعلية.</i>"
    )
    await safe_edit_text(callback.message, report, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🔁 إعادة الفحص الآن", callback_data="adm_system_probe")],
        [premium_button(text="↩️ عودة للوحة التحكم", callback_data="caesar_control_panel")]
    ]), parse_mode="HTML")


@router.callback_query(F.data == "adm_reset_my_test_balance")
async def adm_reset_my_test_balance_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tid = str(callback.from_user.id)
    try:
        await asyncio.to_thread(DatabaseManager.execute_query, """UPDATE users
               SET bot_balance = 0, bonus_balance = 0, game_bonus_amount = 0, bonus_base_balance = 0,
                   promo_pending_balance = 0
               WHERE telegram_id = %s""",
            (tid,)
        )
        await asyncio.to_thread(DatabaseManager.execute_query, "DELETE FROM transactions WHERE user_telegram_id = %s AND (payment_method IN ('game', 'test', 'sandbox') OR reviewed_by = %s OR reviewed_by = 'auto_syriatel')",
            (tid, str(callback.from_user.id))
        )
        if hasattr(DatabaseManager, 'invalidate_settings_cache'):
            await asyncio.to_thread(DatabaseManager.invalidate_settings_cache)
        await safe_answer_callback(callback, "✔️ تم تصفير حسابك الاختباري وتنظيف المعاملات التجريبية بنجاح!", show_alert=True)
        await caesar_control_panel(callback)
    except Exception as e:
        logger.error(f"Reset test balance error: {e}")
        await safe_answer_callback(callback, "⛔ تعذر تصفير الرصيد الاختباري", show_alert=True)


def _ichancy_delete_progress_text(processed, total):
    percent = min(100, int(processed * 100 / total)) if total else 100
    filled = percent * 12 // 100
    bar = "█" * filled + "░" * (12 - filled)
    return (
        f"📊 <code>{bar}</code> <b>{percent}%</b>\n"
        f"👤 تمت معالجة <code>{processed:,}</code> من <code>{total:,}</code> حساباً."
    )


@router.callback_query(F.data == "adm_ichancy_accounts_delete")
async def adm_ichancy_accounts_delete_preview(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        user_ids = await asyncio.to_thread(repo.get_ichancy_account_user_ids)
    except Exception:
        logger.exception("Could not count locally linked iChancy accounts")
        await safe_answer_callback(callback, "⛔ تعذر جلب عدد الحسابات حالياً.", show_alert=True)
        return

    total = len(user_ids)
    if not total:
        await safe_edit_text(
            callback.message,
            "🕹️ ما في حسابات iChancy مرتبطة مخزّنة بقاعدة البوت حالياً.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="↩️ عودة للوحة التحكم", callback_data="caesar_control_panel")]
            ]),
            parse_mode="HTML",
        )
        await safe_answer_callback(callback)
        return

    await safe_edit_text(
        callback.message,
        "⚠️ <b>تأكيد حذف روابط حسابات iChancy</b>\n\n"
        f"عدد الحسابات المرتبطة حالياً بقاعدة البوت: <b>{total:,}</b>.\n\n"
        "سيتم مسح اسم المستخدم وكلمة المرور والبريد وPlayer ID وتاريخ إنشاء الحساب من قاعدة البوت فقط. "
        "لن تتأثر حسابات تيليغرام أو أرصدة البوت واللعبة أو السجلات، ولن تُحذف الحسابات من منصة iChancy نفسها. "
        "بعدها يستطيع المستخدم بدء إنشاء حساب جديد من البوت.\n\n"
        "هل ترغب بمتابعة الحذف؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🗑️ نعم، احذف روابط الحسابات", callback_data="adm_ichancy_accounts_delete_confirm")],
            [premium_button(text="⛔ إلغاء", callback_data="caesar_control_panel")],
        ]),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_ichancy_accounts_delete_confirm")
async def adm_ichancy_accounts_delete_confirm(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    if _ICHANCY_ACCOUNTS_DELETE_LOCK.locked():
        await safe_answer_callback(callback, "⏳ عملية حذف الحسابات جارية بالفعل.", show_alert=True)
        return

    async with _ICHANCY_ACCOUNTS_DELETE_LOCK:
        try:
            # Recount at confirmation time so progress and outcome match current records.
            user_ids = await asyncio.to_thread(repo.get_ichancy_account_user_ids)
        except Exception:
            logger.exception("Could not load locally linked iChancy accounts for deletion")
            await safe_answer_callback(callback, "⛔ تعذر بدء الحذف؛ لم تتغير بيانات الحسابات.", show_alert=True)
            return

        total = len(user_ids)
        if not total:
            await safe_edit_text(
                callback.message,
                "✔️ لا توجد حسابات iChancy مرتبطة تحتاج إلى حذف.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [premium_button(text="↩️ عودة للوحة التحكم", callback_data="caesar_control_panel")]
                ]),
                parse_mode="HTML",
            )
            await safe_answer_callback(callback)
            return

        await safe_edit_text(
            callback.message,
            "⏳ <b>جارٍ حذف روابط حسابات iChancy من قاعدة البوت…</b>\n\n"
            + _ichancy_delete_progress_text(0, total),
            parse_mode="HTML",
        )
        await safe_answer_callback(callback, "بدأ حذف روابط الحسابات…")

        processed = 0
        deleted = 0
        try:
            for start in range(0, total, _ICHANCY_DELETE_BATCH_SIZE):
                batch = user_ids[start:start + _ICHANCY_DELETE_BATCH_SIZE]
                deleted += await asyncio.to_thread(repo.clear_ichancy_account_user_ids, batch)
                processed += len(batch)
                await safe_edit_text(
                    callback.message,
                    "⏳ <b>جارٍ حذف روابط حسابات iChancy من قاعدة البوت…</b>\n\n"
                    + _ichancy_delete_progress_text(processed, total),
                    parse_mode="HTML",
                )
        except Exception:
            logger.exception(
                "iChancy account-link cleanup stopped after %s/%s users; cleared=%s",
                processed, total, deleted,
            )
            await safe_edit_text(
                callback.message,
                "⚠️ <b>توقف الحذف قبل اكتماله بسبب خطأ في قاعدة البيانات.</b>\n\n"
                + _ichancy_delete_progress_text(processed, total)
                + f"\n✔️ تم حذف بيانات ربط <code>{deleted:,}</code> حساباً قبل التوقف.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [premium_button(text="↩️ عودة للوحة التحكم", callback_data="caesar_control_panel")]
                ]),
                parse_mode="HTML",
            )
            return

        await safe_edit_text(
            callback.message,
            "✅ <b>اكتمل حذف روابط حسابات iChancy من قاعدة البوت.</b>\n\n"
            f"تم حذف بيانات ربط <code>{deleted:,}</code> حساباً.\n"
            "بقيت حسابات المستخدمين وأرصدتهم وسجلاتهم كما هي، والحسابات الخارجية على iChancy لم تُمس. "
            "يمكن للمستخدمين بدء إنشاء حسابات جديدة من البوت.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="↩️ عودة للوحة التحكم", callback_data="caesar_control_panel")]
            ]),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "adm_reset_all_db")
async def adm_reset_all_db_confirm(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(
        callback.message,
        "🚧 <b>تنبيه حاسم: تصفير شامل لكل قاعدة البيانات (إنهاء المرحلة التجريبية)</b>\n\n"
        "هل أنت متأكد من رغبتك في تصفير مسح جميع الأرصدة، وسجلات الإيداع والسحب، وسجلات الهدايا والحضور والعجلة، وإجمالي الإيداعات ومستويات VIP لجميع المستخدمين في قاعدة البيانات؟\n\n"
        "🛡️ <i>سيتم الاحتفاظ بحسابات وأسماء المستخدمين وربطهم بـ iChancy كما هي بأمان تام، مع إعادة كل الأرصدة والبيانات إلى الصفر!</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🚧 نعم، انتقل للتأكيد النهائي", callback_data="adm_reset_all_db_step2")],
            [premium_button(text="⛔ إلغاء وعودة", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_reset_all_db_step2")
async def adm_reset_all_db_confirm_step2(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(
        callback.message,
        "🚧 <b>التأكيد النهائي والأخير (Double Confirmation)</b>\n\n"
        "أنت على وشك تنفيذ تصفير كامل ومسح لجميع الجداول المالية والإحصائية في قاعدة البيانات للبدء من الصفر.\n"
        "هل تنفذ أمر التصفير الشامل الآن؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="💫 تنفيذ التصفير الشامل الآن (EXECUTE)", callback_data="adm_reset_all_db_confirmed")],
            [premium_button(text="⛔ تراجع وإلغاء", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_reset_all_db_confirmed")
async def adm_reset_all_db_execute(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "⏳ جارٍ تنفيذ التصفير الشامل لكافة الخزائن والجداول...", show_alert=True)
    try:
        # 1) تصفير كل أرصدة ومؤشرات المستخدمين (مع الحفاظ على معلومات الدخول والربط والآيدي)
        await asyncio.to_thread(DatabaseManager.execute_query, """
            UPDATE users SET 
                bot_balance = 0,
                game_balance = 0,
                bonus_balance = 0,
                game_bonus_amount = 0,
                bonus_base_balance = 0,
                total_deposits = 0,
                vip_tier = 0,
                affiliate_balance = 0,
                cashback_pending_balance = 0,
                checkin_pending_balance = 0,
                promo_pending_balance = 0;
        """)
        # 2) تفريغ جميع جداول الحركات والمعاملات والتاريخ بالكامل باستخدام TRUNCATE أو DELETE
        try:
            await asyncio.to_thread(DatabaseManager.execute_query, """
                TRUNCATE TABLE transactions, gifts, wheel_spins, daily_checkins, 
                               cashback_payouts, affiliate_weekly_commissions, 
                               referral_commissions, prediction_entries, contest_entries RESTART IDENTITY CASCADE;
            """)
        except Exception:
            # احتياط آمن في حال عدم وجود بعض الجداول أو صلاحية TRUNCATE
            for tbl in ["transactions", "gifts", "wheel_spins", "daily_checkins", "cashback_payouts", "affiliate_weekly_commissions", "referral_commissions", "prediction_entries", "contest_entries"]:
                try:
                    await asyncio.to_thread(DatabaseManager.execute_query, f"DELETE FROM {tbl};")
                except Exception:
                    pass

        # 3) تصفير إحصائيات رصيد الوكيل في إعدادات البوت
        await asyncio.to_thread(DatabaseManager.execute_query, "UPDATE bot_settings SET agent_balance = 0 WHERE id = 1;")
        if hasattr(DatabaseManager, 'invalidate_settings_cache'):
            await asyncio.to_thread(DatabaseManager.invalidate_settings_cache)
        
        await safe_edit_text(
            callback.message,
            "💫 <b>تم التصفير الشامل بنجاح 100% (Beta Reset Completed)!</b>\n\n"
            "✔️ تم تصفير جميع الأرصدة النقديّة والمكافآت وإجمالي الإيداعات ومستويات VIP لجميع المستخدمين إلى <code>0 ل.س</code>.\n"
            "✔️ تم مسح جميع سجلات الإيداع والسحب والهدايا والحضور والعجلة والكاش باك وتصفير الجداول بالكامل.\n"
            "🛡️ تم الاحتفاظ بحسابات وأسماء المستخدمين وربطهم بـ iChancy كما هي بأمان.\n\n"
            "<i>النظام الآن مصَفّر بالكامل وجاهز للانطلاق الفعلي بعد انتهاء المرحلة التجريبية!</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="🏡 عودة للوحة التحكم الرئيسية", callback_data="caesar_control_panel")]
            ]),
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error(f"Reset all DB error: {e}", exc_info=True)
        await safe_edit_text(
            callback.message,
            f"⛔ تعذر إتمام التصفير الشامل:\n<code>{str(e)}</code>",
            parse_mode="HTML"
        )


@router.message(Command("reset_db"))
async def reset_db_cmd(message: Message):
    if not is_admin_user(message.from_user.id):
        return
    await message.answer(
        "🚧 <b>تصفير شامل لقاعدة البيانات</b>\n\n"
        "سيبدأ هذا الإجراء خطوات تأكيد مزدوجة قبل التنفيذ.\n"
        "اضغط للمتابعة، أو اختر الإلغاء للعودة دون تغيير البيانات:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🧹 نعم، صَفّر كل الأرصدة والتاريخ الآن", callback_data="adm_reset_all_db")],
            [premium_button(text="⛔ إلغاء وعودة", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )


@router.message(Command("admin"))
async def admin_panel_cmd(message: Message):
    if not is_admin_user(message.from_user.id):
        await message.answer("⛔ <b>لا تملك صلاحية الوصول</b>\n\nهذه اللوحة مخصصة للمشرفين.")
        return
    s = await _gather_dashboard_stats()
    text = build_admin_dashboard_text(
        s['bot_settings'], s['is_ichancy_api_alive'], s['total_bot_balance'],
        s['pending'], s['recent'], s['total_users'], s['new_users'],
        s['today_tx'], s['approved_volume']
    )
    await message.answer(text, reply_markup=get_admin_dashboard_keyboard(), parse_mode="HTML")

@router.callback_query(F.data.startswith("approve_dep_"))
async def approve_dep_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tx_id = int(callback.data.split("_")[-1])
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return

    external_ref = str(tx.get('external_ref') or '').strip()
    if external_ref and await asyncio.to_thread(repo.is_external_ref_used, external_ref, exclude_tx_id=tx_id):
        await safe_answer_callback(
            callback,
            "⛔ رقم الحوالة مستخدم في إيداع مقبول سابقاً. لن يُضاف الرصيد لتجنب التكرار.",
            show_alert=True,
        )
        return

    # 🌟 الرد على الـ callback فوراً (قبل أي عملية شبكة بطيئة) لتفادي خطأ "query is too old"
    await safe_answer_callback(callback, "⏳ جارٍ اعتماد الطلب...")

    # حساب البونص أولاً (قراءة فقط، آمنة خارج المعاملة)
    deposit_amount = int(float(tx['amount']))

    # 1) أفضل بونص عام/فلاش فقط (لا يتراكمان)
    bonus_info = await asyncio.to_thread(repo.calculate_best_deposit_bonus, deposit_amount, tx.get('payment_method'), tx.get('user_telegram_id'))
    public_bonus_amount = int(bonus_info.get('bonus_amount') or 0)
    bonus_rule = bonus_info.get('rule')

    # 2) بونص VIP مستمر حسب طبقة المستخدم الحالية قبل هذا الإيداع
    vip_deposit_bonus = 0
    vip_deposit_pct = 0
    vip_current_tier_name = None
    vip_upgrade = {'upgraded': False}
    try:
        vip_settings = await asyncio.to_thread(repo.get_vip_settings)
        tiers = vip_settings.get('tiers', [])
        if vip_settings.get('vip_enabled', True) and tiers:
            total_before = await asyncio.to_thread(repo.get_user_total_deposits, tx['user_telegram_id'])
            old_vip_info = await asyncio.to_thread(repo.get_vip_tier_info, total_before, tiers)
            new_vip_info = await asyncio.to_thread(repo.get_vip_tier_info, total_before + deposit_amount, tiers)
            vip_deposit_pct = float(old_vip_info.get('current_bonus_pct') or 0)
            vip_current_tier_name = old_vip_info.get('tier_names', [''])[old_vip_info.get('current_index', 0)]
            if vip_deposit_pct > 0:
                vip_deposit_bonus = int(deposit_amount * (vip_deposit_pct / 100.0))
            if new_vip_info.get('current_index', 0) > old_vip_info.get('current_index', 0):
                vip_upgrade = {
                    'upgraded': True,
                    'new_tier': new_vip_info['tier_names'][new_vip_info['current_index']],
                    'new_tier_index': new_vip_info['current_index'],
                    'reward': int(new_vip_info.get('current_reward') or 0),
                }
    except Exception as e:
        logger.error(f"VIP pre-calc error: {e}")
        vip_upgrade = {'upgraded': False}

    vip_upgrade_reward = int(vip_upgrade.get('reward') or 0) if vip_upgrade.get('upgraded') else 0
    bonus_amount = public_bonus_amount + vip_deposit_bonus + vip_upgrade_reward
    # الإيداع والبونص يُضافان معاً إلى bot_balance كرصد نقدي قابل للسحب.

    try:
        player_before = await asyncio.to_thread(repo.get_user, tx['user_telegram_id'])
    except Exception as exc:
        logger.warning("Could not read player snapshot before manual tx #%s: %s", tx_id, exc)
        player_before = None
    cashier_before = None
    cashier_after = None
    payment_method = str(tx.get('payment_method') or '').strip().lower()
    cashier_address = ''
    if payment_method in {'sham_syp', 'sham_usd'}:
        cashier_address = str(
            tx.get('payment_destination')
            or getattr(settings, 'SHAM_CASH_API_QUERY', '')
            or ''
        ).strip()
        try:
            cashier_before = await get_shamcash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read ShamCash balance before manual tx #%s: %s", tx_id, exc)
    elif payment_method == 'syriatel':
        cashier_address = str(
            tx.get('payment_destination')
            or getattr(settings, 'SYRIATEL_CASH_NUMBERS', '')
            or ''
        ).split(',')[0].strip()
        try:
            cashier_before = await get_syriatel_cash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read Syriatel Cash balance before manual tx #%s: %s", tx_id, exc)

    # 🔐 اعتماد ذري كامل (Update 4): قفل + إضافة على الرصيد الفعلي + تعليم المعاملة
    # في معاملة واحدة — يمنع 'الكتابة فوق' والقبول المزدوج.
    result = await asyncio.to_thread(repo.approve_deposit_atomic, telegram_id=tx['user_telegram_id'],
        deposit_amount=deposit_amount,
        bonus_amount=bonus_amount,
        tx_id=tx_id,
        reviewed_by=callback.from_user.id,
        new_vip_tier=int(vip_upgrade.get('new_tier_index')) if vip_upgrade.get('upgraded') else None,
        public_bonus_amount=public_bonus_amount,
        first_deposit_bonus=bool(bonus_rule and bonus_rule.get('first_deposit_only')),
        wheel_bonus_percent=bonus_info.get('wheel_bonus_percent')
    )
    if not result.get('ok'):
        logger.error(f"approve_deposit_atomic failed for tx #{tx_id}: {result.get('reason')}")
        if result.get('reason') == 'duplicate_external_ref':
            await callback.message.answer(
                "⛔ <b>لم يتم اعتماد الإيداع:</b> رقم الحوالة مرتبط بإيداع مقبول آخر. راجع الطلب وارفضه إذا كان مكرراً.",
                parse_mode="HTML",
            )
        return
    if result.get('already_approved'):
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return

    new_balance = int(result.get('new_balance') or 0)
    if payment_method in {'sham_syp', 'sham_usd'}:
        try:
            cashier_after = await get_shamcash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read ShamCash balance after manual tx #%s: %s", tx_id, exc)
    elif payment_method == 'syriatel':
        try:
            cashier_after = await get_syriatel_cash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read Syriatel Cash balance after manual tx #%s: %s", tx_id, exc)

    # 🏅 تثبيت طبقة VIP الجديدة بعد قبول الإيداع (المكافأة احتُسبت ضمن bonus_amount أعلاه)
    try:
        if vip_upgrade.get('upgraded'):
            await asyncio.to_thread(DatabaseManager.execute_query, "UPDATE users SET vip_tier = %s WHERE telegram_id = %s",
                (int(vip_upgrade.get('new_tier_index') or 0), str(tx['user_telegram_id']))
            )
            logger.info(f"VIP Upgrade for user {tx['user_telegram_id']} to {vip_upgrade.get('new_tier')}")
            try:
                await callback.bot.send_message(
                    chat_id=tx['user_telegram_id'],
                    text=(
                        f"✨ <b>تمت ترقيتك إلى {html.escape(str(vip_upgrade.get('new_tier')))}.</b>\n\n"
                        f"🔷 مكافأة الترقية: <code>{vip_upgrade_reward:,} ل.س</code>\n"
                        f"(أُضيفت كرصد طبيعي قابل للسحب)"
                    ),
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.warning(f"Failed to notify VIP upgrade: {e}")
    except Exception as e:
        logger.error(f"VIP upgrade update error: {e}")

    # حساب صافي مخاطرة البونص للأدمن: البونص ناقص ما يُسترد من عمولته لو سُحب.
    # (عمولة السحب تُسترد نسبةً فقط من البونص، فلا تغطّيه — راجع المنطق المالي.)
    try:
        risk_settings = await asyncio.to_thread(repo.get_bot_settings)
        _wc = float((risk_settings or {}).get('withdraw_commission') or 0)
    except Exception:
        _wc = 0.0
    bonus_recovered_by_commission = int(bonus_amount * (_wc / 100.0)) if bonus_amount > 0 else 0
    bonus_net_risk = int(bonus_amount) - bonus_recovered_by_commission

    if bonus_amount > 0:
        log_bonus_parts = []
        if public_bonus_amount > 0 and bonus_rule:
            log_bonus_parts.append(f"🧧 بونص العرض: <code>{public_bonus_amount:,} SYP</code> — <code>{bonus_rule.get('title')}</code>")
        if vip_deposit_bonus > 0:
            log_bonus_parts.append(f"🏅 بونص VIP: <code>{vip_deposit_bonus:,} SYP</code> (<code>{vip_deposit_pct:g}%</code>)")
        if vip_upgrade_reward > 0:
            log_bonus_parts.append(f"✨ مكافأة ترقية VIP: <code>{vip_upgrade_reward:,} SYP</code> — <code>{vip_upgrade.get('new_tier')}</code>")

        risk_flag = "🔻" if bonus_net_risk > bonus_recovered_by_commission else "🔸"
        bonus_log_line = (
            "\n" + "\n".join(log_bonus_parts) +
            f"\n🧧 إجمالي البونص: <code>{bonus_amount:,} SYP</code> → رصيد البوت (قابل للسحب)" +
            f"\n{risk_flag} صافي مخاطرة البونص: <code>{bonus_net_risk:,} SYP</code> "
            f"(يُسترد من العمولة: <code>{bonus_recovered_by_commission:,}</code>)"
        )
    else:
        bonus_log_line = ""

    # 🤝 الإحالات: تفعيل الإحالة عند أول إيداع مقبول، ثم إضافة العمولة فوراً إذا كان صاحب الإحالة مؤهلاً.
    referral_log_line = ""
    if await asyncio.to_thread(repo.are_referrals_enabled):
        newly_activated_referrer = await asyncio.to_thread(repo.activate_referral_if_needed, tx['user_telegram_id'])
        referrer_id = newly_activated_referrer or await asyncio.to_thread(repo.get_referrer_for_referred, tx['user_telegram_id'])
        if referrer_id:
            active_count = await asyncio.to_thread(repo.get_active_referrals_count, referrer_id)
            if newly_activated_referrer:
                try:
                    await callback.bot.send_message(
                        chat_id=referrer_id,
                        text=(
                            "✨ <b>إحالة نشطة جديدة!</b>\n\n"
                            "قام أحد أصدقائك بإكمال أول إيداع مقبول.\n"
                            f"✔️ إحالاتك النشطة الآن: <code>{active_count}</code>\n"
                            f"📈 نسبتك الحالية: <code>{await asyncio.to_thread(repo.get_referral_percent_by_active_count, active_count)}%</code>"
                        ),
                        parse_mode="HTML"
                    )
                except Exception as e:
                    logger.warning(f"Failed to notify referrer activation {referrer_id}: {e}")

            # النظام الجديد: لا تُدفع عمولة على الإيداع نفسه.
            # الإحالة تُفعّل هنا فقط، وتُصرف أرباح المحيل أسبوعياً من خسارة المحالين في اللعبة.
            referral_log_line = (
                f"\n🤝 الإحالة: <code>{referrer_id}</code> مرتبطة بهذا المستخدم. "
                "سيتم احتساب أرباح المحيل أسبوعياً بناءً على خسارة المحال في اللعبة."
            )


    # تحديث رسالة قناة الإيداع مع الحفاظ على تفاصيل الطلب الأصلية
    try:
        audit_details = await build_deposit_audit_block(
            tx,
            result,
            user_before=player_before,
            cashier_before=cashier_before,
            cashier_after=cashier_after,
        )
    except Exception as exc:
        logger.warning("Could not build deposit audit report for manual tx #%s: %s", tx_id, exc)
        audit_details = ""
    deposit_status = (
        f"✔️ <b>تم قبول طلب الإيداع #{tx_id} بنجاح.</b>\n"
        f"🪙 <b>مبلغ الإيداع:</b> <code>{deposit_amount:,} SYP</code>"
        f"{bonus_log_line}"
        f"{referral_log_line}\n"
        f"💳 <b>الرصيد النقدي الجديد:</b> <code>{new_balance:,} SYP</code>"
        f"{audit_details}"
    )
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'caption', None) or ''
    updated = await safe_edit_status_message(
        callback.message,
        append_final_status(original_text, deposit_status),
        parse_mode="HTML"
    )
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            deposit_notice(result, f"#{tx_id}"),
            deposit=True,
        ),
        label="notify_user(deposit approve)"
    )
    await _send_with_retry(
        send_deposit_result(
            callback.bot, tx, getattr(getattr(callback.message, "chat", None), "id", None) if updated else None,
            f"✅ <b>إيداع مقبول يدوياً</b>\n━━━━━━━━━━━━━━━\n"
            f"📍 الطلب: <code>#{tx_id}</code>\n"
            f"🧑‍💼 المستخدم: <code>{tx['user_telegram_id']}</code>\n"
            f"🪙 مبلغ الإيداع: {_fmt_syp_dual(deposit_amount)}"
            f"{bonus_log_line}"
            f"{referral_log_line}\n"
            f"💳 الرصيد النقدي الجديد: {_fmt_syp_dual(new_balance)}"
            f"{audit_details}"
        ),
        label="send_log(deposit approve)"
    )


@router.callback_query(F.data.startswith("recheck_dep_"))
async def recheck_deposit_callback(callback: CallbackQuery):
    """Re-query a pending Syriatel/ShamCash deposit; never credits funds itself."""
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[-1])
    except (TypeError, ValueError):
        await safe_answer_callback(callback, "⚠️ رقم الطلب غير صالح.", show_alert=True)
        return

    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ الطلب لم يعد معلّقاً؛ لم يتم إجراء إعادة التحقق.", show_alert=True)
        return

    gateway = str(tx.get('payment_method') or '').strip().lower()
    transfer = str(tx.get('transfer_number') or '')
    marker = " | Info: "
    if marker not in transfer:
        await safe_answer_callback(callback, "⚠️ لا يمكن استخراج مرجع الحوالة من بيانات هذا الطلب.", show_alert=True)
        return
    user_reference = transfer.split(marker, 1)[1].strip()
    if not user_reference or user_reference == "مكتوب داخل الإيصال":
        await safe_answer_callback(callback, "⚠️ الطلب لا يحتوي مرجعاً نصياً صالحاً؛ راجع صورة الإيصال يدوياً.", show_alert=True)
        return

    created_at = tx.get('created_at')
    if gateway == 'syriatel':
        provider_label = 'Syriatel Cash'
        verify_call = verify_incoming_deposit(
            expected_amount=tx.get('amount'),
            user_reference=user_reference,
            created_at=created_at,
        )
    elif gateway in ('sham_syp', 'sham_usd'):
        provider_label = 'ShamCash'
        original_amount = tx.get('original_amount')
        original_currency = str(tx.get('original_currency') or '').upper()
        if original_amount is None:
            if gateway == 'sham_syp':
                original_amount, original_currency = tx.get('amount'), 'SYP'
            else:
                await safe_answer_callback(
                    callback,
                    "⚠️ هذا طلب ShamCash USD قديم ولا يحفظ المبلغ الأصلي؛ لن نستخدم المبلغ المحوّل لتجنب نتيجة خاطئة.",
                    show_alert=True,
                )
                return
        expected_currency = 'USD' if gateway == 'sham_usd' else 'SYP'
        if original_currency != expected_currency:
            await safe_answer_callback(callback, "⚠️ عملة الطلب الأصلية لا تطابق بوابة الدفع.", show_alert=True)
            return
        account_address = str(
            tx.get('payment_destination')
            or getattr(settings, 'SHAM_CASH_API_QUERY', '')
            or ''
        ).strip()
        verify_call = verify_shamcash_deposit(
            expected_amount=original_amount,
            expected_currency=expected_currency,
            user_reference=user_reference,
            account_address=account_address,
            created_at=created_at,
        )
    else:
        await safe_answer_callback(callback, "⚠️ إعادة التحقق متاحة فقط لطلبات Syriatel Cash وShamCash.", show_alert=True)
        return

    await safe_answer_callback(callback, "⏳ جارٍ الاستعلام من مزوّد الدفع…")
    try:
        result = await verify_call
    except Exception as exc:
        logger.warning("Manual deposit recheck failed for tx #%s (%s)", tx_id, type(exc).__name__)
        await callback.message.answer(
            f"⚠️ <b>تعذر إعادة التحقق من الطلب #{tx_id} عبر {provider_label}.</b> بقي الطلب معلّقاً ولم يتغير الرصيد.",
            parse_mode="HTML",
        )
        return

    latest_tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not latest_tx or latest_tx.get('status') != 'pending':
        await callback.message.answer(
            f"ℹ️ اكتمل استعلام الطلب #{tx_id}، لكن الطلب لم يعد معلّقاً؛ لم تُعدّل حالته ولم يُضف رصيد.",
            parse_mode="HTML",
        )
        return

    if result.get('ok'):
        external_ref = str(result.get('external_ref') or '').strip()
        if external_ref and await asyncio.to_thread(repo.is_external_ref_used, external_ref, exclude_tx_id=tx_id):
            await asyncio.to_thread(repo.set_transaction_external_ref, tx_id, external_ref)
            await callback.message.answer(
                f"⛔ <b>إعادة التحقق للطلب #{tx_id}:</b> عثر {provider_label} على الحوالة، لكن مرجعها <code>{html.escape(external_ref)}</code> مستخدم في إيداع مقبول سابقاً. لا تعتمد هذا الطلب؛ راجع التكرار أو ارفضه. لم يُضف رصيد.",
                parse_mode="HTML",
            )
            return
        if external_ref:
            await asyncio.to_thread(repo.set_transaction_external_ref, tx_id, external_ref)
            ref_line = f"\n🔖 مرجع المزود: <code>{html.escape(external_ref)}</code>"
        else:
            ref_line = ""
        await callback.message.answer(
            f"✅ <b>إعادة التحقق نجحت للطلب #{tx_id} عبر {provider_label}.</b>"
            f"{ref_line}\nالحوالة تطابق البيانات، والطلب ما زال بانتظار قرار المشرف. لم تتم إضافة أي رصيد تلقائياً؛ استخدم زر القبول بعد مراجعة التفاصيل.",
            parse_mode="HTML",
        )
        return

    reason_text = friendly_verification_reason(result)
    await callback.message.answer(
        f"⚠️ <b>إعادة التحقق لم تؤكد الحوالة للطلب #{tx_id} عبر {provider_label}.</b>\n"
        f"النتيجة: <code>{reason_text}</code>\nبقي الطلب معلّقاً ولم يتغير الرصيد. يمكن مراجعة الإيصال واتخاذ قرار يدوي.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("recheck_oxapay_"))
async def recheck_oxapay_deposit_callback(callback: CallbackQuery):
    """Admin retry for an OxaPay payment; only the provider-confirmed atomic path credits funds."""
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[-1])
    except (TypeError, ValueError):
        await safe_answer_callback(callback, "⚠️ رقم الطلب غير صالح.", show_alert=True)
        return

    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ الطلب لم يعد معلّقاً.", show_alert=True)
        return
    if tx.get('payment_method') not in ('usdt_polygon', 'usdt_trc', 'usdt_bep'):
        await safe_answer_callback(callback, "⚠️ هذا ليس طلب OxaPay صالحاً.", show_alert=True)
        return
    track_id = str(tx.get('oxapay_track_id') or '').strip()
    if not track_id:
        await safe_answer_callback(callback, "⚠️ لا يوجد Track ID محفوظ لهذا الطلب.", show_alert=True)
        return

    await safe_answer_callback(callback, "⏳ جارٍ إعادة الاستعلام من OxaPay…")
    try:
        payment = await oxapay.get_payment_information(track_id)
    except Exception as exc:
        logger.warning("Admin OxaPay recheck failed for tx #%s (%s)", tx_id, type(exc).__name__)
        await callback.message.answer(
            f"⚠️ <b>تعذّر استعلام OxaPay للطلب #{tx_id}.</b> بقي الطلب معلّقاً ولم يتغير الرصيد. أعد المحاولة لاحقاً أو راجع الدفع يدوياً.",
            parse_mode="HTML",
        )
        return

    status = str(payment.get('status') or '').strip().lower()
    final_statuses = {'paid', 'completed', 'confirmed', 'success', 'successful'}
    if status not in final_statuses:
        await callback.message.answer(
            f"ℹ️ <b>نتيجة إعادة التحقق للطلب #{tx_id}</b>\n"
            f"الحالة لدى OxaPay: <code>{html.escape(status or 'unknown')}</code>\n"
            "الدفع لم يصل لحالة نهائية؛ بقي الطلب معلّقاً ولم يتغير الرصيد.",
            parse_mode="HTML",
        )
        return

    txs = payment.get('txs') or []
    tx_hash = next((str(item.get('tx_hash')) for item in txs if isinstance(item, dict) and item.get('tx_hash')), None)
    if tx_hash:
        await asyncio.to_thread(repo.set_pending_transaction_payment_tx_hash, tx_id, tx_hash)

    currency = str(payment.get('currency') or '').strip().upper()
    amount_value = payment.get('amount')
    if amount_value is None:
        amount_value = next(
            (item.get('received_amount') or item.get('sent_amount') or item.get('amount')
             for item in txs if isinstance(item, dict)),
            None,
        )
    expected_value = tx.get('expected_crypto_amount') or tx.get('original_amount')
    failure_reason = None
    try:
        if currency not in ('USDT', 'USD TETHER'):
            failure_reason = 'العملة التي أبلغ عنها OxaPay ليست USDT'
        elif expected_value is None or amount_value is None:
            failure_reason = 'المبلغ المؤكد أو مبلغ الطلب غير متوفر للمقارنة الآمنة'
        else:
            expected_amount = Decimal(str(expected_value))
            received_amount = Decimal(str(amount_value))
            if abs(expected_amount - received_amount) > Decimal('0.00000001'):
                failure_reason = (
                    f"المبلغ المؤكد ({received_amount} USDT) لا يطابق المطلوب "
                    f"({expected_amount} USDT)"
                )
    except (InvalidOperation, TypeError, ValueError):
        failure_reason = 'تعذر قراءة مبلغ USDT بشكل صالح'

    if failure_reason:
        await callback.message.answer(
            f"⚠️ <b>أبلغ OxaPay عن دفعة نهائية للطلب #{tx_id}، لكن تعذر تأكيد تطابقها.</b>\n"
            f"السبب: <code>{html.escape(failure_reason)}</code>\n"
            "بقي الطلب معلّقاً ولم يتغير الرصيد. راجع بيانات الدفع قبل اتخاذ قرار القبول أو الرفض.",
            parse_mode="HTML",
        )
        return

    hash_line = f"\n🧷 Tx Hash: <code>{html.escape(tx_hash)}</code>" if tx_hash else ""
    await callback.message.answer(
        f"✅ <b>أكد OxaPay الدفع للطلب #{tx_id}.</b>\n"
        f"المبلغ: <code>{html.escape(str(amount_value))} USDT</code>؛ الشبكة: <code>{html.escape(str(tx.get('payment_network') or tx.get('payment_method') or '—'))}</code>"
        f"{hash_line}\nالطلب ما زال معلّقاً ولم يُضف أي رصيد. استخدم زر <b>قبول</b> لاعتماد الرصيد بعد مراجعتك.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("reject_dep_"))
async def reject_dep_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    tx_id = int(callback.data.split("_")[-1])
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        f"⛔ <b>رفض طلب الإيداع</b>\n\nاختر سبب الرفض للطلب <code>#{tx_id}</code>",
        reply_markup=get_rejection_reason_keyboard("dep_reject_reason", tx_id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


def _shamcash_withdraw_amount_label(tx):
    currency = str(tx.get('withdraw_currency') or 'SYP').upper()
    try:
        amount = Decimal(str(tx.get('withdraw_net_amount')))
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal(str(tx.get('amount') or 0))
    precision = 2 if currency == 'USD' else 0
    return f"{amount:,.{precision}f} {currency}"


def _shamcash_transfer_keyboard(tx_id, uncertain=False, processing=False):
    rows = [[premium_button(
        text=("⏳ تحقق من حالة التحويل" if processing else "🔁 إعادة الطلب بالمفتاح نفسه"),
        callback_data=f"transfer_withdraw_{tx_id}",
    )]]
    if uncertain:
        rows.append([premium_button(
            text="✅ تأكيد بعد التحقق اليدوي",
            callback_data=f"manual_confirm_withdraw_{tx_id}",
        )])
    elif not processing:
        rows.append([premium_button(text="⛔ رفض", callback_data=f"reject_withdraw_{tx_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("transfer_withdraw_"))
async def transfer_withdraw_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return

    claimed = await asyncio.to_thread(repo.claim_shamcash_withdraw_transfer, tx_id)
    if not claimed.get('success'):
        explanations = {
            'in_progress': '⏳ التحويل قيد التنفيذ بالفعل؛ انتظر النتيجة قبل أي إجراء.',
            'already_transferred': '✅ تم تسجيل التحويل لهذا الطلب مسبقاً.',
            'missing_payout_data': '⚠️ الطلب قديم أو بيانات التحويل غير محفوظة؛ استخدم مراجعة يدوية.',
            'not_pending': '⚠️ الطلب غير معلّق أو تمت مراجعته مسبقاً.',
            'wrong_method': '⚠️ هذا الطلب ليس طلب سحب Sham Cash.',
            'database_error': '⚠️ تعذّر حجز الطلب في قاعدة البيانات؛ لم نرسل طلب تحويل.',
        }
        await safe_answer_callback(
            callback,
            explanations.get(claimed.get('reason'), '⚠️ تعذّر بدء التحويل؛ لم نرسل طلباً جديداً.'),
            show_alert=True,
        )
        return

    tx = claimed['transaction']
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'text', None) or ''
    await safe_answer_callback(callback, "⏳ بدأ التحويل الآمن إلى Sham Cash.")
    await safe_edit_status_message(
        callback.message,
        append_final_status(original_text, "⏳ <b>التحويل قيد التنفيذ.</b> لا تضغط الرفض أثناء المعالجة."),
        parse_mode="HTML",
        reply_markup=_shamcash_transfer_keyboard(tx_id, processing=True),
    )

    transfer_result = await transfer_shamcash(
        recipient=tx.get('withdraw_recipient'),
        amount=tx.get('withdraw_net_amount'),
        currency=tx.get('withdraw_currency'),
        idempotency_key=str(tx.get('withdraw_idempotency_key')),
        request_id=tx_id,
    )
    if transfer_result.get('ok'):
        finalized = await asyncio.to_thread(
            repo.complete_shamcash_withdraw_transfer_atomic,
            tx_id,
            callback.from_user.id,
            "API Syria confirmed recipient, amount, and currency",
        )
        if finalized.get('success'):
            tx = finalized['transaction']
            if 'WheelCommission=' in str(tx.get('transfer_number') or ''):
                await asyncio.to_thread(repo.consume_user_wheel_withdraw_commission, tx.get('user_telegram_id'))
            final_status = (
                "✅ <b>تم التحويل بنجاح عبر Sham Cash.</b>\n"
                f"المستلم: <code>{html.escape(str(tx.get('withdraw_recipient') or ''))}</code>\n"
                f"المبلغ المحوّل: <code>{_shamcash_withdraw_amount_label(tx)}</code>"
            )
            await safe_edit_status_message(
                callback.message, append_final_status(original_text, final_status), parse_mode="HTML"
            )
            await _send_with_retry(
                notify_user_about_transaction(
                    callback.bot,
                    tx,
                    "✅ <b>تمت عملية السحب بنجاح إلى حساب Sham Cash الذي أدخلته</b>\n\n"
                    f"• رقم الطلب: <code>#{tx_id}</code>\n"
                    f"• المبلغ المحوّل: <code>{_shamcash_withdraw_amount_label(tx)}</code>",
                ),
                label="notify_user(shamcash withdraw transfer)",
            )
            await _send_with_retry(
                send_log_message(
                    callback.bot,
                    "✅ <b>تحويل Sham Cash ناجح</b>\n\n"
                    f"📍 الطلب: <code>#{tx_id}</code>\n"
                    f"🧑‍💼 المستخدم: <code>{tx.get('user_telegram_id')}</code>\n"
                    f"📲 المستلم: <code>{html.escape(str(tx.get('withdraw_recipient') or ''))}</code>\n"
                    f"🪙 المبلغ: <code>{_shamcash_withdraw_amount_label(tx)}</code>",
                ),
                label="send_log(shamcash withdraw transfer)",
            )
            return

        await asyncio.to_thread(
            repo.update_shamcash_withdraw_transfer_state,
            tx_id,
            'uncertain',
            'API confirmed transfer but local status update failed; reuse the same idempotency key or reconcile manually.',
        )
        message = (
            "🚧 <b>API SYRIA أكد التحويل لكن تعذّر تثبيت الحالة محلياً.</b>\n"
            "لم نرفض الطلب ولم نُعِد الرصيد. تحقّق من سجل Sham Cash، واستخدم إعادة الطلب بالمفتاح نفسه فقط إذا بقيت النتيجة غير مؤكدة."
        )
        await safe_edit_status_message(
            callback.message,
            append_final_status(original_text, message),
            parse_mode="HTML",
            reply_markup=_shamcash_transfer_keyboard(tx_id, uncertain=True),
        )
        await send_log_message(
            callback.bot,
            f"🚧 <b>تحويل Sham Cash يحتاج تسوية يدوية</b>\n\n📍 الطلب: <code>#{tx_id}</code>\n"
            "أكّد API التحويل، لكن تعذّر حفظ حالة الموافقة محلياً. لا ترفض الطلب ولا تُعد الرصيد قبل مراجعة سجل المزوّد.",
        )
        return

    uncertain = bool(transfer_result.get('uncertain'))
    result_state = 'uncertain' if uncertain else 'failed'
    await asyncio.to_thread(
        repo.update_shamcash_withdraw_transfer_state,
        tx_id,
        result_state,
        str(transfer_result.get('reason') or 'provider_error'),
    )
    if uncertain:
        result_text = (
            "⚠️ <b>نتيجة التحويل غير مؤكدة.</b> بقي الطلب معلّقاً ولم يُعَد الرصيد.\n"
            "تحقّق من سجل API Syria/Sham Cash. عند إعادة الطلب سيُستخدم المفتاح نفسه والمبلغ والمستلم نفسيهما؛"
            " ويمكن اعتماد الطلب يدوياً فقط بعد التأكد من وصول الحوالة."
        )
    elif transfer_result.get('reason') == 'not_configured':
        result_text = (
            "⛔ <b>لم يُرسل التحويل.</b> أضف مفتاح API Syria وحساب المصدر المرتبط إلى إعدادات الخدمة،"
            " ثم أعد المحاولة. لم يُعَد الرصيد لأن الطلب ما زال بانتظار قرار المشرف."
        )
    else:
        result_text = (
            "⛔ <b>رفض API SYRIA طلب التحويل.</b> لم نعتبر السحب مدفوعاً ولم نُعِد الرصيد تلقائياً.\n"
            "صحّح الإعداد أو راجع حساب المصدر ثم أعد المحاولة؛ سيبقى مفتاح idempotency ثابتاً."
        )
    await safe_edit_status_message(
        callback.message,
        append_final_status(original_text, result_text),
        parse_mode="HTML",
        reply_markup=_shamcash_transfer_keyboard(tx_id, uncertain=uncertain),
    )
    await send_log_message(
        callback.bot,
        f"⚠️ <b>تعذّر إتمام تحويل Sham Cash</b>\n\n📍 الطلب: <code>#{tx_id}</code>\n"
        f"🔐 الحالة: <code>{result_state}</code>\n"
        "لم يُعدّل رصيد المستخدم؛ يلزم إعادة المحاولة بالمفتاح نفسه أو مراجعة سجل المزوّد.",
    )


@router.callback_query(F.data.startswith("manual_confirm_withdraw_"))
async def manual_confirm_uncertain_withdraw_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return
    result = await asyncio.to_thread(
        repo.manually_confirm_uncertain_shamcash_withdraw, tx_id, callback.from_user.id
    )
    if not result.get('success'):
        await safe_answer_callback(
            callback,
            "⚠️ لا يمكن الإغلاق يدوياً إلا لطلب معلّق نتيجته غير مؤكدة. تحقّق من سجل Sham Cash أولاً.",
            show_alert=True,
        )
        return
    tx = result['transaction']
    if 'WheelCommission=' in str(tx.get('transfer_number') or ''):
        await asyncio.to_thread(repo.consume_user_wheel_withdraw_commission, tx.get('user_telegram_id'))
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'text', None) or ''
    await safe_edit_status_message(
        callback.message,
        append_final_status(
            original_text,
            "✅ <b>أُغلق الطلب يدوياً بعد مراجعة سجل Sham Cash.</b> لم يُرسل هذا الزر تحويلاً جديداً.",
        ),
        parse_mode="HTML",
    )
    amount_label = _shamcash_withdraw_amount_label(tx)
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            "✅ <b>تم تأكيد طلب السحب بعد مراجعة المشرف</b>\n\n"
            f"• رقم الطلب: <code>#{tx_id}</code>\n• المبلغ: <code>{amount_label}</code>",
        ),
        label="notify_user(manual shamcash withdraw confirm)",
    )
    await send_log_message(
        callback.bot,
        "✅ <b>تأكيد يدوي لسحب Sham Cash</b>\n\n"
        f"📍 الطلب: <code>#{tx_id}</code>\n"
        f"🧑‍💼 المشرف: <code>{callback.from_user.id}</code>\n"
        f"🪙 المبلغ: <code>{amount_label}</code>\n"
        "تم الإغلاق بعد مراجعة سجل المزوّد، من دون إرسال تحويل جديد.",
    )
    await safe_answer_callback(callback, "تم تسجيل التأكيد اليدوي.")


@router.callback_query(F.data.startswith("preapprove_withdraw_"))
async def preapprove_withdraw_callback(callback: CallbackQuery):
    """Notify preliminary acceptance and remove only its completed action button."""
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return

    result = await asyncio.to_thread(repo.claim_withdraw_preliminary_notification, tx_id)
    already_notified = not result.get('success') and result.get('reason') == 'already_notified'
    if not result.get('success') and not already_notified:
        await safe_answer_callback(callback, "الطلب غير معلّق أو غير موجود.", show_alert=True)
        return

    if not already_notified:
        tx = result['transaction']
        try:
            await callback.bot.send_message(
                chat_id=tx['user_telegram_id'],
                text=(f"👍 <b>تمت الموافقة مبدئياً على طلب السحب #{tx_id}</b>\n\n"
                      "يجري تجهيز الطلب ومعالجته الآن من قبل الإدارة. هذا إشعار مبدئي فقط؛ لم يتم تنفيذ التحويل بعد، "
                      "وسنرسل لك إشعاراً فور اكتمال عملية السحب."),
                parse_mode="HTML",
            )
        except Exception as exc:
            await asyncio.to_thread(repo.reset_withdraw_preliminary_notification, tx_id)
            logger.warning("Failed to send preliminary withdrawal notice for %s: %s", tx_id, exc)
            await safe_answer_callback(callback, "تعذّر إرسال الإشعار للمستخدم؛ أُتيح إعادة المحاولة.", show_alert=True)
            return

    message = callback.message
    original_text = (
        getattr(message, 'html_text', None)
        or getattr(message, 'text', None)
        or getattr(message, 'html_caption', None)
        or getattr(message, 'caption', None)
        or ''
    )
    status_text = "👍 <b>مقبول مبدئياً.</b> لم يتم تنفيذ التحويل بعد."
    keyboard = getattr(message, 'reply_markup', None)
    rows = getattr(keyboard, 'inline_keyboard', None) or []
    filtered_rows = []
    for row in rows:
        filtered = [button for button in row if getattr(button, 'callback_data', None) != f"preapprove_withdraw_{tx_id}"]
        if filtered:
            filtered_rows.append(filtered)
    updated_markup = InlineKeyboardMarkup(inline_keyboard=filtered_rows) if keyboard is not None else None
    updated_text = original_text if status_text in original_text else append_final_status(original_text, status_text)
    if not updated_text:
        updated_text = f"📬 <b>طلب سحب #{tx_id}</b>\n\n{status_text}"
    await safe_edit_status_message(
        message,
        updated_text,
        parse_mode="HTML",
        reply_markup=updated_markup,
    )
    response = "سبق إرسال الإشعار؛ نُظّفت أزرار الطلب." if already_notified else "تم إرسال القبول المبدئي؛ لم يتم تنفيذ التحويل."
    await safe_answer_callback(callback, response)


@router.callback_query(F.data.startswith("processing_withdraw_"))
async def processing_withdraw_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "الطلب غير معلّق أو تمت مراجعته.", show_alert=True)
        return
    try:
        await callback.bot.send_message(
            chat_id=tx['user_telegram_id'],
            text=f"⏳ <b>طلب السحب #{tx_id} قيد التجهيز والتنفيذ من قبل الإدارة.</b>\nلم يتم تأكيد اكتمال التحويل بعد.",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("Failed to send withdrawal processing notice for %s: %s", tx_id, exc)
        await safe_answer_callback(callback, "تعذّر إرسال الإشعار للمستخدم.", show_alert=True)
        return
    await safe_answer_callback(callback, "أُرسل إشعار قيد التجهيز؛ لم يتغير الرصيد وبقيت الأزرار.")


@router.callback_query(F.data.startswith("withdraw_message_"))
async def withdraw_message_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "الطلب غير معلّق أو غير موجود.", show_alert=True)
        return
    await state.update_data(target_user_id=str(tx['user_telegram_id']), withdrawal_tx_id=tx_id)
    await state.set_state(AdminStates.withdraw_user_message)
    await callback.message.answer(f"✉️ <b>اكتب الرسالة التي تريد إرسالها لمستخدم طلب السحب #{tx_id}:</b>", parse_mode="HTML")
    await safe_answer_callback(callback)


@router.message(AdminStates.withdraw_user_message)
async def withdraw_user_message_input(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    text = (message.text or '').strip()
    if not text or len(text) > 3500:
        await message.answer("⚠️ الرسالة فارغة أو أطول من الحد المسموح.")
        return
    try:
        await message.bot.send_message(
            chat_id=data['target_user_id'],
            text=f"📨 <b>رسالة من الإدارة بخصوص طلب السحب #{data['withdrawal_tx_id']}</b>\n\n{html.escape(text)}",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("Could not send withdrawal admin message: %s", exc)
        await message.answer("تعذّر إرسال الرسالة للمستخدم؛ ربما حظر البوت.")
        await state.clear()
        return
    await message.answer("✅ أُرسلت الرسالة للمستخدم؛ طلب السحب وأزراره لم تتغير.")
    await state.clear()


@router.callback_query(F.data.startswith("withdraw_note_"))
async def withdraw_note_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "الطلب غير معلّق أو غير موجود.", show_alert=True)
        return
    await state.update_data(withdrawal_tx_id=tx_id)
    await state.set_state(AdminStates.withdraw_internal_note)
    await callback.message.answer(f"📝 <b>اكتب الملاحظة الداخلية لطلب السحب #{tx_id}:</b> ستظهر في هذه المجموعة فقط.", parse_mode="HTML")
    await safe_answer_callback(callback)


@router.message(AdminStates.withdraw_internal_note)
async def withdraw_internal_note_input(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    note = (message.text or '').strip()
    if not note or len(note) > 3500:
        await message.answer("⚠️ الملاحظة فارغة أو طويلة جداً.")
        return
    tx_id = data.get('withdrawal_tx_id')
    await message.answer(
        f"📝 <b>ملاحظة داخلية — طلب السحب #{tx_id}</b>\n{html.escape(note)}\n👤 أضافها المشرف <code>{message.from_user.id}</code>",
        parse_mode="HTML",
    )
    await state.clear()


@router.callback_query(F.data.startswith("manual_approve_withdraw_"))
async def manual_approve_shamcash_withdraw_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        tx_id = int(callback.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_answer_callback(callback, "رقم الطلب غير صحيح.", show_alert=True)
        return

    result = await asyncio.to_thread(
        repo.manually_approve_shamcash_withdraw_atomic, tx_id, callback.from_user.id
    )
    if not result.get('success'):
        reasons = {
            'not_pending': "⚠️ الطلب غير معلّق أو تمت مراجعته مسبقاً.",
            'wrong_method': "⚠️ زر التأكيد اليدوي مخصص لسحوبات Sham Cash.",
            'transfer_state_blocks_manual_approval': (
                "⚠️ لا يمكن تسجيل التحويل اليدوي أثناء اتصال API أو عند غموض النتيجة؛ "
                "تحقق من حالة الطلب أولاً."
            ),
        }
        await safe_answer_callback(
            callback,
            reasons.get(result.get('reason'), "⚠️ تعذّر تسجيل التحويل اليدوي بأمان."),
            show_alert=True,
        )
        return

    tx = result['transaction']
    if 'WheelCommission=' in str(tx.get('transfer_number') or ''):
        await asyncio.to_thread(repo.consume_user_wheel_withdraw_commission, tx.get('user_telegram_id'))
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'text', None) or ''
    amount_label = _shamcash_withdraw_amount_label(tx)
    await safe_edit_status_message(
        callback.message,
        append_final_status(original_text, "✅ <b>تم تسجيل التحويل اليدوي من المشرف.</b>"),
        parse_mode="HTML",
    )
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            "✅ <b>تمت عملية السحب بنجاح بعد تأكيد التحويل اليدوي عبر Sham Cash</b>\n\n"
            f"• رقم الطلب: <code>#{tx_id}</code>\n"
            f"• المبلغ: <code>{amount_label}</code>",
        ),
        label="notify_user(manual shamcash withdrawal)",
    )
    await send_log_message(
        callback.bot,
        "✅ <b>تأكيد تحويل Sham Cash يدوي</b>\n\n"
        f"📍 الطلب: <code>#{tx_id}</code>\n"
        f"🧑‍💼 المشرف: <code>{callback.from_user.id}</code>\n"
        f"📲 المستلم: <code>{html.escape(str(tx.get('withdraw_recipient') or ''))}</code>\n"
        f"🪙 الصافي: <code>{amount_label}</code>",
    )
    await safe_answer_callback(callback, "تم تسجيل التحويل اليدوي.")


@router.callback_query(F.data.startswith("approve_withdraw_"))
async def approve_withdraw_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tx_id = int(callback.data.split("_")[-1])
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return
    if (
        str(tx.get('payment_method') or '').lower() in {'sham_syp', 'sham_usd'}
        and str(tx.get('withdraw_transfer_state') or 'not_applicable') != 'not_applicable'
    ):
        await safe_answer_callback(
            callback,
            "استخدم «موافق وتحويل» للتحويل الآلي أو «تم التحويل» بعد تنفيذ التحويل اليدوي لطلب Sham Cash.",
            show_alert=True,
        )
        return

    # 🌟 الرد على الـ callback فوراً لتفادي خطأ "query is too old"
    await safe_answer_callback(callback, "⏳ جارٍ اعتماد طلب السحب...")

    # العمليات السريعة (قاعدة البيانات)
    await asyncio.to_thread(repo.update_transaction_status, tx_id, 'approved', reviewed_by=callback.from_user.id)
    if 'WheelCommission=' in str(tx.get('transfer_number') or ''):
        await asyncio.to_thread(repo.consume_user_wheel_withdraw_commission, tx.get('user_telegram_id'))

    # تحديث رسالة قناة السحب مع إبقاء كل التفاصيل المالية، بدل اختصارها بسطر واحد.
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'caption', None) or ''
    final_text = append_final_status(original_text, "✔️ <b>تم تأكيد التحويل.</b>") if original_text else build_withdraw_approved_details(tx)
    await safe_edit_status_message(
        callback.message,
        final_text,
        parse_mode="HTML"
    )
    is_wish_money = str(tx.get('payment_method') or '').lower() == 'wish_usd'
    payout_text = (
        f"• المبلغ المحوّل: <code>{_shamcash_withdraw_amount_label(tx)}</code>\n"
        f"• المستلم: <code>{html.escape(str(tx.get('withdraw_recipient') or get_withdraw_recipient(tx)))}</code>"
        if is_wish_money and tx.get('withdraw_net_amount')
        else f"• المبلغ: <code>{int(float(tx['amount'])):,} SYP</code>"
    )
    log_payout_text = (
        f"💸 الصافي المحوّل: <code>{_shamcash_withdraw_amount_label(tx)}</code>\n"
        f"📲 المستلم: <code>{html.escape(str(tx.get('withdraw_recipient') or get_withdraw_recipient(tx)))}</code>"
        if is_wish_money and tx.get('withdraw_net_amount')
        else f"🪙 المبلغ: <code>{int(float(tx['amount'])):,} SYP</code>"
    )
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            f"✅ <b>تمت عملية السحب بنجاح بعد تأكيد التحويل اليدوي</b>\n\n"
            f"• رقم الطلب: <code>#{tx_id}</code>\n"
            f"{payout_text}"
        ),
        label="notify_user(withdraw approve)"
    )
    await _send_with_retry(
        send_log_message(
            callback.bot,
            f"✔️ <b>تم قبول طلب السحب</b>\n\n"
            f"📍 الطلب: <code>#{tx_id}</code>\n"
            f"🧑‍💼 المستخدم: <code>{tx['user_telegram_id']}</code>\n"
            f"{log_payout_text}"
        ),
        label="send_log(withdraw approve)"
    )


@router.callback_query(F.data.startswith("reject_withdraw_"))
async def reject_withdraw_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    tx_id = int(callback.data.split("_")[-1])
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return
    if str(tx.get('withdraw_transfer_state') or '') in {'processing', 'uncertain', 'succeeded', 'manual_confirmed'}:
        await safe_answer_callback(
            callback,
            "⚠️ لا يمكن رفض الطلب أو إعادة رصيده قبل التحقق من نتيجة تحويل Sham Cash.",
            show_alert=True,
        )
        return
    await safe_edit_text(
        callback.message,
        f"⛔ <b>رفض طلب السحب</b>\n\nاختر سبب الرفض للطلب <code>#{tx_id}</code>",
        reply_markup=get_rejection_reason_keyboard("withdraw_reject_reason", tx_id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.message(HasPendingRejection())
async def process_custom_rejection(message: Message):
    """✔️ معالج الرفض المخصص - يعمل من محادثة المشرف الخاصة (يعبر مشكلة FSM عبر القنوات)."""
    pending = await asyncio.to_thread(repo.get_pending_rejection, message.from_user.id)
    if not pending:
        return

    reason = (message.text or '').strip()
    if reason.startswith('/'):
        if reason.lower() in ('/cancel', '/cancel_rejection', '/home', '/admin'):
            await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)
            await message.answer("⛔ <b>أُلغيت عملية الرفض المخصص</b>\n\nلم يُرسل الرفض.")
        return
    if not reason:
        await message.answer("✍️ <b>سبب الرفض مطلوب</b>\n\nأرسل السبب كنص حتى نتابع:")
        return

    tx_id = pending['tx_id']
    tx_type = pending['tx_type']
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await message.answer("🚧 <b>الطلب غير متاح</b>\n\nسبق أن عولج هذا الطلب أو لم يعد متاحاً.")
        await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)
        return
    if tx_type == 'withdraw_bot' and str(tx.get('withdraw_transfer_state') or '') in {'processing', 'uncertain', 'succeeded', 'manual_confirmed'}:
        await message.answer(
            "⚠️ <b>لا يمكن رفض هذا السحب بعد.</b> نتيجة تحويل Sham Cash غير مؤكدة؛ "
            "تحقّق من سجل المزوّد أولاً حتى لا يُعاد الرصيد بعد وصول الحوالة."
        )
        await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)
        return

    # معالجة رفض مشاركة المسابقة
    if tx_type == 'contest_entry':
        await asyncio.to_thread(repo.reject_contest_entry, tx_id, reviewed_by=message.from_user.id)

        # إشعار المستخدم
        try:
            entry_data = await asyncio.to_thread(DatabaseManager.execute_query_dict, "SELECT * FROM contest_entries WHERE id = %s",
                (tx_id,),
                fetch='one'
            )
            if entry_data:
                user_telegram_id = entry_data.get('user_telegram_id')
                contest_id = entry_data.get('contest_id')
                contest = await asyncio.to_thread(repo.get_contest, contest_id) if contest_id else None
                contest_title = contest.get('title') if contest else 'المسابقة'

                user_text = (
                    "━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "⛔ <b>تم رفض مشاركتك</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"✨ <b>المسابقة:</b> {html.escape(str(contest_title))}\n"
                    f"🖋️ <b>السبب:</b> {html.escape(reason)}\n\n"
                    "🔆 يمكنك المحاولة مجدداً بمشاركة صحيحة.\n\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━"
                )
                await notify_user_about_transaction(message.bot, {'user_telegram_id': user_telegram_id}, user_text)
        except Exception as e:
            logger.warning(f"Could not notify user about custom contest rejection: {e}")

        # تحديث رسالة القناة
        if pending.get('channel_chat_id') and pending.get('channel_message_id'):
            try:
                await message.bot.edit_message_text(
                    chat_id=pending['channel_chat_id'],
                    message_id=pending['channel_message_id'],
                    text=f"⛔ <b>تم رفض المشاركة #{tx_id}</b>\n🖋️ السبب: {html.escape(reason)}",
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.warning(f"Could not update channel message after custom contest rejection: {e}")

        await message.answer(f"⛔ رُفضت المشاركة <code>#{tx_id}</code> وحفظ السبب وإشعار المستخدم بنجاح.", parse_mode="HTML")
        await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)

        # إرسال سجل
        await send_log_message(
            message.bot,
            f"⛔ <b>تم رفض مشاركة مسابقة (سبب مخصص)</b>\n\n"
            f"📍 المشاركة: <code>#{tx_id}</code>\n"
            f"🖋️ السبب: {html.escape(reason)}\n"
            f"🧑‍💼 المشرف: <code>{message.from_user.id}</code>"
        )
        return

    if tx_type == 'withdraw_bot':
        rejection = await asyncio.to_thread(
            repo.reject_withdraw_transaction_atomic, tx_id, message.from_user.id, reason
        )
        if not rejection.get('success'):
            await message.answer(
                "⚠️ تعذّر رفض السحب أو إعادة الرصيد بأمان. لم يُنفذ أي تغيير؛ "
                "افحص حالة التحويل ثم أعد المحاولة إن بقي الطلب معلّقاً."
            )
            await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)
            return
        tx = rejection['transaction']
        user_text = (
            f"⛔ <b>تم رفض طلب السحب الخاص بك</b>\n\n"
            f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
            f"🖋️ السبب: {html.escape(reason)}\n"
            f"🔷 تم إعادة الرصيد إلى حسابك: <code>{int(float(tx['amount'])):,} SYP</code>"
        )
        log_text = (
            f"⛔ <b>تم رفض سحب (سبب مخصص)</b>\n\n"
            f"📍 الطلب: <code>#{tx_id}</code>\n"
            f"🧑‍💼 المستخدم: <code>{tx['user_telegram_id']}</code>\n"
            f"🪙 المبلغ المعاد: <code>{int(float(tx['amount'])):,} SYP</code>\n"
            f"🖋️ السبب: {html.escape(reason)}"
        )
    else:
        await asyncio.to_thread(repo.update_transaction_status, tx_id, 'rejected', reviewed_by=message.from_user.id)
        await asyncio.to_thread(repo.update_transaction_rejection_reason, tx_id, reason)
        user_text = (
            f"⛔ <b>تم رفض طلب الإيداع الخاص بك</b>\n\n"
            f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
            f"🖋️ السبب: {html.escape(reason)}"
        )
        log_text = (
            f"⛔ <b>تم رفض إيداع (سبب مخصص)</b>\n\n"
            f"📍 الطلب: <code>#{tx_id}</code>\n"
            f"🧑‍💼 المستخدم: <code>{tx['user_telegram_id']}</code>\n"
            f"🖋️ السبب: {html.escape(reason)}"
        )

    # إشعار المستخدم + السجل
    await notify_user_about_transaction(message.bot, tx, user_text)
    if tx_type == "withdraw_bot":
        await send_log_message(message.bot, log_text)

    # تحديث رسالة القناة الأصلية لعرض الحالة النهائية
    if pending.get('channel_chat_id') and pending.get('channel_message_id'):
        try:
            await message.bot.edit_message_text(
                chat_id=pending['channel_chat_id'],
                message_id=pending['channel_message_id'],
                text=f"⛔ <b>تم رفض الطلب #{tx_id}</b>\n🖋️ السبب: {html.escape(reason)}",
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Could not update channel message after rejection: {e}")

    await message.answer(f"⛔ رُفض الطلب <code>#{tx_id}</code> وحفظ السبب وإشعار المستخدم بنجاح.", parse_mode="HTML")
    await asyncio.to_thread(repo.clear_pending_rejection, message.from_user.id)


@router.callback_query(F.data == "adm_cancel_rejection")
async def adm_cancel_rejection_callback(callback: CallbackQuery):
    if not is_admin_user(callback.from_user.id):
        return
    await asyncio.to_thread(repo.clear_pending_rejection, callback.from_user.id)
    await safe_edit_text(callback.message, "⛔ تم إلغاء طلب الرفض المخصص.", parse_mode="HTML")
    await safe_answer_callback(callback, "تم الإلغاء")




@router.callback_query(F.data.startswith("dep_reject_reason|"))
async def dep_reject_reason_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    _, reason_code, tx_id_text = callback.data.split("|")
    tx_id = int(tx_id_text)
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return
    if reason_code == 'custom':
        await asyncio.to_thread(repo.set_pending_rejection, callback.from_user.id, tx_id, 'deposit_bot', callback.message.chat.id, callback.message.message_id)
        await safe_edit_text(callback.message, f"✍️ <b>طلب رفض مخصص للإيداع #{tx_id}</b>\n\nأرسل سبب الرفض في <b>محادثتك الخاصة</b> مع البوت الآن ↘️", parse_mode="HTML")
        try:
            await callback.bot.send_message(
                callback.from_user.id,
                f"✍️ <b>سبب رفض مخصص لطلب الإيداع #{tx_id}</b>\n\n"
                "• أرسل السبب كنص في هذه المحادثة.\n"
                "• سيصل للمستخدم كما كتبته.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء الرفض المخصص", callback_data="adm_cancel_rejection")]]),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Could not DM admin for custom rejection: {e}")
        await safe_answer_callback(callback, "أرسل السبب في المحادثة الخاصة 📨")
        return
    reason = map_reason_code(reason_code)
    # 🌟 الرد على الـ callback فوراً
    await safe_answer_callback(callback, "⏳ جارٍ رفض الإيداع...")
    await asyncio.to_thread(repo.update_transaction_status, tx_id, 'rejected', reviewed_by=callback.from_user.id)
    await asyncio.to_thread(repo.update_transaction_rejection_reason, tx_id, reason)
    await safe_edit_text(callback.message, f"⛔ تم رفض طلب الإيداع <code>#{tx_id}</code>\n🖋️ السبب: {reason}", parse_mode="HTML")
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            f"⛔ <b>تم رفض طلب الإيداع</b>\n\n"
            f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
            f"🖋️ سبب الرفض: {html.escape(reason)}"
        ),
        label="notify_user(dep reject)"
    )


@router.callback_query(F.data.startswith("withdraw_reject_reason|"))
async def withdraw_reject_reason_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    _, reason_code, tx_id_text = callback.data.split("|")
    tx_id = int(tx_id_text)
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        await safe_answer_callback(callback, "⚠️ هذا الطلب تمت مراجعته مسبقاً.", show_alert=True)
        return
    if str(tx.get('withdraw_transfer_state') or '') in {'processing', 'uncertain', 'succeeded', 'manual_confirmed'}:
        await safe_answer_callback(
            callback,
            "⚠️ لا يمكن رفض السحب أو إعادة رصيده قبل حسم نتيجة تحويل Sham Cash.",
            show_alert=True,
        )
        return
    if reason_code == 'custom':
        await asyncio.to_thread(repo.set_pending_rejection, callback.from_user.id, tx_id, 'withdraw_bot', callback.message.chat.id, callback.message.message_id)
        await safe_edit_text(callback.message, f"✍️ <b>طلب رفض مخصص للسحب #{tx_id}</b>\n\nأرسل سبب الرفض في <b>محادثتك الخاصة</b> مع البوت الآن ↘️", parse_mode="HTML")
        try:
            await callback.bot.send_message(
                callback.from_user.id,
                f"✍️ <b>سبب رفض مخصص لطلب السحب #{tx_id}</b>\n\n"
                "• أرسل السبب كنص في هذه المحادثة.\n"
                "• سيصل للمستخدم كما كتبته.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء الرفض المخصص", callback_data="adm_cancel_rejection")]]),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Could not DM admin for custom rejection: {e}")
        await safe_answer_callback(callback, "أرسل السبب في المحادثة الخاصة 📨")
        return
    reason = map_reason_code(reason_code)
    rejected = await asyncio.to_thread(
        repo.reject_withdraw_transaction_atomic, tx_id, callback.from_user.id, reason
    )
    if not rejected.get('success'):
        await safe_answer_callback(
            callback,
            "⚠️ لم يُرفض الطلب ولم يُعَد الرصيد؛ نتيجة التحويل قد تكون غير مؤكدة.",
            show_alert=True,
        )
        return
    tx = rejected['transaction']
    await safe_answer_callback(callback, "تم الرفض وإعادة الرصيد.")
    await safe_edit_text(callback.message, f"⛔ تم رفض طلب السحب <code>#{tx_id}</code>\n🖋️ السبب: {reason}", parse_mode="HTML")
    await _send_with_retry(
        notify_user_about_transaction(
            callback.bot,
            tx,
            f"⛔ <b>تم رفض طلب السحب</b>\n\n"
            f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
            f"🖋️ سبب الرفض: {html.escape(reason)}\n\n"
            f"🔷 <b>أُعيد إلى حسابك:</b> <code>{int(float(tx['amount'])):,} SYP</code>"
        ),
        label="notify_user(withdraw reject)"
    )
    await _send_with_retry(
        send_log_message(
            callback.bot,
            f"⛔ <b>تم رفض طلب السحب</b>\n\n"
            f"📍 الطلب: <code>#{tx_id}</code>\n"
            f"🧑‍💼 المستخدم: <code>{tx['user_telegram_id']}</code>\n"
            f"🪙 المبلغ المعاد: <code>{int(float(tx['amount'])):,} SYP</code>\n"
            f"🖋️ السبب: {html.escape(reason)}"
        ),
        label="send_log(withdraw reject)"
    )


@router.callback_query(F.data == "adm_payment_addresses")
async def adm_payment_addresses_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()

    addresses = await asyncio.to_thread(repo.get_all_payment_addresses)
    text = "💳 <b>إدارة عناوين الإيداع</b>\n\n"
    rows = []
    for item in addresses:
        source = (
            f"ملف الصراف: {html.escape(str(item.get('cashier_profile_name') or 'فعّال'))}"
            if item['source'] == 'cashier_profile'
            else "لوحة الأدمن" if item['source'] == 'database' else "Render"
        )
        text += (
            f"💳 <b>{html.escape(str(item['label']))}</b>\n"
            f"• العنوان: <code>{html.escape(str(item['address'] or 'غير محدد'))}</code>\n"
            f"• صورة QR: <b>{'مرفقة' if item.get('qr_file_id') else 'غير مرفقة'}</b>\n"
            f"• المصدر: <b>{source}</b>\n\n"
        )
        rows.append([premium_button(text=f"🖋️ تعديل {item['label']}", callback_data=f"adm_pay_edit_{item['method']}")])
        if item['method'] in repo.PAYMENT_QR_METHODS:
            rows.append([premium_button(text=f"🖼️ صورة QR — {item['label']}", callback_data=f"adm_pay_qr_{item['method']}")])

    wish_enabled = await asyncio.to_thread(repo.get_wish_money_enabled)
    text += f"💸 <b>حالة Wish Money USD:</b> {'مفعّل' if wish_enabled else 'متوقف'}\n\n"
    rows.append([premium_button(
        text=("⏸️ إيقاف Wish Money" if wish_enabled else "▶️ تفعيل Wish Money"),
        callback_data="adm_toggle_wish_money",
    )])
    rows.append([premium_button(text="🔁 إعادة عنوان لقيمة Render", callback_data="adm_pay_reset_menu")])
    rows.append([premium_button(text="↩️ عودة للوحة الأدمن", callback_data="back_to_admin_main")])
    await safe_edit_text(callback.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_toggle_wish_money")
async def adm_toggle_wish_money_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    currently_enabled = await asyncio.to_thread(repo.get_wish_money_enabled)
    if not await asyncio.to_thread(repo.set_wish_money_enabled, not currently_enabled):
        await safe_answer_callback(
            callback,
            "أضف عنوان Wish Money أولاً من زر تعديل العنوان، ثم فعّل الطريقة.",
            show_alert=True,
        )
        return
    await adm_payment_addresses_callback(callback, state)


@router.callback_query(F.data.startswith("adm_pay_edit_"))
async def adm_pay_edit_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    method = callback.data.replace("adm_pay_edit_", "", 1)
    if method not in repo.PAYMENT_METHOD_LABELS:
        await safe_answer_callback(callback, "🚧 طريقة الدفع غير معروفة.", show_alert=True)
        return

    label = repo.PAYMENT_METHOD_LABELS[method]
    current = await asyncio.to_thread(repo.get_payment_address, method)
    fallback = await asyncio.to_thread(repo.get_payment_address_fallback, method)
    source = "لوحة الأدمن" if await asyncio.to_thread(repo.get_payment_address_source, method) == 'database' else "Render"
    await state.update_data(payment_method=method)
    await safe_edit_text(
        callback.message,
        f"🖋️ <b>تعديل عنوان الإيداع</b>\n\n"
        f"💳 الطريقة: <b>{html.escape(str(label))}</b>\n"
        f"📍 المصدر الحالي: <b>{html.escape(str(source))}</b>\n"
        f"📍 العنوان الحالي: <code>{html.escape(str(current or 'غير محدد'))}</code>\n"
        f"🔁 قيمة Render الاحتياطية: <code>{html.escape(str(fallback or 'غير محددة'))}</code>\n\n"
        "أرسل العنوان أو الرقم الجديد كما تريد عرضه للمستخدمين:",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.editing_payment_address)
    await safe_answer_callback(callback)


@router.message(AdminStates.editing_payment_address)
async def process_payment_address_update(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    method = data.get('payment_method')
    if method not in repo.PAYMENT_METHOD_LABELS:
        await state.clear()
        await message.answer("⚠️ <b>انتهت صلاحية العملية</b>\n\nافتح إدارة عناوين الإيداع من جديد للمتابعة.", parse_mode="HTML")
        return

    address = (message.text or '').strip()
    if not address:
        await message.answer("⚠️ <b>العنوان مطلوب</b>\n\nأرسل عنواناً أو رقماً صحيحاً غير فارغ:")
        return
    if len(address) > 900:
        await message.answer("⚠️ <b>العنوان طويل جداً</b>\n\nاختصره ثم أعد إرساله:")
        return

    await asyncio.to_thread(repo.set_payment_address, method, address, updated_by=message.from_user.id)
    label = repo.PAYMENT_METHOD_LABELS[method]
    await message.answer(
        f"✔️ <b>تم تحديث عنوان الإيداع</b>\n\n"
        f"💳 الطريقة: <b>{html.escape(str(label))}</b>\n"
        f"العنوان الجديد الذي سيظهر للمستخدمين: <code>{html.escape(address)}</code>",
        parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data.regexp(r"^adm_pay_qr_(syriatel|sham_syp|sham_usd)$"))
async def adm_payment_qr_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    method = callback.data.removeprefix("adm_pay_qr_")
    if method not in repo.PAYMENT_QR_METHODS:
        await safe_answer_callback(callback, "🚧 طريقة الدفع غير مدعومة لصورة QR.", show_alert=True)
        return
    await state.clear()
    profile = await asyncio.to_thread(repo.get_active_cashier_profile)
    profile_id = int(profile['id']) if profile else None
    current_qr = await asyncio.to_thread(repo.get_payment_qr_file_id, method, profile_id)
    scoped_qr = await asyncio.to_thread(repo.get_payment_qr_file_id, method, profile_id, False)
    label = repo.PAYMENT_METHOD_LABELS[method]
    scope = f"ملف الصراف الفعّال: <b>{html.escape(str(profile.get('name') or profile_id))}</b>" if profile else "إعدادات طريقة الدفع العامة"
    status = "يوجد QR محفوظ ويظهر للمستخدمين." if current_qr else "لا توجد صورة QR محفوظة لهذه الطريقة حالياً."
    if profile and not scoped_qr and current_qr:
        status += " سيبقى QR العام مستخدماً إلى أن ترفع صورة خاصة بهذا الملف."
    rows = []
    if scoped_qr:
        rows.append([premium_button(text="🗑️ حذف صورة QR من هذا العنوان", callback_data=f"adm_pay_qr_delete_{method}_{profile_id or 0}")])
    rows.append([premium_button(text="⛔ إلغاء", callback_data="adm_pay_qr_cancel")])
    await state.update_data(payment_qr_method=method, payment_qr_profile_id=profile_id)
    await state.set_state(AdminStates.editing_payment_qr)
    await safe_edit_text(
        callback.message,
        f"🖼️ <b>إدارة صورة QR</b>\n\n💳 الطريقة: <b>{html.escape(str(label))}</b>\n{scope}\n\n{status}\n\nأرسل صورة QR هنا كـ<b>صورة</b> (وليس كملف). ستظهر للمستخدمين مع العنوان النصي القابل للنسخ، ويمكنك رفع صورة جديدة لاستبدال الحالية.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.message(AdminStates.editing_payment_qr)
async def process_payment_qr_upload(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    if not message.photo:
        await message.answer("⚠️ أرسل صورة QR كصورة مباشرةً، وليس كملف أو رسالة نصية.")
        return
    data = await state.get_data()
    method = data.get('payment_qr_method')
    profile_id = data.get('payment_qr_profile_id')
    if method not in repo.PAYMENT_QR_METHODS:
        await state.clear()
        await message.answer("⚠️ انتهت صلاحية العملية. افتح إدارة عناوين الإيداع من جديد.")
        return
    file_id = message.photo[-1].file_id
    try:
        saved = await asyncio.to_thread(
            repo.set_payment_qr_file_id,
            method,
            file_id,
            message.from_user.id,
            profile_id,
        )
    except Exception:
        logger.exception("Failed to save payment QR for %s", method)
        saved = False
    if not saved:
        await message.answer("⛔ تعذر حفظ صورة QR. حاول مرة ثانية أو ارجع لإدارة العناوين.")
        return
    label = repo.PAYMENT_METHOD_LABELS[method]
    await state.clear()
    await message.answer(
        f"✅ تم حفظ صورة QR لطريقة <b>{html.escape(str(label))}</b>. ستظهر للمستخدمين مع عنوان الدفع النصي القابل للنسخ.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="💳 إدارة عناوين الإيداع", callback_data="adm_payment_addresses")]
        ]),
        parse_mode="HTML",
    )


@router.callback_query(F.data.regexp(r"^adm_pay_qr_delete_(syriatel|sham_syp|sham_usd)_\d+$"))
async def delete_payment_qr_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    rest = callback.data.removeprefix("adm_pay_qr_delete_")
    method, profile_id_text = rest.rsplit("_", 1)
    if method not in repo.PAYMENT_QR_METHODS:
        await safe_answer_callback(callback, "🚧 طريقة الدفع غير معروفة.", show_alert=True)
        return
    profile_id = int(profile_id_text) or None
    if profile_id and not await asyncio.to_thread(repo.get_cashier_profile, profile_id):
        await safe_answer_callback(callback, "ملف الصراف لم يعد موجوداً؛ حدّث الصفحة.", show_alert=True)
        return
    await asyncio.to_thread(repo.delete_payment_qr_file_id, method, profile_id)
    await state.clear()
    label = repo.PAYMENT_METHOD_LABELS[method]
    remaining_qr = await asyncio.to_thread(repo.get_payment_qr_file_id, method, profile_id)
    note = "سيُستخدم QR العام كبديل." if profile_id and remaining_qr else "لن تظهر صورة QR حتى ترفع صورة جديدة." if not remaining_qr else ""
    await safe_edit_text(
        callback.message,
        f"🗑️ حُذفت صورة QR الخاصة بـ<b>{html.escape(str(label))}</b>.\n{note}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🖼️ رفع صورة QR جديدة", callback_data=f"adm_pay_qr_{method}")],
            [premium_button(text="💳 عناوين الإيداع", callback_data="adm_payment_addresses")],
        ]),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback, "تم حذف صورة QR.")


@router.callback_query(F.data == "adm_pay_qr_cancel")
async def cancel_payment_qr_upload_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        "تم إلغاء إدارة صورة QR.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="💳 عناوين الإيداع", callback_data="adm_payment_addresses")]
        ]),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_pay_reset_menu")
async def adm_pay_reset_menu_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    rows = []
    text = ("🔁 <b>إعادة عنوان إيداع لقيمة Render</b>\n\n"
            "اختر طريقة الدفع التي تريد إعادة عنوانها إلى القيمة الافتراضية:\n\n")
    for method, label in repo.PAYMENT_METHOD_LABELS.items():
        source = await asyncio.to_thread(repo.get_payment_address_source, method)
        source_text = "لوحة الأدمن" if source == 'database' else "القيمة الافتراضية في Render"
        text += f"• <b>{html.escape(str(label))}:</b> {source_text}\n"
        rows.append([premium_button(text=f"🔁 {label}", callback_data=f"adm_pay_reset_{method}")])
    rows.append([premium_button(text="↩️ رجوع", callback_data="adm_payment_addresses")])
    await safe_edit_text(callback.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("adm_pay_reset_"))
async def adm_pay_reset_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    method = callback.data.replace("adm_pay_reset_", "", 1)
    if method not in repo.PAYMENT_METHOD_LABELS:
        await safe_answer_callback(callback, "🚧 طريقة الدفع غير معروفة.", show_alert=True)
        return
    await asyncio.to_thread(repo.reset_payment_address, method)
    label = repo.PAYMENT_METHOD_LABELS[method]
    fallback = await asyncio.to_thread(repo.get_payment_address_fallback, method)
    if method == 'wish_usd' and not str(fallback or '').strip():
        await asyncio.to_thread(repo.set_wish_money_enabled, False)
    await safe_edit_text(
        callback.message,
        f"✔️ أُعيد <b>{html.escape(str(label))}</b> إلى القيمة الاحتياطية في Render.\n\n"
        f"القيمة الحالية:\n<code>{html.escape(str(fallback or 'غير محددة'))}</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ عناوين الإيداع", callback_data="adm_payment_addresses")],
            [premium_button(text="✨ لوحة الأدمن", callback_data="back_to_admin_main")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback, "تمت الإعادة لقيمة Render.")

def _format_rate_timestamp(value):
    if not value:
        return "لم يحدث بعد"
    try:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (AttributeError, ValueError):
        return "غير متاح"


async def _render_exchange_rate_menu(message):
    bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    api_key = await asyncio.to_thread(repo.get_integration_api_key, "sptoday")
    enabled = bool(bot_settings.get("usd_rate_auto_enabled"))
    key_status = "مضبوط" if api_key else "غير مضبوط"
    error = bot_settings.get("usd_rate_auto_last_error")
    text = (
        "💹 <b>إعدادات أسعار الصرف</b>\n\n"
        "• <b>شراء الدولار عند الإيداع:</b> "
        f"<code>{float(bot_settings.get('usd_buy_rate') or 0):,.2f} ل.س</code>\n"
        "• <b>بيع الدولار عند السحب:</b> "
        f"<code>{float(bot_settings.get('usd_sell_rate') or 0):,.2f} ل.س</code>\n"
        f"• <b>التحديث التلقائي من SP Today:</b> {'✅ مفعّل' if enabled else '⏸️ متوقف'}\n"
        f"• <b>مفتاح API:</b> {key_status}\n"
        f"• <b>آخر تحديث ناجح:</b> <code>{_format_rate_timestamp(bot_settings.get('usd_rate_auto_updated_at'))}</code>\n"
        f"• <b>آخر تحديث من المصدر:</b> <code>{_format_rate_timestamp(bot_settings.get('usd_rate_auto_source_updated_at'))}</code>"
    )
    if error:
        text += f"\n⚠️ <b>آخر تعذّر:</b> {html.escape(str(error)[:250])}"
    text += (
        "\n\nتُفحص الأسعار كل 5 ساعات. إيقاف التحديث يثبّت السعر الحالي، "
        "وتعديل السعر يدوياً يوقف التحديث التلقائي تلقائياً."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="🖋️ تعديل سعر الإيداع (شراء)", callback_data="edit_rate_buy"),
            premium_button(text="🖋️ تعديل سعر السحب (بيع)", callback_data="edit_rate_sell")
        ],
        [premium_button(
            text="⏸️ إيقاف التلقائي" if enabled else "🤖 تشغيل التلقائي",
            callback_data="toggle_usd_rate_auto",
        )],
        [premium_button(text="🔑 ضبط/تغيير مفتاح SP Today", callback_data="set_sptoday_api_key")],
        [premium_button(text="🔄 جلب السعر الآن", callback_data="refresh_usd_rate_now")],
        [premium_button(text="↩️ عودة للوحة الأدمن", callback_data="back_to_admin_main")]
    ])
    await safe_edit_text(message, text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data == "adm_rates_menu")
async def adm_rates_menu_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await _render_exchange_rate_menu(callback.message)
    await safe_answer_callback(callback)


@router.callback_query(F.data == "toggle_usd_rate_auto")
async def toggle_usd_rate_auto_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    if bool(bot_settings.get("usd_rate_auto_enabled")):
        await asyncio.to_thread(repo.update_usd_rate_auto_state, enabled=False)
        await _render_exchange_rate_menu(callback.message)
        await safe_answer_callback(callback, "⏸️ ثبتنا الأسعار الحالية وأوقفنا التحديث التلقائي.")
        return

    try:
        rates = await refresh_usd_rates_from_sptoday()
    except SPtodayRateError as exc:
        await asyncio.to_thread(repo.update_usd_rate_auto_state, last_error=str(exc))
        await _render_exchange_rate_menu(callback.message)
        await safe_answer_callback(callback, str(exc), show_alert=True)
        return
    except Exception as exc:
        logger.exception("Failed to enable SP Today automatic rates: %s", exc)
        safe_error = "تعذر الاتصال بمصدر السعر؛ لم نفعّل التحديث التلقائي."
        await asyncio.to_thread(repo.update_usd_rate_auto_state, last_error=safe_error)
        await _render_exchange_rate_menu(callback.message)
        await safe_answer_callback(callback, safe_error, show_alert=True)
        return

    await asyncio.to_thread(
        repo.update_usd_rate_auto_state, enabled=True, clear_error=True
    )
    await _render_exchange_rate_menu(callback.message)
    await safe_answer_callback(
        callback,
        f"✅ تم تفعيل التحديث كل 5 ساعات. شراء {rates['buy']:,.2f} وبيع {rates['sell']:,.2f} ل.س.",
    )


@router.callback_query(F.data == "refresh_usd_rate_now")
async def refresh_usd_rate_now_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    try:
        rates = await refresh_usd_rates_from_sptoday()
    except SPtodayRateError as exc:
        await asyncio.to_thread(repo.update_usd_rate_auto_state, last_error=str(exc))
        await _render_exchange_rate_menu(callback.message)
        await safe_answer_callback(callback, str(exc), show_alert=True)
        return
    except Exception as exc:
        logger.exception("Manual SP Today rate refresh failed: %s", exc)
        safe_error = "تعذر الاتصال بمصدر السعر حالياً؛ بقي السعر السابق كما هو."
        await asyncio.to_thread(repo.update_usd_rate_auto_state, last_error=safe_error)
        await _render_exchange_rate_menu(callback.message)
        await safe_answer_callback(callback, safe_error, show_alert=True)
        return

    await asyncio.to_thread(repo.update_usd_rate_auto_state, clear_error=True)
    await _render_exchange_rate_menu(callback.message)
    await safe_answer_callback(
        callback, f"✅ تم جلب السعر. شراء {rates['buy']:,.2f} وبيع {rates['sell']:,.2f} ل.س."
    )


@router.callback_query(F.data == "set_sptoday_api_key")
async def set_sptoday_api_key_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    if not callback.message or callback.message.chat.type != "private":
        await safe_answer_callback(callback, "افتح محادثة البوت الخاصة ثم اضبط المفتاح هناك.", show_alert=True)
        return
    await state.set_state(AdminStates.entering_sptoday_api_key)
    await safe_edit_text(
        callback.message,
        "🔑 أرسل مفتاح SP Today API في هذه المحادثة الخاصة.\n\n"
        "سيُحفظ على الخادم ولن أعرضه بعد الحفظ. أرسل /cancel للإلغاء.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ إلغاء", callback_data="adm_rates_menu")]
        ]),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_sptoday_api_key)
async def process_sptoday_api_key(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    if message.chat.type != "private":
        await state.clear()
        await message.answer("⛔ لأمان المفتاح، أرسله ضمن محادثة البوت الخاصة فقط.")
        return
    value = (message.text or "").strip()
    if value.lower() in {"/cancel", "إلغاء"}:
        await state.clear()
        await message.answer("تم إلغاء إعداد مفتاح SP Today.")
        return
    message_deleted = True
    try:
        await message.delete()
    except Exception:
        message_deleted = False
        logger.warning("Could not delete private SP Today API key message from Telegram chat.")
    if not value.startswith("sp_live_") or len(value) > 512:
        warning = "⚠️ صيغة المفتاح غير صحيحة. تأكد أنه مفتاح SP Today الذي يبدأ بـ <code>sp_live_</code> ثم أرسله مجدداً."
        if not message_deleted:
            warning += "\nما قدرت أحذف الرسالة القديمة؛ احذفها يدوياً إذا احتوت على مفتاحك."
        await message.answer(warning, parse_mode="HTML")
        return

    await asyncio.to_thread(repo.set_integration_api_key, "sptoday", value)
    await state.clear()
    response = "✅ تم حفظ مفتاح SP Today، ولن يظهر في لوحة الأسعار."
    if not message_deleted:
        response += " ما قدرت أحذف الرسالة من المحادثة؛ احذفها يدوياً إذا بدك تمسحها من سجل تيليغرام."
    bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    if bool(bot_settings.get("usd_rate_auto_enabled")):
        try:
            await refresh_usd_rates_from_sptoday()
            await asyncio.to_thread(repo.update_usd_rate_auto_state, clear_error=True)
            response += " تم التحقق منه وتحديث السعرين الآن."
        except SPtodayRateError as exc:
            await asyncio.to_thread(repo.update_usd_rate_auto_state, last_error=str(exc))
            response += f" لكن تعذر التحقق منه حالياً: {html.escape(str(exc))}"
    await message.answer(response, parse_mode="HTML")


@router.callback_query(F.data == "back_to_admin_main")
async def back_to_admin_main_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await caesar_control_panel(callback)


@router.callback_query(F.data == "edit_rate_game")
async def edit_rate_game_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(callback.message, "ℹ️ سعر iChancy ثابت حالياً: <b>1 ل.س جديدة = 1 ل.س جديدة</b> ولا يحتاج إلى تعديل.", parse_mode="HTML")
    await safe_answer_callback(callback, "النسبة ثابتة 1=1")


@router.message(AdminStates.entering_exchange_rate)
async def process_new_exchange_rate(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    text = message.text.strip().replace(',', '')
    if not text.isdigit():
        await message.answer("⚠️ <b>المدخل غير صحيح</b>\n\nأرسل أرقاماً فقط ثم أعد المحاولة:")
        return
    rate = int(text)
    await asyncio.to_thread(repo.update_bot_settings, exchange_rate=rate)
    await message.answer(f"✔️ تم تحديث سعر صرف اللعبة بنجاح إلى: <code>{rate:,} ل.س</code> لـ 1 ل.س جديدة", parse_mode="HTML")
    await state.clear()


@router.callback_query(F.data == "edit_rate_buy")
async def edit_rate_buy_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(callback.message, "🖋️ أدخل <b>سعر شراء الدولار عند الإيداع بالليرة السورية</b> (أرقام فقط):")
    await state.set_state(AdminStates.entering_buy_rate)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_buy_rate)
async def process_new_buy_rate(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    text = message.text.strip().replace(',', '')
    try:
        rate = Decimal(text)
    except (InvalidOperation, ValueError):
        await message.answer("⚠️ <b>القيمة غير صحيحة</b>\n\nأرسل رقماً صحيحاً للمتابعة:")
        return
    bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    sell_rate = Decimal(str(bot_settings.get('usd_sell_rate') or 0))
    if not rate.is_finite() or rate <= 0 or rate >= sell_rate:
        await message.answer("⚠️ لازم يكون سعر شراء الدولار أكبر من صفر وأقل من سعر بيعه الحالي.", parse_mode="HTML")
        return
    await asyncio.to_thread(
        repo.update_bot_settings, usd_buy_rate=rate, disable_usd_rate_auto=True
    )
    await message.answer(
        f"✔️ تم تثبيت سعر الشراء عند الإيداع على <code>{rate:,.2f} ل.س</code> للدولار.\n"
        "⏸️ أوقفنا التحديث التلقائي حتى ما يتغير السعر اليدوي.", parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data == "edit_rate_sell")
async def edit_rate_sell_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(callback.message, "🖋️ أدخل <b>سعر بيع الدولار عند السحب بالليرة السورية</b> (أرقام فقط):")
    await state.set_state(AdminStates.entering_sell_rate)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_sell_rate)
async def process_new_sell_rate(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    text = message.text.strip().replace(',', '')
    try:
        rate = Decimal(text)
    except (InvalidOperation, ValueError):
        await message.answer("⚠️ <b>القيمة غير صحيحة</b>\n\nأرسل رقماً صحيحاً للمتابعة:")
        return
    bot_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    buy_rate = Decimal(str(bot_settings.get('usd_buy_rate') or 0))
    if not rate.is_finite() or rate <= buy_rate:
        await message.answer("⚠️ لازم يكون سعر بيع الدولار أعلى من سعر شرائه الحالي.", parse_mode="HTML")
        return
    await asyncio.to_thread(
        repo.update_bot_settings, usd_sell_rate=rate, disable_usd_rate_auto=True
    )
    await message.answer(
        f"✔️ تم تثبيت سعر البيع عند السحب على <code>{rate:,.2f} ل.س</code> للدولار.\n"
        "⏸️ أوقفنا التحديث التلقائي حتى ما يتغير السعر اليدوي.", parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data == "adm_comm_menu")
async def adm_comm_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
    await safe_edit_text(
        callback.message,
        f"🏷️ <b>إعداد عمولة السحب</b>\n\n"
        f"العمولة الحالية: <code>{float(bot_settings['withdraw_commission']):,.2f}%</code>\n\n"
        "أرسل النسبة الجديدة بالأرقام فقط.\n"
        "• مثال: <code>10</code> تعني عمولة 10%."
    )
    await state.set_state(AdminStates.entering_commission)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_commission)
async def process_new_commission(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    text = message.text.strip().replace('%', '')
    try:
        comm = float(text)
    except ValueError:
        await message.answer("⚠️ <b>النسبة غير صحيحة</b>\n\nأرسل نسبة مئوية بالأرقام فقط:")
        return
    await asyncio.to_thread(repo.update_bot_settings, withdraw_commission=comm)
    await message.answer(f"✔️ تم تحديث نسبة عمولة السحب بنجاح إلى: <code>{comm}%</code>", parse_mode="HTML")
    await state.clear()


@router.callback_query(F.data == "adm_agent_bal")
async def adm_agent_bal_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(callback.message, "⏳ جارٍ جلب رصيد محفظة الوكيل… يرجى الانتظار.")
    balance = await ichancy_api_client.get_admin_balance()
    if balance is not None:
        await asyncio.to_thread(repo.update_bot_settings, agent_balance=int(balance))
        await safe_edit_text(
            callback.message,
            f"🕹️ <b>رصيد محفظة الوكيل على iChancy</b>\n\n"
            f"🪙 الرصيد الفعلي: <code>{balance:,} ل.س جديدة</code>\n\n"
            "تأكد من توفر رصيد كافٍ لتلبية طلبات شحن حسابات اللاعبين.",
            reply_markup=get_admin_keyboard(),
            parse_mode="HTML"
        )
    else:
        await safe_edit_text(
            callback.message,
            "⛔ <b>تعذّر جلب رصيد محفظة الوكيل</b>\n\n"
            "تعذّر الاتصال بلوحة iChancy.\n"
            "• تحقّق من بيانات AGENT_USERNAME وAGENT_PASSWORD.\n"
            "• تأكد من صلاحيات الوكيل؛ تُجدّد الرموز تلقائياً.",
            reply_markup=get_admin_keyboard(),
            parse_mode="HTML"
        )
    await safe_answer_callback(callback)


# ================================================================
# 🗄️ النسخ الاحتياطي الكامل لقاعدة البيانات
# ================================================================

def _backup_menu_keyboard(enabled=False):
    rows = [
        [premium_button(text="📦 نسخ احتياطي فوري", callback_data="adm_backup_now")],
        [premium_button(text="🗓️ جدولة النسخ الاحتياطي", callback_data="adm_backup_schedule")],
    ]
    if enabled:
        rows.append([premium_button(text="⛔ إيقاف الجدولة", callback_data="adm_backup_schedule_disable")])
    rows.append([premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "adm_backup_menu")
async def adm_backup_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    backup_settings = await asyncio.to_thread(repo.get_bot_settings) or {}
    enabled = bool(backup_settings.get('backup_schedule_enabled'))
    interval = int(backup_settings.get('backup_schedule_interval_days') or 1)
    next_run = backup_settings.get('backup_next_run_at')
    status = f"✅ مفعّلة كل <code>{interval}</code> يوم" if enabled else "⛔ غير مفعّلة"
    next_text = f"\n⏰ النسخة القادمة: <code>{next_run}</code>" if enabled and next_run else ""
    text = (
        "🗄️ <b>النسخ الاحتياطي لقاعدة البيانات</b>\n\n"
        "لتحديد وجهة النسخ، اكتب /setbackup داخل مجموعة خاصة بالإدارة.\nالنسخة تشمل جميع الجداول والبيانات.\n\n"
        f"📅 الجدولة الحالية: {status}{next_text}\n\n"
        "اختر العملية المطلوبة:"
    )
    await safe_edit_text(callback.message, text, reply_markup=_backup_menu_keyboard(enabled), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_backup_now")
async def adm_backup_now_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "⏳ بدأ تجهيز النسخة...")
    progress = await callback.message.answer("⏳ <b>جارٍ تجهيز النسخة الاحتياطية</b>\n\nقد يستغرق ذلك بعض الوقت؛ يرجى الانتظار.", parse_mode="HTML")
    await run_backup_and_send(callback.bot, progress_message=progress, trigger="نسخ فوري من الأدمن")


@router.callback_query(F.data == "adm_backup_schedule")
async def adm_backup_schedule_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(
        callback.message,
        "🗓️ <b>جدولة النسخ الاحتياطي</b>\n\nأرسل عدد الأيام بين كل نسخة وأخرى (من 1 إلى 365):\n\nمثال: <code>1</code> = نسخة تلقائية كل يوم.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="↩️ إلغاء", callback_data="adm_backup_menu")]]),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.entering_backup_interval)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_backup_interval)
async def process_backup_interval(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    try:
        days = int((message.text or "").strip())
    except ValueError:
        await message.answer("⚠️ <b>العدد غير صحيح</b>\n\nأرسل عدداً صحيحاً بين 1 و365.")
        return
    if not 1 <= days <= 365:
        await message.answer("⚠️ <b>المدة خارج النطاق</b>\n\nأدخل مدة بين يوم واحد و365 يوماً.")
        return
    await state.update_data(backup_interval_days=days)
    await message.answer(
        f"✅ المدة المحددة: <code>{days}</code> يوم. اضغط حفظ لتفعيل الجدولة.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="💾 حفظ وتفعيل", callback_data="adm_backup_schedule_save")],
            [premium_button(text="↩️ إلغاء", callback_data="adm_backup_menu")],
        ]),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_backup_schedule_save")
async def adm_backup_schedule_save_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    data = await state.get_data()
    days = int(data.get('backup_interval_days') or 0)
    if not 1 <= days <= 365:
        await safe_answer_callback(callback, "⛔ أعد إدخال عدد الأيام.", show_alert=True)
        return
    next_run = datetime.now(timezone.utc) + timedelta(days=days)
    await asyncio.to_thread(repo.update_bot_settings, backup_schedule_enabled=True, backup_schedule_interval_days=days, backup_next_run_at=next_run, backup_last_run_at=None)
    await state.clear()
    await safe_answer_callback(callback, "تم حفظ الجدولة ✔️")
    await adm_backup_menu_callback(callback, state)


@router.callback_query(F.data == "adm_backup_schedule_disable")
async def adm_backup_schedule_disable_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await asyncio.to_thread(repo.update_bot_settings, backup_schedule_enabled=False)
    await state.clear()
    await safe_answer_callback(callback, "تم إيقاف الجدولة")
    await adm_backup_menu_callback(callback, state)


# ================================================================
# 🤝 التحكم بنظام الإحالات
# ================================================================

@router.callback_query(F.data == "adm_referrals_toggle")
async def adm_referrals_toggle_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    enabled = await asyncio.to_thread(repo.are_referrals_enabled)
    status = "🔹 مفعّلة" if enabled else "🔻 متوقفة"
    text = (
        "🤝 <b>نظام الإحالات</b>\n\n"
        f"الحالة الحالية: <b>{status}</b>\n\n"
        "شرائح العمولة:\n"
        "• من 0 إلى 4 إحالات نشطة = 7%\n"
        "• من 5 إلى 14 إحالة نشطة = 10%\n"
        "• 15 إحالة نشطة فأكثر = 12%\n\n"
        "تُحسب الأرباح أسبوعياً من صافي خسارة المحالين النشطين في اللعبة."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(
            text="🔻 إيقاف الإحالات" if enabled else "🔹 تفعيل الإحالات",
            callback_data="adm_referrals_disable" if enabled else "adm_referrals_enable"
        )],
        [premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")]
    ])
    await safe_edit_text(callback.message, text, reply_markup=keyboard, parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_referrals_enable")
async def adm_referrals_enable_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await asyncio.to_thread(repo.set_referrals_enabled, True)
    await safe_answer_callback(callback, "تم تفعيل الإحالات ✔️")
    await adm_referrals_toggle_callback(callback)


@router.callback_query(F.data == "adm_referrals_disable")
async def adm_referrals_disable_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await asyncio.to_thread(repo.set_referrals_enabled, False)
    await safe_answer_callback(callback, "أُوقفت الإحالات مؤقتاً 🔻")
    await adm_referrals_toggle_callback(callback)



# ================================================================
# 🎡 إدارة عجلة الحظ من البوت
# ================================================================

WHEEL_PRIZE_TYPES = {
    'item': '🎁 جائزة عينية', 'cash': '💰 مبلغ نقدي',
    'bonus_percent': '🧧 بونص إيداع البوت', 'charge_percent': '🎮 بونص شحن iChancy',
    'bot_balance_percent': '⚡ بونص فوري من الرصيد', 'free_spin': '🎟️ لفات مجانية',
    'loss_cashback': '💎 استرداد خسارة لمرة واحدة', 'code': '🎫 كود نقدي',
    'first_deposit_bonus': '🪙 بونص أول شحن', 'retry': '🔁 إعادة محاولة', 'luck': '🍀 زيادة الحظ', 'nothing': 'حظ أوفر',
}


def _wheel_prize_actual_percent(prize, prizes):
    total = sum(float(item.get('weight') or 0) for item in prizes if item.get('is_active'))
    weight = float(prize.get('weight') or 0)
    return weight * 100 / total if total > 0 and prize.get('is_active') else 0.0


def pct(n):
    return format(Decimal(str(n)).normalize(),'f')+'%'


def wheel_summary(prizes, exclude=None):
    total = sum(Decimal(str(p['weight'] or 0)) for p in prizes if p['is_active'] and p['id'] != exclude)
    if total == 100:
        return "✅ اكتملت النسب 100%"
    if total > 100:
        return f"المجموع {pct(total)} • زائد {pct(total-100)}"
    return f"المجموع {pct(total)} • باقي {pct(100-total)}"


async def wheel_total(exclude=None):
    return wheel_summary(await asyncio.to_thread(repo.list_wheel_prizes, True), exclude)


async def ask_win(exclude=None):
    return f"شو نسبة الفوز؟ اكتب من 0 لـ100.\n{await wheel_total(exclude)}\n0% بتخلّي الجائزة ظاهرة من دون ربح."


def win_percent(text):
    raw = (text or '').strip().rstrip('%٪').strip().replace(',','.').replace('٫','.')
    if not re.fullmatch(r'(?:\d{1,3}(?:\.\d{1,4})?|\.\d{1,4})',raw) or Decimal(raw)>100:
        raise ValueError
    return Decimal(raw)


def label_value(label, kind):
    if kind in ('item','nothing'):
        return 0
    cash = kind in ('cash','code')
    spins = kind in ('retry','free_spin')
    unit = r'(?:ليرة|ليرات|ل\.?س|syp)' if cash else r'(?:لفة|لفّة|لفات|لفّات|محاولة|محاولات)' if spins else r'[%٪]'
    if cash:
        label = re.sub(r'(?<!\d)\d{1,3}(?:[,٬]\d{3})+(?!\d)',lambda m: re.sub('[,٬]','',m[0]),label)
    if len(re.findall(r'\d+',label)) != 1 or re.search(r'[-−+.,٫٬]\s*\d',label):
        return None
    match = re.search(r'(?<!\w)(\d+)\s*'+unit+r'(?!\w)',label,re.I)
    if not match and cash:
        match = re.fullmatch(r'(\d+)',label)
    if match and 1 <= int(match[1]) <= (999999999999 if cash else 100):
        return int(match[1])
    return None


def value_text(kind, value):
    if kind in ('item','nothing') or value is None:
        return ''
    unit = ' ل.س' if kind in ('cash','code') else ' لفّة' if kind in ('free_spin','retry') else '%'
    return f" • {int(value):,}{unit}"


def wheel_admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🖼 صور أزرار العجلة", callback_data="wp_photo")],
        [premium_button(text="➕ إضافة جائزة", callback_data="adm_wheel_add")],
        [premium_button(text="📋 الجوائز الحالية", callback_data="adm_wheel_prizes"), premium_button(text="📜 سجل النتائج", callback_data="adm_wheel_history")],
        [premium_button(text="🎁 إهداء لفات", callback_data="adm_wheel_gift")],
        [premium_button(text="🎟 اللفات التلقائية", callback_data="auto_spins")],
        [premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")],
    ])


@router.callback_query(F.data == "adm_wheel_menu")
async def adm_wheel_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    await state.clear()
    stats = await asyncio.to_thread(repo.get_wheel_stats)
    await safe_edit_text(callback.message,
        "🎡 <b>إدارة عجلة الحظ</b>\n\n"
        f"📅 دورات اليوم: <code>{stats.get('today_spins', 0)}</code>\n"
        f"🎁 جوائز اليوم: <code>{stats.get('today_rewards', 0):,}</code>\n"
        f"📊 إجمالي الدورات: <code>{stats.get('total_spins', 0)}</code>\n\n"
        f"{await wheel_total()}",
        reply_markup=wheel_admin_keyboard(), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "wp_photo")
async def wheel_photos(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    rows = [[premium_button(text=title, callback_data="wp_photo:"+key)]
            for key, title in repo.WHEEL_SCREENS.items()]
    rows.append([premium_button(text="رجوع", callback_data="adm_wheel_menu")])
    await safe_edit_text(callback.message, "اختار الزر اللي بدك تغيّر صورته.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("wp_photo:"))
async def choose_wheel_photo(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    key = callback.data.split(":")[1]
    if key not in repo.WHEEL_SCREENS:
        return await safe_answer_callback(callback, "الزر غير متاح")
    await state.clear()
    if callback.data.endswith(":remove"):
        ok = await asyncio.to_thread(repo.set_wheel_photo, key, None)
        await safe_answer_callback(callback, "تم حذف الصورة" if ok else "ما في صورة للحذف")
        return await safe_edit_text(callback.message, repo.WHEEL_SCREENS[key], reply_markup=wheel_admin_keyboard())
    await state.set_state(AdminStates.wheel_photo)
    await state.update_data(screen=key)
    rows = [[premium_button(text="رجوع", callback_data="wp_photo")]]
    if await asyncio.to_thread(repo.wheel_photo, key):
        rows.insert(0, [premium_button(text="حذف الصورة", callback_data=callback.data+":remove")])
    await safe_edit_text(callback.message, "ابعث صورة لـ «"+repo.WHEEL_SCREENS[key]+"» وبتنحفظ فوراً.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_photo)
async def upload_wheel_photo(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    if not message.photo or message.media_group_id:
        return await message.answer("ابعث صورة واحدة فقط.")
    key = (await state.get_data()).get("screen")
    if not await asyncio.to_thread(repo.set_wheel_photo, key, message.photo[-1].file_id):
        return await message.answer("تعذّر حفظ الصورة. جرّب مرة تانية.")
    await state.clear()
    await message.answer("✅ انحفظت صورة «"+repo.WHEEL_SCREENS[key]+"».", reply_markup=wheel_admin_keyboard())


@router.callback_query(F.data.regexp(r"^wp_bonus:[0-9]+:[0-2]$"))
async def change_bonus(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    _, pid, idx = callback.data.split(":")
    kind = repo.WHEEL_BONUSES[int(idx)]
    ok = await asyncio.to_thread(repo.set_wheel_bonus, int(pid), kind)
    await safe_answer_callback(callback, "تم التعديل" if ok else "تعذّر التعديل")
    if ok:
        await safe_edit_text(callback.message, WHEEL_PRIZE_TYPES[kind], reply_markup=wheel_admin_keyboard())


@router.callback_query(F.data == "adm_wheel_add")
async def adm_wheel_add_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    await state.clear()
    await state.set_state(AdminStates.wheel_prize_label)
    await safe_edit_text(callback.message, f"اكتب اسم الجائزة مع قيمتها، مثل 1000 ليرة أو بونص 5% أو آيفون 17.\n{await wheel_total()}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="إلغاء",callback_data="adm_wheel_menu")]]))
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_prize_label)
async def process_wheel_prize_label(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state): return
    label = (message.text or '').strip()
    if not 1 <= len(label) <= 80:
        return await message.answer("اكتب اسماً من حرف إلى 80 حرفاً.")
    data = await state.get_data()
    if data.get('rename'):
        ok = await asyncio.to_thread(repo.update_wheel_prize, data['rename'], label=label)
        await state.clear()
        return await message.answer("✅ تم تغيير الاسم." if ok else "تعذّر تغيير الاسم.", reply_markup=wheel_admin_keyboard())
    await state.update_data(label=label)
    await state.set_state(None)
    buttons = [premium_button(text=v, callback_data='adm_wheel_type_'+k) for k,v in WHEEL_PRIZE_TYPES.items()]
    rows = [buttons[i:i+2] for i in range(0,len(buttons),2)]
    rows.append([premium_button(text='إلغاء', callback_data='adm_wheel_menu')])
    await message.answer(f"شو نوع «{html.escape(label)}»؟",reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))




@router.callback_query(F.data.startswith("adm_wheel_type_"))
async def adm_wheel_type_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    kind = callback.data.removeprefix('adm_wheel_type_')
    if kind not in WHEEL_PRIZE_TYPES or not (await state.get_data()).get('label'):
        return await safe_answer_callback(callback, "ابدأ من إضافة جائزة.")
    value = label_value((await state.get_data())['label'], kind)
    await state.update_data(kind=kind, value=value)
    if value is not None:
        await state.set_state(AdminStates.wheel_prize_weight)
        prompt = await ask_win()
    else:
        await state.set_state(AdminStates.wheel_prize_value)
        prompt = ("كم المبلغ بالليرة؟" if kind in ('cash','code') else "كم لفّة؟" if kind in ('free_spin','retry') else "قديش نسبة المكافأة؟ مثال 5%")
    await safe_edit_text(callback.message, WHEEL_PRIZE_TYPES[kind]+value_text(kind,value)+'\n'+prompt,reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text='إلغاء',callback_data='adm_wheel_menu')]]))
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_prize_value)
async def process_wheel_prize_value(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state): return
    kind = (await state.get_data())['kind']
    limit = 999999999999 if kind in ('cash','code') else 100
    try:
        value = int((message.text or '').strip().rstrip('%٪'))
        if not 1 <= value <= limit: raise ValueError
    except ValueError:
        return await message.answer(f"أرسل رقماً صحيحاً من 1 إلى {limit}.")
    await state.update_data(value=value)
    await state.set_state(AdminStates.wheel_prize_weight)
    await message.answer(await ask_win())


@router.message(AdminStates.wheel_prize_weight)
async def process_wheel_prize_weight(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state): return
    try:
        weight = win_percent(message.text)
    except (ValueError,InvalidOperation):
        return await message.answer(await ask_win())
    data = await state.get_data()
    pid = await asyncio.to_thread(repo.create_wheel_prize,data['kind'],data['value'],float(weight),data['label'],message.from_user.id)
    await state.clear()
    await message.answer(f"✅ أُضيفت {html.escape(data['label'])} • {pct(weight)}\n{await wheel_total()}" if pid else "تعذّر حفظ الجائزة.", reply_markup=wheel_admin_keyboard())


@router.callback_query(F.data.regexp(r"^wp:(name|remove|yes|enable):\d+$"))
async def prize_action(callback: CallbackQuery,state: FSMContext):
    if not await ensure_admin_callback(callback): return
    _, action, pid = callback.data.split(':')
    await state.clear()
    if action=='name':
        await state.update_data(rename=int(pid))
        await state.set_state(AdminStates.wheel_prize_label)
        await callback.message.answer("أرسل الاسم الجديد.",reply_markup=wheel_admin_keyboard())
    elif action=='remove':
        await callback.message.answer("تنحذف الجائزة من العجلة؟ الأرباح السابقة بتضل محفوظة.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text="تأكيد الحذف",callback_data='wp:yes:'+pid),premium_button(text="إلغاء",callback_data='adm_wheel_prizes')]]))
    else:
        if action=='yes':
            await asyncio.to_thread(repo.delete_wheel_prize,int(pid))
        else:
            await asyncio.to_thread(repo.update_wheel_prize,int(pid),is_active=True)
        return await adm_wheel_prizes_callback(callback)
    await safe_answer_callback(callback)


@router.callback_query((F.data == "adm_wheel_prizes") | F.data.regexp(r"^wp_page:\d+$"))
async def adm_wheel_prizes_callback(callback: CallbackQuery, state: FSMContext = None):
    if state: await state.clear()
    if not await ensure_admin_callback(callback): return
    prizes = await asyncio.to_thread(repo.list_wheel_prizes, True)
    text = f"📋 <b>جوائز العجلة</b>\n{wheel_summary(prizes)}\n\n"
    if sum(Decimal(str(p['weight'])) for p in prizes if p['is_active']) != 100:
        text += "حتى تطابق فرص الفوز النسب المدخلة، خلّي المجموع 100%.\n"
    rows = []
    offset=int(callback.data.split(':')[1]) if callback.data.startswith('wp_page:') else 0
    for p in prizes[offset:offset+10]:
        status = '✅' if p.get('is_active') else '⛔'
        text += f"{status} {html.escape(str(p['label'])[:40])} • {WHEEL_PRIZE_TYPES.get(p['prize_type'],'')} • {pct(p['weight'])}\n"
        rows.append([premium_button(text=f"✏️ {str(p['label'])[:30]} • {pct(p['weight'])}", callback_data=f"adm_wheel_edit_{p['id']}")])
        if p.get('is_active'): rows.append([premium_button(text=f"⛔ تعطيل {str(p['label'])[:30]}", callback_data=f"adm_wheel_disable_{p['id']}")])
    if offset:
        rows.append([premium_button(text="السابق",callback_data=f"wp_page:{max(0,offset-10)}")])
    if len(prizes)>offset+10:
        rows.append([premium_button(text="التالي",callback_data=f"wp_page:{offset+10}")])
    rows.append([premium_button(text="↩️ رجوع", callback_data="adm_wheel_menu")])
    await safe_edit_text(callback.message, text[:3900], reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML"); await safe_answer_callback(callback)


@router.callback_query(F.data.regexp(r"^adm_wheel_edit_[0-9]+$"))
async def adm_wheel_prize_edit_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    prize_id = int(callback.data.rsplit('_', 1)[-1])
    prizes = await asyncio.to_thread(repo.list_wheel_prizes, True)
    prize = next((p for p in prizes if int(p.get('id') or 0) == prize_id), None)
    if not prize:
        await safe_answer_callback(callback, "الجائزة غير موجودة.", show_alert=True)
        return
    kind = prize["prize_type"]
    label = html.escape(str(prize.get('label') or ''))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✏️ تعديل الاسم",callback_data=f"wp:name:{prize_id}"),premium_button(text="🗑 حذف الجائزة",callback_data=f"wp:remove:{prize_id}")],
        *([[premium_button(text="تفعيل",callback_data=f"wp:enable:{prize_id}")]] if not prize['is_active'] else []),
        *([[premium_button(text="🪙 تعديل قيمة الجائزة", callback_data=f"adm_wheel_edit_value_{prize_id}")]] if prize['prize_type'] not in ('item','nothing') else []),
        *[[premium_button(text="تغيير إلى "+WHEEL_PRIZE_TYPES[k], callback_data=f"wp_bonus:{prize_id}:{i}")]
          for i,k in enumerate(repo.WHEEL_BONUSES) if kind in repo.WHEEL_BONUSES and k != kind],
        [premium_button(text="📈 تعديل نسبة الفوز", callback_data=f"adm_wheel_edit_weight_{prize_id}")],
        [premium_button(text="↩️ رجوع للجوائز", callback_data="adm_wheel_prizes")],
    ])
    await safe_edit_text(
        callback.message,
        f"✏️ <b>{label}</b>\n{WHEEL_PRIZE_TYPES.get(kind,'بونص أول شحن')}{value_text(kind,prize['prize_value'])}\nنسبة الفوز {pct(prize['weight'])}\n{wheel_summary(prizes)}",
        reply_markup=keyboard, parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("adm_wheel_edit_value_"))
async def adm_wheel_edit_value_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    prize_id = int(callback.data.rsplit('_', 1)[-1])
    prizes = await asyncio.to_thread(repo.list_wheel_prizes,True)
    current=next((p for p in prizes if p['id']==prize_id),None)
    if not current or current['prize_type'] in ('item','nothing'):
        return await safe_answer_callback(callback,"لا تحتاج هذه الجائزة إلى قيمة.")
    await state.update_data(wheel_edit_prize_id=prize_id,editing_kind=current['prize_type'])
    await state.set_state(AdminStates.wheel_edit_prize_value)
    kind = current['prize_type']
    prompt = "قديش المبلغ بالليرة؟" if kind in ('cash','code') else "كم لفّة؟" if kind in ('free_spin','retry') else "قديش نسبة المكافأة؟"
    await safe_edit_text(callback.message, prompt)
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_edit_prize_value)
async def process_wheel_edit_prize_value(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state): return
    try:
        value = Decimal((message.text or '').strip().replace(',', '.'))
        kind=(await state.get_data()).get('editing_kind')
        limit=999999999999 if kind in ('cash','code') else 100
        if not value.is_finite() or value!=int(value) or not 1<=value<=limit:
            raise ValueError
    except (InvalidOperation, ValueError):
        await message.answer("⚠️ أرسل قيمة صحيحة موجبة. النسبة لا تتجاوز 100.")
        return
    data = await state.get_data()
    ok = await asyncio.to_thread(repo.update_wheel_prize, int(data['wheel_edit_prize_id']), prize_value=float(value))
    await state.clear()
    text = "✅ تم تحديث قيمة الجائزة." if ok else "⛔ لم أتمكن من تحديث الجائزة."
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="📋 العودة لجوائز العجلة", callback_data="adm_wheel_prizes")]]))


@router.callback_query(F.data.startswith("adm_wheel_edit_weight_"))
async def adm_wheel_edit_weight_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback): return
    prize_id = int(callback.data.rsplit('_', 1)[-1])
    await state.update_data(wheel_edit_prize_id=prize_id)
    await state.set_state(AdminStates.wheel_edit_prize_weight)
    await safe_edit_text(callback.message, "بعد استبعاد النسبة القديمة\n"+await ask_win(prize_id))
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_edit_prize_weight)
async def process_wheel_edit_prize_weight(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state): return
    try:
        weight = win_percent(message.text)
    except (InvalidOperation, ValueError):
        return await message.answer(await ask_win((await state.get_data())['wheel_edit_prize_id']))
    data = await state.get_data()
    prize_id = int(data['wheel_edit_prize_id'])
    ok = await asyncio.to_thread(repo.update_wheel_prize, prize_id, weight=float(weight))
    await state.clear()
    text = f"✅ نسبة الفوز {pct(weight)}\n{await wheel_total()}" if ok else "تعذّر حفظ النسبة."
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="📋 العودة لجوائز العجلة", callback_data="adm_wheel_prizes")]]))


@router.callback_query(F.data.startswith("adm_wheel_disable_"))
async def adm_wheel_disable_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback): return
    await asyncio.to_thread(repo.disable_wheel_prize, int(callback.data.replace('adm_wheel_disable_', '')))
    await safe_answer_callback(callback, "تم تعطيل الهدية."); await adm_wheel_prizes_callback(callback)


@router.callback_query(F.data == "adm_wheel_history")
async def adm_wheel_history_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback): return
    rows = await asyncio.to_thread(repo.get_wheel_history, 35)
    text = "📜 <b>آخر نتائج عجلة الحظ</b>\n\n"
    for r in rows:
        user = html.escape(str(r.get('telegram_username') or r.get('telegram_id')))
        text += f"• <b>{user}</b> (<code>{r.get('telegram_id')}</code>) — {html.escape(str(r.get('prize_label') or '—'))} — {r.get('created_at').strftime('%Y-%m-%d %H:%M') if r.get('created_at') else ''}\n"
    await safe_edit_text(callback.message, text[:3900] or 'لا توجد نتائج بعد.', reply_markup=wheel_admin_keyboard(), parse_mode="HTML"); await safe_answer_callback(callback)


def welcome_panel(cfg):
    active = cfg["enabled"]
    text = (
        "🎁 <b>الهدية الترحيبية</b>\n\n"
        f"الحالة: {'🟢 مفعّلة' if active else '🔴 متوقفة'}\n"
        f"المبلغ لكل لاعب: <b>{cfg['amount']:,} ل.س</b>\n\n"
        "بتنضاف لرصيد البوت مرة واحدة لما يتأكّد أول حساب iChancy للاعب. "
        "فكّ الربط وإنشاء حساب جديد ما بيعطي هدية ثانية."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✏️ تحديد مبلغ الهدية", callback_data="adm_welcome_amount")],
        [premium_button(text="إيقاف الهدية" if active else "تفعيل الهدية",
                        callback_data="adm_welcome_off" if active else "adm_welcome_on")],
        [premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")],
    ])
    return text, keyboard


@router.callback_query(F.data.in_({"adm_welcome","adm_welcome_on","adm_welcome_off","adm_welcome_amount"}))
async def welcome_admin(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    if callback.data == "adm_welcome_amount":
        await state.set_state(AdminStates.welcome_amount)
        await safe_edit_text(callback.message, "قديش بدك تكون الهدية بالليرة؟ اكتب المبلغ، مثلاً 500.",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                 premium_button(text="إلغاء", callback_data="adm_welcome")]]))
    else:
        enabled = {"adm_welcome_on":True, "adm_welcome_off":False}.get(callback.data)
        cfg = await asyncio.to_thread(repo.welcome_settings, enabled=enabled)
        if not cfg:
            return await safe_answer_callback(callback, "حدّد مبلغ الهدية أولاً.", show_alert=True)
        text, keyboard = welcome_panel(cfg)
        await safe_edit_text(callback.message, text, reply_markup=keyboard)
    await safe_answer_callback(callback)


@router.message(AdminStates.welcome_amount)
async def welcome_amount(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    raw = (message.text or "").strip().replace(",", "").replace("٬","")
    if not raw.isdecimal() or len(raw)>19 or not 0 < int(raw) <= 9223372036854775807:
        return await message.answer("اكتب مبلغ صحيح أكبر من صفر بالليرة.")
    cfg = await asyncio.to_thread(repo.welcome_settings, amount=int(raw))
    await state.clear()
    text, keyboard = welcome_panel(cfg)
    await message.answer("✅ انحفظ المبلغ.\n\n"+text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^auto_spins(?::(welcome|daily):[01])?$"))
async def automatic_spins_admin(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    parts = callback.data.split(":")
    args = (parts[1], parts[2]=="1") if len(parts)==3 else ()
    cfg = await asyncio.to_thread(repo.automatic_spin_settings, *args)
    rows = []
    for key,name,on in [("welcome","اللفة الترحيبية",cfg["welcome_spin"]),
                        ("daily","لفة كل 24 ساعة",cfg["daily_since"])]:
        rows.append([premium_button(text=("🟢 إيقاف " if on else "⚪ تفعيل ")+name,
                                    callback_data=f"auto_spins:{key}:{0 if on else 1}")])
    rows.append([premium_button(text="↩️ رجوع",callback_data="adm_wheel_menu")])
    await safe_edit_text(callback.message,
        "🎟 <b>اللفات التلقائية</b>\n\n"
        "🎁 الترحيبية مرة واحدة عند تأكيد أول حساب iChancy.\n\n"
        "🕒 لفّة كل 24 ساعة لكل لاعب عنده حساب مؤكد، حتى لو ما أودع. "
        "أول لفّة بعد 24 ساعة من التفعيل أو تأكيد الحساب، أيهما أحدث.\n\n"
        "الخيارين مستقلّين عن لفّة الإيداع وعن الهدية النقدية.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await safe_answer_callback(callback)


def spin_cancel():
    return [premium_button(text="إلغاء", callback_data="adm_wheel_menu")]


@router.callback_query(F.data.in_({"adm_wheel_gift","spin_one","spin_all"}))
async def adm_wheel_gift_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    rows = []
    if callback.data == "adm_wheel_gift":
        text = "🎁 لمين بدك تهدي لفات؟"
        rows = [[premium_button(text="👤 لمستخدم واحد", callback_data="spin_one")],
                [premium_button(text="👥 لكل المستخدمين", callback_data="spin_all")]]
    elif callback.data == "spin_one":
        text = "أرسل آيدي المستخدم على تيليغرام."
        await state.set_state(AdminStates.wheel_gift_user_id)
    else:
        text = "قديش بدك تهدي لكل مستخدم غير محظور؟ اكتب 1 للفة واحدة."
        await state.update_data(gift_all=True)
        await state.set_state(AdminStates.wheel_gift_amount)
    await safe_edit_text(callback.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows+[spin_cancel()]))
    await safe_answer_callback(callback)


@router.message(AdminStates.wheel_gift_user_id)
async def process_wheel_gift_user_id(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    tid = (message.text or "").strip()
    user = await asyncio.to_thread(repo.get_user, tid) if tid.isdecimal() else None
    if not user or user.get("is_banned"):
        return await message.answer("المستخدم غير موجود أو محظور. تأكّد من الآيدي.")
    name = html.escape(user.get("telegram_username") or "بدون معرّف")
    await state.update_data(gift_all=False, gift_uid=tid)
    await state.set_state(AdminStates.wheel_gift_amount)
    await message.answer(f"👤 {name} • <code>{tid}</code>\n\nكم لفّة بدك تهديه؟ اكتب 1 للفة واحدة.",
                         parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[spin_cancel()]))


@router.message(AdminStates.wheel_gift_amount)
async def process_wheel_gift_amount(message: Message, state: FSMContext):
    import secrets
    if not await ensure_admin_message(message, state):
        return
    raw = (message.text or "").strip()
    if not raw.isdecimal() or not 1 <= int(raw) <= 1000:
        return await message.answer("اكتب عدد اللفات من 1 إلى 1000.")
    data = await state.get_data()
    amount = int(raw)
    if data.get("gift_all") is True:
        count = await asyncio.to_thread(repo.spin_gift_count)
        if not count:
            return await message.answer("ما في مستخدمين متاحين حالياً.")
        who = f"👥 كل المستخدمين غير المحظورين ({count:,})"
    elif data.get("gift_uid"):
        count = 1
        who = f"👤 المستخدم <code>{data['gift_uid']}</code>"
    else:
        return await message.answer("افتح الإهداء من جديد.", reply_markup=wheel_admin_keyboard())
    token = secrets.token_hex(12)
    await state.update_data(gift_token=token, gift_amount=amount, gift_count=count)
    await state.set_state(AdminStates.wheel_gift_confirm)
    await message.answer(
        f"🎁 <b>تأكيد إهداء اللفات</b>\n\n{who}\n🎡 لكل مستخدم: <b>{amount}</b>\n"
        f"المجموع: <b>{amount*count:,}</b> لفة مجانية.\nرح يوصل إشعار لكل مستفيد.",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="✅ تأكيد الإهداء", callback_data="spin_send:"+token)], spin_cancel()]))


@router.callback_query(F.data.startswith("spin_send:"))
async def confirm_spin_gift(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    data = await state.get_data()
    token = callback.data.split(":",1)[1]
    target = None if data.get("gift_all") is True else data.get("gift_uid")
    if (not token or token != data.get("gift_token") or
            (not target and data.get("gift_all") is not True)):
        return await safe_answer_callback(callback, "انتهى هذا الطلب.", show_alert=True)
    await safe_answer_callback(callback)
    count = await asyncio.to_thread(repo.award_spin_gift, token, callback.from_user.id,
                                    target, data["gift_amount"], data["gift_count"])
    await state.clear()
    if count:
        text = f"✅ تم الإهداء إلى {count:,} مستخدم. حصة كل مستخدم {data['gift_amount']} لفة مجانية."
    else:
        text = "ما انضافت لفات جديدة. الطلب منفّذ سابقاً أو تغيّر عدد المستفيدين."
    await safe_edit_text(callback.message, text, reply_markup=wheel_admin_keyboard())


# ================================================================
# 🧧 البونصات والعروض على طرق الإيداع
# ================================================================

BONUS_PAYMENT_METHOD_LABELS = {
    'all': 'كل طرق الإيداع',
    'syriatel': 'Syriatel Cash',
    'sham_syp': 'Sham Cash SYP',
    'sham_usd': 'Sham Cash USD',
    'usdt_trc': 'USDT TRC20',
    'usdt_bep': 'USDT BEP20',
}


def get_bonus_menu_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="⊕ إنشاء عرض بونص", callback_data="bonus_create")],
        [premium_button(text="🗒️ العروض الحالية", callback_data="bonus_list")],
        [premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")]
    ])


@router.callback_query(F.data == "adm_bonus_menu")
async def adm_bonus_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    active_count = len(await asyncio.to_thread(repo.get_active_bonus_rules))
    await safe_edit_text(
        callback.message,
        "🧧 <b>البونصات والعروض</b>\n\n"
        "تُطبّق البونصات على <b>الإيداعات</b> عند اعتماد المشرف للطلب فقط.\n"
        "عند انطباق أكثر من عرض، يُمنح المستخدم <b>أعلى بونص فقط</b>.\n\n"
        f"📍 العروض الفعالة حالياً: <code>{active_count}</code>",
        reply_markup=get_bonus_menu_keyboard(),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "bonus_create")
async def bonus_create_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        "⊕ <b>إنشاء عرض بونص جديد</b>\n\n"
        "أرسل اسم العرض.\n"
        "مثال: <code>عرض شام كاش 10%</code>",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.entering_bonus_title)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_bonus_title)
async def process_bonus_title(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    title = (message.text or '').strip()
    if len(title) < 3:
        await message.answer("⚠️ <b>اسم العرض قصير جداً</b>\n\nأرسل اسماً أوضح ثم أعد المحاولة.")
        return
    await state.update_data(bonus_title=title[:150])
    await message.answer(
        "📈 أدخل نسبة البونص.\n"
        "مثال: <code>10</code> تعني 10%",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.entering_bonus_percent)


@router.message(AdminStates.entering_bonus_percent)
async def process_bonus_percent(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    raw = (message.text or '').strip().replace('%', '').replace(',', '.')
    try:
        percent = float(raw)
    except ValueError:
        await message.answer("⚠️ <b>النسبة غير صحيحة</b>\n\nأدخل نسبة رقمية صحيحة، مثل <code>10</code>.", parse_mode="HTML")
        return
    if percent <= 0 or percent > 100:
        await message.answer("⚠️ <b>النسبة خارج النطاق</b>\n\nأدخل نسبة أكبر من 0 ولا تتجاوز 100.")
        return
    await state.update_data(bonus_percent=percent)

    rows = [[premium_button(text=label, callback_data=f"bonus_method_{key}")]
            for key, label in BONUS_PAYMENT_METHOD_LABELS.items()]
    rows.append([premium_button(text="⛔ إلغاء", callback_data="adm_bonus_menu")])
    await message.answer(
        "💳 <b>طريقة الإيداع للبونص</b>\n\nاختر طريقة الإيداع التي سيُطبّق عليها العرض.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.callback_query(F.data.startswith("bonus_method_"))
async def bonus_method_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    method = callback.data.replace("bonus_method_", "")
    if method not in BONUS_PAYMENT_METHOD_LABELS:
        await safe_answer_callback(callback, "طريقة غير معروفة", show_alert=True)
        return
    await state.update_data(bonus_payment_method=method)
    await safe_edit_text(
        callback.message,
        "🪙 أرسل الحد الأدنى للإيداع بالليرة السورية.\n"
        "مثال: <code>100000</code>\n"
        "أرسل <code>0</code> إذا بدون حد أدنى.",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.entering_bonus_min_amount)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_bonus_min_amount)
async def process_bonus_min_amount(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    raw = (message.text or '').strip().replace(',', '')
    try:
        min_amount = int(raw)
    except ValueError:
        await message.answer("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل رقماً صحيحاً، مثل <code>100000</code>.", parse_mode="HTML")
        return
    if min_amount < 0:
        await message.answer("⚠️ <b>الحد الأدنى غير صالح</b>\n\nلا يمكن أن يكون سالباً؛ أدخل قيمة صحيحة.")
        return
    await state.update_data(bonus_min_amount=min_amount)
    await message.answer(
        "🛡️ أرسل الحد الأعلى لقيمة البونص بالليرة السورية.\n"
        "مثال: <code>50000</code>\n"
        "أرسل <code>0</code> إذا بدون حد أعلى.",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.entering_bonus_max_amount)


@router.message(AdminStates.entering_bonus_max_amount)
async def process_bonus_max_amount(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    raw = (message.text or '').strip().replace(',', '')
    try:
        max_amount = int(raw)
    except ValueError:
        await message.answer("⛔ الرجاء إدخال رقم صحيح. مثال: <code>50000</code>", parse_mode="HTML")
        return
    if max_amount < 0:
        await message.answer("⚠️ <b>الحد الأعلى غير صالح</b>\n\nلا يمكن أن يكون سالباً؛ أدخل قيمة صحيحة.")
        return

    data = await state.get_data()
    title = data['bonus_title']
    percent = data['bonus_percent']
    method = data['bonus_payment_method']
    min_amount = data['bonus_min_amount']

    rule_id = await asyncio.to_thread(repo.create_bonus_rule, title=title,
        percent=percent,
        payment_method=method,
        min_amount_syp=min_amount,
        max_bonus_syp=max_amount,
        created_by=message.from_user.id
    )

    if not rule_id:
        await message.answer("⛔ <b>تعذّر إنشاء العرض</b>\n\nحاول مجدداً لاحقاً.")
        await state.clear()
        return

    await message.answer(
        "✔️ <b>تم إنشاء عرض البونص وتفعيله!</b>\n\n"
        f"🔖 رقم العرض: <code>#{rule_id}</code>\n"
        f"🏷️ الاسم: <b>{title}</b>\n"
        f"📈 النسبة: <code>{percent:g}%</code>\n"
        f"💳 الطريقة: <code>{BONUS_PAYMENT_METHOD_LABELS.get(method, method)}</code>\n"
        f"🪙 الحد الأدنى: <code>{min_amount:,} SYP</code>\n"
        f"🛡️ الحد الأعلى للبونص: <code>{max_amount:,} SYP</code>\n\n"
        "سيتم تطبيق العرض تلقائياً عند قبول الإيداعات المطابقة.",
        reply_markup=get_bonus_menu_keyboard(),
        parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data == "bonus_list")
async def bonus_list_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    rules = await asyncio.to_thread(repo.get_all_bonus_rules, limit=20)
    if not rules:
        await safe_edit_text(
            callback.message,
            "🗒️ <b>العروض الحالية</b>\n\nلا توجد عروض بونص بعد.",
            reply_markup=get_bonus_menu_keyboard(),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    text = "🗒️ <b>آخر عروض البونص:</b>\n\n"
    rows = []
    for r in rules:
        status = "🔹 فعال" if r.get('is_active') else "🔻 متوقف"
        method_label = BONUS_PAYMENT_METHOD_LABELS.get(r.get('payment_method'), r.get('payment_method'))
        text += (
            f"<b>#{r['id']} - {r['title']}</b>\n"
            f"{status} | {float(r['percent']):g}% | {method_label}\n"
            f"حد أدنى: {float(r.get('min_amount_syp') or 0):,.0f} SYP | "
            f"حد أعلى: {float(r.get('max_bonus_syp') or 0):,.0f} SYP\n\n"
        )
        if r.get('is_active'):
            rows.append([premium_button(text=f"⛔ إيقاف #{r['id']}", callback_data=f"bonus_disable_{r['id']}")])
    rows.append([premium_button(text="↩️ رجوع", callback_data="adm_bonus_menu")])
    await safe_edit_text(callback.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("bonus_disable_"))
async def bonus_disable_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    rule_id = int(callback.data.replace("bonus_disable_", ""))
    await asyncio.to_thread(repo.disable_bonus_rule, rule_id)
    await safe_answer_callback(callback, "تم إيقاف العرض.")
    await bonus_list_callback(callback)



# ================================================================
# 🎟️ إنشاء كود هدية من البوت للمستخدمين
# ================================================================

@router.callback_query(F.data == "adm_create_bot_gift")
async def adm_create_bot_gift_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        "🎟️ <b>إنشاء كود هدية من المشرف</b>\n\n"
        "اختر نوع الكود الذي تريد إنشاءه:\n\n"
        "🧧 <b>كود بونص:</b> يبدأ بـ <code>JUDE-BONUS-</code> ويضاف إلى رصيد البوت المتاح للشحن والسحب.\n"
        "💳 <b>كود كاش:</b> يبدأ بـ <code>JUDE-CASH-</code> ويضاف إلى رصيد البوت القابل للسحب.\n\n"
        "ملاحظة: الكود يستخدم مرة واحدة فقط، ولا يتم خصم قيمته من رصيد الأدمن.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🧧 كود بونص قابل للسحب", callback_data="adm_bot_gift_type_bonus")],
            [premium_button(text="💳 كود كاش قابل للسحب", callback_data="adm_bot_gift_type_cash")],
            [premium_button(text="↩️ عودة للوحة الأدمن", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("adm_bot_gift_type_"))
async def adm_bot_gift_type_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    gift_type = callback.data.replace("adm_bot_gift_type_", "")
    if gift_type not in {"bonus", "cash"}:
        await safe_answer_callback(callback, "نوع غير معروف", show_alert=True)
        return
    await state.update_data(bot_gift_type=gift_type)
    prefix = "JUDE-BONUS-" if gift_type == "bonus" else "JUDE-CASH-"
    label = "بونص قابل للسحب" if gift_type == "bonus" else "كاش قابل للسحب"
    await safe_edit_text(
        callback.message,
        f"🎟️ <b>إنشاء كود {label}</b>\n\n"
        f"أرسل قيمة الكود بالليرة السورية الجديدة بين <code>{repo.ADMIN_GIFT_CODE_MIN_AMOUNT}</code> و<code>{repo.ADMIN_GIFT_CODE_MAX_AMOUNT}</code>.\n\n"
        f"سيتم إنشاء كود يبدأ بـ: <code>{prefix}</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ اختيار نوع آخر", callback_data="adm_create_bot_gift")]
        ]),
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.entering_bot_gift_amount)
    await safe_answer_callback(callback)


@router.message(AdminStates.entering_bot_gift_amount)
async def process_bot_gift_amount(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return

    text = (message.text or '').strip().replace(',', '').replace('٬', '').replace('،', '')
    try:
        amount = int(text)
        if not (repo.ADMIN_GIFT_CODE_MIN_AMOUNT <= amount <= repo.ADMIN_GIFT_CODE_MAX_AMOUNT):
            raise ValueError
    except (ValueError, TypeError):
        await message.answer(
            "⚠️ <b>قيمة الكود غير صحيحة</b>\n\n"
            f"أدخل مبلغاً صحيحاً بين <code>{repo.ADMIN_GIFT_CODE_MIN_AMOUNT}</code> و"
            f"<code>{repo.ADMIN_GIFT_CODE_MAX_AMOUNT}</code> ل.س جديدة.",
            parse_mode="HTML",
        )
        return

    data = await state.get_data()
    gift_type = data.get('bot_gift_type') or 'bonus'
    prefix = "JUDE-BONUS-" if gift_type == "bonus" else "JUDE-CASH-"
    type_label = "بونص قابل للسحب" if gift_type == "bonus" else "كاش قابل للسحب"
    code = prefix + ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))

    success, msg = await asyncio.to_thread(repo.create_bot_gift, message.from_user.id, amount, code)
    if not success:
        await message.answer(f"⛔ <b>تعذّر إنشاء كود الهدية</b>\n\n{html.escape(str(msg))}", parse_mode="HTML")
        await state.clear()
        return

    result_text = (
        "✔️ <b>تم إنشاء كود هدية من المشرف بنجاح!</b>\n\n"
        f"🏷️ <b>النوع:</b> <code>{type_label}</code>\n"
        f"🎟️ <b>الكود:</b> <code>{code}</code>\n"
        f"🪙 <b>القيمة:</b> <code>{amount:,} ل.س جديدة</code>\n"
        "🔁 <b>عدد الاستخدامات:</b> مرة واحدة فقط\n\n"
        "يمكنك الآن إرسال هذا الكود للمستخدم المطلوب أو نشره في القناة."
    )
    await message.answer(
        result_text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🎟️ إنشاء كود آخر", callback_data="adm_create_bot_gift")],
            [premium_button(text="🏡 لوحة التحكم", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )

    # رسالة منفصلة وجاهزة للنسخ/المشاركة؛ يبقى ملخص الأدمن وأزراره كما هما.
    await message.answer(
        "📣 <b>رسالة جاهزة للمشاركة</b>\n\n" +
        format_single_code_announcement(code, amount, gift_type),
        parse_mode="HTML",
    )

    await send_log_message(
        message.bot,
        "🎟️ <b>إنشاء كود هدية من البوت</b>\n\n"
        f"✨ الأدمن: <code>{message.from_user.id}</code>\n"
        f"🎟️ الكود: <code>{code}</code>\n"
        f"🪙 القيمة: <code>{amount:,} ل.س جديدة</code>"
    )
    await state.clear()


_active_game_code_creations = set()


@router.callback_query(F.data == "adm_game_codes_create")
async def adm_game_codes_create_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        "🎟️ <b>إنشاء دفعة أكواد رصيد عادي</b>\n\nكم كوداً تريد إنشاءه؟\nالعدد المسموح: <code>1–10</code>.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء", callback_data="adm_game_codes_cancel")]]),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.game_codes_count)
    await safe_answer_callback(callback)


def _admin_code_number(raw, minimum, maximum):
    value = int(str(raw or '').strip().replace(',', '').replace('٬', ''))
    if value < minimum or value > maximum:
        raise ValueError
    return value


@router.message(AdminStates.game_codes_count)
async def admin_game_codes_count_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    try:
        count = _admin_code_number(message.text, 1, 10)
    except (ValueError, TypeError):
        await message.answer("⚠️ أدخل عدداً صحيحاً بين <code>1</code> و<code>10</code>.", parse_mode="HTML")
        return
    await state.update_data(game_codes_count=count)
    await message.answer(
        f"✅ العدد: <b>{count}</b> كود.\n\nأدخل قيمة كل كود بالليرة السورية الجديدة (من <code>{repo.ADMIN_GIFT_CODE_MIN_AMOUNT}</code> إلى <code>{repo.ADMIN_GIFT_CODE_MAX_AMOUNT}</code>).",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء", callback_data="adm_game_codes_cancel")]]),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.game_codes_amount)


@router.message(AdminStates.game_codes_amount)
async def admin_game_codes_amount_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    try:
        amount = _admin_code_number(message.text, repo.ADMIN_GIFT_CODE_MIN_AMOUNT, repo.ADMIN_GIFT_CODE_MAX_AMOUNT)
    except (ValueError, TypeError):
        await message.answer(f"⚠️ أدخل قيمة صحيحة بين <code>{repo.ADMIN_GIFT_CODE_MIN_AMOUNT}</code> و<code>{repo.ADMIN_GIFT_CODE_MAX_AMOUNT}</code> ل.س جديدة.", parse_mode="HTML")
        return
    await state.update_data(game_codes_amount=amount)
    await message.answer(
        f"✅ قيمة كل كود: <b>{amount:,} ل.س جديدة</b>.\n\nلكم شخصاً يكون كل كود صالحاً؟ أدخل عدداً بين <code>1</code> و<code>10</code>.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء", callback_data="adm_game_codes_cancel")]]),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.game_codes_users)


@router.message(AdminStates.game_codes_users)
async def admin_game_codes_users_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    try:
        uses = _admin_code_number(message.text, 1, 10)
    except (ValueError, TypeError):
        await message.answer("⚠️ أدخل عدداً صحيحاً بين <code>1</code> و<code>10</code>.", parse_mode="HTML")
        return
    data = await state.get_data()
    count, amount = int(data.get('game_codes_count') or 0), int(data.get('game_codes_amount') or 0)
    total = count * amount * uses
    if not count or not amount or total > 1_000_000_000:
        await message.answer("⛔ مجموع الالتزام لهذه الدفعة يتجاوز الحد الآمن وهو <code>1,000,000,000</code> ل.س. ابدأ دفعة أصغر.", parse_mode="HTML")
        await state.clear()
        return
    await state.update_data(game_codes_users=uses)
    await message.answer(
        "🧾 <b>مراجعة الدفعة قبل الإنشاء</b>\n\n"
        f"🎟️ عدد الأكواد الفريدة: <code>{count}</code>\n"
        f"🪙 قيمة كل استخدام: <code>{amount:,} ل.س جديدة</code>\n"
        f"👥 صلاحية كل كود: <code>{uses}</code> أشخاص\n"
        f"🔁 أقصى عدد استخدامات: <code>{count * uses:,}</code>\n"
        f"💰 أقصى التزام إجمالي: <code>{total:,} ل.س جديدة</code>\n\n"
        "كل مستفيد يحصل على المبلغ مباشرة في رصيد البوت العادي القابل للسحب. يُسمح لكل معرّف تيليغرام باسترداد كود إداري واحد فقط خلال كل 24 ساعة.\n\nهل تؤكد إنشاء الأكواد؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="✅ تأكيد وإنشاء الأكواد", callback_data="adm_game_codes_confirm")],
            [premium_button(text="⛔ إلغاء", callback_data="adm_game_codes_cancel")],
        ]),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.game_codes_confirm)


@router.callback_query(F.data == "adm_game_codes_confirm")
async def admin_game_codes_confirm_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    admin_key = str(callback.from_user.id)
    if admin_key in _active_game_code_creations:
        await safe_answer_callback(callback, "⏳ جارٍ إنشاء هذه الدفعة بالفعل.", show_alert=True)
        return
    _active_game_code_creations.add(admin_key)
    try:
        if await state.get_state() != AdminStates.game_codes_confirm.state:
            await safe_answer_callback(callback, "انتهت صلاحية التأكيد؛ ابدأ إنشاء الدفعة من جديد.", show_alert=True)
            return
        data = await state.get_data()
        count = int(data.get('game_codes_count') or 0)
        amount = int(data.get('game_codes_amount') or 0)
        uses = int(data.get('game_codes_users') or 0)
        await state.clear()
        result = await asyncio.to_thread(repo.create_admin_game_code_batch, callback.from_user.id, count, amount, uses)
        if not result.get('ok'):
            reason = "مجموع المبالغ تجاوز الحد الآمن." if result.get('reason') == 'budget_limit' else "تعذّر إنشاء الدفعة؛ تحقق من القيم وحاول مجدداً."
            await safe_edit_text(callback.message, f"⛔ <b>لم يتم إنشاء الأكواد</b>\n\n{reason}", parse_mode="HTML")
            return
        await safe_edit_text(
            callback.message,
            "✅ <b>تم إنشاء دفعة الأكواد بنجاح</b>\n\n"
            f"📦 الدفعة: <code>#{result['batch_id']}</code>\n"
            f"🎟️ عدد الأكواد: <code>{result['code_count']}</code>\n"
            f"🪙 قيمة كل استخدام: <code>{result['amount']:,} ل.س جديدة</code>\n"
            f"👥 المستخدمون المسموحون لكل كود: <code>{result['users_per_code']}</code>\n"
            f"💰 أقصى التزام: <code>{result['total_budget']:,} ل.س جديدة</code>\n\n"
            "📋 <b>الأكواد ستصل برسائل مرتبة وقابلة للنسخ أدناه.</b>\n\n"
            "⚠️ احفظ الأكواد وشاركها مع المستفيدين فقط. المبلغ يُضاف فور استرداد الكود إلى رصيد البوت العادي القابل للسحب. يُسمح بكود إداري واحد لكل مستخدم خلال 24 ساعة.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="📊 متابعة حالة الأكواد", callback_data="adm_game_codes_status")],
                [premium_button(text="🎟️ إنشاء دفعة أخرى", callback_data="adm_game_codes_create")],
                [premium_button(text="🏡 لوحة التحكم", callback_data="caesar_control_panel")],
            ]),
            parse_mode="HTML",
        )
        codes = result['codes']
        for announcement in format_game_code_batch_announcements(
            codes, result['amount'], result['users_per_code']
        ):
            await callback.message.answer(announcement, parse_mode="HTML")
    finally:
        _active_game_code_creations.discard(admin_key)


@router.callback_query(F.data == "adm_game_codes_cancel")
async def admin_game_codes_cancel_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(callback.message, "تم إلغاء إنشاء الأكواد.", reply_markup=get_admin_dashboard_keyboard(), parse_mode="HTML")
    await safe_answer_callback(callback)


def _admin_game_code_batch_keyboard(batches):
    rows = []
    for batch in batches:
        batch_id = int(batch['id'])
        label = f"دفعة #{batch_id} · {batch['used_code_count']}/{batch['code_count']} أكواد · {batch['redeemed_count']} استخدام"
        rows.append([premium_button(text=label[:60], callback_data=f"adm_game_codes_batch_{batch_id}_0")])
    rows.append([premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "adm_game_codes_status")
async def admin_game_codes_status_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    batches = await asyncio.to_thread(repo.get_admin_game_code_batches, 20)
    if not batches:
        await safe_edit_text(
            callback.message,
            "📊 <b>حالة الأكواد</b>\n\nما في دفعات أكواد منشأة لحد الآن.",
            reply_markup=_admin_game_code_batch_keyboard([]), parse_mode="HTML",
        )
    else:
        await safe_edit_text(
            callback.message,
            "📊 <b>حالة دفعات الأكواد</b>\n\nاختر دفعة لعرض عدد الأكواد المستخدمة والاستخدامات المتبقية لكل كود:",
            reply_markup=_admin_game_code_batch_keyboard(batches), parse_mode="HTML",
        )
    await safe_answer_callback(callback)


async def _show_admin_game_code_batch(callback: CallbackQuery, batch_id: int, page: int):
    batch = await asyncio.to_thread(repo.get_admin_game_code_batch, batch_id)
    if not batch:
        await safe_answer_callback(callback, "لم يتم العثور على دفعة الأكواد.", show_alert=True)
        return
    codes = await asyncio.to_thread(repo.get_admin_game_code_batch_codes, batch_id)
    page_size = 12
    page_count = max(1, (len(codes) + page_size - 1) // page_size)
    page = max(0, min(page, page_count - 1))
    displayed = codes[page * page_size:(page + 1) * page_size]
    lines = [
        f"📦 <b>دفعة الأكواد #{batch_id}</b>",
        f"🪙 قيمة الاستخدام: <code>{int(batch['reward_amount']):,} ل.س جديدة</code>",
        f"🎟️ أكواد مستخدمة: <code>{batch['used_code_count']}/{batch['code_count']}</code>",
        f"🧹 أكواد غير مستخدمة: <code>{batch['unused_code_count']}</code>",
        f"👥 إجمالي المستفيدين/الاستخدامات: <code>{batch['redeemed_count']}</code>",
        f"🔁 استخدامات متبقية: <code>{batch['remaining_uses']}</code>",
        f"📌 الحالة: <code>{html.escape(str(batch['status']))}</code>",
        f"\n<b>تفاصيل الأكواد — صفحة {page + 1}/{page_count}:</b>",
    ]
    for item in displayed:
        lines.append(
            f"• <code>{html.escape(str(item['code']))}</code> — "
            f"<b>{int(item['redemptions_count'])}/{int(item['max_redemptions'])}</b> استخدام"
        )
    rows = []
    nav = []
    if page > 0:
        nav.append(premium_button(text="⬅️ السابق", callback_data=f"adm_game_codes_batch_{batch_id}_{page - 1}"))
    if page + 1 < page_count:
        nav.append(premium_button(text="التالي ➡️", callback_data=f"adm_game_codes_batch_{batch_id}_{page + 1}"))
    if nav:
        rows.append(nav)
    unused_count = int(batch.get('unused_code_count') or 0)
    if unused_count:
        rows.append([premium_button(
            text=f"🧹 حذف الأكواد غير المستخدمة ({unused_count})",
            callback_data=f"adm_game_codes_delete_unused_{batch_id}",
        )])
    rows.append([premium_button(
        text="🗑️ حذف الدفعة كاملة",
        callback_data=f"adm_game_codes_delete_batch_{batch_id}",
    )])
    rows.append([premium_button(text="↩️ كل الدفعات", callback_data="adm_game_codes_status")])
    await safe_edit_text(callback.message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.regexp(r"^adm_game_codes_batch_\d+_\d+$"))
async def admin_game_codes_batch_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    _, _, _, _, batch_id, page = callback.data.split("_")
    await _show_admin_game_code_batch(callback, int(batch_id), int(page))


@router.callback_query(F.data.regexp(r"^adm_game_codes_delete_unused_\d+$"))
async def admin_game_codes_delete_unused_request(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    batch_id = int(callback.data.rsplit("_", 1)[1])
    batch = await asyncio.to_thread(repo.get_admin_game_code_batch, batch_id)
    if not batch:
        await safe_answer_callback(callback, "لم يتم العثور على دفعة الأكواد.", show_alert=True)
        return
    unused_count = int(batch.get('unused_code_count') or 0)
    if unused_count == 0:
        await safe_answer_callback(callback, "ما في أكواد غير مستخدمة بهالدفعة.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text=f"تأكيد حذف {unused_count} كود", callback_data=f"adm_game_codes_confirm_unused_{batch_id}")],
        [premium_button(text="إلغاء والرجوع للدفعة", callback_data=f"adm_game_codes_batch_{batch_id}_0")],
    ])
    await safe_edit_text(
        callback.message,
        f"⚠️ <b>تأكيد حذف الأكواد غير المستخدمة</b>\n\nسيتم حذف <b>{unused_count}</b> كود لم يُستخدم من الدفعة #{batch_id}. الأكواد المستخدمة وسجلها سيبقون كما هم.",
        reply_markup=keyboard, parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.regexp(r"^adm_game_codes_confirm_unused_\d+$"))
async def admin_game_codes_delete_unused_confirm(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    batch_id = int(callback.data.rsplit("_", 1)[1])
    result = await asyncio.to_thread(repo.delete_admin_game_code_batch_unused, batch_id)
    if not result.get('ok'):
        await safe_answer_callback(callback, "تعذر حذف الأكواد؛ قد تكون الدفعة حُذفت مسبقاً.", show_alert=True)
        return
    remaining = int(result.get('remaining_count') or 0)
    rows = []
    if remaining:
        rows.append([premium_button(text="📦 عرض الأكواد المتبقية", callback_data=f"adm_game_codes_batch_{batch_id}_0")])
    rows.append([premium_button(text="📊 كل الدفعات", callback_data="adm_game_codes_status")])
    await safe_edit_text(
        callback.message,
        f"✅ تم حذف <b>{result['deleted_count']}</b> كود غير مستخدم من الدفعة #{batch_id}.\nالأكواد المتبقية: <b>{remaining}</b>.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.regexp(r"^adm_game_codes_delete_batch_\d+$"))
async def admin_game_codes_delete_batch_request(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    batch_id = int(callback.data.rsplit("_", 1)[1])
    batch = await asyncio.to_thread(repo.get_admin_game_code_batch, batch_id)
    if not batch:
        await safe_answer_callback(callback, "لم يتم العثور على دفعة الأكواد.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="تأكيد الحذف النهائي", callback_data=f"adm_game_codes_confirm_batch_{batch_id}")],
        [premium_button(text="إلغاء والرجوع للدفعة", callback_data=f"adm_game_codes_batch_{batch_id}_0")],
    ])
    await safe_edit_text(
        callback.message,
        f"🚨 <b>تأكيد حذف الدفعة #{batch_id} بالكامل</b>\n\nسيتم حذف جميع أكوادها نهائياً، ومعها سجلات استرداد هذه الأكواد. <b>أي رصيد سبق منحه للمستخدمين لن يُسحب أو يُلغى.</b> لا يمكن التراجع عن الحذف.",
        reply_markup=keyboard, parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.regexp(r"^adm_game_codes_confirm_batch_\d+$"))
async def admin_game_codes_delete_batch_confirm(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    batch_id = int(callback.data.rsplit("_", 1)[1])
    result = await asyncio.to_thread(repo.delete_admin_game_code_batch, batch_id)
    if not result.get('ok'):
        await safe_answer_callback(callback, "تعذر حذف الدفعة؛ قد تكون حُذفت مسبقاً.", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        f"✅ تم حذف الدفعة #{batch_id} بالكامل ({result['deleted_count']} كود). الأكواد لم تعد قابلة للاسترداد، وأي أرصدة سبق منحها بقيت كما هي.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="📊 حالة الأكواد", callback_data="adm_game_codes_status")],
            [premium_button(text="🏡 لوحة التحكم", callback_data="caesar_control_panel")],
        ]), parse_mode="HTML",
    )
    await safe_answer_callback(callback)


# ================================================================
# 📣 إرسال الرسائل للمستخدمين من أزرار الأدمن
# ================================================================

_BROADCAST_AUDIENCES = {
    'all': 'كل المستخدمين',
    'accepted_terms': 'المستخدمون الذين وافقوا على الشروط',
    'ichancy': 'المستخدمون الذين لديهم حساب iChancy',
    'balance': 'المستخدمون الذين لديهم رصيد',
}


def _broadcast_audience_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text=label, callback_data=f"adm_bc_audience_{key}")]
        for key, label in _BROADCAST_AUDIENCES.items()
    ] + [[premium_button(text="↩️ إلغاء", callback_data="adm_bc_cancel")]])


def _broadcast_review_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🧑‍🤝‍🧑 عدد المستلمين", callback_data="adm_bc_count"),
         premium_button(text="🧪 إرسال تجربة لنفسي", callback_data="adm_bc_test")],
        [premium_button(text="🛫 تأكيد الإرسال", callback_data="adm_bc_send")],
        [premium_button(text="✏️ تعديل الرسالة", callback_data="adm_broadcast"),
         premium_button(text="⛔ إلغاء", callback_data="adm_bc_cancel")],
    ])


async def _copy_broadcast(bot, chat_id, data):
    await bot.copy_message(chat_id=chat_id, from_chat_id=data['broadcast_chat'],
                           message_id=data['broadcast_msg'])


async def _send_admin_broadcast(bot, data, admin_id):
    audience = data['broadcast_audience']
    message_type = 'announcement'
    title = data['broadcast_title']
    message = data['broadcast_message_html']
    targets = await asyncio.to_thread(repo.get_broadcast_targets, audience=audience, limit=20000)
    broadcast_id = await asyncio.to_thread(
        repo.create_broadcast, title, message, audience, message_type,
        created_by=admin_id, total_targets=len(targets)
    )
    if broadcast_id:
        await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'sending', started=True)
    sent = failed = 0
    last_error = None
    for telegram_id in targets:
        try:
            await _copy_broadcast(bot, telegram_id, data)
            sent += 1
        except Exception as exc:
            failed += 1
            last_error = str(exc)[:300]
        if (sent + failed) % 25 == 0 and broadcast_id:
            await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'sending', sent_count=sent, failed_count=failed, last_error=last_error)
        await asyncio.sleep(0.18)
    if broadcast_id:
        await asyncio.to_thread(repo.update_broadcast_status, broadcast_id, 'finished', sent_count=sent, failed_count=failed, last_error=last_error, finished=True)
    return len(targets), sent, failed


@router.callback_query(F.data == "adm_broadcast")
async def admin_broadcast_start_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await state.set_state(AdminStates.broadcast_message)
    await safe_edit_text(
        callback.message,
        "📣 <b>إرسال رسالة للمستخدمين</b>\n\n"
        "أرسل نصاً أو صورة مع تعليق أو بدونه. ضَع العنوان والتنسيق والإيموجي المميزة ضمن الرسالة نفسها.\n"
        "ستظهر معاينة قبل اختيار الجمهور وتأكيد الإرسال.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="⛔ إلغاء", callback_data="adm_bc_cancel")]
        ]),
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_bc_cancel")
async def admin_broadcast_cancel(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await caesar_control_panel(callback)


@router.message(AdminStates.broadcast_message)
async def admin_broadcast_message_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    if message.media_group_id or not (message.text or message.photo):
        await message.answer("أرسل رسالة نصية أو صورة واحدة فقط.")
        return
    try:
        preview = await message.bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    except Exception as exc:
        logger.warning("Broadcast preview failed: %s", exc)
        await message.answer("تعذّرت معاينة الرسالة. أعد إرسالها.")
        return
    raw = (message.text or message.caption or '').strip()
    await state.update_data(
        broadcast_chat=message.chat.id, broadcast_msg=preview.message_id,
        broadcast_title=raw.splitlines()[0][:200] if raw else 'صورة',
        broadcast_message_html=message.html_text or 'صورة',
    )
    await state.set_state(None)
    controls = await message.answer("👆 هذه معاينة الرسالة. اختر الجمهور:", reply_markup=_broadcast_audience_keyboard())
    await state.update_data(broadcast_controls=controls.message_id)


@router.callback_query(F.data.startswith("adm_bc_audience_"))
async def admin_broadcast_audience_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    audience = callback.data.replace('adm_bc_audience_', '', 1)
    if audience not in _BROADCAST_AUDIENCES:
        await safe_answer_callback(callback, 'جمهور غير صالح.', show_alert=True)
        return
    if (await state.get_data()).get('broadcast_controls') != callback.message.message_id:
        await safe_answer_callback(callback, 'أنشئ الرسالة أولاً.', show_alert=True)
        return
    await state.update_data(broadcast_audience=audience)
    await safe_edit_text(callback.message, f"👥 الجمهور: {_BROADCAST_AUDIENCES[audience]}\n\nتأكيد إرسال الرسالة المعروضة أعلاه؟",
                         reply_markup=_broadcast_review_keyboard())
    await safe_answer_callback(callback)


@router.callback_query(F.data.in_({"adm_bc_count", "adm_bc_test", "adm_bc_send"}))
async def admin_broadcast_action_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    data = await state.get_data()
    if data.get('broadcast_controls') != callback.message.message_id or not data.get('broadcast_audience'):
        await safe_answer_callback(callback, 'أنشئ الرسالة واختر الجمهور أولاً.', show_alert=True)
        return
    action = callback.data.replace('adm_bc_', '')
    audience = data['broadcast_audience']
    if action == 'count':
        targets = await asyncio.to_thread(repo.get_broadcast_targets, audience=audience, limit=20000)
        await safe_answer_callback(callback, f"عدد المستلمين: {len(targets):,}", show_alert=True)
        return
    if action == 'test':
        try:
            await _copy_broadcast(callback.bot, callback.from_user.id, data)
            await safe_answer_callback(callback, '✔️ وصلت رسالة التجربة إلى محادثتك.', show_alert=True)
        except Exception as exc:
            logger.warning('Admin broadcast test failed: %s', exc)
            await safe_answer_callback(callback, '⛔ فشل إرسال التجربة.', show_alert=True)
        return
    await safe_edit_text(callback.message, "🛫 <b>جارٍ إرسال الرسالة</b>\n\n"
                         "سيتم الإرسال تدريجياً للمستخدمين. يرجى الانتظار حتى يظهر التقرير النهائي.", parse_mode="HTML")
    total, sent, failed = await _send_admin_broadcast(callback.bot, data, callback.from_user.id)
    await state.clear()
    await safe_edit_text(callback.message,
        f"✔️ <b>اكتمل إرسال الرسالة</b>\n\n"
        f"📊 <b>تقرير الإرسال</b>\n"
        f"• المستهدفون: <code>{total:,}</code>\n"
        f"• تم الإرسال: <code>{sent:,}</code>\n"
        f"• تعذّر الإرسال: <code>{failed:,}</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text='🏡 لوحة التحكم', callback_data='caesar_control_panel')]]), parse_mode="HTML")
    await safe_answer_callback(callback)


# ================================================================
# 🌟 إدارة المستخدمين (بحث + تعديل رصيد)
# ================================================================

@router.callback_query(F.data == "adm_users_menu")
async def adm_users_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    stats = await asyncio.to_thread(repo.get_user_management_stats)
    await safe_edit_text(
        callback.message,
        f"🔍 <b>إدارة المستخدمين</b>\n\n"
        f"🧑‍🤝‍🧑 <b>إجمالي المسجّلين:</b> <code>{stats['total_users']:,}</code>\n"
        f"🆕 <b>مستخدمون جدد اليوم:</b> <code>{stats['new_users_today']:,}</code>\n"
        f"🟢 <b>المستخدمون النشطون:</b> <code>{stats['active_users']:,}</code>\n"
        f"⚪ <b>المستخدمون الخاملون:</b> <code>{stats['inactive_users']:,}</code>\n"
        f"🎮 <b>لديهم حساب iChancy:</b> <code>{stats['ichancy_users']:,}</code>\n"
        f"➖ <b>بدون حساب iChancy:</b> <code>{stats['non_ichancy_users']:,}</code>\n\n"
        f"<i>النشاط محسوب حسب وجود حركة خلال آخر 7 أيام.</i>\n\n"
        f"أرسل الآن <b>معرّف Telegram</b> أو <b>اسم المستخدم</b> للبحث عنه:",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.searching_user)
    await safe_answer_callback(callback)


@router.message(AdminStates.searching_user)
async def process_user_search(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    query = (message.text or '').strip()
    if not query:
        await message.answer("⚠️ <b>قيمة البحث مطلوبة</b>\n\nأدخل معرّف Telegram أو اسم المستخدم.")
        return

    users = await asyncio.to_thread(repo.search_user, query)
    if not users:
        await message.answer(
            f"⛔ لم يتم العثور على مستخدم يطابق: <code>{html.escape(query)}</code>\n\nحاول مرة أخرى أو اضغط /admin للعودة.",
            parse_mode="HTML"
        )
        return

    text = f"🔍 <b>نتائج البحث ({len(users)}):</b>\n\n"
    keyboard_rows = []
    for u in users:
        tid = str(u['telegram_id'])
        uname = str(u.get('telegram_username') or 'بدون معرف')
        bal = int(u.get('bot_balance') or 0)
        status = '⛔ محظور' if u.get('is_banned') else '✔️ نشط'
        text += (
            f"🧑‍💼 <code>{html.escape(tid)}</code> | {html.escape(uname)}\n"
            f"   🔷 <code>{bal:,} SYP</code> | 🕹️ <code>{html.escape(str(u.get('ichancy_username') or '—'))}</code> | {status}\n\n"
        )
        keyboard_rows.append([premium_button(
            text=f"👤 فتح ملف {uname[:18]}",
            callback_data=f"admuser_view_{tid}"
        )])

    keyboard_rows.append([premium_button(text="↩️ رجوع", callback_data="adm_users_menu")])
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows), parse_mode="HTML")


def _user_has_ichancy_account(user):
    return bool(user) and any(
        str(user.get(field) or "").strip()
        for field in ("ichancy_username", "ichancy_password", "ichancy_email", "player_id")
    )


def _admin_user_keyboard(user):
    tid = str(user.get('telegram_id'))
    banned = bool(user.get('is_banned'))
    keyboard = [
        [premium_button(text="➕ إضافة رصيد", callback_data=f"admuser_add_{tid}"), premium_button(text="➖ حذف رصيد", callback_data=f"admuser_remove_{tid}")],
        [premium_button(text="📨 إرسال رسالة", callback_data=f"admuser_msg_{tid}"), premium_button(text="🧾 سجل العمليات", callback_data=f"admuser_history_{tid}")],
        [premium_button(text="⛔ حظر المستخدم" if not banned else "✅ فك الحظر", callback_data=f"admuser_{'ban' if not banned else 'unban'}_{tid}"), premium_button(text="🔄 تحديث الملف", callback_data=f"admuser_view_{tid}")],
        [premium_button(text="🔍 بحث عن مستخدم آخر", callback_data="adm_users_menu"), premium_button(text="🏡 لوحة التحكم", callback_data="caesar_control_panel")],
    ]
    if _user_has_ichancy_account(user):
        keyboard.insert(-1, [premium_button(text="🗑️ حذف حساب iChancy", callback_data=f"admuser_ichancy_delete_preview_{tid}")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def _admin_user_profile_text(user):
    status = '⛔ محظور' if user.get('is_banned') else '✔️ نشط'
    phone = html.escape(str(user.get('phone_number') or 'غير مشارك'))
    phone_verified_at = user.get('phone_verified_at')
    if hasattr(phone_verified_at, 'strftime'):
        phone_verified_at = phone_verified_at.strftime('%Y-%m-%d %H:%M')
    phone_verified_at = html.escape(str(phone_verified_at or '—'))
    return (
        f"🧑‍💼 <b>ملف المستخدم</b> — {status}\n\n"
        f"🔖 <b>Telegram ID:</b> <code>{html.escape(str(user.get('telegram_id')))}</code>\n"
        f"🏷️ <b>Username:</b> <code>{html.escape(str(user.get('telegram_username') or 'بدون معرف'))}</code>\n"
        f"🕹️ <b>حساب iChancy:</b> <code>{html.escape(str(user.get('ichancy_username') or 'غير مرتبط'))}</code>\n"
        f"🗝️ <b>Player ID:</b> <code>{html.escape(str(user.get('player_id') or 'غير متوفر'))}</code>\n"
        f"📱 <b>رقم الهاتف:</b> <code>{phone}</code>\n"
        f"🕒 <b>وقت التحقق:</b> <code>{phone_verified_at}</code>\n"
        f"🔷 <b>رصيد البوت:</b> <code>{int(user.get('bot_balance') or 0):,} SYP</code>\n"
        f"🕹️ <b>رصيد اللعبة:</b> <code>{int(user.get('game_balance') or 0):,} ل.س جديدة</code>\n"
        f"📃 <b>الشروط:</b> {'نعم ✔️' if user.get('terms_accepted') else 'لا ⛔'}\n"
        f"📅 <b>تاريخ التسجيل:</b> <code>{html.escape(str(user.get('created_at') or '—'))}</code>"
    )


@router.callback_query(F.data.startswith("admuser_view_"))
async def admin_user_view_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    tid = callback.data.replace("admuser_view_", "", 1)
    user = await asyncio.to_thread(repo.get_user, tid)
    if not user:
        await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
        return
    await state.clear()
    await safe_edit_text(callback.message, _admin_user_profile_text(user), reply_markup=_admin_user_keyboard(user))
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("admuser_ichancy_delete_preview_"))
async def admin_user_ichancy_delete_preview(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tid = callback.data.replace("admuser_ichancy_delete_preview_", "", 1)
    user = await asyncio.to_thread(repo.get_user, tid)
    if not user:
        await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
        return
    if not _user_has_ichancy_account(user):
        await safe_answer_callback(callback, "ℹ️ ما عاد في بيانات iChancy مرتبطة بهالمستخدم.", show_alert=True)
        await safe_edit_text(callback.message, _admin_user_profile_text(user), reply_markup=_admin_user_keyboard(user))
        return

    await safe_edit_text(
        callback.message,
        "⚠️ <b>تأكيد حذف حساب iChancy لهذا المستخدم</b>\n\n"
        f"المستخدم: <code>{html.escape(str(user.get('telegram_username') or tid))}</code>\n"
        f"Telegram ID: <code>{html.escape(tid)}</code>\n\n"
        "سيتم مسح بيانات ربط iChancy وبيانات تسجيل الدخول من قاعدة البوت لهذا المستخدم فقط. "
        "سيبقى حسابه على تيليغرام وأرصدته وسجلاته كما هي، ولن يُحذف الحساب الخارجي من منصة iChancy. "
        "بعدها يستطيع إنشاء حساب جديد من البوت. هل تريد المتابعة؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="✅ تأكيد حذف حساب iChancy", callback_data=f"admuser_ichancy_delete_confirm_{tid}")],
            [premium_button(text="↩️ إلغاء والعودة للملف", callback_data=f"admuser_view_{tid}")],
        ]),
        parse_mode="HTML",
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("admuser_ichancy_delete_confirm_"))
async def admin_user_ichancy_delete_confirm(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tid = callback.data.replace("admuser_ichancy_delete_confirm_", "", 1)
    if _ICHANCY_ACCOUNTS_DELETE_LOCK.locked():
        await safe_answer_callback(callback, "⏳ يوجد حذف حسابات iChancy جارٍ حالياً.", show_alert=True)
        return

    async with _ICHANCY_ACCOUNTS_DELETE_LOCK:
        user = await asyncio.to_thread(repo.get_user, tid)
        if not user:
            await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
            return
        if not _user_has_ichancy_account(user):
            await safe_edit_text(callback.message, _admin_user_profile_text(user), reply_markup=_admin_user_keyboard(user))
            await safe_answer_callback(callback, "ℹ️ ما عاد في بيانات iChancy لحذفها.", show_alert=True)
            return

        try:
            deleted = await asyncio.to_thread(repo.clear_ichancy_account_user_ids, [tid])
        except Exception:
            logger.exception("Could not clear iChancy account link for user %s", tid)
            await safe_answer_callback(callback, "⛔ تعذر حذف بيانات الحساب؛ لم يكتمل التغيير.", show_alert=True)
            return

        refreshed_user = await asyncio.to_thread(repo.get_user, tid)
        if not refreshed_user:
            await safe_answer_callback(callback, "⚠️ لم يعد ملف المستخدم متاحاً.", show_alert=True)
            return
        if not deleted:
            await safe_edit_text(callback.message, _admin_user_profile_text(refreshed_user), reply_markup=_admin_user_keyboard(refreshed_user))
            await safe_answer_callback(callback, "ℹ️ لم تكن هناك بيانات iChancy مرتبطة لحذفها.", show_alert=True)
            return

        await safe_edit_text(
            callback.message,
            "✅ <b>تم حذف بيانات ربط iChancy لهذا المستخدم فقط.</b>\n\n"
            + _admin_user_profile_text(refreshed_user),
            reply_markup=_admin_user_keyboard(refreshed_user),
            parse_mode="HTML",
        )
        await safe_answer_callback(callback, "تم حذف بيانات iChancy لهذا المستخدم فقط.")


@router.callback_query(F.data.startswith("admuser_history_"))
async def admin_user_history_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    tid = callback.data.replace("admuser_history_", "", 1)
    user = await asyncio.to_thread(repo.get_user, tid)
    if not user:
        await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
        return
    history = await asyncio.to_thread(repo.get_user_transactions_history, tid, 50)
    lines = [f"🧾 <b>سجل عمليات المستخدم</b>\n👤 <code>{html.escape(str(user.get('telegram_username') or tid))}</code>\n"]
    for tx in history:
        lines.append(f"• <b>#{tx.get('id')}</b> {html.escape(str(tx.get('type') or 'عملية'))} | {html.escape(str(tx.get('status') or '—'))} | <code>{float(tx.get('amount') or 0):g}</code> | {html.escape(str(tx.get('created_at') or '—'))}")
    if not history:
        lines.append("لا يوجد سجل عمليات.")
    await safe_edit_text(callback.message, '\n'.join(lines), reply_markup=_admin_user_keyboard(user))
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("admuser_ban_") | F.data.startswith("admuser_unban_"))
async def admin_user_ban_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    parts = callback.data.split('_', 2)
    action, tid = parts[1], parts[2]
    banned = action == 'ban'
    if not await asyncio.to_thread(repo.set_user_banned, tid, banned):
        await safe_answer_callback(callback, "المستخدم غير موجود.", show_alert=True)
        return
    invalidate_user_status_cache(tid)
    try:
        await callback.bot.send_message(chat_id=tid, text=('⛔ <b>تم حظر حسابك</b>\n\nلا يمكنك استخدام البوت حالياً.' if banned else '✅ <b>تم فك الحظر عن حسابك</b>\n\nيمكنك استخدام البوت مجدداً.'), parse_mode="HTML")
    except Exception:
        pass
    user = await asyncio.to_thread(repo.get_user, tid)
    await safe_edit_text(callback.message, _admin_user_profile_text(user), reply_markup=_admin_user_keyboard(user))
    await safe_answer_callback(callback, 'تم الحظر' if banned else 'تم فك الحظر')


@router.callback_query(F.data.startswith("admuser_add_") | F.data.startswith("admuser_remove_"))
async def admin_user_amount_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    action, tid = callback.data.split('_', 2)[1:]
    user = await asyncio.to_thread(repo.get_user, tid)
    if not user:
        await safe_answer_callback(callback, "المستخدم غير موجود.", show_alert=True)
        return
    await state.update_data(target_user_id=tid, user_balance_action=action)
    await safe_edit_text(callback.message, f"{'➕ إضافة' if action == 'add' else '➖ حذف'} رصيد\n\nالمستخدم: <code>{html.escape(tid)}</code>\nالرصيد الحالي: <code>{int(user.get('bot_balance') or 0):,} SYP</code>\n\nأرسل المبلغ رقمياً بالليرة السورية:", parse_mode='HTML')
    await state.set_state(AdminStates.user_amount)
    await safe_answer_callback(callback)


@router.message(AdminStates.user_amount)
async def admin_user_amount_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    tid, action = data.get('target_user_id'), data.get('user_balance_action')
    try:
        amount = int((message.text or '').strip().replace(',', '').replace('+', ''))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ <b>المبلغ غير صالح</b>\n\nأدخل مبلغاً صحيحاً موجباً ثم أعد المحاولة.", parse_mode="HTML")
        return
    delta = amount if action == 'add' else -amount
    result = await asyncio.to_thread(repo.admin_adjust_user_balance, tid, delta, message.from_user.id)
    if not result:
        await message.answer("⛔ <b>تعذّر تعديل الرصيد</b>\n\nتحقق من وجود المستخدم وأن الخصم لا يتجاوز رصيده.", parse_mode="HTML")
        return
    user = await asyncio.to_thread(repo.get_user, tid)
    try:
        await message.bot.send_message(chat_id=tid, text=f"🔷 <b>تحديث رصيدك</b>\n\n"
        f"• {'أُضيف' if delta > 0 else 'خُصم'}: <code>{amount:,} SYP</code>\n"
        f"• الرصيد الحالي: <code>{int(user.get('bot_balance') or 0):,} ل.س</code>", parse_mode="HTML")
    except Exception:
        pass
    await message.answer(
        f"✔️ <b>تم {'إضافة' if delta > 0 else 'حذف'} الرصيد وتسجيل العملية</b>\n\n"
        f"🪙 المبلغ: <code>{amount:,} SYP</code>\n"
        f"🔷 الرصيد الجديد: <code>{int(user.get('bot_balance') or 0):,} SYP</code>",
        reply_markup=_admin_user_keyboard(user), parse_mode='HTML')
    await state.clear()


@router.callback_query(F.data.startswith("admuser_msg_"))
async def admin_user_message_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    tid = callback.data.replace('admuser_msg_', '', 1)
    if not await asyncio.to_thread(repo.get_user, tid):
        await safe_answer_callback(callback, 'المستخدم غير موجود.', show_alert=True)
        return
    await state.update_data(target_user_id=tid)
    await safe_edit_text(callback.message, f"📨 <b>إرسال رسالة للمستخدم</b>\n\nاكتب الرسالة التي تريد توجيهها إلى <code>{html.escape(tid)}</code>:", parse_mode='HTML')
    await state.set_state(AdminStates.user_message)
    await safe_answer_callback(callback)


@router.message(AdminStates.user_message)
async def admin_user_message_message(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    tid, text = data.get('target_user_id'), (message.text or '').strip()
    if not text or len(text) > 3500:
        await message.answer("⚠️ <b>الرسالة غير صالحة</b>\n\nلا يمكن أن تكون فارغة أو أطول من الحد المسموح.", parse_mode="HTML")
        return
    try:
        await message.bot.send_message(chat_id=tid, text=f'📨 <b>رسالة من الإدارة</b>\n\n{html.escape(text)}', parse_mode="HTML")
    except Exception:
        await message.answer("⛔ <b>تعذّر إرسال الرسالة</b>\n\nربما حظر المستخدم البوت؛ تحقق ثم أعد المحاولة.", parse_mode="HTML")
        await state.clear()
        return
    user = await asyncio.to_thread(repo.get_user, tid)
    await message.answer("✅ <b>تم إرسال الرسالة للمستخدم</b>\n\nيمكنك متابعة المحادثة أو العودة إلى ملفه.", reply_markup=_admin_user_keyboard(user), parse_mode="HTML")
    await state.clear()


@router.callback_query(F.data.startswith("setbal_"))
async def set_balance_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    telegram_id = callback.data.replace("setbal_", "")
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await safe_answer_callback(callback, "🔎 ما لقينا هالمستخدم.", show_alert=True)
        return
    await state.update_data(target_user_id=telegram_id)
    await safe_edit_text(
        callback.message,
        f"🖋️ <b>تعديل رصيد المستخدم</b>\n\n"
        f"🧑‍💼 المستخدم: <code>{html.escape(str(telegram_id))}</code> — {html.escape(str(user.get('telegram_username') or 'بدون اسم'))}\n"
        f"🔷 الرصيد الحالي: <code>{int(user.get('bot_balance', 0)):,} SYP</code>\n\n"
        "أرسل الرصيد الجديد بالليرة السورية.\n"
        "• مثال: <code>50000</code> لتعيين رصيد محدد.\n"
        "• مثال: <code>-3000</code> لخصم مبلغ نسبي.",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.setting_balance)
    await safe_answer_callback(callback)


@router.message(AdminStates.setting_balance)
async def process_set_balance(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    data = await state.get_data()
    telegram_id = data.get('target_user_id')
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await message.answer("🚧 <b>المستخدم غير موجود</b>\n\nتعذّر العثور عليه؛ أعد البحث ثم حاول مجدداً.")
        await state.clear()
        return

    raw = (message.text or '').strip().replace(',', '').replace('+', '')
    try:
        delta_mode = message.text.strip().startswith('-')
        value = int(raw.replace('-', ''))
        if value < 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ <b>القيمة غير صحيحة</b>\n\nأدخل رقماً صحيحاً ثم أعد المحاولة.")
        return

    old_balance = int(user.get('bot_balance', 0))
    if delta_mode:
        new_balance = old_balance - value
        action = f"خصم {value:,}"
    else:
        new_balance = value
        action = f"تعيين إلى {value:,}"

    if new_balance < 0:
        await message.answer(f"⛔ <b>الرصيد الناتج غير مسموح</b>\n\nالقيمة بعد التعديل: <code>{new_balance:,}</code>\nلا يمكن أن يصبح الرصيد سالباً.", parse_mode="HTML")
        return

    await asyncio.to_thread(repo.set_user_balance, telegram_id, new_balance)
    await message.answer(
        f"✔️ <b>تم تحديث الرصيد بنجاح!</b>\n\n"
        f"🧑‍💼 <code>{telegram_id}</code>\n"
        f"🖋️ <b>العملية:</b> {action} SYP\n"
        f"🔷 <b>الرصيد القديم:</b> <code>{old_balance:,} SYP</code>\n"
        f"🔷 <b>الرصيد الجديد:</b> <code>{new_balance:,} SYP</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🔍 بحث عن مستخدم آخر", callback_data="adm_users_menu")],
            [premium_button(text="🏡 لوحة التحكم", callback_data="caesar_control_panel")]
        ]),
        parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data == "adm_close_panel")
async def adm_close_panel_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_edit_text(callback.message, "🔐 <b>تم إغلاق لوحة التحكم</b>\n\nيمكنك فتحها مجدداً باستخدام /admin.")
    await safe_answer_callback(callback)


# ================================================================
# ✨ مسابقات Jude Robert - أزرار القبول/الرفض من القناة
# ================================================================

def get_contest_rejection_reason_keyboard(entry_id: int):
    """قائمة أسباب رفض المشاركة في المسابقة."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="📷 صورة غير واضحة", callback_data=f"contest_reject_reason|receipt_unclear|{entry_id}"),
            premium_button(text="🧷 الرابط غير صحيح", callback_data=f"contest_reject_reason|wrong_link|{entry_id}")
        ],
        [
            premium_button(text="⛔ مشاركة مكررة", callback_data=f"contest_reject_reason|duplicate|{entry_id}"),
            premium_button(text="🖋️ محتوى غير مرتبط", callback_data=f"contest_reject_reason|irrelevant|{entry_id}")
        ],
        [premium_button(text="✍️ سبب مخصص (من المحادثة)", callback_data=f"contest_reject_reason|custom|{entry_id}")],
        [premium_button(text="↩️ إلغاء", callback_data="caesar_control_panel")]
    ])

def map_contest_rejection_reason(reason_code: str) -> str:
    """تحويل كود السبب إلى نص عربي."""
    return {
        'receipt_unclear': 'الصورة/الإثبات غير واضح.',
        'wrong_link': 'الرابط غير صحيح أو غير موجود.',
        'duplicate': 'مشاركة مكررة.',
        'irrelevant': 'المحتوى غير مرتبط بالمسابقة.',
    }.get(reason_code, 'تم رفض المشاركة.')


@router.callback_query(F.data.startswith("approve_contest_"))
async def approve_contest_callback(callback: CallbackQuery):
    """قبول مشاركة المسابقة من القناة."""
    if not await ensure_admin_callback(callback):
        return

    entry_id = int(callback.data.split("_")[-1])
    result = await asyncio.to_thread(repo.approve_contest_entry, entry_id, reviewed_by=callback.from_user.id)

    if not result.get('ok'):
        reason = result.get('reason', 'unknown')
        reasons = {
            'entry_not_found': 'المشاركة غير موجودة.',
            'already_reviewed': 'تمت مراجعة هذه المشاركة مسبقاً.',
            'contest_not_found': 'المسابقة غير موجودة.',
            'winners_limit_reached': 'تم الوصول للحد الأقصى من الفائزين.',
        }
        await safe_answer_callback(callback, f"⛔ {reasons.get(reason, 'تعذر قبول المشاركة.')}", show_alert=True)
        return

    # الرد على الـ callback فوراً
    await safe_answer_callback(callback, "✔️ تم قبول المشاركة!")

    # تحديث رسالة القناة
    user_telegram_id = result.get('user_telegram_id')
    gift_code = result.get('gift_code')
    reward_amount = result.get('reward_amount')
    contest_id = result.get('contest_id')

    # تحديث نص الرسالة
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'caption', None) or ''
    status_text = "✔️ <b>تم قبول المشاركة</b>"
    if gift_code:
        status_text += f"\n🧧 <b>كود الهدية:</b> <code>{gift_code}</code>"
    elif reward_amount and reward_amount > 0:
        status_text += f"\n🪙 <b>تم إضافة:</b> <code>{reward_amount:,} SYP</code> إلى رصيد المستخدم"

    try:
        if getattr(callback.message, 'photo', None):
            await callback.message.edit_caption(
                caption=f"{original_text}\n\n{status_text}",
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(
                f"{original_text}\n\n{status_text}",
                parse_mode="HTML"
            )
    except Exception as e:
        logger.warning(f"Could not update channel message after contest approval: {e}")

    # إشعار المستخدم بالقبول
    if user_telegram_id:
        contest = await asyncio.to_thread(repo.get_contest, contest_id)
        contest_title = contest.get('title') if contest else 'المسابقة'

        user_text = (
            "━━━━━━━━━━━━━━━━━━━━━━━\n"
            "✔️ <b>تم قبول مشاركتك!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"✨ <b>المسابقة:</b> {contest_title}\n\n"
        )
        if gift_code:
            user_text += (
                f"🧧 <b>كود الجائزة:</b> <code>{gift_code}</code>\n\n"
                "🔆 يمكنك استرداد الكود من زر <b>🎟️ كود هدية</b> في القائمة الرئيسية."
            )
        elif reward_amount and reward_amount > 0:
            user = await asyncio.to_thread(repo.get_user, user_telegram_id)
            new_balance = int(user.get('bot_balance') or 0) if user else 0
            user_text += (
                f"🪙 <b>قيمة الجائزة:</b> <code>{reward_amount:,} SYP</code>\n\n"
                f"🔷 <b>رصيدك الحالي:</b> <code>{new_balance:,} SYP</code>\n\n"
                "✨ تهانينا! تم إضافة الجائزة إلى رصيدك."
            )
        else:
            user_text += "✨ تهانينا! مشاركتك مقبولة ومؤهلة للفوز."

        user_text += "\n\n━━━━━━━━━━━━━━━━━━━━━━━"

        try:
            await callback.bot.send_message(
                chat_id=user_telegram_id,
                text=user_text,
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Failed to notify user {user_telegram_id} about contest approval: {e}")

    # إرسال سجل
    await send_log_message(
        callback.bot,
        f"✔️ <b>تم قبول مشاركة مسابقة</b>\n\n"
        f"📍 المشاركة: <code>#{entry_id}</code>\n"
        f"✨ المسابقة: <code>#{contest_id}</code>\n"
        f"🧑‍💼 المشرف: <code>{callback.from_user.id}</code>"
    )


@router.callback_query(F.data.startswith("reject_contest_"))
async def reject_contest_callback(callback: CallbackQuery, state: FSMContext):
    """رفض مشاركة المسابقة - عرض قائمة الأسباب."""
    if not await ensure_admin_callback(callback):
        return

    entry_id = int(callback.data.split("_")[-1])

    await safe_edit_text(
        callback.message,
        f"⛔ <b>اختر سبب رفض المشاركة</b> <code>#{entry_id}</code>",
        reply_markup=get_contest_rejection_reason_keyboard(entry_id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("contest_reject_reason|"))
async def contest_reject_reason_callback(callback: CallbackQuery, state: FSMContext):
    """معالجة سبب رفض المشاركة."""
    if not await ensure_admin_callback(callback):
        return

    _, reason_code, entry_id_text = callback.data.split("|")
    entry_id = int(entry_id_text)

    if reason_code == 'custom':
        # حفظ الطلب المعلق للمعالجة من المحادثة الخاصة
        # سنستخدم نفس آلية pending_rejection مع نوع مختلف
        await asyncio.to_thread(repo.set_pending_rejection, callback.from_user.id, entry_id, 'contest_entry', callback.message.chat.id, callback.message.message_id)
        await safe_edit_text(
            callback.message,
            f"✍️ <b>طلب رفض مخصص للمشاركة #{entry_id}</b>\n\n"
            "أرسل سبب الرفض في <b>محادثتك الخاصة</b> مع البوت الآن ↘️",
            parse_mode="HTML"
        )
        try:
            await callback.bot.send_message(
                callback.from_user.id,
                f"✍️ <b>سبب رفض مخصص للمشاركة #{entry_id}</b>\n\n"
                "أرسل الآن نص السبب (سيُرسل للمستخدم فوراً):",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="⛔ إلغاء الرفض المخصص", callback_data="adm_cancel_rejection")]]),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Could not DM admin for custom contest rejection: {e}")
        await safe_answer_callback(callback, "أرسل السبب في المحادثة الخاصة 📨")
        return

    reason = map_contest_rejection_reason(reason_code)

    # الرد على الـ callback فوراً
    await safe_answer_callback(callback, "⏳ جارٍ رفض المشاركة...")

    # رفض المشاركة
    await asyncio.to_thread(repo.reject_contest_entry, entry_id, reviewed_by=callback.from_user.id)

    # تحديث رسالة القناة
    original_text = getattr(callback.message, 'html_text', None) or getattr(callback.message, 'caption', None) or ''
    status_text = f"⛔ <b>تم رفض المشاركة</b>\n🖋️ <b>السبب:</b> {reason}"

    try:
        if getattr(callback.message, 'photo', None):
            await callback.message.edit_caption(
                caption=f"{original_text}\n\n{status_text}",
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(
                f"{original_text}\n\n{status_text}",
                parse_mode="HTML"
            )
    except Exception as e:
        logger.warning(f"Could not update channel message after contest rejection: {e}")

    # إشعار المستخدم بالرفض
    # نحتاج للبحث عن entry_id للحصول على user_telegram_id
    # نستخدم query مباشر
    try:
        entry_data = await asyncio.to_thread(DatabaseManager.execute_query_dict, "SELECT * FROM contest_entries WHERE id = %s",
            (entry_id,),
            fetch='one'
        )
        if entry_data:
            user_telegram_id = entry_data.get('user_telegram_id')
            contest_id = entry_data.get('contest_id')
            contest = await asyncio.to_thread(repo.get_contest, contest_id) if contest_id else None
            contest_title = contest.get('title') if contest else 'المسابقة'

            user_text = (
                "━━━━━━━━━━━━━━━━━━━━━━━\n"
                "⛔ <b>تم رفض مشاركتك</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"✨ <b>المسابقة:</b> {html.escape(str(contest_title))}\n"
                f"🖋️ <b>السبب:</b> {html.escape(reason)}\n\n"
                "🔆 يمكنك المحاولة مجدداً بمشاركة صحيحة.\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━━"
            )

            try:
                await callback.bot.send_message(
                    chat_id=user_telegram_id,
                    text=user_text,
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.warning(f"Failed to notify user {user_telegram_id} about contest rejection: {e}")
    except Exception as e:
        logger.warning(f"Could not fetch entry data for notification: {e}")

    # إرسال سجل
    await send_log_message(
        callback.bot,
        f"⛔ <b>تم رفض مشاركة مسابقة</b>\n\n"
        f"📍 المشاركة: <code>#{entry_id}</code>\n"
        f"🖋️ السبب: {html.escape(reason)}\n"
        f"🧑‍💼 المشرف: <code>{callback.from_user.id}</code>"
    )


# ================================================================
# 🌟 (Update 18) قسم لوحة المتصدرين الأسبوعية (Turnover Leaderboard)
# ================================================================

def _lb_status_text():
    """نص لوحة إدارة المتصدرين: الحالة + الجوائز + آخر تحديث/تسوية."""
    feats = repo.get_user_features_settings()
    cfg = repo.get_lb_config()
    enabled = bool(feats.get('leaderboard_enabled', True))
    lb_type = str(feats.get('leaderboard_type') or 'all_time')
    type_label = {'weekly': '🗓️ أسبوعي (دوران مراهنات حقيقي)', 'monthly': '🗓️ شهري', 'all_time': '∞ كلي (رصيد البوت)'}.get(lb_type, lb_type)
    tracked = repo.get_lb_tracked_count()
    last_refresh = repo.get_lb_last_refresh()
    refresh_txt = last_refresh.strftime('%Y-%m-%d %H:%M') if last_refresh else 'لم يتم بعد'
    last_done = cfg['last_settled_week'] or 'لا شيء بعد'
    qualified_hint = f"{cfg['min_weekly_turnover']:,}" if cfg['min_weekly_turnover'] > 0 else "بدون حد"

    return (
        "🏅 <b>إدارة لوحة المتصدرين الأسبوعية</b>\n\n"
        f"🔋 ظهور اللوحة للمستخدمين: <b>{'🔹 مفعّل' if enabled else '🔻 متوقف'}</b>\n"
        f"📈 نوع الترتيب: <b>{type_label}</b>\n"
        f"🧑‍🤝‍🧑 لاعبون متتبَّعون: <code>{tracked}</code>\n"
        f"🕰️ آخر تحديث إحصائيات: <code>{refresh_txt}</code>\n"
        f"🚩 آخر أسبوع مُسوّى: <code>{last_done}</code>\n\n"
        "🧧 <b>الجوائز (SYP):</b>\n"
        f"🏆 الأول: <code>{cfg['prize_1']:,}</code>\n"
        f"🎖️ الثاني: <code>{cfg['prize_2']:,}</code>\n"
        f"🏵️ الثالث: <code>{cfg['prize_3']:,}</code>\n"
        f"🧿 حد التأهل الأسبوعي: <code>{qualified_hint}</code>\n"
        f"🧠 قيد الجوائز تلقائياً: <b>{'🔹 مفعّل' if cfg['auto_credit'] else '🔻 متوقف (أرشفة فقط)'}</b>\n\n"
        "🔆 الترتيب بالوضع الأسبوعي يعتمد على دوران المراهنات الفعلي في iChancy، "
        "وتُسوّى الجوائز آلياً اثنين 00:05 بتوقيت سوريا. التفعيل والنوع يُداران أيضاً "
        "من لوحة الميزات في الـ Mini App."
    )


def _lb_menu_keyboard():
    feats = repo.get_user_features_settings()
    cfg = repo.get_lb_config()
    enabled = bool(feats.get('leaderboard_enabled', True))
    weekly_mode = str(feats.get('leaderboard_type') or 'all_time') == 'weekly'
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(
                text="🔻 إيقاف الظهور" if enabled else "🔹 تفعيل الظهور",
                callback_data="adm_lb_toggle_visible"
            ),
            premium_button(
                text="🔁 إلغاء الوضع الأسبوعي" if weekly_mode else "🗓️ تفعيل الوضع الأسبوعي",
                callback_data="adm_lb_toggle_type"
            ),
        ],
        [
            premium_button(text="🏆 جائزة الأول", callback_data="adm_lb_set_p1"),
            premium_button(text="🎖️ جائزة الثاني", callback_data="adm_lb_set_p2"),
            premium_button(text="🏵️ جائزة الثالث", callback_data="adm_lb_set_p3"),
        ],
        [
            premium_button(text="🧿 حد التأهل", callback_data="adm_lb_set_min"),
            premium_button(
                text="🧠 إيقاف القيد التلقائي" if cfg['auto_credit'] else "🧠 تفعيل القيد التلقائي",
                callback_data="adm_lb_toggle_autocredit"
            ),
        ],
        [
            premium_button(text="🔁 تحديث الإحصائيات الآن", callback_data="adm_lb_refresh_now"),
            premium_button(text="🏅 تسوية الأسبوع الآن", callback_data="adm_lb_settle_now"),
        ],
        [premium_button(text="📃 آخر النتائج", callback_data="adm_lb_history")],
        [premium_button(text="↩️ لوحة التحكم", callback_data="caesar_control_panel")],
    ])


@router.callback_query(F.data == "adm_lb_menu")
async def adm_lb_menu_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    await safe_edit_text(callback.message, _lb_status_text(), reply_markup=_lb_menu_keyboard(), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "adm_lb_toggle_visible")
async def adm_lb_toggle_visible_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    feats = await asyncio.to_thread(repo.get_user_features_settings)
    await asyncio.to_thread(repo.update_user_features_settings, leaderboard_enabled=not bool(feats.get('leaderboard_enabled', True)))
    await safe_answer_callback(callback, "تم تحديث حالة الظهور ✔️")
    await adm_lb_menu_callback(callback, state)


@router.callback_query(F.data == "adm_lb_toggle_type")
async def adm_lb_toggle_type_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    feats = await asyncio.to_thread(repo.get_user_features_settings)
    weekly_mode = str(feats.get('leaderboard_type') or 'all_time') == 'weekly'
    new_type = 'all_time' if weekly_mode else 'weekly'
    await asyncio.to_thread(repo.update_user_features_settings, leaderboard_type=new_type)
    if new_type == 'weekly':
        await safe_answer_callback(callback, "🗓️ الوضع الأسبوعي مفعّل — سيبدأ التتبع عند أول تحديث إحصائيات")
    else:
        await safe_answer_callback(callback, "🔁 عدنا للترتيب الكلي (رصيد البوت)")
    await adm_lb_menu_callback(callback, state)


@router.callback_query(F.data == "adm_lb_toggle_autocredit")
async def adm_lb_toggle_autocredit_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    cfg = await asyncio.to_thread(repo.get_lb_config)
    await asyncio.to_thread(repo.update_lb_settings, auto_credit=not cfg['auto_credit'])
    await safe_answer_callback(callback, "تم تحديث القيد التلقائي 🧠")
    await adm_lb_menu_callback(callback, state)


@router.callback_query(F.data.in_({"adm_lb_set_p1", "adm_lb_set_p2", "adm_lb_set_p3", "adm_lb_set_min"}))
async def adm_lb_prompt_value_callback(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    prompts = {
        "adm_lb_set_p1": ("🏆 جائزة المركز الأول", AdminStates.entering_lb_prize_1),
        "adm_lb_set_p2": ("🎖️ جائزة المركز الثاني", AdminStates.entering_lb_prize_2),
        "adm_lb_set_p3": ("🏵️ جائزة المركز الثالث", AdminStates.entering_lb_prize_3),
        "adm_lb_set_min": ("🧿 الحد الأدنى لنقاط الدوران الأسبوعية للتأهل", AdminStates.entering_lb_min_turnover),
    }
    label, target_state = prompts[callback.data]
    await state.set_state(target_state)
    await safe_edit_text(
        callback.message,
        f"{label}\n\nأرسل القيمة الجديدة بالليرة السورية (رقم صحيح، 0 للإلغاء/بدون):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="⛔ إلغاء", callback_data="adm_lb_menu")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


async def _process_lb_value(message: Message, state: FSMContext, apply_func, success_label):
    if not is_admin_user(message.from_user.id):
        return
    try:
        value = int(str(message.text or "").strip().replace(",", ""))
        if value < 0:
            raise ValueError("negative")
    except (ValueError, TypeError):
        await message.answer("⚠️ <b>القيمة غير صحيحة</b>\n\nأدخل رقماً صحيحاً غير سالب، أو أرسل /cancel للإلغاء.")
        return
    await asyncio.to_thread(apply_func, value)
    await state.clear()
    await message.answer(f"✔️ {success_label}: <code>{value:,}</code>", parse_mode="HTML")


@router.message(AdminStates.entering_lb_prize_1)
async def process_lb_prize_1(message: Message, state: FSMContext):
    await _process_lb_value(message, state, lambda v: repo.update_lb_settings(prize_1=v), "🏆 جائزة المركز الأول")


@router.message(AdminStates.entering_lb_prize_2)
async def process_lb_prize_2(message: Message, state: FSMContext):
    await _process_lb_value(message, state, lambda v: repo.update_lb_settings(prize_2=v), "🎖️ جائزة المركز الثاني")


@router.message(AdminStates.entering_lb_prize_3)
async def process_lb_prize_3(message: Message, state: FSMContext):
    await _process_lb_value(message, state, lambda v: repo.update_lb_settings(prize_3=v), "🏵️ جائزة المركز الثالث")


@router.message(AdminStates.entering_lb_min_turnover)
async def process_lb_min_turnover(message: Message, state: FSMContext):
    await _process_lb_value(message, state, lambda v: repo.update_lb_settings(min_weekly_turnover=v), "🧿 حد التأهل الأسبوعي")


@router.callback_query(F.data == "adm_lb_refresh_now")
async def adm_lb_refresh_now_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "🔁 جاري جلب إحصائيات iChancy...")
    from telegram_bot.main import refresh_turnover_leaderboard  # استيراد مؤجّل لتفادي الدورية
    updated = await refresh_turnover_leaderboard()
    await safe_edit_text(
        callback.message,
        _lb_status_text() + f"\n\n✔️ <b>آخر تحديث الآن:</b> <code>{updated}</code> سجل" if updated else
        _lb_status_text() + "\n\n🚧 <b>فشل التحديث الآن</b> — راجع الجلسة/السجلات",
        reply_markup=_lb_menu_keyboard(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "adm_lb_settle_now")
async def adm_lb_settle_now_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "🏅 جاري التسوية اليدوية للأسبوع الـمنصرم...")
    from telegram_bot.main import settle_weekly_leaderboard  # استيراد مؤجّل لتفادي الدورية
    result = await settle_weekly_leaderboard(bot=callback.bot, manual=True)
    if result.get('ok'):
        note = (
            f"✔️ تمت التسوية — فائزون: {result.get('winners', 0)} | مدفوعات: {result.get('credited', 0)}"
            if not result.get('skipped') else
            f"ℹ️ الأسبوع {result.get('week_start')} مُسوّى مسبقاً — لا شيء جديد."
        )
    else:
        reasons = {
            'refresh_failed': 'تعذّر جلب الإحصائيات من iChancy (تحقق من الجلسة).',
            'no_participants': 'لا يوجد متتبَّعون في دورة الأسبوع الـمنصرم.',
        }
        note = f"🚧 لم تكتمل التسوية: {reasons.get(result.get('reason'), result.get('reason') or 'خطأ غير متوقع')}"
    await safe_edit_text(
        callback.message,
        _lb_status_text() + f"\n\n<b>{note}</b>",
        reply_markup=_lb_menu_keyboard(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "adm_lb_history")
async def adm_lb_history_callback(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    rank_emoji = {1: '🏆', 2: '🎖️', 3: '🏵️'}
    last = await asyncio.to_thread(repo.get_lb_last_results, limit=10)
    if not last.get('results'):
        text = "📃 <b>أرشيف المتصدرين</b>\n\nلا توجد أسابيع مؤرشفة بعد."
    else:
        wk = last['week_start']
        wk_txt = wk.strftime('%Y-%m-%d') if hasattr(wk, 'strftime') else str(wk)
        text = f"📃 <b>آخر نتائج مؤرشفة — أسبوع {wk_txt}</b>\n\n"
        for r in last['results']:
            medal = rank_emoji.get(r['rank'], f"#{r['rank']}")
            prize_txt = f" | 🪙 {int(r['prize_syp']):,} SYP {'✔️' if r.get('credited') else '⏳'}" if r.get('prize_syp') else ""
            text += f"{medal} {r['username']} — <code>{int(r['weekly_turnover']):,}</code>{prize_txt}\n"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="↩️ قسم المتصدرين", callback_data="adm_lb_menu")]
        ]),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


class AgentAccountStates(StatesGroup):
    entering_field = State()
    entering_proxy = State()


def _agent_settings_keyboard():
    from aiogram.types import InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="👤 تعديل اسم الدخول", callback_data="adm_agent_field_username"),
         premium_button(text="📧 تعديل البريد", callback_data="adm_agent_field_email")],
        [premium_button(text="🔒 تغيير كلمة المرور", callback_data="adm_agent_field_password")],
        [premium_button(text="🆔 تعديل Parent ID", callback_data="adm_agent_field_parent_id"),
         premium_button(text="🆔 تعديل Agent ID", callback_data="adm_agent_field_agent_id")],
        [premium_button(text="🌐 تغيير / اختبار البروكسي", callback_data="adm_agent_proxy_edit")],
        [premium_button(text="🧪 اختبار الاتصال بالكامل", callback_data="adm_agent_full_connection_test")],
        [premium_button(text="↩️ لوحة الأدمن", callback_data="caesar_control_panel")],
    ])


@router.callback_query(F.data == "adm_agent_account_settings")
async def adm_agent_account_settings(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.clear()
    runtime = await asyncio.to_thread(ichancy_api_client._get_runtime_agent_config)
    password_state = "مضبوطة (مخفية)" if runtime.get("password") else "غير مضبوطة"
    proxy_state = runtime.get("proxy_url") or getattr(settings, "ICHANCY_PROXY_URL", "") or "غير مستخدم"
    text = (
        "🛡️ <b>بيانات الوكيل / الكاشيرة</b>\n\n"
        f"📧 البريد: <code>{html.escape(str(runtime.get('email') or 'غير مضبوط'))}</code>\n"
        f"👤 اسم الدخول: <code>{html.escape(str(runtime.get('username') or 'غير مضبوط'))}</code>\n"
        f"🔒 كلمة المرور: <code>{password_state}</code>\n"
        f"🆔 Parent ID: <code>{html.escape(str(runtime.get('parent_id') or 'غير مضبوط'))}</code>\n"
        f"🆔 Agent ID: <code>{html.escape(str(runtime.get('agent_id') or 'غير مضبوط'))}</code>\n"
        f"🌐 Proxy: <code>{html.escape(str(proxy_state))}</code>\n\n"
        "اختر الزر الخاص بالمعلومة التي تريد تعديلها. كلمة المرور الحالية لا تُعرض."
    )
    await safe_edit_text(callback.message, text, reply_markup=_agent_settings_keyboard(), parse_mode="HTML")
    await safe_answer_callback(callback)


_AGENT_FIELD_LABELS = {
    "username": "اسم الدخول",
    "email": "البريد الإلكتروني",
    "password": "كلمة المرور الجديدة",
    "parent_id": "Parent ID",
    "agent_id": "Agent ID",
}


@router.callback_query(F.data.startswith("adm_agent_field_"))
async def adm_agent_field_edit(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    field = callback.data.removeprefix("adm_agent_field_")
    if field not in _AGENT_FIELD_LABELS:
        await safe_answer_callback(callback, "الحقل غير معروف.", show_alert=True)
        return
    await state.clear()
    await state.update_data(agent_field=field)
    await state.set_state(AgentAccountStates.entering_field)
    label = _AGENT_FIELD_LABELS[field]
    extra = " لن تظهر القيمة الحالية؛ اكتب كلمة المرور الجديدة فقط." if field == "password" else ""
    await callback.message.answer(f"أرسل {label} الجديدة برسالة واحدة.{extra}\nأرسل /cancel للإلغاء.")
    await safe_answer_callback(callback)


@router.message(AgentAccountStates.entering_field)
async def adm_agent_field_save(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    value = (message.text or "").strip()
    data = await state.get_data()
    field = data.get("agent_field")
    if value.lower() == "/cancel":
        await state.clear()
        await message.answer("تم الإلغاء.", reply_markup=_agent_settings_keyboard())
        return
    if field not in _AGENT_FIELD_LABELS:
        await state.clear()
        await message.answer("انتهت جلسة التعديل؛ افتح صفحة بيانات الوكيل وحاول مجددًا.")
        return
    if not value:
        await message.answer("لا يمكن أن تكون القيمة فارغة. أرسل قيمة صالحة أو /cancel.")
        return
    if field in {"parent_id", "agent_id"} and not value.isdigit():
        await message.answer("يجب أن يكون المعرّف أرقامًا فقط. أعد الإرسال أو /cancel.")
        return
    if field == "username" and any(ch.isspace() for ch in value):
        await message.answer("اسم الدخول لا يجب أن يحتوي مسافات. أعد الإرسال أو /cancel.")
        return
    if field == "email" and ("@" not in value or "." not in value.rsplit("@", 1)[-1]):
        await message.answer("صيغة البريد الإلكتروني غير صحيحة. أعد الإرسال أو /cancel.")
        return

    # Do not leave a newly submitted password visible in the administrator's chat.
    if field == "password":
        try:
            await message.delete()
        except Exception:
            logger.warning("Could not delete the admin password message from Telegram chat")

    try:
        current = await asyncio.to_thread(ichancy_api_client._get_runtime_agent_config)
        current_values = {
            "username": current.get("username") or getattr(settings, "AGENT_USERNAME", None) or "",
            "password": current.get("password") or getattr(settings, "AGENT_PASSWORD", None) or "",
            "email": current.get("email") or "",
            "parent_id": current.get("parent_id") or getattr(settings, "PARENT_ID", None) or "",
            "agent_id": current.get("agent_id") or getattr(settings, "AGENT_ID", None) or "",
            "proxy_url": current.get("proxy_url") or getattr(settings, "ICHANCY_PROXY_URL", "") or "",
        }
        current_values[field] = value
        await asyncio.to_thread(
            DatabaseManager.execute_query,
            "INSERT INTO agent_runtime_config (id, username, password, email, parent_id, agent_id, proxy_url, updated_at) "
            "VALUES (1, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (id) DO UPDATE SET username = EXCLUDED.username, password = EXCLUDED.password, "
            "email = EXCLUDED.email, parent_id = EXCLUDED.parent_id, agent_id = EXCLUDED.agent_id, "
            "proxy_url = EXCLUDED.proxy_url, updated_at = CURRENT_TIMESTAMP",
            tuple(current_values[key] for key in ("username", "password", "email", "parent_id", "agent_id", "proxy_url")),
        )

        signed_in = None
        if field in {"username", "password"}:
            await asyncio.to_thread(
                DatabaseManager.execute_query,
                "UPDATE bot_settings SET ichancy_access_token = NULL, ichancy_refresh_token = NULL, ichancy_access_token_expires_at = 0 WHERE id = 1",
            )
            ichancy_api_client._official_access_token = None
            ichancy_api_client._official_refresh_token = None
            ichancy_api_client._official_access_token_expires_at = 0
            signed_in = await asyncio.to_thread(ichancy_api_client._official_sign_in)

        await state.clear()
        if field == "password":
            result = "✅ تم تغيير كلمة المرور، ومسح التوكنات القديمة." + (" تم تسجيل الدخول فورًا." if signed_in else " تعذر تسجيل الدخول الآن؛ ستتم المحاولة تلقائيًا.")
        elif field == "username":
            result = "✅ تم تحديث اسم الدخول ومسح التوكنات القديمة." + (" تم تسجيل الدخول فورًا." if signed_in else " تعذر تسجيل الدخول الآن؛ تحقق من البيانات.")
        else:
            result = f"✅ تم تحديث {html.escape(_AGENT_FIELD_LABELS[field])} فقط."
        await message.answer(result, reply_markup=_agent_settings_keyboard())
    except Exception as exc:
        logger.exception("Failed to update a single runtime agent field")
        if field == "password":
            await message.answer(f"تعذر حفظ كلمة المرور. ({type(exc).__name__})")
        else:
            await message.answer(f"تعذر حفظ التعديل. ({type(exc).__name__})")


def _run_agent_connection_diagnostics():
    """Run safe read-only connectivity checks; never return secrets or token values."""
    import requests
    from urllib.parse import urlparse
    from config import settings as app_settings

    checks = []
    started = time.monotonic()
    def record(label, ok, detail, elapsed_ms=None):
        checks.append({"label": label, "ok": bool(ok), "detail": str(detail), "elapsed_ms": elapsed_ms})

    db_started = time.monotonic()
    try:
        row = DatabaseManager.execute_query("SELECT 1", fetch="one")
        record("قاعدة البيانات", bool(row and row[0] == 1), "تنفيذ SELECT 1 ناجح." if row and row[0] == 1 else "لم يُرجع الاستعلام النتيجة المتوقعة.", round((time.monotonic() - db_started) * 1000))
    except Exception as exc:
        record("قاعدة البيانات", False, f"{type(exc).__name__}: {str(exc)[:220]}", round((time.monotonic() - db_started) * 1000))

    runtime = {}
    try:
        runtime = ichancy_api_client._get_runtime_agent_config() or {}
    except Exception as exc:
        record("قراءة إعدادات الحساب", False, f"تعذر تحميل الإعدادات ({type(exc).__name__}).")
    username = runtime.get("username") or getattr(app_settings, "AGENT_USERNAME", None)
    password = runtime.get("password") or getattr(app_settings, "AGENT_PASSWORD", None)
    parent_id = runtime.get("parent_id") or getattr(app_settings, "PARENT_ID", None)
    agent_id = runtime.get("agent_id") or getattr(app_settings, "AGENT_ID", None)
    proxy = runtime.get("proxy_url") or getattr(app_settings, "ICHANCY_PROXY_URL", "") or ""
    record(
        "اكتمال الإعدادات",
        bool(username and password and parent_id and agent_id),
        f"اسم الدخول={'موجود' if username else 'ناقص'}؛ كلمة المرور={'موجودة' if password else 'ناقصة'}؛ Parent ID={'موجود' if parent_id else 'ناقص'}؛ Agent ID={'موجود' if agent_id else 'ناقص'}.",
    )

    base_url = str(getattr(ichancy_api_client, "BASE_URL", "https://agents.ichancy100.com")).rstrip("/")
    parsed_proxy = urlparse(proxy) if proxy else None
    proxy_label = "بدون بروكسي" if not proxy else f"{parsed_proxy.scheme}://{parsed_proxy.hostname or 'host'}:{parsed_proxy.port or 'default'}"
    net_started = time.monotonic()
    try:
        kwargs = {"timeout": 12}
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        response = requests.get(base_url, **kwargs)
        ok = response.status_code < 500
        record("الوصول لخادم iChancy", ok, f"{proxy_label}؛ HTTP {response.status_code}؛ الوجهة {base_url}.", round((time.monotonic() - net_started) * 1000))
    except requests.RequestException as exc:
        safe_error = str(exc).replace(proxy, "[proxy]") if proxy else str(exc)
        record("الوصول لخادم iChancy", False, f"{proxy_label}؛ {type(exc).__name__}: {safe_error[:220]}؛ الوجهة {base_url}.", round((time.monotonic() - net_started) * 1000))

    auth_started = time.monotonic()
    signed_in = False
    try:
        signed_in = bool(ichancy_api_client._official_sign_in())
        auth_detail = "نجح تسجيل الدخول واستلم النظام جلسة صالحة." if signed_in else (getattr(ichancy_api_client, "_official_last_auth_error", None) or "فشل تسجيل الدخول؛ راجع بيانات الحساب أو تفاصيل الاتصال السابقة.")
        record("مصادقة الوكيل", signed_in, auth_detail, round((time.monotonic() - auth_started) * 1000))
    except Exception as exc:
        record("مصادقة الوكيل", False, f"{type(exc).__name__}: {str(exc)[:220]}", round((time.monotonic() - auth_started) * 1000))

    if signed_in:
        api_started = time.monotonic()
        try:
            balance = ichancy_api_client._get_admin_balance()
            api_ok = balance is not None
            detail = "نجح استعلام API للقراءة فقط (محفظة الوكيل)." if api_ok else "تم الاتصال لكن لم تُستخرج نتيجة محفظة صالحة؛ تحقق من صلاحيات الحساب واستجابة API."
            if api_ok:
                detail += f" القيمة المعادة: {int(balance):,} NPS."
            record("استجابة API للوكيل", api_ok, detail, round((time.monotonic() - api_started) * 1000))
        except Exception as exc:
            record("استجابة API للوكيل", False, f"{type(exc).__name__}: {str(exc)[:220]}", round((time.monotonic() - api_started) * 1000))
    else:
        record("استجابة API للوكيل", False, "لم يُنفذ الاختبار المحمي لأن مصادقة الوكيل لم تنجح.")

    return {"checks": checks, "total_ms": round((time.monotonic() - started) * 1000)}


@router.callback_query(F.data == "adm_agent_full_connection_test")
async def adm_agent_full_connection_test(callback: CallbackQuery):
    if not await ensure_admin_callback(callback):
        return
    await safe_answer_callback(callback, "⏳ جارٍ تنفيذ فحوصات الاتصال الآمنة…")
    progress = await callback.message.answer("🧪 <b>بدأ اختبار الاتصال الشامل…</b>\nيتم فحص قاعدة البيانات والشبكة ومصادقة الوكيل وواجهة API للقراءة فقط.")
    try:
        result = await asyncio.to_thread(_run_agent_connection_diagnostics)
        lines = ["🧪 <b>تقرير اختبار الاتصال الشامل</b>", ""]
        for check in result["checks"]:
            icon = "✅" if check["ok"] else "❌"
            elapsed = f" — <code>{check['elapsed_ms']} ms</code>" if check.get("elapsed_ms") is not None else ""
            lines.append(f"{icon} <b>{html.escape(check['label'])}</b>{elapsed}")
            lines.append(f"   {html.escape(check['detail'])}")
        overall = all(check["ok"] for check in result["checks"])
        lines.extend(["", f"النتيجة الإجمالية: <b>{'الاتصال يعمل بالكامل' if overall else 'هناك نقاط تحتاج مراجعة'}</b>", f"المدة الإجمالية: <code>{result['total_ms']} ms</code>", "", "ملاحظة: لم يتم عرض كلمة المرور أو أي توكن في هذا التقرير."])
        await safe_edit_text(progress, "\n".join(lines), reply_markup=_agent_settings_keyboard(), parse_mode="HTML")
    except Exception as exc:
        logger.exception("Full agent connectivity diagnostics failed")
        await safe_edit_text(progress, f"❌ تعذر إكمال التقرير: <code>{html.escape(type(exc).__name__)}</code>", reply_markup=_agent_settings_keyboard(), parse_mode="HTML")


@router.callback_query(F.data == "adm_agent_proxy_edit")
async def adm_agent_proxy_edit(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin_callback(callback):
        return
    await state.set_state(AgentAccountStates.entering_proxy)
    await callback.message.answer(
        "أرسل رابط البروكسي بصيغة http://user:pass@host:port أو socks5h://host:port.\n"
        "أرسل OFF لإيقاف البروكسي، أو /cancel للإلغاء. سيتم اختباره قبل اعتماده."
    )
    await safe_answer_callback(callback)


@router.message(AgentAccountStates.entering_proxy)
async def adm_agent_proxy_save(message: Message, state: FSMContext):
    if not await ensure_admin_message(message, state):
        return
    value = (message.text or "").strip()
    if value.lower() == "/cancel":
        await state.clear()
        await message.answer("تم الإلغاء.")
        return
    proxy = "" if value.lower() == "off" else value
    if proxy:
        from urllib.parse import urlparse
        parsed = urlparse(proxy)
        if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
            await message.answer("صيغة البروكسي غير صحيحة. استخدم http(s):// أو socks5h://host:port.")
            return
        import requests
        try:
            response = await asyncio.to_thread(
                requests.get, ichancy_api_client.BASE_URL,
                proxies={"http": proxy, "https": proxy}, timeout=12,
            )
            if response.status_code >= 500:
                await message.answer(f"فشل اختبار البروكسي: رد الخادم HTTP {response.status_code}. لم يتم تغييره.")
                return
        except requests.RequestException as exc:
            await message.answer(f"فشل اختبار البروكسي: {html.escape(str(exc)[:300])}. لم يتم تغيير الإعداد الحالي.")
            return
    try:
        current = await asyncio.to_thread(ichancy_api_client._get_runtime_agent_config)
        await asyncio.to_thread(
            DatabaseManager.execute_query,
            "INSERT INTO agent_runtime_config (id, username, password, email, parent_id, agent_id, proxy_url, updated_at) "
            "VALUES (1, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (id) DO UPDATE SET proxy_url = EXCLUDED.proxy_url, updated_at = CURRENT_TIMESTAMP",
            (current.get("username") or getattr(settings, "AGENT_USERNAME", None), current.get("password") or getattr(settings, "AGENT_PASSWORD", None), current.get("email"), current.get("parent_id") or getattr(settings, "PARENT_ID", None), current.get("agent_id") or getattr(settings, "AGENT_ID", None), proxy),
        )
        ichancy_api_client.apply_runtime_proxy(proxy)
        await asyncio.to_thread(
            DatabaseManager.execute_query,
            "UPDATE bot_settings SET ichancy_access_token = NULL, ichancy_refresh_token = NULL, ichancy_access_token_expires_at = 0 WHERE id = 1",
        )
        ichancy_api_client._official_access_token = None
        ichancy_api_client._official_refresh_token = None
        ichancy_api_client._official_access_token_expires_at = 0
        signed_in = await asyncio.to_thread(ichancy_api_client._official_sign_in)
        await state.clear()
        result = "✅ تم اختبار البروكسي واعتماده، وتم تجديد جلسة الوكيل." if signed_in else "✅ البروكسي اجتاز اختبار الاتصال واعتمد. تعذر تجديد الجلسة الآن؛ ستتم المحاولة تلقائيًا."
        await message.answer(result, reply_markup=_agent_settings_keyboard())
    except Exception as exc:
        logger.exception("Failed to save runtime proxy")
        await message.answer(f"تعذر حفظ البروكسي. ({type(exc).__name__})")


@router.callback_query(F.data.regexp(r"^jlog:\d+$"))
async def game_log_history(callback: CallbackQuery):
    if not await ensure_admin_callback(callback): return
    await safe_answer_callback(callback)
    uid=callback.data.split(':')[1]
    user=await asyncio.to_thread(repo.get_user,uid) or {}
    balance=await cb.balance(user['player_id']) if user.get('player_id') else None
    live=f"{balance:,}" if balance is not None else "تعذّرت القراءة"
    rows=await asyncio.to_thread(repo.DatabaseManager.execute_query,
        """SELECT id,type,status,amount,created_at FROM transactions
           WHERE user_telegram_id=%s AND type IN ('deposit_to_game','withdraw_from_game')
           ORDER BY id DESC LIMIT 10""",(uid,),'all')
    lines=[f"📒 سجل iChancy • <code>{html.escape(str(user.get('ichancy_username') or uid))}</code>",
           f"💰 رصيد المنصة: {live} • رصيد البوت: {int(user.get('bot_balance') or 0):,} ل.س"]
    for number,kind,status,amount,at in rows:
        label='شحن' if kind=='deposit_to_game' else 'سحب'
        state={'completed':'✅','approved':'✅','pending':'⏳','rejected':'❌','failed':'❌'}.get(status,html.escape(status))
        lines.append(f"{state} #{number} • {label} {amount:,} • {at.astimezone(repo.SYRIA_TZ):%m-%d %H:%M}")
    await callback.message.answer('\n'.join(lines),parse_mode='HTML')
