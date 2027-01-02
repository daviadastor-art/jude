from telegram_bot.keyboards.premium import premium_button
import asyncio
import random
import string
import logging
import html
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime
from contextlib import suppress
from aiogram import Router, F
from aiogram.filters import StateFilter
from telegram_bot.deposit_notice import deposit_notice, mark_deposit_prompt
from telegram_bot.keyboards.inline import get_deposit_followup_keyboard
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, WebAppInfo, InputMediaPhoto
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from config import settings
from config.currency import format_new, require_new_integer
import database.repository as repo
from database.connection import DatabaseManager
from ichancy_api.client import ichancy_api_client
from integrations.syriatel_cash import (
    verify_incoming_deposit,
    verify_shamcash_deposit,
    get_shamcash_balance,
    get_syriatel_cash_balance,
    friendly_verification_reason,
)
from integrations import oxapay
from telegram_bot.keyboards.inline import (
    get_main_menu_keyboard,
    get_ichancy_submenu,
    get_contests_list_keyboard,
    get_contest_submit_keyboard,
    get_prediction_card_options_keyboard,
    get_prediction_cards_list_keyboard,
    get_wheel_url,
)
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup
from telegram_bot.game_logs import send_game_log_message, last_deposit, group_text
from telegram_bot.gift_code_messages import format_code_redemption_alert
from telegram_bot.deposit_audit import build_deposit_audit_block

router = Router()
logger = logging.getLogger(__name__)

# 🔐 قفل حماية ضد النقر المزدوج السريع على أزرار التأكيد (Double-Click Guard)
_user_action_locks = set()

def _try_acquire_lock(user_id) -> bool:
    uid = str(user_id)
    if uid in _user_action_locks:
        return False
    _user_action_locks.add(uid)
    return True

def _release_lock(user_id):
    _user_action_locks.discard(str(user_id))

MAX_WITHDRAW_SYP = 5_000_000

def _get_min_deposit_syp():
    """أدنى مبلغ إيداع بالليرة — من قاعدة البيانات، مع fallback."""
    try:
        s = repo.get_bot_settings()
        return int(s.get('min_deposit_syp', 20000) or 20000)
    except:
        return 20000

def _get_min_deposit_usd():
    """أدنى مبلغ إيداع بالدولار — من قاعدة البيانات، مع fallback."""
    try:
        s = repo.get_bot_settings()
        return int(s.get('min_deposit_usd', 5) or 5)
    except:
        return 5

def _get_min_withdraw_syp():
    """أدنى مبلغ سحب بالليرة — من قاعدة البيانات، مع fallback."""
    try:
        s = repo.get_bot_settings()
        return int(s.get('min_withdraw_syp', 25000) or 25000)
    except:
        return 25000

def _get_min_withdraw_usd():
    """أدنى مبلغ سحب بالدولار — من قاعدة البيانات، مع fallback (احتياطي فقط)."""
    try:
        s = repo.get_bot_settings()
        return int(s.get('min_withdraw_usd', 10) or 10)
    except:
        return 10

def _get_syp_version():
    try:
        s = repo.get_bot_settings()
        return 'new'
    except:
        return 'new'

def _fmt_syp_dual(amount_new):
    return f"<code>{format_new(amount_new)} ل.س جديدة</code>"

def _fmt_limits_dual(amount_new):
    return _fmt_syp_dual(amount_new)

def _fmt_syp_copy_label(amount_new):
    return f"🗒️ نسخ {format_new(amount_new)} ل.س جديدة"

def _get_syp_copy_amount(amount_new):
    return format_new(amount_new)

ADMIN_IDS = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]


def is_admin_user(user_id) -> bool:
    return str(user_id) in ADMIN_IDS


def get_admin_target_chat_ids():
    return ADMIN_IDS or [str(settings.ADMIN_ID)]


async def _send_deposit_review_alert(bot, target_chat, text, keyboard, photo_id=None):
    async def send_to(chat_id):
        if photo_id:
            await bot.send_photo(chat_id=chat_id, photo=photo_id, caption=text, reply_markup=keyboard, parse_mode="HTML")
        else:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard, parse_mode="HTML")

    if target_chat:
        try:
            await send_to(target_chat)
            return
        except Exception as channel_error:
            logger.error("Failed to post deposit review to channel %s: %s", target_chat, channel_error)

    # Channel absent or unavailable: ensure that review actions still reach admins privately.
    for admin_id in get_admin_target_chat_ids():
        try:
            await send_to(admin_id)
        except Exception as admin_error:
            logger.warning("Failed to send fallback deposit review to admin %s: %s", admin_id, admin_error)


def get_deposit_review_target(gateway, provider_review_channel=None):
    """Wish Money proofs go only to its dedicated review group (or admin fallback)."""
    if str(gateway or '').strip().lower() == 'wish_usd':
        return settings.WISH_MONEY_REVIEW_GROUP_ID or None
    if gateway in ("sham_syp", "sham_usd"):
        return provider_review_channel or None
    return provider_review_channel or settings.DEPOSIT_GROUP_ID or None


async def notify_admins(bot, text, reply_markup=None, parse_mode="HTML"):
    for admin_id in get_admin_target_chat_ids():
        try:
            await bot.send_message(chat_id=admin_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception as e:
            logger.warning(f"notify_admins failed for {admin_id}: {e}")


def get_support_chat_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🔻 إنهاء المحادثة", callback_data="end_support_chat")]
    ])


def get_admin_reply_keyboard(user_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="↩️ رد على المستخدم", callback_data=f"reply_user_{user_id}")],
        [premium_button(text="🧑‍💼 تفاصيل المستخدم", callback_data=f"user_details_{user_id}")]
    ])


async def forward_support_message_to_admins(message: Message):
    """Forward/copy any support-chat message to admins with a safe reply button."""
    sender = message.from_user
    user = await asyncio.to_thread(repo.get_user, str(sender.id))

    display_name = sender.full_name or sender.first_name or "مستخدم"
    username = f"@{sender.username}" if sender.username else "بدون معرف"
    bot_balance = int((user or {}).get('bot_balance') or 0)
    ichancy_username = (user or {}).get('ichancy_username') or 'غير مرتبط'
    player_id = (user or {}).get('player_id') or 'غير متوفر'

    caption = (
        "📨 <b>رسالة دعم مباشر جديدة</b>\n\n"
        f"🧑‍💼 <b>المرسل:</b> {display_name}\n"
        f"🏷️ <b>المعرف:</b> {username}\n"
        f"🔖 <b>Telegram ID:</b> <code>{sender.id}</code>\n"
        f"🔷 <b>رصيد البوت:</b> <code>{bot_balance:,} ل.س جديدة</code>\n"
        f"🕹️ <b>iChancy:</b> <code>{ichancy_username}</code>\n"
        f"🆔 <b>آيدي اللاعب:</b> <code>{html.escape(str(player_id))}</code>"
    )
    reply_markup = get_admin_reply_keyboard(sender.id)

    sent_any = False
    for admin_id in get_admin_target_chat_ids():
        try:
            await message.bot.send_message(chat_id=admin_id, text=caption, reply_markup=reply_markup, parse_mode="HTML")
            await message.bot.copy_message(chat_id=admin_id, from_chat_id=message.chat.id, message_id=message.message_id)
            sent_any = True
        except Exception as e:
            logger.warning(f"forward_support_message_to_admins failed for {admin_id}: {e}")
    return sent_any


def get_log_channel_id():
    return getattr(settings, "MISC_LOG_GROUP_ID", None)


# 🌟 تحسين دالة إرسال السجلات لتعيد bool وتدعم التتبع
async def send_log_message(bot, text, parse_mode="HTML"):
    log_channel_id = get_log_channel_id()
    if not log_channel_id:
        logger.debug("LOG_CHANNEL_ID not configured")
        return False
    try:
        await bot.send_message(chat_id=log_channel_id, text=text, parse_mode=parse_mode)
        logger.debug(f"✔️ Log sent to {log_channel_id}")
        return True
    except Exception as e:
        logger.error(f"⛔ send_log_message failed: {e}")
        return False


async def send_coming_soon(callback: CallbackQuery, title: str):
    await safe_edit_text(
        callback.message,
        f"✨ <b>{title}</b>\n\nستتوفر هذه الميزة في تحديث قادم.\nيمكنك العودة إلى القائمة الرئيسية أو استخدام الخدمات المتاحة.",
        reply_markup=get_user_menu_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


class BotStates(StatesGroup):
    selecting_deposit_currency = State()
    selecting_deposit_gateway = State()
    entering_deposit_amount = State()
    entering_deposit_proof = State()

    selecting_withdraw_currency = State()
    selecting_withdraw_gateway = State()
    entering_withdraw_recipient = State()
    entering_withdraw_amount = State()
    confirming_withdraw = State()

    entering_gift_amount = State()
    entering_gift_code_to_redeem = State()

    entering_admin_message = State()
    support_chat_active = State()
    replying_to_user = State()

    entering_ichancy_username = State()
    entering_ichancy_password = State()

    entering_game_deposit_amount = State()
    entering_game_withdraw_amount = State()
    confirming_game_deposit = State()
    confirming_game_withdraw = State()

    entering_admin_search = State()
    entering_rejection_reason = State()
    entering_contest_proof = State()


# Fixed AI shortcuts reuse existing gateways and checks; this mapping cannot create a transaction.
AI_PAYMENT_SHORTCUTS = {
    "deposit_syriatel": ("deposit", "syp", "syriatel"),
    "deposit_sham_syp": ("deposit", "syp", "sham_syp"),
    "deposit_sham_usd": ("deposit", "usd", "sham_usd"),
    "deposit_wish_usd": ("deposit", "usd", "wish_usd"),
    "deposit_usdt_polygon": ("deposit", "usd", "usdt_polygon"),
    "deposit_usdt_trc": ("deposit", "usd", "usdt_trc"),
    "deposit_usdt_bep": ("deposit", "usd", "usdt_bep"),
    "withdraw_syriatel": ("withdraw", "syp", "syriatel"),
    "withdraw_sham_syp": ("withdraw", "syp", "sham_syp"),
    "withdraw_sham_usd": ("withdraw", "usd", "sham_usd"),
    "withdraw_usdt_trc": ("withdraw", "usd", "usdt_trc"),
    "withdraw_usdt_bep": ("withdraw", "usd", "usdt_bep"),
}


def get_user_menu_keyboard(user_id):
    is_admin = is_admin_user(user_id)
    return get_main_menu_keyboard(is_admin=is_admin)


def safe_balance(user):
    """🛡️ إرجاع رصيد البوت بأمان (يتعامل مع None/مستخدم جديد)."""
    return int(user.get('bot_balance') or 0) if user else 0


def has_usd_deposits_approved(telegram_id):
    history = repo.get_user_transactions_history(telegram_id, limit=100)
    usd_gateways = ['sham_usd', 'usdt_polygon', 'usdt_trc', 'usdt_bep']
    for tx in history:
        if tx['type'] == 'deposit_bot' and tx['payment_method'] in usd_gateways and tx['status'] == 'approved':
            return True
    return False


def has_pending_transaction(telegram_id, tx_type=None):
    """فحص وجود أي طلب معلّق للمستخدم مباشرة من قاعدة البيانات.

    كان الفحص سابقاً يعتمد على آخر 20 عملية فقط، وهذا قد يسمح بإنشاء طلب جديد
    إذا كان هناك طلب معلّق قديم خارج آخر 20 سجل. هذه الدالة الآن تستخدم
    repository لضمان فحص كل الطلبات المعلّقة فعلياً.
    """
    return repo.has_pending_transaction(telegram_id, tx_type)


def is_valid_phone_number(value: str) -> bool:
    cleaned = value.replace(' ', '').replace('-', '')
    return cleaned.isdigit() and 8 <= len(cleaned) <= 15


def is_valid_sham_account(value: str) -> bool:
    cleaned = value.strip().replace(' ', '')
    return len(cleaned) >= 6


def is_valid_usdt_address(value: str) -> bool:
    cleaned = value.strip()
    if cleaned.startswith('T') and 20 <= len(cleaned) <= 50:
        return True
    if cleaned.startswith('0x') and len(cleaned) == 42:
        return True
    return False


def validate_recipient_by_gateway(gateway: str, recipient: str):
    if gateway == 'syriatel' and not is_valid_phone_number(recipient):
        return False, "⛔ رقم الهاتف غير صالح. يرجى إدخال رقم صحيح."
    if gateway in ['sham_syp', 'sham_usd'] and not is_valid_sham_account(recipient):
        return False, "⛔ معرف أو رقم حساب شام كاش غير صالح."
    if gateway == 'wish_usd' and not is_valid_sham_account(recipient):
        return False, "⛔ معرّف أو رقم حساب Wish Money غير صالح."
    if gateway in ['usdt_trc', 'usdt_bep'] and not is_valid_usdt_address(recipient):
        return False, "⛔ عنوان المحفظة غير صالح مبدئياً."
    return True, None


async def safe_edit_text(target_message, text, reply_markup=None, parse_mode="HTML"):
    try:
        await target_message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return True
    except Exception as e:
        logger.warning(f"safe_edit_text fallback triggered: {e}")
        try:
            await target_message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
            return True
        except Exception as inner_e:
            logger.error(f"safe_edit_text final fallback failed: {inner_e}")
            return False


async def safe_delete_message(target_message):
    try:
        await target_message.delete()
        return True
    except Exception as e:
        logger.warning(f"safe_delete_message ignored: {e}")
        return False


async def safe_answer_callback(callback: CallbackQuery, text=None, show_alert=False):
    try:
        await callback.answer(text or "✔️", show_alert=show_alert)
        return True
    except Exception as e:
        logger.warning(f"safe_answer_callback ignored: {e}")
        return False


async def send_expired_flow_message(target_message, user_id):
    try:
        await target_message.answer(
            "🚧 <b>انتهت صلاحية هذه العملية أو تم استخدام هذا الزر سابقاً.</b>\n\n"
            "عُد إلى القائمة الرئيسية وابدأ العملية من جديد.",
            reply_markup=get_user_menu_keyboard(user_id),
            parse_mode="HTML"
        )
    except Exception as e:
        logger.warning(f"send_expired_flow_message failed: {e}")


async def ensure_admin_callback(callback: CallbackQuery) -> bool:
    if not is_admin_user(callback.from_user.id):
        await safe_answer_callback(callback, "⛔ غير مسموح لك باستخدام أدوات الإدارة.", show_alert=True)
        return False
    return True


async def ensure_admin_message(message: Message, state: FSMContext | None = None) -> bool:
    if not is_admin_user(message.from_user.id):
        if state:
            await state.clear()
        await message.answer("⛔ <b>غير مسموح</b>\n\nلا يمكنك استخدام أدوات الإدارة.", parse_mode="HTML")
        return False
    return True


async def require_ichancy_registered(callback: CallbackQuery) -> bool:
    user = await asyncio.to_thread(repo.get_user, str(callback.from_user.id))
    if not user or not user.get('player_id'):
        await safe_edit_text(
            callback.message,
            "✨ <b>اربط حساب iChancy أولاً</b>\n\n"
            "لشحن رصيد اللعبة أو سحبه، أنشئ حساب iChancy واربطه بالبوت.\n"
            "اضغط الزر أدناه للبدء:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="🌟 إنشاء حساب iChancy", callback_data="create_ichancy_account")],
                [premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")],
            ]),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return False
    return True



async def _deliver_flow_message(target_message, text, reply_markup=None, parse_mode="HTML", edit=False):
    """Send the same entry screen from either a callback or a /start deep link."""
    if edit:
        return await safe_edit_text(
            target_message,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    await target_message.answer(
        text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    return True


async def _ensure_service_gate(target_message, user_id, service, edit=False):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, service)
    if allowed:
        return True
    await _deliver_flow_message(
        target_message,
        f"🛡️ <b>الخدمة غير متاحة مؤقتاً</b>\n\n{reason}",
        reply_markup=get_user_menu_keyboard(user_id),
        edit=edit,
    )
    return False


async def start_deposit_flow(target_message, user_id, state: FSMContext, edit=False):
    """Open the existing deposit flow without creating a financial transaction."""
    if not await _ensure_service_gate(target_message, user_id, 'deposit', edit=edit):
        return False
    telegram_id = str(user_id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user or not user.get('player_id'):
        await _deliver_flow_message(
            target_message,
            "✨ <b>حساب اللعبة غير مرتبط</b>\n\n"
            "أنشئ حساب iChancy واربطه بالبوت للحصول على معرّف اللاعب (Player ID).\n"
            "انتقل إلى قسم 🧭️ <b>حساب iChancy</b> لبدء التسجيل.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    if has_pending_transaction(telegram_id, 'deposit_bot'):
        await _deliver_flow_message(
            target_message,
            "⏳ <b>عندك طلب إيداع قيد المراجعة</b>\n\nاستنى لحتى تخلص مراجعته قبل ما تبعت طلب جديد.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="🇸🇾 ليرة سورية", callback_data="dep_curr_syp"),
            premium_button(text="🇺🇸 دولار أمريكي (USD)", callback_data="dep_curr_usd")
        ],
        [premium_button(text="↩️ القائمة الرئيسية", callback_data="back_to_main_menu")]
    ])
    await _deliver_flow_message(
        target_message,
        "📨 <b>إيداع رصيد</b>\n\nاختار العملة اللي بدك تودع فيها:",
        reply_markup=keyboard,
        edit=edit,
    )
    await state.set_state(BotStates.selecting_deposit_currency)
    return True


async def start_withdraw_flow(target_message, user_id, state: FSMContext, edit=False):
    """Open the existing withdraw flow without deducting any balance."""
    if not await _ensure_service_gate(target_message, user_id, 'withdraw', edit=edit):
        return False
    telegram_id = str(user_id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user or not user.get('player_id'):
        await _deliver_flow_message(
            target_message,
            "✨ <b>حساب اللعبة غير مرتبط</b>\n\n"
            "أنشئ حساب iChancy واربطه بالبوت للحصول على معرّف اللاعب (Player ID).\n"
            "انتقل إلى قسم 🧭️ <b>حساب iChancy</b> لبدء التسجيل.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    if safe_balance(user) <= 0:
        await _deliver_flow_message(
            target_message,
            "⛔ <b>ما عندك رصيد قابل للسحب حالياً</b>\n\nاشحن رصيدك أولاً، وبعدها فيك ترجع وتطلب السحب.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    if has_pending_transaction(telegram_id, 'withdraw_bot'):
        await _deliver_flow_message(
            target_message,
            "⏳ <b>عندك طلب سحب قيد المراجعة</b>\n\nاستنى لحتى تخلص مراجعته قبل ما تبعت طلب جديد.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    if not has_usd_deposits_approved(telegram_id):
        await state.update_data(withdraw_currency='syp')
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🔹 Syriatel Cash", callback_data="wit_gate_syriatel")],
            [premium_button(text="📲 Sham Cash (SYP)", callback_data="wit_gate_sham_syp")],
            [premium_button(text="💸 Wish Money (USD)", callback_data="wit_gate_wish_usd")],
            [premium_button(text="↩️ القائمة الرئيسية", callback_data="back_to_main_menu")]
        ])
        await _deliver_flow_message(
            target_message,
            f"📬 <b>سحب من البوت (ليرة سورية):</b>\n\n"
            f"🪙 رصيدك: <code>{safe_balance(user):,} ل.س جديدة</code>\n"
            "💸 يمكنك سحب رصيد الليرة إلى Wish Money بالدولار حسب سعر بيع الدولار المعتمد.\n"
            "🚧 وسائل السحب الأخرى بالدولار تتطلب إيداعاً سابقاً بالدولار.\n\n"
            "اختر طريقة السحب:",
            reply_markup=keyboard,
            edit=edit,
        )
        await state.set_state(BotStates.selecting_withdraw_gateway)
        return True

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="🇸🇾 ليرة سورية", callback_data="wit_curr_syp"),
            premium_button(text="🇺🇸 دولار أمريكي (USD)", callback_data="wit_curr_usd")
        ],
        [premium_button(text="↩️ القائمة الرئيسية", callback_data="back_to_main_menu")]
    ])
    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
    usd_sell_rate = float(bot_settings['usd_sell_rate'])
    approx_usd = safe_balance(user) / usd_sell_rate if usd_sell_rate > 0 else 0
    await _deliver_flow_message(
        target_message,
        f"📬 <b>سحب من البوت:</b>\n\n"
        f"🪙 رصيدك: <code>{safe_balance(user):,} ل.س جديدة</code>\n"
        f"💹 ما يعادل تقريباً: <code>{approx_usd:,.2f} USD</code> (حسب سعر الصرف الحالي)\n\n"
        "اختر عملة السحب:",
        reply_markup=keyboard,
        edit=edit,
    )
    await state.set_state(BotStates.selecting_withdraw_currency)
    return True


async def start_gift_flow(target_message, user_id, state: FSMContext, edit=False):
    """Open the existing gift-code flow without deducting any balance yet."""
    if not await _ensure_service_gate(target_message, user_id, None, edit=edit):
        return False
    telegram_id = str(user_id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user or safe_balance(user) <= 0:
        await _deliver_flow_message(
            target_message,
            "⛔ رصيدك غير كافٍ لإنشاء كود هدية.",
            reply_markup=get_user_menu_keyboard(user_id),
            edit=edit,
        )
        return False

    await _deliver_flow_message(
        target_message,
        f"🧧 <b>إهداء رصيد</b>\n\nرصيدك الحالي: <code>{safe_balance(user):,} ل.س جديدة</code>\n\n"
        "الحد الأدنى 500 ل.س. إلك عمليتين باليوم للإرسال والاستلام مع بعض بتوقيت سوريا.\n"
        "تُخصم عمولة 10% من المبلغ. مثلاً إذا أرسلت 500 يصل 450 ل.س.\n\n"
        "أرسل المبلغ الذي تريد إهداءه:",
        edit=edit,
    )
    await state.set_state(BotStates.entering_gift_amount)
    return True

def format_deposit_admin_message(tx_id, telegram_id, username, amount, currency, gateway, transfer_number, amount_syp, user_balance, player_id=None, ichancy_username=None):
    username_text = html.escape(f"@{username}" if username else "بدون معرف")
    transfer_number = html.escape(str(transfer_number))
    if ichancy_username:
        ichancy_username=html.escape(str(ichancy_username))
    gateway_labels = {'wish_usd': 'Wish Money (USD)', 'sham_syp':'شام كاش (SYP)', 'sham_usd':'شام كاش (USD)'}
    gateway_name = gateway_labels.get(gateway, gateway.upper())
    msg = (
        f"⚠️ <b>إيداع يحتاج مراجعة</b> — {gateway_name}\n"
        f"🔖 <b>رقم الطلب:</b> <code>#{tx_id}</code>\n━━━━━━━━━━━━━━━\n"
        f"🧑‍💼 <b>المستخدم:</b> {username_text}\n"
        f"💬 <b>Telegram ID:</b> <code>{telegram_id}</code>\n"
    )
    if ichancy_username:
        msg += f"🕹️ <b>اسم اللاعب (iChancy):</b> <code>{ichancy_username}</code>\n"
    if player_id:
        msg += f"🗝️ <b>Player ID:</b> <code>{player_id}</code>\n"
    msg += (
        f"━━━━━━━━━━━━━━━\n🪙 <b>المبلغ الأصلي:</b> <code>{amount:,} {currency}</code>\n"
        f"💹 <b>المكافئ بالليرة:</b> {_fmt_syp_dual(amount_syp)}\n"
        f"💳 <b>الوسيلة:</b> <code>{gateway_name}</code>\n"
        f"🔢 <b>الإثبات:</b> <code>{transfer_number}</code>\n"
        f"🔷 <b>رصيد المستخدم الحالي:</b> {_fmt_syp_dual(user_balance)}"
    )
    return msg


async def _get_deposit_review_user_record(telegram_id):
    """Fetch the user row before indexing it; asyncio.to_thread returns a coroutine."""
    return await asyncio.to_thread(repo.get_user, telegram_id) or {}


def _user_auto_verification_note(result):
    reason_text = friendly_verification_reason(result)
    return f"تعذّر التحقق آلياً: {reason_text} طلبك قيد المراجعة اليدوية."


def format_withdraw_admin_message(tx_id, telegram_id, username, entered_syp, gateway, recipient, gross_label, commission_label, net_label, user_balance_before, player_id=None, ichancy_username=None, display_name=None, summary=None, bonus_balance=0, request_time=None, exchange_rate=None):
    username_text = html.escape(f"@{username}" if username else "بدون معرف")
    name_text = html.escape(str(display_name or 'غير متوفر'))
    gateway_labels = {
        'syriatel': 'سيريتل كاش • سوري',
        'sham_syp': 'شام كاش • سوري', 'sham_usd': 'شام كاش • دولار',
        'wish_usd': 'Wish Money • دولار',
        'usdt_polygon': 'USDT Polygon', 'usdt_trc': 'USDT TRC20', 'usdt_bep': 'USDT BEP20',
    }
    gateway_name = gateway_labels.get(gateway, gateway.upper())
    summary = summary or {}
    request_time = request_time or datetime.now().strftime('%Y-%m-%d %H:%M')
    exchange_rate_line = (
        f"💱 <b>سعر بيع الدولار المعتمد:</b> <code>1 USD = {Decimal(str(exchange_rate)):,.2f} ل.س جديدة</code>\n"
        if exchange_rate is not None and gateway in {'sham_usd', 'wish_usd', 'usdt_trc', 'usdt_bep'}
        else ""
    )
    msg = (
        f"📤 <b>طلب سحب #{tx_id}</b> • ⏳ بانتظار موافقة الإدارة\n"
        "عند الموافقة اليدوية يُسجَّل التحويل بعد تنفيذه من الإدارة؛ والتحويل الآلي متاح فقط للوسائل المدعومة.\n"
        "━━━━━━━━━━━━━━━\n"
        f"👤 <b>اللاعب:</b> {name_text}\n💬 <b>تيليغرام:</b> {username_text}\n"
        f"🎮 <b>آيدي اللاعب:</b> {html.escape(str(player_id or 'غير متوفر'))}\n🆔 <b>آيدي تيليغرام:</b> <code>{telegram_id}</code>\n"
    )
    if ichancy_username:
        msg += f"🎮 <b>حساب iChancy:</b> <code>{html.escape(str(ichancy_username))}</code>\n"
    msg += (
        "━━━━━━━━━━━━━━━\n"
        f"💵 <b>المبلغ المخصوم:</b> {_fmt_syp_dual(entered_syp)} (العمولة {html.escape(str(commission_label))})\n"
        f"{exchange_rate_line}"
        f"📈 <b>القيمة قبل العمولة:</b> <code>{html.escape(str(gross_label))}</code>\n"
        f"💸 <b>المطلوب تحويله:</b> <code>{html.escape(str(net_label))}</code>\n"
        "━━━━━━━━━━━━━━━\n"
        f"🏦 <b>الطريقة:</b> {html.escape(gateway_name)}\n"
        f"📥 <b>إلى:</b> <code>{html.escape(str(recipient))}</code>\n"
        + ("👤 <b>صاحب الحساب في ShamCash:</b> غير محفوظ ضمن بيانات البوت الحالية\n" if gateway in {'sham_syp', 'sham_usd'} else "")
        +
        "━━━━━━━━━━━━━━━\n"
        f"💰 <b>رصيده المتاح بعد الحجز:</b> {_fmt_syp_dual(user_balance_before)}\n"
        f"📊 <b>إيداعات مقبولة:</b> {int(summary.get('deposits_count') or 0)}\n💰 <b>إجمالي الإيداعات:</b> {int(float(summary.get('deposits_total') or 0)):,} ل.س\n"
        f"🎮 <b>عدد شحنات iChancy:</b> {int(summary.get('game_count') or 0):,}\n"
        f"💳 <b>إجمالي شحن iChancy:</b> {int(summary.get('game_total') or 0):,} ل.س\n"
        f"🎟️ <b>عدد الأكواد المستردة:</b> {int(summary.get('codes_count') or 0):,}\n"
        f"🎁 <b>إجمالي رصيد الأكواد:</b> {int(summary.get('codes_total') or 0):,} ل.س\n"
        f"• <b>إجمالي السحوبات المدفوعة:</b> {int(float(summary.get('withdrawals_total') or 0)):,} ل.س\n📊 <b>عدد السحوبات:</b> {int(summary.get('paid_withdrawals_count') or 0)}\n"
        f"🎁 <b>رصيد مكافآت اللعب الحالي:</b> {int(bonus_balance or 0):,} ل.س (ليس إجمالي المكافآت التاريخي; لا يوجد بونص مُفعّل إذا كان الرصيد صفراً)\n"
        f"⚡ <b>التحويل الآلي:</b> {'متاح عبر شام كاش فقط' if gateway in {'sham_syp', 'sham_usd'} else 'غير متاح لهذه الوسيلة؛ يتطلب تأكيد التحويل اليدوي'}\n"
        f"🕒 <b>وقت الطلب:</b> <code>{html.escape(str(request_time))}</code>\n"
        "━━━━━━━━━━━━━━━\n"
        "ℹ️ <b>وظائف الأزرار</b>\n"
        "• موافق (سحب أوتو): يحوّل عبر API عند دعم شام كاش.\n"
        "• موافق (سحب يدوي): يُستخدم بعد أن يحوّل المشرف المبلغ بنفسه.\n"
        "• قبول مبدئي / قيد التجهيز: إشعار للمستخدم فقط، دون تحويل أو تعديل الرصيد.\n"
        "• رفض: يطلب سبباً ثم يعيد المبلغ المحجوز وفق المسار الحالي.\n"
        "• ملاحظة: ملاحظة داخلية في المجموعة.\n• مراسلة: رسالة مباشرة للمستخدم."
    )
    return msg


# ================================================================
# 🌟 دوال الإيداع والسحب من / إلى اللعبة (مضافة للاستخدام المستقبلي)
# ================================================================

async def cashier_text():
    value=await _read_live_ichancy_balance(ichancy_api_client.get_admin_balance)
    return f"{value:,.2f} ل.س" if value is not None else "غير متاح"


async def save_cb_before(tx_id,player_id,value):
    from database.jude_cashback import record_before
    try:
        await asyncio.to_thread(record_before,tx_id,player_id,value)
    except Exception:
        logger.exception("Could not save pre-transfer balance for cashback")


async def _read_live_ichancy_balance(reader, *args):
    """Best-effort balance read; failures must never block a game operation."""
    try:
        value = await reader(*args)
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            return Decimal(str(value))
    except Exception as exc:
        logger.debug("Optional iChancy balance read failed: %s", exc)
    return None


def _balance_transition(label, before, after):
    if before is None or after is None:
        first=f"{before:,.2f}" if before is not None else "غير متاح"
        last=f"{after:,.2f}" if after is not None else "غير متاح"
        return f"\n{label}\nقبل: {first} ← بعد: {last}"
    delta = after - before
    sign = "+" if delta >= 0 else "−"
    return (
        f"\n{label}\n"
        f"   قبل: {before:,.2f} ← بعد: {after:,.2f} ({sign}{abs(delta):,.2f})"
    )


async def deposit_to_player_game(
    user_id: int,
    amount_syp: Decimal,
    bot
) -> bool:
    """
    تحويل مبلغ من رصيد البوت (SYP) إلى حساب اللاعب في اللعبة (ل.س جديدة).
    النسبة الثابتة: 1 SYP = 1 ل.س جديدة

    🔐 آمن ذرياً (Update 3): يخصم المبلغ مسبقاً قبل استدعاء الـ API،
    فلو فشل الـ API يُعاد الرصيد فوراً. مستحيل ضياع/تضاعف المبلغ.
    """
    tx_id = None
    try:
        logger.info(f"🔁 Starting deposit_to_player for user {user_id}, amount_syp: {amount_syp}")
        user = await asyncio.to_thread(repo.get_user, user_id)
        if not user:
            logger.error(f"⛔ User {user_id} not found")
            return False

        player_id = user.get('player_id')
        if not player_id:
            logger.error(f"⛔ User {user_id} has no player_id")
            return False

        username = user.get('telegram_username') or 'Unknown'

        player_balance_before = await _read_live_ichancy_balance(
            ichancy_api_client.get_player_balance, player_id
        )
        if player_balance_before is None:
            try:
                linked = await asyncio.wait_for(
                    ichancy_api_client.check_player_link(user.get('ichancy_username'), player_id),
                    timeout=10,
                )
            except Exception:
                linked = None
            if linked is not True:
                reason = "player_not_linked" if linked is False else "link_unverified"
                logger.warning("Skipped deposit before reservation: %s", reason)
                if linked is False:
                    await send_game_log_message(
                        bot, f"⚠️ حساب اللاعب <code>{html.escape(str(player_id))}</code> غير مطابق لسجل الوكيل. "
                             f"المستخدم <code>{user_id}</code> • لم يُخصم شيء.", uid=user_id)
                return {'success': False, 'reason': reason}
        agent_balance_before = await _read_live_ichancy_balance(
            ichancy_api_client.get_admin_balance
        )

        # 🌟 النسبة الثابتة 1 SYP = 1 ل.س جديدة للمبلغ النقدي، ويُضاف بونص اللعب تلقائياً حسب إعدادات الأدمن
        cash_amount = int(amount_syp)
        pending_game_credit = sum(
            int(user.get(key) or 0)
            for key in ('cashback_pending_balance', 'checkin_pending_balance', 'promo_pending_balance')
        )
        if cash_amount < 0 or (cash_amount == 0 and pending_game_credit <= 0):
            return {'success': False, 'reason': 'invalid_amount'}

        # 🔐 الخطوة 1: خصم ذري مسبق (قفل الصف + خصم + سجل pending)
        # هذا يحمي من: النقر المزدوج + انقطاع الاتصال
        reserve = await asyncio.to_thread(repo.reserve_game_deposit_atomic, user_id, amount_syp, player_id)
        if not reserve.get('success'):
            reason = reserve.get('reason')
            if reason == 'insufficient':
                old_balance = int(reserve.get('old_balance', 0))
                logger.error(f"⛔ Insufficient bot balance: {old_balance} < {amount_syp}")
                log_text = (
                    f"⛔ <b>فشل شحن اللعبة - رصيد غير كافٍ</b>\n\n"
                    f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                    f"🪙 المبلغ المطلوب: {amount_syp:,} ل.س جديدة\n"
                    f"🚧 رصيد البوت لديك: {old_balance:,} ل.س جديدة\n"
                    f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                )
                await send_game_log_message(bot, log_text)
            else:
                logger.error(f"⛔ reserve_game_deposit_atomic failed: {reason}")
            return False

        tx_id = reserve['tx_id']
        await save_cb_before(tx_id,player_id,player_balance_before)
        bonus_amount = int(reserve.get('bonus_amount') or 0)
        cashback_amount = int(reserve.get('cashback_amount') or 0)
        checkin_amount = int(reserve.get('checkin_amount') or 0)
        promo_amount = int(reserve.get('promo_amount') or 0)
        total_to_game = int(reserve.get('total_to_game') or cash_amount)

        # 🔐 الخطوة 2: iChancy يستخدم الليرة السورية الجديدة بنفس وحدة البوت (1=1).
        api_total_to_game = total_to_game
        logger.info(f"📬 Calling API depositToPlayer: player_id={player_id}, amount_new={api_total_to_game}")
        deposit_result = await ichancy_api_client.deposit_to_player(
            player_id=player_id,
            amount=api_total_to_game
        )

        if not deposit_result or not deposit_result.get('success'):
            error_msg = deposit_result.get('message', 'Unknown error') if deposit_result else 'No response from API'
            logger.error(f"⛔ depositToPlayer API failed: {error_msg}")
            if deposit_result and deposit_result.get('uncertain'):
                # لا نعيد الرصيد تلقائياً لأن API قد يكون نفذ الشحن لكن التحقق من الرصيد فشل/تأخر.
                # نترك المعاملة pending للمراجعة اليدوية حتى لا يحدث شحن فعلي + رد رصيد للمستخدم.
                log_text = (
                    f"🚧 <b>شحن لعبة غير مؤكد ويحتاج مراجعة</b>\n\n"
                    f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                    f"🕹️ حساب اللعبة: {player_id}\n"
                    f"🪙 المبلغ النقدي: {cash_amount:,} ل.س جديدة\n"
                    f"🧧 البونص المرفق: {bonus_amount:,} ل.س جديدة\n"
                    f"🎟️ رصيد الأكواد المستخدم: {promo_amount:,} ل.س جديدة\n"
                    f"🕹️ الإجمالي المطلوب: {total_to_game:,} ل.س جديدة\n"
                    f"🚧 السبب: {error_msg}\n"
                    f"📍 المعاملة بقيت pending: <code>#{tx_id}</code>"
                )
                await notify_admins(bot, log_text)
                await send_game_log_message(bot, log_text)
                return {'success': False, 'uncertain': True, 'tx_id': tx_id, 'message': error_msg}
            # 🔐 إعادة الرصيد فوراً بعد فشل مؤكد للـ API
            await asyncio.to_thread(repo.revert_game_transaction, tx_id)
            log_text = (
                f"⛔ <b>فشل شحن اللعبة - خطأ API (تم إعادة الرصيد)</b>\n\n"
                f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                f"🕹️ حساب اللعبة: {player_id}\n"
                f"🪙 المبلغ النقدي: {cash_amount:,} ل.س جديدة\n"
                f"🧧 البونص المرفق: {bonus_amount:,} ل.س جديدة\n"
                f"🎟️ رصيد الأكواد المستخدم: {promo_amount:,} ل.س جديدة\n"
                f"🕹️ الإجمالي للعبة: {total_to_game:,} ل.س جديدة\n"
                f"🔻 الخطأ: {error_msg}\n"
                f"🔁 تم إعادة الرصيد النقدي والبونص للمستخدم\n"
                f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            await send_game_log_message(bot, log_text)
            return False

        # 🔐 الخطوة 3: نجح الـ API → تأكيد العملية + تفعيل البونص النشط + تحديث رصيد اللعبة محلياً
        confirmation = await asyncio.to_thread(
            repo.confirm_reserved_game_deposit, tx_id, api_total_to_game
        )
        if not isinstance(confirmation, dict) or not confirmation.get('success'):
            error_msg = (confirmation or {}).get('reason', 'database_confirmation_failed') if isinstance(confirmation, dict) else 'database_confirmation_failed'
            logger.error("iChancy deposit succeeded but local confirmation failed for tx #%s: %s", tx_id, error_msg)
            alert_text = (
                "🚧 <b>شحن iChancy نُفّذ لكن تأكيد قاعدة البيانات تعذّر</b>\n\n"
                f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                f"🕹️ حساب اللعبة: {player_id}\n"
                f"📍 المعاملة المعلّقة: <code>#{tx_id}</code>\n"
                "لم تتم إعادة الرصيد تلقائياً؛ يلزم التحقق اليدوي لتجنب تكرار الشحن."
            )
            await notify_admins(bot, alert_text)
            await send_game_log_message(bot, alert_text)
            return {'success': False, 'uncertain': True, 'tx_id': tx_id, 'message': str(error_msg)}

        logger.info(f"✔️ depositToPlayer successful for user {user_id} (tx #{tx_id})")
        player_balance_after = await _read_live_ichancy_balance(
            ichancy_api_client.get_player_balance, player_id
        )
        agent_balance_after = await _read_live_ichancy_balance(
            ichancy_api_client.get_admin_balance
        )
        balance_details = (
            _balance_transition("👤 <b>رصيد حساب اللاعب في iChancy</b>", player_balance_before, player_balance_after)
            + _balance_transition("🏦 <b>رصيد الكاشير (الوكيل)</b>", agent_balance_before, agent_balance_after)
        )
        extras = ' • '.join(f"{name} {value:,}" for name, value in (
            ('بونص',bonus_amount),('أكواد',promo_amount),('تعويض',cashback_amount),('حضور',checkin_amount)
        ) if value)
        breakdown = f"\nنقدي {cash_amount:,} • {extras}" if extras else ''
        log_text = (
            f"📒 <b>سجل iChancy</b> — شحن #{tx_id}\n━━━━━━━━━━━━━━━\n"
            f"👤 {html.escape(str(username))} • <code>{user_id}</code>\n"
            f"🎮 حساب iChancy: <code>{html.escape(str(user.get('ichancy_username') or '—'))}</code> • <code>{player_id}</code>\n"
            f"━━━━━━━━━━━━━━━\n💵 المبلغ: <b>{api_total_to_game:,}</b> ل.س\n📌 الحالة: ✅ مكتملة\n━━━━━━━━━━━━━━━"
            f"{breakdown}{balance_details}\n👛 البوت {int(confirmation.get('bot_balance') or 0):,} ل.س"
            f"{await last_deposit(user_id)}"
        )
        await send_game_log_message(bot, log_text,uid=user_id)
        return {
            'success': True,
            'cash_amount': cash_amount,
            'bonus_amount': bonus_amount,
            'cashback_amount': cashback_amount,
            'checkin_amount': checkin_amount,
            'promo_amount': promo_amount,
            'total_to_game': api_total_to_game,
            'tx_id': tx_id,
            'bot_balance': confirmation.get('bot_balance'),
            'game_balance': confirmation.get('game_balance'),
            'game_bonus_amount': confirmation.get('game_bonus_amount'),
        }

    except Exception as e:
        logger.error(f"⛔ Exception in deposit_to_player: {e}", exc_info=True)
        log_text = (
            f"🚧 <b>خطأ استثناء في شحن اللعبة</b>\n\n"
            f"🧑‍💼 المستخدم ID: {user_id}\n"
            f"🪙 المبلغ: {amount_syp:,} ل.س جديدة\n"
            f"⛔ الخطأ: {str(e)}\n"
            f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        await send_game_log_message(bot, log_text)
        if tx_id is not None:
            try:
                still_pending = await asyncio.to_thread(repo.is_transaction_pending, tx_id)
            except Exception:
                still_pending = True
            if still_pending:
                await notify_admins(bot, log_text + f"\n📍 المعاملة بقيت معلّقة: <code>#{tx_id}</code>")
                return {'success': False, 'uncertain': True, 'tx_id': tx_id, 'message': str(e)}
        return False



async def withdraw_from_player_game(
    user_id: int,
    amount_nsp: Decimal,
    bot,
    *,
    player_balance_before=None,
    audit_balances=True,
) -> bool:
    """سحب مبلغ من حساب اللاعب بالليرة الجديدة إلى رصيد البوت 1=1.

    🔐 آمن ذرياً (Update 3): نسجل المعاملة pending أولاً، ثم نستدعي الـ API،
    ثم نضيف الرصيد فقط عند النجاح. مستحيل ضياع/تضاعف المبلغ.
    🌟 (Rollover Guard): يمنع السحب إذا كان هناك بونص محجوز لم يتم تدويره.
    """
    tx_id = None
    try:
        logger.info(f"🔁 Starting withdraw_from_player for user {user_id}, amount_nsp: {amount_nsp}")
        user = await asyncio.to_thread(repo.get_user, user_id)
        if not user:
            logger.error(f"⛔ User {user_id} not found")
            return False

        player_id = user.get('player_id')
        if not player_id:
            logger.error(f"⛔ User {user_id} has no player_id")
            return False

        username = user.get('telegram_username') or 'Unknown'

        # 🧧 لا يوجد تدوير الآن: بونص اللعبة النشط يُخصم من مبلغ السحب عند التسوية.

        if audit_balances or player_balance_before is None:
            player_balance_before = await _read_live_ichancy_balance(
                ichancy_api_client.get_player_balance, player_id
            )
        agent_balance_before = (
            await _read_live_ichancy_balance(ichancy_api_client.get_admin_balance)
            if audit_balances else None
        )

        # iChancy ورصيد البوت يستخدمان الليرة السورية الجديدة بنفس الوحدة.
        amount_syp = int(amount_nsp)

        # 🔐 الخطوة 1: تسجيل المعاملة pending كدليل على العملية الجارية
        # (الرصيد لا يُضاف هنا بعد؛ يُضاف فقط عند نجاح الـ API)
        tx_id = await asyncio.to_thread(repo.create_transaction, telegram_id=str(user_id),
            tx_type='withdraw_from_game',
            amount=amount_syp,
            payment_method='game',
            transfer_number=f'Withdrawing {int(amount_nsp)} ل.س جديدة from player {player_id}',
            status='pending'
        )

        await save_cb_before(tx_id,player_id,player_balance_before)
        # 🔐 الخطوة 2: استدعاء iChancy API
        logger.info(f"📨 Calling API withdrawFromPlayer: player_id={player_id}, amount_nsp={int(amount_nsp)}")
        withdraw_result = await ichancy_api_client.withdraw_from_player(
            player_id=player_id,
            amount=int(amount_nsp)
        )

        if not withdraw_result or not withdraw_result.get('success'):
            error_msg = withdraw_result.get('message', 'Unknown error') if withdraw_result else 'No response'
            logger.error(f"⛔ withdrawFromPlayer API failed: {error_msg}")
            if withdraw_result and withdraw_result.get('uncertain'):
                # The request may have completed before the transport failed. Keep it pending.
                alert_text = (
                    "🚧 <b>سحب iChancy غير مؤكد — يحتاج مطابقة</b>\n\n"
                    f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                    f"🕹️ حساب اللعبة: {player_id}\n"
                    f"🪙 المبلغ: {int(amount_nsp):,} ل.س جديدة (NPS)\n"
                    f"📍 المعاملة بقيت معلّقة: <code>#{tx_id}</code>\n"
                    f"🔎 السبب: {error_msg}\n"
                    "لا تعيدوا تنفيذ العملية قبل مطابقة رصيد اللاعب وسجل حركات أشانسي."
                )
                await notify_admins(bot, alert_text)
                await send_game_log_message(bot, alert_text)
                return {'success': False, 'uncertain': True, 'tx_id': tx_id, 'message': error_msg}
            # 🔐 تعليم المعاملة كفاشلة دون إضافة رصيد (المبلغ لم يُخصم من اللعبة)
            if tx_id:
                await asyncio.to_thread(repo.update_transaction_status, tx_id, 'failed')
                await asyncio.to_thread(repo.update_transaction_rejection_reason, tx_id, f'iChancy API failed: {error_msg}')
            log_text = (
                f"⛔ <b>فشل السحب من اللعبة - خطأ API</b>\n\n"
                f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                f"🕹️ حساب اللعبة: {player_id}\n"
                f"🪙 المبلغ: {int(amount_nsp):,} ل.س جديدة\n"
                f"🔻 الخطأ: {error_msg}\n"
                f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            await send_game_log_message(bot, log_text)
            return False

        # 🔐 الخطوة 3: نجح الـ API → إضافة كامل المبلغ لرصيد البوت
        settlement = await asyncio.to_thread(repo.settle_game_withdraw_with_active_bonus, user_id, amount_nsp, tx_id=tx_id)
        if not settlement.get('ok'):
            logger.error(f"⛔ settlement failed after iChancy withdraw: {settlement}")
            alert_text = (
                "🚧 <b>iChancy أكد السحب لكن تسوية البوت فشلت</b>\n\n"
                f"🧑‍💼 المستخدم: {username} ({user_id})\n"
                f"🕹️ حساب اللعبة: {player_id}\n"
                f"🪙 المبلغ المؤكد سحبه: {int(amount_nsp):,} ل.س جديدة (NPS)\n"
                f"📍 المعاملة المعلّقة: <code>#{tx_id}</code>\n"
                "يلزم استكمال إضافة الرصيد بعد التحقق؛ لا تعيدوا طلب السحب من iChancy."
            )
            await notify_admins(bot, alert_text)
            await send_game_log_message(bot, alert_text)
            return {
                'success': False,
                'uncertain': True,
                'withdrawal_confirmed': True,
                'amount': int(amount_nsp),
                'reason': 'settlement_failed',
                'tx_id': tx_id,
            }
        cash_credited = int(settlement.get('cash_credited') or 0)
        bonus_deducted = int(settlement.get('bonus_deducted') or 0)
        logger.info(f"✔️ withdrawFromPlayer successful for user {user_id}")
        if audit_balances:
            player_balance_after = await _read_live_ichancy_balance(
                ichancy_api_client.get_player_balance, player_id
            )
            agent_balance_after = await _read_live_ichancy_balance(ichancy_api_client.get_admin_balance)
            balance_details = (
                _balance_transition("👤 <b>رصيد حساب اللاعب في iChancy</b>", player_balance_before, player_balance_after)
                + _balance_transition("🏦 <b>رصيد الكاشير (الوكيل)</b>", agent_balance_before, agent_balance_after)
            )
        else:
            balance_details = "\nℹ️ تمت تسوية الرصيد ضمن عملية سحب جماعي مؤكدة من iChancy."
        log_text = (
            f"📒 <b>سجل iChancy</b> — سحب #{tx_id}\n━━━━━━━━━━━━━━━\n"
            f"👤 {html.escape(str(username))} • <code>{user_id}</code>\n"
            f"🎮 حساب iChancy: <code>{html.escape(str(user.get('ichancy_username') or '—'))}</code> • <code>{player_id}</code>\n"
            f"━━━━━━━━━━━━━━━\n💵 المبلغ: <b>{int(amount_nsp):,}</b> ل.س\n📌 الحالة: ✅ مكتملة\n━━━━━━━━━━━━━━━"
            f"{balance_details}\n👛 البوت {int(settlement.get('old_balance') or 0):,} ← {int(settlement.get('new_balance') or 0):,} ل.س (+{cash_credited:,})"
        )
        await send_game_log_message(bot, log_text,uid=user_id)
        return {'success': True, **settlement}

    except Exception as e:
        logger.error(f"⛔ Exception in withdraw_from_player: {e}", exc_info=True)
        log_text = (
            f"🚧 <b>خطأ استثناء في سحب اللعبة</b>\n\n"
            f"🧑‍💼 المستخدم ID: {user_id}\n"
            f"🪙 المبلغ: {amount_nsp:,} ل.س جديدة\n"
            f"⛔ الخطأ: {str(e)}\n"
            f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        await send_game_log_message(bot, log_text)
        if tx_id is not None:
            try:
                still_pending = await asyncio.to_thread(repo.is_transaction_pending, tx_id)
            except Exception:
                still_pending = True
            if still_pending:
                await notify_admins(bot, log_text + f"\n📍 المعاملة بقيت معلّقة: <code>#{tx_id}</code>")
                return {'success': False, 'uncertain': True, 'tx_id': tx_id, 'message': str(e)}
        return False



def get_syriatel_auto_config():
    """إعدادات Syriatel؛ وجهة المجموعة الصريحة في البيئة تتقدم على قيمة DB قديمة."""
    try:
        bs = repo.get_bot_settings() or {}
    except Exception:
        bs = {}
    mode = str(bs.get('syriatel_auto_mode') or getattr(settings, 'SYRIATEL_AUTO_MODE', 'off') or 'off').strip()
    if mode not in ('off', 'verify_only', 'auto_approve'):
        mode = 'off'
    channel_id = str(getattr(settings, 'SYRIATEL_REVIEW_GROUP_ID', '') or (None if getattr(settings,'SYRIATEL_REVIEW_GROUP_ID_BOUND',False) else bs.get('syriatel_auto_channel_id')) or '').strip()
    return mode, channel_id


def get_shamcash_auto_config():
    """إعدادات ShamCash؛ وجهة المجموعة الصريحة في البيئة تتقدم على قيمة DB قديمة."""
    try:
        bs = repo.get_bot_settings() or {}
    except Exception:
        bs = {}
    mode = str(bs.get('shamcash_auto_mode') or getattr(settings, 'SHAM_CASH_AUTO_MODE', 'off') or 'off').strip()
    if mode not in ('off', 'verify_only', 'auto_approve'):
        mode = 'off'
    channel_id = str(getattr(settings, 'SHAM_CASH_REVIEW_GROUP_ID', '') or (None if getattr(settings,'SHAM_CASH_REVIEW_GROUP_ID_BOUND',False) else bs.get('shamcash_auto_channel_id')) or '').strip()
    return mode, channel_id


async def send_syriatel_auto_message(bot, text):
    """إرسال إشعار لقناة Syriatel Auto الخاصة إن وُجدت."""
    _, channel_id = get_syriatel_auto_config()
    if not channel_id:
        return False
    try:
        await bot.send_message(chat_id=channel_id, text=text, parse_mode="HTML")
        return True
    except Exception as e:
        logger.warning(f"Syriatel auto channel send failed: {e}")
        return False


async def send_shamcash_auto_message(bot, text):
    """إرسال إشعار قناة ShamCash Auto الاختيارية."""
    _, channel_id = get_shamcash_auto_config()
    if not channel_id:
        return False
    try:
        await bot.send_message(chat_id=channel_id, text=text, parse_mode="HTML")
        return True
    except Exception as e:
        logger.warning(f"ShamCash auto channel send failed: {e}")
        return False


async def auto_approve_cash_deposit(bot, tx_id, external_ref=None, provider_label='Syriatel Cash', reviewer='auto_syriatel'):
    """قبول إيداع نقدي تلقائياً بعد تحقق API، مع نفس منطق البونصات الرئيسي."""
    tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
    if not tx or tx.get('status') != 'pending':
        return {'ok': False, 'reason': 'not_pending'}
    deposit_amount = int(float(tx.get('amount') or 0))
    payment_method = str(tx.get('payment_method') or '').strip().lower()
    is_shamcash = payment_method in {'sham_syp', 'sham_usd'}
    is_syriatel = payment_method == 'syriatel'
    try:
        player_before = await asyncio.to_thread(repo.get_user, tx['user_telegram_id'])
    except Exception as exc:
        logger.warning("Could not read player snapshot before tx #%s: %s", tx_id, exc)
        player_before = None
    cashier_before = None
    cashier_after = None
    cashier_address = ''
    if is_shamcash:
        cashier_address = str(
            tx.get('payment_destination')
            or getattr(settings, 'SHAM_CASH_API_QUERY', '')
            or ''
        ).strip()
        try:
            cashier_before = await get_shamcash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read ShamCash balance before tx #%s: %s", tx_id, exc)
    elif is_syriatel:
        cashier_address = str(
            tx.get('payment_destination')
            or getattr(settings, 'SYRIATEL_CASH_NUMBERS', '')
            or ''
        ).split(',')[0].strip()
        try:
            cashier_before = await get_syriatel_cash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read Syriatel Cash balance before tx #%s: %s", tx_id, exc)

    # منع إعادة استخدام نفس رقم العملية
    if external_ref and await asyncio.to_thread(repo.is_external_ref_used, external_ref, exclude_tx_id=tx_id):
        return {'ok': False, 'reason': 'external_ref_used'}
    if external_ref:
        await asyncio.to_thread(repo.set_transaction_external_ref, tx_id, external_ref)

    # أفضل بونص عام/فلاش
    bonus_info = await asyncio.to_thread(repo.calculate_best_deposit_bonus, deposit_amount, tx.get('payment_method'), tx.get('user_telegram_id'))
    public_bonus_amount = int(bonus_info.get('bonus_amount') or 0)
    bonus_rule = bonus_info.get('rule')

    # بونص VIP + مكافأة الترقية كما في قبول الأدمن
    vip_deposit_bonus = 0
    vip_deposit_pct = 0
    vip_upgrade = {'upgraded': False}
    try:
        vip_settings = await asyncio.to_thread(repo.get_vip_settings)
        tiers = vip_settings.get('tiers', [])
        if vip_settings.get('vip_enabled', True) and tiers:
            total_before = await asyncio.to_thread(repo.get_user_total_deposits, tx['user_telegram_id'])
            old_vip_info = await asyncio.to_thread(repo.get_vip_tier_info, total_before, tiers)
            new_vip_info = await asyncio.to_thread(repo.get_vip_tier_info, total_before + deposit_amount, tiers)
            vip_deposit_pct = float(old_vip_info.get('current_bonus_pct') or 0)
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
        logger.error(f"Auto Syriatel VIP calc error: {e}")

    vip_upgrade_reward = int(vip_upgrade.get('reward') or 0) if vip_upgrade.get('upgraded') else 0
    bonus_amount = public_bonus_amount + vip_deposit_bonus + vip_upgrade_reward

    result = await asyncio.to_thread(repo.approve_deposit_atomic, telegram_id=tx['user_telegram_id'],
        deposit_amount=deposit_amount,
        bonus_amount=bonus_amount,
        tx_id=tx_id,
        reviewed_by=reviewer,
        new_vip_tier=int(vip_upgrade.get('new_tier_index')) if vip_upgrade.get('upgraded') else None,
        public_bonus_amount=public_bonus_amount,
        first_deposit_bonus=bool(bonus_rule and bonus_rule.get('first_deposit_only')),
        wheel_bonus_percent=bonus_info.get('wheel_bonus_percent')
    )
    if not result.get('ok') or result.get('already_approved'):
        return {'ok': False, 'reason': result.get('reason') or 'approve_failed'}
    if is_shamcash:
        try:
            cashier_after = await get_shamcash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read ShamCash balance after tx #%s: %s", tx_id, exc)
    elif is_syriatel:
        try:
            cashier_after = await get_syriatel_cash_balance(cashier_address)
        except Exception as exc:
            logger.warning("Could not read Syriatel Cash balance after tx #%s: %s", tx_id, exc)
    if vip_upgrade.get('upgraded'):
        try:
            await asyncio.to_thread(DatabaseManager.execute_query, "UPDATE users SET vip_tier = %s WHERE telegram_id = %s",
                (int(vip_upgrade.get('new_tier_index') or 0), str(tx['user_telegram_id']))
            )
            await bot.send_message(
                chat_id=tx['user_telegram_id'],
                text=(
                    f"✨ <b>مبروك! تمت ترقيتك إلى {vip_upgrade.get('new_tier')}!</b>\n\n"
                    f"🔷 مكافأة الترقية: <code>{vip_upgrade_reward:,} ل.س</code>\n"
                    "(أُضيفت لرصيد المكافآت 🧧 للاستخدام في اللعبة)"
                ),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.warning(f"Auto {provider_label} VIP notify/update failed: {e}")

    # الإحالات: تفعيل فقط، أرباحها أسبوعية من خسائر اللعبة
    if await asyncio.to_thread(repo.are_referrals_enabled):
        try:
            newly_activated_referrer = await asyncio.to_thread(repo.activate_referral_if_needed, tx['user_telegram_id'])
            if newly_activated_referrer:
                active_count = await asyncio.to_thread(repo.get_active_referrals_count, newly_activated_referrer)
                with suppress(Exception):
                    await bot.send_message(
                        chat_id=newly_activated_referrer,
                        text=(
                            "✨ <b>إحالة نشطة جديدة!</b>\n\n"
                            "قام أحد أصدقائك بإكمال أول إيداع مقبول.\n"
                            f"✔️ إحالاتك النشطة الآن: <code>{active_count}</code>\n"
                            "🔆 أرباح الإحالات تُحسب أسبوعياً من خسارة المحالين في اللعبة."
                        ),
                        parse_mode="HTML"
                    )
        except Exception as e:
            logger.warning(f"Auto {provider_label} referral activation failed: {e}")

    user = await asyncio.to_thread(repo.get_user, tx['user_telegram_id'])
    await bot.send_message(
        chat_id=tx['user_telegram_id'],
        text=deposit_notice(result, f"#{tx_id} · {provider_label} · {external_ref or '—'}"),
        reply_markup=get_deposit_followup_keyboard(), parse_mode="HTML",
    )
    await mark_deposit_prompt(bot, tx['user_telegram_id'])
    auto_log_text = (
        f"✅ <b>إيداع مُتحقَّق منه تلقائياً</b> — {provider_label}\n"
        f"🆔 طلب <code>#{tx_id}</code>\n━━━━━━━━━━━━━━━\n"
        f"👤 آيدي <code>{tx['user_telegram_id']}</code>\n"
        f"🧾 رقم العملية: <code>{html.escape(str(external_ref or '—'))}</code>\n"
        f"🪙 المبلغ: {_fmt_syp_dual(deposit_amount)}\n"
        f"🧧 البونص: <code>{bonus_amount:,} ل.س جديدة</code>"
    )
    bonus_audit_lines = []
    if public_bonus_amount > 0 and bonus_rule:
        bonus_audit_lines.append(
            f"• بونص العرض: <code>{public_bonus_amount:,} ل.س جديدة</code> — "
            f"<code>{html.escape(str(bonus_rule.get('title') or 'عرض'))}</code>"
        )
    if vip_deposit_bonus > 0:
        bonus_audit_lines.append(f"• بونص VIP: <code>{vip_deposit_bonus:,} ل.س جديدة</code> (<code>{vip_deposit_pct:g}%</code>)")
    if vip_upgrade_reward > 0:
        bonus_audit_lines.append(f"• مكافأة ترقية VIP: <code>{vip_upgrade_reward:,} ل.س جديدة</code>")
    if bonus_amount > 0:
        auto_log_text += "\n🎁 <b>تفصيل مكونات البونص</b>\n" + ("\n".join(bonus_audit_lines) or "• تفاصيل العرض غير متاحة")
    try:
        auto_log_text += await build_deposit_audit_block(
            tx,
            result,
            user_before=player_before,
            user_after=user,
            cashier_before=cashier_before,
            cashier_after=cashier_after,
        )
    except Exception as exc:
        logger.warning("Could not build deposit audit report for tx #%s: %s", tx_id, exc)
    # إرسال إشعار القبول النهائي إلى قناة مزود الدفع نفسه، وليس دائماً إلى قناة Syriatel.
    if is_shamcash:
        await send_shamcash_auto_message(bot, group_text(auto_log_text))
    else:
        await send_log_message(bot, auto_log_text)
        await send_syriatel_auto_message(bot, auto_log_text)
    return {'ok': True, 'bonus_amount': bonus_amount, 'new_balance': safe_balance(user)}


async def auto_approve_syriatel_deposit(bot, tx_id, external_ref=None):
    """Compatibility wrapper for existing Syriatel callers."""
    return await auto_approve_cash_deposit(bot, tx_id, external_ref, 'Syriatel Cash', 'auto_syriatel')


async def auto_approve_shamcash_deposit(bot, tx_id, external_ref=None):
    """Compatibility wrapper for ShamCash automatic approval."""
    return await auto_approve_cash_deposit(bot, tx_id, external_ref, 'ShamCash', 'auto_shamcash')

# معالجات القوائم الرئيسية
# ================================================================

@router.callback_query(F.data == "back_to_main_menu")
async def back_to_main_menu_callback(callback: CallbackQuery, state: FSMContext):
    # ✔️ مسح أي حالة جارية (إيداع/سحب/هدية) لمنع بقاء المستخدم عالقاً
    await state.clear()

    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)

    if not user:
        await safe_edit_text(
            callback.message,
            "👋 <b>مرحباً بك!</b>\n\n"
            "يبدو أنك لم تبدأ استخدام البوت بعد.\n"
            "اضغط /start للمتابعة.",
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    bot_balance = safe_balance(user)
    game_balance = await asyncio.to_thread(repo.get_user_game_balance, telegram_id)
    affiliate_balance = int(user.get('affiliate_balance') or 0)
    affiliate_line = f"🤝 <b>أرباح الإحالات:</b><code>{affiliate_balance:,} ل.س جديدة</code>\n" if affiliate_balance > 0 else ""
    balance_text = (
        f"🔷 <b>رصيد البوت:</b><code>{format_new(bot_balance)} ل.س جديدة</code>\n"
        f"{affiliate_line}"
        f"🕹️ <b>رصيد iChancy:</b><code>{game_balance:,} ل.س جديدة</code>\n\n"
        " <i>اختر الخدمة المطلوبة:</i>"
    )

    await safe_edit_text(
        callback.message,
        balance_text,
        reply_markup=get_user_menu_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "ichancy_menu")
async def ichancy_menu_callback(callback: CallbackQuery):
    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)

    if not user:
        await callback.message.edit_text("⚠️ <b>ما لقينا حسابك</b>\n\nابدأ من جديد باستخدام /start.", parse_mode="HTML")
        await callback.answer()
        return

    if user.get('ichancy_username'):
        player_id = user.get('player_id')
        api_balance = await ichancy_api_client.get_player_balance(player_id)
        if api_balance is not None:
            display_balance = int(api_balance)
            await asyncio.to_thread(repo.update_user_game_balance, telegram_id, display_balance)
        else:
            display_balance = await asyncio.to_thread(repo.get_user_game_balance, telegram_id)

        status_text = (
            "🧭️ <b>حساب iChancy الخاص بك:</b>\n\n"
            f"🧑‍💼 <b>اسم المستخدم:</b><code>{user['ichancy_username']}</code>\n"
            f"📨 <b>الإيميل:</b><code>{user['ichancy_email']}</code>\n"
            f"🔐 <b>كلمة المرور:</b><code>{user['ichancy_password']}</code>\n"
            f"🔖 <b>معرف اللاعب (Player ID):</b><code>{player_id}</code>\n\n"
            f"🪙 <b>رصيد iChancy الفعلي:</b><code>{display_balance:,} ل.س جديدة</code>"
        )
        await callback.message.edit_text(status_text, reply_markup=get_ichancy_submenu(has_account=True), parse_mode="HTML")
    else:
        text = "🚧 <b>ليس لديك حساب iChancy مرتبط بعد!</b>\n\nأنشئ حساباً جديداً واربطه بالبوت بضغطة زر:"
        await callback.message.edit_text(text, reply_markup=get_ichancy_submenu(has_account=False), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "create_ichancy_account")
async def create_ichancy_account_callback(callback: CallbackQuery, state: FSMContext):
    # Begin authentication while the user is entering their credentials, so a
    # cold/expired agent token does not add a sign-in round trip at submit time.
    asyncio.create_task(_warm_ichancy_session())
    # المسار الاحترافي الجديد: بيانات مقترحة + زر «أوافق» أو «تغيير البيانات».
    from telegram_bot.handlers.onboarding import show_account_proposal
    await show_account_proposal(callback.message, callback.from_user, state, edit=True)
    await callback.answer()


async def _warm_ichancy_session():
    try:
        await ichancy_api_client.login_agent()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Background iChancy authentication warm-up failed")


@router.message(BotStates.entering_ichancy_username)
async def process_ichancy_username(message: Message, state: FSMContext):
    username = message.text.strip().lower()
    if not username.isalnum():
        await message.answer("⛔ <b>اسم المستخدم غير صالح</b>\n\nاستخدم أحرفاً إنجليزية وأرقاماً فقط، بلا مسافات، ثم أعد إدخاله.", parse_mode="HTML")
        return
    await state.update_data(ichancy_username=username)
    await message.answer("🔐 <b>كلمة مرور الحساب</b>\n\nأرسل كلمة المرور لإكمال إنشاء الحساب.", parse_mode="HTML")
    await state.set_state(BotStates.entering_ichancy_password)


@router.message(BotStates.entering_ichancy_password)
async def process_ichancy_password(message: Message, state: FSMContext):
    password = message.text.strip()
    data = await state.get_data()
    username = data.get('ichancy_username')
    telegram_id = str(message.from_user.id)

    email = f"{username}@gmail.com"
    await message.answer("⏳ <b>إنشاء حساب iChancy</b>\n\nعم ننشئ الحساب، استنى شوي…", parse_mode="HTML")

    result = await ichancy_api_client.register_account(username, password, email)

    retry_count = 0
    error_text = str(result.get('error', '')).lower() if isinstance(result, dict) else ''
    retryable_registration_error = any(
        marker in error_text
        for marker in ('already exists', 'already registered', 'duplicate', 'مسجل مسبقاً', 'موجود مسبقاً')
    )
    # A single random-suffix retry handles a username collision in the normal
    # case. Repeated remote attempts can otherwise make account creation feel
    # stuck without materially improving the chance of success.
    while not result['success'] and retryable_registration_error and retry_count < 1:
        retry_count += 1
        random_suffix = ''.join(random.choices(string.digits, k=5))
        username = f"{data.get('ichancy_username')}{random_suffix}"
        email = f"{username}@gmail.com"
        result = await ichancy_api_client.register_account(username, password, email)
        error_text = str(result.get('error', '')).lower() if isinstance(result, dict) else ''
        retryable_registration_error = any(
            marker in error_text
            for marker in ('already exists', 'already registered', 'duplicate', 'مسجل مسبقاً', 'موجود مسبقاً')
        )

    if result['success']:
        player_id = result.get('player_id')
        if not player_id:
            # The registration endpoint can succeed before its search index
            # exposes the new player. Do not make the user wait for retries.
            await asyncio.to_thread(repo.update_user_ichancy_details, telegram_id, username, password, email, None)

            async def sync_player_id_later():
                try:
                    synced_player_id = await ichancy_api_client.get_player_id(username)
                    if synced_player_id:
                        await asyncio.to_thread(repo.update_user_ichancy_details, telegram_id, username, password, email, synced_player_id
                        )
                        logger.info("iChancy player id synchronized for %s", username)
                except Exception:
                    logger.exception("Delayed iChancy player id synchronization failed for %s", username)

            asyncio.create_task(sync_player_id_later())

        if player_id:
            await asyncio.to_thread(repo.update_user_ichancy_details, telegram_id, username, password, email, player_id)
            stored_user = await asyncio.to_thread(repo.get_user, telegram_id) or {}
            success_text = (
                "✔️ <b>تم إنشاء وربط الحساب بنجاح!</b>\n\n"
                f"🧑‍💼 <b>اسم الدخول:</b><code>{html.escape(str(username))}</code>\n"
                f"🔐 <b>كلمة المرور:</b><code>{html.escape(str(password))}</code>\n"
                f"📨 <b>الإيميل المسجل:</b><code>{html.escape(str(email))}</code>\n"
                f"🔖 <b>معرف اللاعب:</b><code>{html.escape(str(player_id))}</code>"
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="🧭️ خيارات الحساب", callback_data="ichancy_menu")],
                [premium_button(text="🏡 القائمة الرئيسية", callback_data="back_to_main_menu")]
            ])
            await message.answer(success_text, reply_markup=keyboard, parse_mode="HTML")
            await send_game_log_message(
                message.bot,
                "📒 <b>سجل iChancy</b> — 🆕 حساب جديد\n\n"
                f"👤 {html.escape(message.from_user.username or message.from_user.first_name)} • <code>{telegram_id}</code>\n"
                f"🎮 اسم الحساب: <code>{html.escape(str(username))}</code> • <code>{player_id}</code>\n"
                f"🏦 رصيد الكاشير (الوكيل) الآن: <b>{await cashier_text()}</b>\n🕒 {repo.get_syria_now():%Y-%m-%d %H:%M}", uid=telegram_id
            )
        else:
            await message.answer(
                "🚧 <b>الحساب جاهز، وربط معرّف اللاعب متأخر</b>\n\n"
                f"🧑‍💼 <b>اسم الدخول:</b><code>{html.escape(str(username))}</code>\n"
                f"🔐 <b>كلمة المرور:</b><code>{html.escape(str(password))}</code>\n"
                f"📨 <b>الإيميل:</b><code>{email}</code>\n\n"
                "حاول مجدداً بعد لحظات من قسم 🧭️ حساب iChancy، أو تواصل مع الإدارة لمزامنة المعرّف.",
                reply_markup=get_user_menu_keyboard(message.from_user.id),
                parse_mode="HTML"
            )
            await send_game_log_message(
                message.bot,
                "🚧 <b>تم إنشاء حساب جديد لكن Player ID لم يُجلب بعد</b>\n\n"
                f"🧑‍💼 تيليغرام: @{message.from_user.username if message.from_user.username else message.from_user.first_name}\n"
                f"🔖 Telegram ID: <code>{telegram_id}</code>\n"
                f"🧭 iChancy Username: <code>{html.escape(str(username))}</code>\n"
                f"📨 Email: <code>{email}</code>"
            )
    else:
        error_msg = result.get('error', 'خطأ غير معروف')
        await message.answer(
            f"⛔ <b>تعذّر إنشاء الحساب</b>\n\n"
            f"التفاصيل: <b>{html.escape(str(error_msg))}</b>\n\n"
            "فِيك تعيد المحاولة من القائمة الرئيسية.",
            reply_markup=get_user_menu_keyboard(message.from_user.id),
            parse_mode="HTML"
        )

    await state.clear()


# ================================================================
# 🎡 عجلة الحظ داخل البوت
# ================================================================


def _wheel_bot_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="فتح JudeSpin", web_app=WebAppInfo(url=get_wheel_url()), icon_custom_emoji_id="5859717477860122503", style="success")],
        [
            premium_button(text="📜 الشروط والأحكام", callback_data="wheel_terms"),
            premium_button(text="🎁 الجوائز", callback_data="wheel_prizes")
        ],
        [premium_button(text="🛒 شراء اللفة — 250 ل.س جديدة", callback_data="wheel_buy_spin", style="primary")],
        [premium_button(text="↩️ القائمة الرئيسية", callback_data="back_to_main_menu")],
    ])


def _wheel_prizes_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="فتح JudeSpin", web_app=WebAppInfo(url=get_wheel_url()), icon_custom_emoji_id="5859717477860122503", style="success")],
        [
            premium_button(text="📜 الشروط والأحكام", callback_data="wheel_terms"),
            premium_button(text="↩️ العودة للعجلة", callback_data="wheel_menu")
        ],
        [premium_button(text="🛒 شراء اللفة — 250 ل.س جديدة", callback_data="wheel_buy_spin", style="primary")],
    ])


def _wheel_purchase_confirm_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✅ تأكيد شراء اللفة", callback_data="wheel_buy_confirm")],
        [premium_button(text="↩️ إلغاء", callback_data="wheel_buy_cancel")],
    ])


WHEEL_TERMS = (
    "\n🔓 تُفتح العجلة بعد أن يتجاوز مجموع إيداعاتك المعتمدة 500 ل.س جديدة.\n"
    "🎁 بعد استيفاء الشرط، تحصل على لفة مجانية عند اعتماد إيداعك، بحد أقصى لفة مجانية واحدة في اليوم.\n"
    "🛒 سعر اللفة الإضافية: <b>250 ل.س جديدة</b>."
)


def _wheel_bot_text(state):
    return (
        "🎡 <b>عجلة الحظ</b>\n\n"
        f"🎟️ لفاتك الحالية: {int(state.get('current_spins', 0))}\n"
        f"🆓 لفات مجانية: {int(state.get('free_spins', 0))}\n"
        f"🛒 لفات مشتراة: {int(state.get('paid_spins', 0))}\n"
        f"📊 عدد اللفات المستخدمة: {int(state.get('used_spins', 0))}\n"
        + WHEEL_TERMS
    )


async def _edit_wheel_message(message, text, reply_markup, screen="menu"):
    kwargs = dict(reply_markup=reply_markup, parse_mode="HTML")
    photo = await asyncio.to_thread(repo.wheel_photo, screen)
    if photo and len(text) <= 1024:
        try:
            return await message.edit_media(media=InputMediaPhoto(media=photo, caption=text, parse_mode="HTML"),
                                            reply_markup=reply_markup)
        except Exception as exc:
            logger.warning("Wheel image unavailable for %s: %s", screen, type(exc).__name__)
    if not getattr(message, "photo", None):
        return await message.edit_text(text, **kwargs)
    # Telegram cannot strip media in place. Replace only after sending the text.
    result = await message.answer(text, **kwargs)
    try:
        await message.delete()
    except Exception:
        logger.warning("Could not remove previous wheel photo")
    return result


@router.callback_query(F.data == "wheel_menu")
async def wheel_menu_callback(callback: CallbackQuery):
    state = await asyncio.to_thread(repo.get_wheel_user_state, str(callback.from_user.id), False)
    if not state:
        await safe_answer_callback(callback, "تعذّر تحميل بيانات عجلة الحظ.", show_alert=True)
        return
    text = _wheel_bot_text(state)
    await _edit_wheel_message(callback.message, text, _wheel_bot_keyboard())
    await safe_answer_callback(callback)


@router.callback_query(F.data == "wheel_buy_spin")
async def wheel_buy_spin_callback(callback: CallbackQuery):
    await _edit_wheel_message(
        callback.message,
        "🛒 تأكيد شراء لفة\n\n"
        "سيتم خصم 250 ل.س جديدة من رصيدك وإضافة لفة واحدة إلى محفظتك.\n\n"
        "هل تريد المتابعة؟",
        _wheel_purchase_confirm_keyboard(), "buy"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "wheel_prizes")
async def wheel_prizes_callback(callback: CallbackQuery):
    state = await asyncio.to_thread(repo.get_wheel_user_state, str(callback.from_user.id), False)
    if not state:
        await safe_answer_callback(callback, "تعذّر تحميل الجوائز حالياً.", show_alert=True)
        return
    prizes = state.get('prizes') or []
    type_names = {
        'cash': 'رصيد فوري',
        'bonus_percent': 'بونص على إيداع البوت', 'charge_percent':'بونص شحن iChancy',
        'item':'جائزة عينية','code':'كود نقدي','bot_balance_percent':'بونص فوري من الرصيد',
        'first_deposit_bonus':'بونص أول شحن','loss_cashback':'استرداد خسارة',
        'free_spin': 'لفات مجانية',
        'retry': 'إعادة محاولة',
        'luck': 'حظ أوفر',
        'nothing': 'حظ أوفر بالمرة القادمة',
    }
    lines = ["🎁 الجوائز الموجودة في JudeSpin", "", "كل لفة يتم اختيار نتيجتها عشوائياً من الجوائز المفعّلة حالياً:", ""]
    for index, prize in enumerate(prizes, 1):
        label = html.escape(str(prize.get('label') or 'جائزة'))
        kind = type_names.get(prize.get('type'), prize.get('type') or 'جائزة')
        value = float(prize.get('value') or 0)
        if value and prize.get('type') == 'cash':
            detail = f" — {int(value):,} ل.س جديدة"
        elif value and prize.get('type') in ('bonus_percent','charge_percent','bot_balance_percent','loss_cashback','first_deposit_bonus','luck'):
            detail = f" — {value:g}%"
        elif value and prize.get('type') in ('free_spin', 'retry'):
            detail = f" — {int(value)}"
        else:
            detail = ""
        lines.append(f"{index}. {label}{detail}\n   النوع: {kind}")
    if not prizes:
        lines.append("لا توجد جوائز مفعّلة حالياً.")
    text="\n".join(lines)
    if len(text)>950:
        for i in range(0,len(lines),8):
            await callback.message.answer("\n".join(lines[i:i+8]),parse_mode="HTML",
                                          reply_markup=_wheel_prizes_keyboard() if i+8>=len(lines) else None)
    else:
        await _edit_wheel_message(callback.message,text,_wheel_prizes_keyboard(), "prizes")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "jcb_me")
async def cashback_mine(callback: CallbackQuery):
    from telegram_bot.jude_cashback import player_text
    await safe_answer_callback(callback)
    if callback.message.chat.id == callback.from_user.id:
        await safe_edit_text(callback.message,await player_text(callback.from_user.id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[premium_button(text="🏠 القائمة الرئيسية",callback_data="back_to_main_menu")]]))


@router.callback_query(F.data == "wheel_buy_cancel")
async def wheel_buy_cancel_callback(callback: CallbackQuery):
    state = await asyncio.to_thread(repo.get_wheel_user_state, str(callback.from_user.id), False)
    if not state:
        await safe_answer_callback(callback, "تعذّر تحميل بيانات العجلة.", show_alert=True)
        return
    await _edit_wheel_message(callback.message, _wheel_bot_text(state), _wheel_bot_keyboard(), "cancel")
    await safe_answer_callback(callback, "تم إلغاء الشراء")


@router.callback_query(F.data == "wheel_buy_confirm")
async def wheel_buy_confirm_callback(callback: CallbackQuery):
    await safe_answer_callback(callback, "⏳ جارٍ شراء اللفة...")
    result = await asyncio.to_thread(repo.buy_wheel_spin_atomic, str(callback.from_user.id))
    if result.get('ok'):
        from telegram_bot.game_logs import wheel_event
        await wheel_event(callback.bot,callback.from_user.id,result)
    if not result.get('ok'):
        message = "رصيدك غير كافٍ لشراء اللفة (السعر 250 ل.س جديدة)." if result.get('reason') == 'insufficient_balance' else "تعذّر شراء اللفة الآن."
        await _edit_wheel_message(callback.message, f"⛔ {message}", _wheel_bot_keyboard(), "confirm")
        return
    state = await asyncio.to_thread(repo.get_wheel_user_state, str(callback.from_user.id), False)
    await _edit_wheel_message(
        callback.message,
        "✅ تم شراء لفة بنجاح\n\n"
        f"💳 تم خصم: {result['price']:,} ل.س جديدة\n"
        f"🎟️ لفاتك الحالية: {state.get('current_spins', 0)}",
        _wheel_bot_keyboard(), "confirm"
    )


@router.callback_query(F.data == "wheel_terms")
async def wheel_terms_callback(callback: CallbackQuery):
    await _edit_wheel_message(callback.message,
        "📜 <b>شروط وأحكام JudeSpin</b>\n\n" + WHEEL_TERMS.strip(),
        _wheel_bot_keyboard(), "terms")
    await safe_answer_callback(callback)


# ================================================================
# الإيداع في البوت (مع التحسينات الجديدة)
# ================================================================

_OXAPAY_FINAL_STATUSES = {'paid', 'completed', 'confirmed', 'success', 'successful'}


def get_oxapay_status_keyboard(tx_id, include_cancel=True):
    rows = [[premium_button(text="🔄 التحقق من حالة الدفع", callback_data=f"usdt_check_{int(tx_id)}")]]
    if include_cancel:
        rows.append([premium_button(text="🛑 إلغاء طلب الشحن", callback_data=f"usdt_cancel_{int(tx_id)}")])
    rows.append([premium_button(text="↩️ القائمة الرئيسية", callback_data="back_to_main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _notify_oxapay_admin_review(bot, tx, reason):
    """Escalate OxaPay API/verification exceptions to the configured review channel."""
    tx_id = int(tx.get('id'))
    gateway = html.escape(str(tx.get('payment_network') or tx.get('payment_method') or 'USDT'))
    track_id = html.escape(str(tx.get('oxapay_track_id') or 'غير متوفر'))
    order_id = html.escape(str(tx.get('oxapay_order_id') or f'JUDE-{tx_id}'))
    text = (
        "⚠️ <b>مراجعة يدوية مطلوبة — تعذّر التحقق من OxaPay</b>\n\n"
        f"📍 الطلب: <code>#{tx_id}</code>\n"
        f"🧑‍💼 Telegram ID: <code>{html.escape(str(tx.get('user_telegram_id') or '—'))}</code>\n"
        f"💳 المبلغ المطلوب: <code>{html.escape(str(tx.get('expected_crypto_amount') or tx.get('original_amount') or '—'))} USDT</code>\n"
        f"🪙 الرصيد المكافئ: <code>{int(float(tx.get('amount') or 0)):,} SYP</code>\n"
        f"🧭 الشبكة: <code>{gateway}</code>\n"
        f"🔍 Track ID: <code>{track_id}</code>\n"
        f"🧷 Order ID: <code>{order_id}</code>\n"
        f"📝 السبب: <code>{html.escape(str(reason)[:120])}</code>\n\n"
        "الحالة بقيت معلّقة.\n"
        "✔️ <b>قبول:</b> يعتمد الطلب ويضيف الرصيد بعد مراجعة المشرف.\n"
        "⛔ <b>رفض:</b> يرفض الطلب مع تسجيل السبب.\n"
        "🔄 <b>إعادة التحقق:</b> استعلام من OxaPay فقط؛ لا يضيف الرصيد تلقائياً."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="✔️ قبول", callback_data=f"approve_dep_{tx_id}"),
            premium_button(text="⛔ رفض", callback_data=f"reject_dep_{tx_id}"),
        ],
        [premium_button(text="🔄 إعادة التحقق من OxaPay", callback_data=f"recheck_oxapay_{tx_id}")],
        [premium_button(text="🧑‍💼 تفاصيل المستخدم", callback_data=f"user_details_{tx.get('user_telegram_id')}")],
    ])
    target_chat = oxapay.DEPOSIT_GROUP_ID or getattr(settings, 'DEPOSIT_GROUP_ID', None)
    if target_chat:
        try:
            await bot.send_message(chat_id=target_chat, text=text, reply_markup=keyboard, parse_mode="HTML")
            return True
        except Exception as exc:
            logger.warning("OxaPay review-channel notification failed: %s", type(exc).__name__)
    for admin_id in get_admin_target_chat_ids():
        try:
            await bot.send_message(chat_id=admin_id, text=text, reply_markup=keyboard, parse_mode="HTML")
        except Exception as exc:
            logger.warning("OxaPay admin notification failed for %s (%s)", admin_id, type(exc).__name__)
    return False


def format_oxapay_status(tx, payment):
    status = str(payment.get('status') or 'unknown').strip().lower()
    status_labels = {
        'pending': '⏳ بانتظار الدفع',
        'waiting': '⏳ بانتظار الدفع',
        'paying': '📨 تم رصد الدفع، بانتظار التأكيد',
        'confirming': '🔗 العملية قيد تأكيد الشبكة',
        'processing': '🔄 العملية قيد المعالجة',
        'paid': '✅ تم الدفع',
        'completed': '✅ اكتمل الدفع',
        'confirmed': '✅ تم تأكيد الدفع',
        'failed': '❌ فشل الدفع',
        'expired': '⌛ انتهت صلاحية الطلب',
        'cancelled': '🛑 أُلغي الطلب',
    }
    txs = payment.get('txs') or []
    confirmations = next((item.get('confirmations') for item in txs if isinstance(item, dict) and item.get('confirmations') is not None), None)
    tx_hash = next((item.get('tx_hash') for item in txs if isinstance(item, dict) and item.get('tx_hash')), None)
    extra = ''
    if confirmations is not None:
        extra += f"\n🔗 التأكيدات: <code>{html.escape(str(confirmations))}</code>"
    if tx_hash:
        extra += f"\n🧷 Tx Hash: <code>{html.escape(str(tx_hash))}</code>"
    return (
        "🪙 <b>حالة شحن USDT</b>\n\n"
        f"📍 رقم الطلب: <code>#{int(tx.get('id'))}</code>\n"
        f"💳 المبلغ المطلوب: <code>{html.escape(str(tx.get('expected_crypto_amount') or tx.get('original_amount') or '—'))} USDT</code>\n"
        f"🧭 الشبكة: <code>{html.escape(str(tx.get('payment_network') or tx.get('payment_method') or '—'))}</code>\n"
        f"📈 الحالة الحالية: <b>{status_labels.get(status, html.escape(status))}</b>{extra}"
    ), status


async def _load_owned_oxapay_transaction(callback, tx_id):
    try:
        tx = await asyncio.to_thread(repo.get_transaction_by_id, int(tx_id))
    except (TypeError, ValueError):
        tx = None
    if not tx or str(tx.get('user_telegram_id')) != str(callback.from_user.id):
        await safe_answer_callback(callback, "⛔ هذا الطلب غير موجود أو لا يخص حسابك.", show_alert=True)
        return None
    if tx.get('payment_method') not in ('usdt_polygon', 'usdt_trc', 'usdt_bep'):
        await safe_answer_callback(callback, "⛔ هذا ليس طلب USDT إلكتروني.", show_alert=True)
        return None
    return tx


async def _apply_oxapay_status(bot, tx, payment):
    payload = dict(payment or {})
    payload.setdefault('track_id', tx.get('oxapay_track_id'))
    payload.setdefault('order_id', tx.get('oxapay_order_id'))
    return await asyncio.to_thread(repo.complete_oxapay_payment_atomic, payload)


async def _show_crypto_deposit(callback, tx_id, result):
    await callback.message.edit_text(
        deposit_notice(result, f"USDT #{tx_id}"),
        reply_markup=get_deposit_followup_keyboard(), parse_mode="HTML",
    )
    await mark_deposit_prompt(callback.bot, callback.from_user.id)


@router.callback_query(F.data.startswith("usdt_check_"))
async def check_oxapay_payment_callback(callback: CallbackQuery):
    tx_id = callback.data.replace("usdt_check_", "", 1)
    tx = await _load_owned_oxapay_transaction(callback, tx_id)
    if not tx:
        return
    if tx.get('status') == 'approved':
        await safe_answer_callback(callback, "✅ تم اعتماد هذا الطلب وإضافة الرصيد مسبقاً.", show_alert=True)
        return
    if tx.get('status') != 'pending':
        await safe_answer_callback(callback, f"حالة الطلب: {tx.get('status')}", show_alert=True)
        return
    await safe_answer_callback(callback, "🔄 جاري الاستعلام من شبكة OxaPay...")
    try:
        payment = await oxapay.get_payment_information(tx.get('oxapay_track_id'))
    except Exception as exc:
        logger.warning(f"OxaPay manual status check failed for tx {tx_id}: {exc}")
        await _notify_oxapay_admin_review(callback.bot, tx, f"تعذر الوصول إلى API ({type(exc).__name__})")
        await callback.message.edit_text(
            "⛔ <b>تعذر جلب حالة الدفع حالياً</b>\n\nحاول الضغط على زر التحقق بعد لحظات.",
            reply_markup=get_oxapay_status_keyboard(tx_id), parse_mode="HTML",
        )
        return
    result = await _apply_oxapay_status(callback.bot, tx, payment)
    if result.get('deposit_added'):
        await _show_crypto_deposit(callback, tx_id, result)
        return
    text, status = format_oxapay_status(tx, payment)
    if result.get('reason') == 'amount_mismatch':
        await _notify_oxapay_admin_review(callback.bot, tx, "المبلغ المؤكد من OxaPay لا يطابق مبلغ الطلب")
        text += "\n\n⚠️ المبلغ المستلم لا يطابق المبلغ المطلوب. تواصل مع الدعم قبل إرسال أي مبلغ إضافي."
    elif status in _OXAPAY_FINAL_STATUSES and result.get('already_processed'):
        text += "\n\n✅ تمت معالجة هذا الدفع مسبقاً. افحص رصيدك من القائمة الرئيسية."
    elif status in _OXAPAY_FINAL_STATUSES:
        await _notify_oxapay_admin_review(callback.bot, tx, f"الحالة النهائية {status} لم تُعتمد تلقائياً: {result.get('reason') or 'سبب غير معروف'}")
        text += "\n\n⚠️ تعذّر اعتماد الدفع تلقائياً. أُبلغت الإدارة للمراجعة."
    else:
        text += "\n\nيمكنك إعادة التحقق بعد إتمام التحويل وانتظار تأكيدات الشبكة."
    await callback.message.edit_text(text, reply_markup=get_oxapay_status_keyboard(tx_id), parse_mode="HTML")


@router.callback_query(F.data.startswith("usdt_cancel_"))
async def cancel_oxapay_payment_callback(callback: CallbackQuery):
    tx_id = callback.data.replace("usdt_cancel_", "", 1)
    tx = await _load_owned_oxapay_transaction(callback, tx_id)
    if not tx:
        return
    if tx.get('status') != 'pending':
        await safe_answer_callback(callback, f"لا يمكن إلغاء الطلب؛ حالته الحالية: {tx.get('status')}", show_alert=True)
        return
    await safe_answer_callback(callback, "🔄 يتم التأكد من عدم وصول الدفع قبل الإلغاء...")
    try:
        payment = await oxapay.get_payment_information(tx.get('oxapay_track_id'))
    except Exception as exc:
        logger.warning(f"OxaPay cancel precheck failed for tx {tx_id}: {exc}")
        await _notify_oxapay_admin_review(callback.bot, tx, f"تعذر الوصول إلى API أثناء التحقق قبل الإلغاء ({type(exc).__name__})")
        await callback.message.edit_text(
            "⛔ <b>تعذر التحقق من حالة الدفع</b>\n\nلم يتم إلغاء الطلب لحماية أموالك. حاول بعد لحظات.",
            reply_markup=get_oxapay_status_keyboard(tx_id), parse_mode="HTML",
        )
        return
    status = str(payment.get('status') or '').strip().lower()
    if status in _OXAPAY_FINAL_STATUSES:
        result = await _apply_oxapay_status(callback.bot, tx, payment)
        if result.get('deposit_added'):
            await _show_crypto_deposit(callback, tx_id, result)
            return
        if result.get('already_processed'):
            await callback.message.edit_text(
                "✅ <b>تم العثور على عملية دفع مكتملة</b>\n\n"
                "تمت معالجة الشحن أو أن الطلب بانتظار اعتماد الرصيد.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML",
            )
            return
        text, _ = format_oxapay_status(tx, payment)
        await _notify_oxapay_admin_review(
            callback.bot,
            tx,
            f"دفعة بحالة نهائية لم تُعتمد أثناء التحقق قبل الإلغاء: {result.get('reason') or 'سبب غير معروف'}",
        )
        await callback.message.edit_text(
            text + "\n\n⚠️ <b>تعذّر اعتماد المبلغ تلقائياً</b>\n\n"
            "أبلغت OxaPay عن اكتمال الدفع، لكن ما قدرنا نضيف المبلغ تلقائياً. ما ألغينا الطلب حفاظاً على أموالك؛ تواصل مع الدعم واذكر رقم الطلب.",
            reply_markup=get_oxapay_status_keyboard(tx_id, include_cancel=False), parse_mode="HTML",
        )
        return
    if payment.get('txs') or status in {'confirming', 'processing', 'paying'}:
        text, _ = format_oxapay_status(tx, payment)
        await callback.message.edit_text(
            text + "\n\n⚠️ <b>تم رصد حركة دفع على الشبكة</b>\n\n"
            "ما ألغينا الطلب حفاظاً على أموالك. انتظر التأكيد أو تواصل مع الدعم.",
            reply_markup=get_oxapay_status_keyboard(tx_id, include_cancel=False), parse_mode="HTML",
        )
        return
    result = await asyncio.to_thread(repo.cancel_oxapay_transaction_atomic, int(tx_id), callback.from_user.id)
    if result.get('cancelled'):
        await callback.message.edit_text(
            "🛑 <b>تم إلغاء طلب شحن USDT</b>\n\n"
            "لم يُخصم أي مبلغ من رصيدك. يمكنك إنشاء طلب جديد من القائمة الرئيسية.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML",
        )
    else:
        await safe_answer_callback(callback, "تعذر إلغاء الطلب؛ ربما تمت معالجته للتو.", show_alert=True)

@router.callback_query(F.data == "deposit_bot")
async def deposit_bot_callback(callback: CallbackQuery, state: FSMContext):
    await start_deposit_flow(callback.message, callback.from_user.id, state, edit=True)
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("dep_curr_"), BotStates.selecting_deposit_currency)
async def process_deposit_currency(callback: CallbackQuery, state: FSMContext):
    currency = callback.data.split("_")[2]
    await state.update_data(deposit_currency=currency)

    if currency == 'syp':
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🔹 Syriatel Cash", callback_data="dep_gate_syriatel")],
            [premium_button(text="📲 Sham Cash (SYP)", callback_data="dep_gate_sham_syp")],
            [premium_button(text="↩️ عودة", callback_data="deposit_bot")]
        ])
        await callback.message.edit_text("🇸🇾 <b>إيداع بالليرة السورية الجديدة</b>\n\nاختار وسيلة الإيداع المناسبة:", reply_markup=keyboard, parse_mode="HTML")
    else:
        settings_row = await asyncio.to_thread(repo.get_bot_settings) or {}
        usd_deposit_rate = Decimal(str(settings_row.get('usd_buy_rate') or 0))
        usd_rows = [
            [premium_button(text="📲 Sham Cash (USD)", callback_data="dep_gate_sham_usd")],
        ]
        if await asyncio.to_thread(repo.get_wish_money_enabled):
            usd_rows.append([premium_button(
                text="💸 Wish Money (USD)", callback_data="dep_gate_wish_usd",
                icon_custom_emoji_id="5427118703835625983",
            )])
        usd_rows.extend([
            [premium_button(text="🪙 USDT - Polygon", callback_data="dep_gate_usdt_polygon")],
            [premium_button(text="🪙 USDT - TRC20", callback_data="dep_gate_usdt_trc")],
            [premium_button(text="🪙 USDT - BEP20", callback_data="dep_gate_usdt_bep")],
            [premium_button(text="↩️ عودة", callback_data="deposit_bot")]
        ])
        keyboard = InlineKeyboardMarkup(inline_keyboard=usd_rows)
        await callback.message.edit_text(
            "🇺🇸 <b>إيداع بالدولار الأمريكي</b>\n\n"
            f"💹 سعر الإيداع الحالي: <code>1 USD = {usd_deposit_rate:,.2f} ل.س جديدة</code>\n"
            "سيظهر السعر المعتمد والمبلغ المقابل قبل تأكيد طلب الشحن.\n\n"
            "اختار وسيلة الإيداع المناسبة:", reply_markup=keyboard, parse_mode="HTML"
        )

    await state.set_state(BotStates.selecting_deposit_gateway)
    await callback.answer()


@router.callback_query(F.data.startswith("dep_gate_"), BotStates.selecting_deposit_gateway)
async def process_deposit_gateway(callback: CallbackQuery, state: FSMContext):
    gateway = callback.data.replace("dep_gate_", "")
    if gateway == 'mtn':
        await callback.answer("⚠️ طريقة MTN Cash غير متاحة حالياً. اختر وسيلة دفع أخرى.", show_alert=True)
        return
    if gateway == 'wish_usd' and not await asyncio.to_thread(repo.get_wish_money_enabled):
        await callback.answer("⚠️ الإيداع عبر Wish Money متوقف حالياً.", show_alert=True)
        return
    if gateway in ('usdt_polygon', 'usdt_trc', 'usdt_bep'):
        if not oxapay.is_configured():
            await callback.answer("⚠️ الدفع الإلكتروني غير مفعّل حالياً. يُرجى اختيار وسيلة أخرى.", show_alert=True)
            return
        settings_row = await asyncio.to_thread(repo.get_bot_settings) or {}
        usd_rate = Decimal(str(settings_row.get('usd_buy_rate') or 0))
        await state.update_data(deposit_currency='usd', deposit_gateway=gateway, deposit_oxapay=True)
        labels = {
            'usdt_polygon': 'USDT (Polygon)',
            'usdt_trc': 'USDT (TRC20)',
            'usdt_bep': 'USDT (BEP20)',
        }
        await callback.message.edit_text(
            f"🪙 <b>شحن عبر {labels[gateway]}</b>\n\n"
            "أدخل المبلغ الذي تريد دفعه بالدولار الأمريكي / USDT.\n"
            f"سعر الصرف الحالي: <code>1 USD = {usd_rate:,.2f} ل.س جديدة</code>.\n"
            "سيحسب البوت قيمته بالليرة السورية وفق هذا السعر، "
            "ثم سيظهر لك العنوان هنا داخل المحادثة.", parse_mode="HTML"
        )
        await state.set_state(BotStates.entering_deposit_amount)
        await callback.answer()
        return
    payment_route = await asyncio.to_thread(repo.get_payment_routing_context, gateway)
    payment_address = payment_route.get('address') or ''
    payment_qr_file_id = await asyncio.to_thread(
        repo.get_payment_qr_file_id,
        gateway,
        payment_route.get('cashier_profile_id'),
    )
    await state.update_data(
        deposit_gateway=gateway,
        deposit_payment_destination=payment_address,
        deposit_cashier_profile_id=payment_route.get('cashier_profile_id'),
        deposit_cashier_profile_name=payment_route.get('cashier_profile_name'),
        deposit_payment_source=payment_route.get('source'),
    )

    min_dep_syp = _get_min_deposit_syp()
    min_dep_syp_new_str = format_new(min_dep_syp)
    address_for_html = html.escape(str(payment_address))
    instructions = {
        'syriatel': f"🔹 <b>إيداع سيريتل كاش:</b>\n\nيرجى تحويل الرصيد إلى أحد الأرقام التالية:\n📲 <code>{address_for_html}</code>\n\n🚧 الحد الأدنى: {format_new(min_dep_syp)} ل.س جديدة",
        'sham_syp': f"📲 <b>إيداع شام كاش (ليرة):</b>\n\nيرجى تحويل الرصيد إلى:\n🔖 <code>{address_for_html}</code>\n\n🚧 الحد الأدنى: {format_new(min_dep_syp)} ل.س جديدة",
        'sham_usd': f"📲 <b>إيداع شام كاش (دولار):</b>\n\nيرجى تحويل الرصيد إلى:\n🔖 <code>{address_for_html}</code>\n\n🚧 الحد الأدنى: {_get_min_deposit_usd()} دولار",
        'wish_usd': f"💸 <b>إيداع Wish Money (دولار):</b>\n\nيرجى التحويل إلى العنوان التالي:\n🔖 <code>{address_for_html}</code>\n\nبعد التحويل، أرسل لقطة شاشة واضحة وكاملة للعملية. ستُراجع يدوياً قبل إضافة الرصيد.\n🚧 الحد الأدنى: {_get_min_deposit_usd()} دولار",
        'usdt_trc': f"🪙 <b>إيداع USDT (TRC-20):</b>\n\nيرجى إرسال الـ USDT إلى:\n🗝️ <code>{address_for_html}</code>\n\n🚧 الحد الأدنى: {_get_min_deposit_usd()} USDT",
        'usdt_bep': f"🪙 <b>إيداع USDT (BEP-20):</b>\n\nيرجى إرسال الـ USDT إلى:\n🗝️ <code>{address_for_html}</code>\n\n🚧 الحد الأدنى: {_get_min_deposit_usd()} USDT"
    }.get(gateway, "الرجاء التحويل إلى حسابات الإدارة.")

    currency_data = await state.get_data()
    if currency_data.get('deposit_currency') == 'usd':
        settings_row = await asyncio.to_thread(repo.get_bot_settings) or {}
        usd_rate = Decimal(str(settings_row.get('usd_buy_rate') or 0))
        instructions += (
            f"\n\n💹 <b>سعر الصرف الحالي:</b> "
            f"<code>1 USD = {usd_rate:,.2f} ل.س جديدة</code>"
        )

    amount_prompt = "<b>الآن يرجى إدخال قيمة المبلغ الذي قمت بتحويله ↘️:</b>"
    if payment_qr_file_id:
        qr_titles = {
            'syriatel': 'سيريتل كاش',
            'sham_syp': 'شام كاش (ليرة)',
            'sham_usd': 'شام كاش (دولار)',
        }
        try:
            await callback.message.answer_photo(
                photo=payment_qr_file_id,
                caption=f"🖼️ رمز QR للإيداع عبر <b>{qr_titles.get(gateway, 'الدفع')}</b>",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("Unable to send payment QR for %s: %s", gateway, exc)
            await callback.message.edit_text(f"{instructions}\n\n{amount_prompt}", parse_mode="HTML")
        else:
            await callback.message.edit_text(
                "✅ أرسلت لك صورة QR، والعنوان النصي القابل للنسخ وتعليمات الإيداع بالرسالة التالية.",
                parse_mode="HTML",
            )
            await callback.message.answer(f"{instructions}\n\n{amount_prompt}", parse_mode="HTML")
    else:
        await callback.message.edit_text(f"{instructions}\n\n{amount_prompt}", parse_mode="HTML")
    await state.set_state(BotStates.entering_deposit_amount)
    await callback.answer()


# 🌟 استبدال معالج المبلغ القديم بالنسخة المُحسَّنة
@router.message(BotStates.entering_deposit_amount)
async def process_deposit_amount(message: Message, state: FSMContext):
    """معالج مبلغ الإيداع مع الحسابات الصحيحة وعرض بيانات المستخدم الكاملة"""
    user_id = message.from_user.id
    user_data = await state.get_data()

    try:
        amount_text = message.text.strip().replace(',', '')
        try:
            amount = Decimal(amount_text)
        except (ValueError, InvalidOperation):
            await message.reply("⛔ <b>المبلغ مو بصيغة صحيحة</b>\n\nأرسل رقم صحيح.\nمثال: 100 أو 100.50")
            return

        currency = user_data.get('deposit_currency')  # 'syp' أو 'usd'
        gateway = user_data.get('deposit_gateway')

        # التحقق من الحدود حسب العملة
        if currency == 'usd':
            if amount < _get_min_deposit_usd():
                await message.reply(f"⚠️ <b>المبلغ أقل من الحد الأدنى للإيداع</b>\n\nالحد الأدنى: <code>${_get_min_deposit_usd()}</code>.", parse_mode="HTML")
                return
            if amount > 5000:
                await message.reply("⚠️ <b>تجاوزت الحد الأعلى للإيداع</b>\n\nالحد الأقصى للإيداع بالدولار هو <code>$5,000</code>.", parse_mode="HTML")
                return

            # حساب الصرف: ضرب × سعر الشراء المخزّن في قاعدة البيانات
            # مهم: هذا السعر قابل للتعديل من لوحة الأدمن، لذلك لا نعتمد على .env هنا.
            bot_settings = await asyncio.to_thread(repo.get_bot_settings)
            exchange_rate_buy = Decimal(str(bot_settings['usd_buy_rate']))
            if exchange_rate_buy <= 0:
                await message.reply("⚠️ <b>تعذّر إتمام الإيداع</b>\n\nيوجد خطأ في سعر شراء الدولار. تواصل مع الدعم.", parse_mode="HTML")
                await state.clear()
                return

            amount_in_syp = amount * exchange_rate_buy

            logger.info(f"💳 USD Deposit: ${amount} × DB usd_buy_rate={exchange_rate_buy} = {amount_in_syp} SYP")
        else:  # syp
            if amount < _get_min_deposit_syp():
                await message.reply(f"⚠️ <b>المبلغ أقل من الحد الأدنى للإيداع</b>\n\nالحد الأدنى: <code>{_get_min_deposit_syp():,} ل.س</code>.", parse_mode="HTML")
                return
            if amount > MAX_WITHDRAW_SYP:  # استخدمنا نفس حد السحب كحد أقصى
                await message.reply(f"⚠️ <b>تجاوزت الحد الأعلى للإيداع</b>\n\nالحد الأقصى: <code>{MAX_WITHDRAW_SYP:,} ل.س</code>.", parse_mode="HTML")
                return

            try:
                amount = Decimal(require_new_integer(amount))
            except ValueError:
                await message.reply("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل مبلغاً صحيحاً بالليرة الجديدة دون كسور.", parse_mode="HTML")
                return
            amount_in_syp = amount
            logger.info(f"💳 SYP_NEW Deposit: {amount_in_syp}")

        # OxaPay USDT: create a white-label payment and show its address in Telegram.
        if gateway in ('usdt_polygon', 'usdt_trc', 'usdt_bep'):
            if has_pending_transaction(message.from_user.id, 'deposit_bot'):
                await message.reply("⏳ <b>لديك طلب شحن قيد الانتظار</b>\n\nانتظر تأكيده قبل إنشاء طلب جديد.", parse_mode="HTML")
                await state.clear()
                return
            settings_row = await asyncio.to_thread(repo.get_bot_settings)
            rate = Decimal(str(settings_row.get('usd_buy_rate') or 0))
            if rate <= 0:
                await message.reply("⚠️ <b>سعر الصرف غير مضبوط</b>\n\nتواصل مع الإدارة.", parse_mode="HTML")
                await state.clear()
                return
            # The user enters the crypto amount directly. SYP is the credited bot balance.
            amount_usdt = amount.quantize(Decimal('0.00000001'))
            tx_id = await asyncio.to_thread(repo.create_transaction, telegram_id=str(message.from_user.id), tx_type='deposit_bot', amount=int(amount_in_syp),
                payment_method=gateway, transfer_number='OxaPay pending', status='pending',
                original_amount=amount_usdt, original_currency='USDT', converted_amount_syp=int(amount_in_syp),
                external_ref=f'oxapay-pending-{message.from_user.id}-{int(datetime.now().timestamp())}'
            )
            if not tx_id:
                await message.reply("⚠️ <b>تعذّر إنشاء طلب الشحن</b>\n\nحاول مجدداً لاحقاً.", parse_mode="HTML")
                await state.clear()
                return
            order_id = f"JUDE-{tx_id}"
            try:
                payment = await oxapay.create_white_label_payment(
                    amount_usdt=amount_usdt, network=gateway.replace('usdt_', ''),
                    order_id=order_id, description=f"Jude Robert bot deposit #{tx_id}"
                )
                await asyncio.to_thread(repo.set_oxapay_payment_details, tx_id, track_id=payment['track_id'], order_id=order_id,
                    network=payment.get('network') or gateway, address=payment['address'],
                    expected_crypto_amount=payment.get('pay_amount') or amount_usdt
                )
                oxapay_notice_group = oxapay.DEPOSIT_GROUP_ID or getattr(settings, 'DEPOSIT_GROUP_ID', None)
                if oxapay_notice_group:
                    try:
                        await message.bot.send_message(
                            chat_id=oxapay_notice_group,
                            text=(
                                "🌟 <b>إنشاء طلب إيداع USDT</b>\n\n"
                                f"📍 الطلب: <code>#{tx_id}</code>\n"
                                f"🧑‍💼 Telegram ID: <code>{message.from_user.id}</code>\n"
                                f"💳 المبلغ الأساسي: <code>{amount_usdt} USDT</code>\n"
                                f"🪙 المضاف المتوقع: <code>{int(amount_in_syp):,} SYP</code>\n"
                                f"🧭 الشبكة: <code>{payment.get('network') or gateway}</code>\n"
                                f"📨 العنوان: <code>{payment['address']}</code>\n"
                                f"🔍 Track ID: <code>{payment['track_id']}</code>\n"
                                f"🧷 Order ID: <code>{order_id}</code>\n"
                                "📈 الحالة: <code>WAITING</code>"
                            ), parse_mode="HTML"
                        )
                    except Exception as log_error:
                        logger.error(f"OxaPay creation log failed: {log_error}")
            except Exception as exc:
                logger.error(f"OxaPay payment creation failed for tx {tx_id}: {exc}", exc_info=True)
                await asyncio.to_thread(repo.delete_transaction_safe, tx_id, refund=False)
                await message.reply("⚠️ <b>تعذّر تجهيز عنوان الدفع</b>\n\nلم يُنشأ أي طلب. حاول مجدداً بعد قليل.", parse_mode="HTML")
                await state.clear()
                return
            await message.reply(
                "✅ <b>جهّزنا طلب الشحن</b>\n\nراجع التفاصيل قبل التحويل، وخلي التحويل على الشبكة المحددة فقط:\n\n"
                f"💳 المبلغ الذي ستدفعه: <code>{amount_usdt} USDT</code>\n"
                f"🪙 سيُضاف إلى رصيدك: <code>{int(amount_in_syp):,} ل.س جديدة</code>\n"
                f"💹 سعر الصرف: <code>1 USDT = {rate:,} ل.س</code>\n"
                f"🪙 المبلغ المطلوب: <code>{payment.get('pay_amount') or amount_usdt} USDT</code>\n"
                f"🧭 الشبكة: <code>{payment.get('network') or gateway}</code>\n\n"
                f"📨 <b>حوّل المبلغ إلى العنوان التالي:</b>\n<code>{payment['address']}</code>\n\n"
                "🚧 أرسل USDT على نفس الشبكة فقط. رسوم الشبكة ورسوم الدفع عليك، وسيتم التحقق تلقائياً وإضافة الرصيد بعد تأكيد الشبكة.\n"
                f"📍 رقم الطلب: <code>#{tx_id}</code>\n\n"
                "بعد التحويل، اضغط <b>التحقق من حالة الدفع</b>. يمكنك إلغاء الطلب إذا لم تدفع.",
                reply_markup=get_oxapay_status_keyboard(tx_id), parse_mode="HTML"
            )
            await state.clear()
            return

        # جلب بيانات المستخدم الكاملة
        user = await asyncio.to_thread(repo.get_user, user_id)
        if not user:
            await message.reply("⚠️ <b>تعذّر العثور على الحساب</b>\n\nابدأ من جديد باستخدام /start.", parse_mode="HTML")
            return

        # حفظ البيانات في الـ state
        await state.update_data({
            'deposit_amount': float(amount),
            'deposit_amount_in_syp': float(amount_in_syp),
            'deposit_currency': currency,
            'deposit_gateway': gateway,
        })

        # بناء رسالة التأكيد مع البيانات الكاملة
        username = user.get('telegram_username') or 'بدون اسم'
        player_id = user.get('player_id') or 'لم يتم الربط'
        current_balance = Decimal(str(user.get('bot_balance', 0)))

        confirmation_text = (
            f"<b>🗒️ تفاصيل الإيداع النهائية</b>\n\n"
            f"<b>📈 بيانات حسابك:</b>\n"
            f"🧑‍💼 اسم المستخدم: <code>{html.escape(str(username))}</code>\n"
            f"🔖 معرف Telegram: <code>{user_id}</code>\n"
            f"🕹️ معرف اللاعب (Player ID): <code>{player_id}</code>\n"
            f"🪙 الرصيد الحالي: {current_balance:,} ل.س جديدة\n\n"
            f"<b>💳 تفاصيل العملية:</b>\n"
            f"💹 العملة: {currency.upper()}\n"
            f"🏛️ طريقة الدفع: {gateway}\n"
            f"📍 المبلغ: {amount} {currency.upper()}\n"
        )
        if currency == 'usd':
            confirmation_text += (
                f"📈 سعر الصرف: 1 USD = {exchange_rate_buy:,.2f} ل.س جديدة\n"
                f"✔️ المبلغ بـ SYP: {amount_in_syp:,} ل.س جديدة\n\n"
            )
        else:
            confirmation_text += "\n"

        confirmation_text += (
            f"<b>ملاحظات:</b>\n"
            f"• سيتم إضافة {amount_in_syp:,} SYP لرصيدك\n"
            f"• الرصيد الجديد: {current_balance + amount_in_syp:,} ل.س جديدة\n"
            f"• يرجى التأكد من بيانات التحويل\n\n"
            + ("📸 <b>الآن أرسل لقطة شاشة واضحة وكاملة للعملية:</b> يجب أن تظهر تفاصيل التحويل كاملة. ↘️"
               if gateway == 'wish_usd' else "🔢 <b>الآن أرسل رقم العملية فقط:</b> أرقام فقط بدون صورة أو إيصال ↘️")
        )

        confirm_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="⛔ إلغاء العملية والعودة للقائمة", callback_data="back_to_main_menu")]
        ])
        await message.reply(confirmation_text, reply_markup=confirm_keyboard, parse_mode="HTML")

        # إرسال السجل
        log_text = (
            f"<b>📨 محاولة إيداع جديدة</b>\n\n"
            f"<b>🧑‍💼 بيانات المستخدم:</b>\n"
            f"🔖 Telegram ID: <code>{user_id}</code>\n"
            f"🖋️ اسم المستخدم: {username}\n"
            f"🕹️ حساب اللعبة (Player ID): {player_id}\n\n"
            f"<b>🪙 تفاصيل الإيداع:</b>\n"
            f"💹 العملة: {currency.upper()}\n"
            f"🏛️ البوابة: {gateway}\n"
            f"📈 المبلغ: {amount} {currency.upper()}\n"
            f"✔️ المعادل بـ SYP: {amount_in_syp:,} ل.س جديدة\n"
            f"⏰ الوقت: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"🔸 الحالة: في انتظار التأكيد"
        )
        if gateway not in ("sham_syp", "sham_usd"):
            await send_log_message(message.bot, log_text)

        await state.set_state(BotStates.entering_deposit_proof)

    except Exception as e:
        logger.error(f"⛔ Error in process_deposit_amount: {e}")
        await message.reply("⚠️ <b>تعذّرت معالجة الطلب</b>\n\nحاول مجدداً لاحقاً.", parse_mode="HTML")


# معالج الإثبات (معدل لاستخدام المبلغ المحسوب مسبقاً)
@router.message(BotStates.entering_deposit_proof)
async def process_deposit_proof(message: Message, state: FSMContext):
    data = await state.get_data()
    currency = data.get('deposit_currency')
    gateway = data.get('deposit_gateway')
    amount = data.get('deposit_amount')
    amount_to_save_syp = data.get('deposit_amount_in_syp')  # 🌟 استخدام القيمة المحسوبة مسبقاً

    if gateway == 'wish_usd':
        if not message.photo:
            await message.reply(
                "⛔ <b>لقطة الشاشة مطلوبة</b>\n\nأرسل صورة واضحة وكاملة لإثبات عملية التحويل عبر Wish Money.",
                parse_mode="HTML",
            )
            return
        photo_id = message.photo[-1].file_id
        transfer_number = "إثبات بصورة Wish Money"
    else:
        # الطرق الأخرى تستمر باعتماد رقم العملية النصي فقط.
        if not message.text or not message.text.strip().isdigit():
            await message.reply(
                "⛔ <b>رقم العملية مطلوب</b>\n\nأرسل الرقم فقط، من دون صورة أو إيصال أو نص إضافي.",
                parse_mode="HTML",
            )
            return
        photo_id = None
        transfer_number = message.text.strip()

    username = message.from_user.username or message.from_user.first_name

    # إذا لم تكن موجودة (للتوافق) نعيد حسابها بسعر شراء الدولار من قاعدة البيانات
    if amount_to_save_syp is None:
        if currency == 'usd':
            bot_settings = await asyncio.to_thread(repo.get_bot_settings)
            usd_buy_rate = Decimal(str(bot_settings['usd_buy_rate']))
            amount_to_save_syp = Decimal(str(amount)) * usd_buy_rate
        else:
            amount_to_save_syp = amount

    short_tx_code = "JUDE-D-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))

    await state.update_data(
        photo_id=photo_id,
        transfer_number=transfer_number,
        amount_to_save_syp=amount_to_save_syp,
        short_tx_code=short_tx_code,
        username=username
    )

    gateway_title = 'Wish Money (USD)' if gateway == 'wish_usd' else gateway.upper()
    confirm_text = (
        ("📋 <b>مراجعة طلب الإيداع</b>\n\nدقّق بالمبلغ وصورة الإثبات قبل إرسال الطلب للمراجعة:\n\n"
         if gateway == 'wish_usd' else "📋 <b>مراجعة طلب الإيداع</b>\n\nدقّق بالمبلغ ورقم العملية قبل إرسال الطلب للمراجعة:\n\n")
        + f"🗝️ <b>رمز المعاملة:</b><code>{short_tx_code}</code>\n"
        + f"💳 <b>بوابة الدفع:</b><code>{gateway_title}</code>\n"
        + f"🪙 <b>المبلغ المدخل:</b><code>{amount:,} {'ل.س' if currency == 'syp' else 'USD'}</code>\n"
        + f"💹 <b>الرصيد المكافئ للتعبئة:</b>{_fmt_syp_dual(amount_to_save_syp)}\n"
        + (("📸 <b>الإثبات:</b> صورة مرفقة\n\n") if gateway == 'wish_usd' else f"🔢 <b>الإثبات:</b> <code>{html.escape(str(transfer_number))}</code>\n\n")
        + "إذا كانت التفاصيل صحيحة، اضغط «تأكيد وإرسال الطلب» لإرسالها للمراجعة:"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🔹 تأكيد وإرسال الطلب", callback_data="confirm_my_deposit")],
        [premium_button(text="⛔ إلغاء الطلب", callback_data="back_to_main_menu")]
    ])

    if photo_id:
        await message.answer_photo(photo=photo_id, caption=confirm_text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await message.answer(confirm_text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data == "confirm_my_deposit")
async def confirm_my_deposit_callback(callback: CallbackQuery, state: FSMContext):
    if not _try_acquire_lock(callback.from_user.id):
        await safe_answer_callback(callback, "⏳ جاري إرسال طلبك، يرجى الانتظار...", show_alert=True)
        return
    try:
        allowed, reason = await asyncio.to_thread(repo.service_gate_status, 'deposit')
        if not allowed:
            await callback.message.answer(f"🛡️ <b>الخدمة غير متاحة</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
            await state.clear()
            await safe_answer_callback(callback, reason, show_alert=True)
            return
        data = await state.get_data()
        if not data:
            await send_expired_flow_message(callback.message, callback.from_user.id)
            await safe_answer_callback(callback, "🚧 انتهت صلاحية الطلب!", show_alert=True)
            return

        telegram_id = str(callback.from_user.id)
        if has_pending_transaction(telegram_id, 'deposit_bot'):
            await callback.message.answer(
                "⏳ <b>لديك طلب إيداع قيد المراجعة</b>\n\nانتظر اكتمال مراجعته قبل إرسال طلب جديد.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML"
            )
            await state.clear()
            await safe_answer_callback(callback)
            return

        username = data.get('username')
        currency = data.get('deposit_currency')
        gateway = data.get('deposit_gateway')
        amount = data.get('deposit_amount')
        if gateway == 'wish_usd' and not await asyncio.to_thread(repo.get_wish_money_enabled):
            await callback.message.answer(
                "⚠️ تم إيقاف الإيداع عبر Wish Money قبل إرسال الطلب. تواصل مع الإدارة.",
                parse_mode="HTML",
            )
            await state.clear()
            await safe_answer_callback(callback, "طريقة الدفع متوقفة حالياً.", show_alert=True)
            return
        amount_to_save_syp = data.get('amount_to_save_syp')
        short_tx_code = data.get('short_tx_code')
        transfer_number = data.get('transfer_number')
        photo_id = data.get('photo_id')
        cashier_profile_id = data.get('deposit_cashier_profile_id')
        cashier_profile_name = data.get('deposit_cashier_profile_name')
        payment_destination = data.get('deposit_payment_destination')
        if not payment_destination:
            fallback_route = await asyncio.to_thread(repo.get_payment_routing_context, gateway)
            payment_destination = fallback_route.get('address')
            cashier_profile_id = fallback_route.get('cashier_profile_id')
            cashier_profile_name = fallback_route.get('cashier_profile_name')

        if not all([currency, gateway, amount, amount_to_save_syp, short_tx_code]):
            await send_expired_flow_message(callback.message, callback.from_user.id)
            await state.clear()
            await safe_answer_callback(callback, "🚧 بيانات الطلب غير مكتملة.", show_alert=True)
            return

        tx_id = await asyncio.to_thread(repo.create_transaction, telegram_id=telegram_id,
            tx_type='deposit_bot',
            amount=amount_to_save_syp,
            payment_method=gateway,
            transfer_number=f"Code: {short_tx_code} | Info: {transfer_number}",
            status='pending',
            original_amount=amount,
            original_currency=currency.upper(),
            converted_amount_syp=amount_to_save_syp,
            cashier_profile_id=cashier_profile_id,
            cashier_profile_name=cashier_profile_name,
            payment_destination=payment_destination,
        )

        # ✔️ تحقق تلقائي لإيداعات Syriatel Cash وShamCash عبر API عند توفر الإثبات النصي
        auto_verified = False
        auto_verify_note = ""
        user_auto_verify_note = ""
        auto_provider = None
        auto_mode = 'off'
        auto_channel_sender = None
        manual_recheck_required = False
        if gateway == 'syriatel':
            auto_mode, _ = get_syriatel_auto_config()
            auto_provider = 'Syriatel Cash'
            auto_channel_sender = send_syriatel_auto_message
        elif gateway in ('sham_syp', 'sham_usd'):
            auto_mode, _ = get_shamcash_auto_config()
            auto_provider = 'ShamCash'
            auto_channel_sender = send_shamcash_auto_message

        if (
            auto_provider
            and auto_mode != 'off'
            and transfer_number
            and transfer_number != "مكتوب داخل الإيصال"
        ):
            try:
                tx_row = await asyncio.to_thread(repo.get_transaction_by_id, tx_id)
                if gateway == 'syriatel':
                    verify = await verify_incoming_deposit(
                        expected_amount=amount_to_save_syp,
                        user_reference=transfer_number,
                        created_at=tx_row.get('created_at') if tx_row else None,
                    )
                else:
                    sham_account = str(payment_destination or getattr(settings, 'SHAM_CASH_API_QUERY', '') or '').strip()
                    verify = await verify_shamcash_deposit(
                        expected_amount=amount if currency == 'usd' else amount_to_save_syp,
                        expected_currency=currency.upper(),
                        user_reference=transfer_number,
                        account_address=sham_account,
                        created_at=tx_row.get('created_at') if tx_row else None,
                    )
                if verify.get('ok'):
                    external_ref = verify.get('external_ref')
                    if await asyncio.to_thread(repo.is_external_ref_used, external_ref, exclude_tx_id=tx_id):
                        if external_ref:
                            await asyncio.to_thread(repo.set_transaction_external_ref, tx_id, external_ref)
                        auto_verify_note = "🚧 رقم العملية موجود سابقاً، تم تحويل الطلب للمراجعة اليدوية."
                        user_auto_verify_note = "تعذّر اعتماد الحوالة آلياً؛ طلبك قيد المراجعة اليدوية."
                    elif auto_mode == 'auto_approve':
                        approved = await auto_approve_cash_deposit(
                            callback.bot, tx_id, external_ref=external_ref,
                            provider_label=auto_provider,
                            reviewer='auto_syriatel' if gateway == 'syriatel' else 'auto_shamcash',
                        )
                        if approved.get('ok'):
                            auto_verified = True
                        else:
                            auto_verify_note = f"🚧 تحقق API نجح لكن تعذر القبول التلقائي ({approved.get('reason')}). تم تحويل الطلب للمراجعة اليدوية."
                            user_auto_verify_note = "تم العثور على الحوالة، لكن تعذّر اعتمادها آلياً؛ طلبك قيد المراجعة اليدوية."
                    else:
                        await asyncio.to_thread(repo.set_transaction_external_ref, tx_id, external_ref)
                        auto_verify_note = f"✔️ تم التحقق من الحوالة عبر API. رقم العملية: {external_ref}. بانتظار قبول المشرف."
                        user_auto_verify_note = "تم التحقق من الحوالة، وطلبك بانتظار مراجعة المشرف."
                else:
                    manual_recheck_required = True
                    reason_text = friendly_verification_reason(verify)
                    auto_verify_note = (
                        f"⚠️ <b>تعذر التحقق الآلي عبر {html.escape(auto_provider)}:</b> "
                        f"<code>{reason_text}</code>. أُرسل الطلب للمراجعة اليدوية؛ زر «إعادة التحقق» يعيد الاستعلام فقط ولا يضيف رصيداً."
                    )
                    user_auto_verify_note = _user_auto_verification_note(verify)
            except Exception as e:
                logger.error(f"{auto_provider} auto verify flow failed: {e}", exc_info=True)
                manual_recheck_required = True
                auto_verify_note = (
                    f"⚠️ <b>تعذر التحقق الآلي عبر {html.escape(auto_provider)} مؤقتاً.</b> "
                    "أُرسل الطلب للمراجعة اليدوية؛ زر «إعادة التحقق» يعيد الاستعلام فقط ولا يضيف رصيداً."
                )
                user_auto_verify_note = "تعذّر التحقق مؤقتاً؛ طلبك قيد المراجعة اليدوية."

        _, _syriatel_channel = get_syriatel_auto_config()
        _, _shamcash_channel = get_shamcash_auto_config()
        provider_review_channel = (
            _syriatel_channel if gateway == 'syriatel'
            else _shamcash_channel if gateway in ('sham_syp', 'sham_usd')
            else None
        )
        # Wish Money is manual-only and never falls through to an automated provider/general group.
        target_chat = get_deposit_review_target(gateway, provider_review_channel)

        if auto_verify_note and auto_channel_sender:
            auto_notice_channel = _syriatel_channel if gateway == 'syriatel' else _shamcash_channel
            if not auto_notice_channel or str(auto_notice_channel) != str(target_chat):
                await auto_channel_sender(
                    callback.bot,
                    f"🔸 <b>{auto_provider} Auto</b>\n\n📍 الطلب: <code>#{tx_id}</code>\n🧑‍💼 المستخدم: <code>{telegram_id}</code>\n🪙 المبلغ: {_fmt_syp_dual(amount_to_save_syp)}\n🔍 النتيجة: {auto_verify_note}"
                )

        if auto_verified:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            # The approval already sent the receipt. Keep its amount prompt after clearing proof entry.
            await state.clear()
            await state.update_data(deposit_prompt=True)
            await safe_answer_callback(callback, "تم التحقق والقبول تلقائياً ✔️")
            return

        success_text = (
            "✅ <b>تم إرسال طلب الإيداع للمراجعة</b>\n\nرح نبلغك برسالة لما تتحدث حالة الطلب:\n\n"
            f"🗝️ <b>رمز التحقق:</b><code>{short_tx_code}</code>\n"
            f"📍 <b>رقم الطلب:</b><code>#{tx_id}</code>\n"
            f"🪙 <b>المبلغ المطلوب تعبئته:</b><code>{amount:,} {'ل.س' if currency == 'syp' else 'USD'}</code>\n"
            f"💹 <b>الرصيد المكافئ:</b>{_fmt_syp_dual(amount_to_save_syp)}\n\n"
            f"{('\n' + user_auto_verify_note + '\n') if user_auto_verify_note else ''}"
            "ستصلك رسالة عند تحديث حالة الطلب."
        )

        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as e:
            logger.warning(f"edit_reply_markup ignored: {e}")

        await callback.message.answer(success_text, reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")

        user_record = await _get_deposit_review_user_record(telegram_id)
        admin_text = format_deposit_admin_message(
            tx_id=tx_id,
            telegram_id=telegram_id,
            username=username,
            amount=amount,
            currency='SYP' if currency == 'syp' else 'USD',
            gateway=gateway,
            transfer_number=transfer_number,
            amount_syp=amount_to_save_syp,
            user_balance=user_record.get('bot_balance', 0),
            player_id=user_record.get('player_id'),
            ichancy_username=user_record.get('ichancy_username')
        )
        if cashier_profile_name:
            admin_text += f"\n🧑‍💼 <b>مشرف الاستلام:</b> <code>{cashier_profile_name}</code>"
        if payment_destination:
            admin_text += f"\n🏛️ <b>عنوان الاستلام المثبت:</b> <code>{payment_destination}</code>"
        if auto_verify_note:
            admin_text += f"\n\n{auto_verify_note}"
        if manual_recheck_required:
            admin_text += (
                "\n\n📋 <b>إجراءات المراجعة:</b>\n"
                "✔️ <b>قبول:</b> اعتماد الطلب وإضافة الرصيد بعد مراجعة المشرف.\n"
                "⛔ <b>رفض:</b> رفض الطلب مع تسجيل السبب.\n"
                "🔄 <b>إعادة التحقق:</b> استعلام جديد من المزوّد فقط؛ لا يغيّر الحالة ولا يضيف رصيداً."
            )

        # 🌟 (Update 5) زر نسخ ذكي للإيداع — أرقام فقط، حسب نوع العملة
        if currency == 'usd':
            # إيداع بالدولار → نسخ المبلغ بالدولار (ما حوّله المستخدم فعلياً)
            dep_usd = float(amount)
            copy_button_label = f"🗒️ نسخ {dep_usd:,.2f} USD"
            copy_dep_data = f"copy_usd_{dep_usd:.2f}"
        else:
            # إيداع بالليرة → نسخ المبلغ بالليرة الجديدة
            dep_new = int(float(amount_to_save_syp))
            copy_button_label = f"🗒️ نسخ {format_new(dep_new)} ل.س جديدة"
            copy_dep_data = f"copy_amt_{dep_new}"
        admin_keyboard_rows = [
            [
                premium_button(text="✔️ قبول", callback_data=f"approve_dep_{tx_id}"),
                premium_button(text="⛔ رفض", callback_data=f"reject_dep_{tx_id}")
            ],
            [premium_button(text="🧑‍💼 تفاصيل المستخدم", callback_data=f"user_details_{telegram_id}")],
            [premium_button(text=copy_button_label, callback_data=copy_dep_data)]
        ]
        if manual_recheck_required:
            admin_keyboard_rows.insert(
                1,
                [premium_button(text="🔄 إعادة التحقق من الحوالة", callback_data=f"recheck_dep_{tx_id}")],
            )
        admin_keyboard = InlineKeyboardMarkup(inline_keyboard=admin_keyboard_rows)

        # Try the configured channel first; if Telegram rejects it, privately notify admins instead.
        await _send_deposit_review_alert(callback.bot, target_chat, group_text(admin_text), admin_keyboard, photo_id)

        if gateway not in ("sham_syp", "sham_usd"):
            await send_log_message(
            callback.bot,
            "📥 <b>طلب إيداع جديد</b> • ⏳ بانتظار المراجعة\n\n"
            f"🧑‍💼 المستخدم: @{callback.from_user.username if callback.from_user.username else callback.from_user.first_name}\n"
            f"🔖 الآيدي: <code>{telegram_id}</code>\n"
            f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
            f"🪙 المبلغ الأصلي: <code>{amount}</code> <b>{'SYP' if currency == 'syp' else 'USD'}</b>\n"
            f"💹 المكافئ: <code>{amount_to_save_syp:,} ل.س جديدة</code>\n"
            f"💳 الوسيلة: <code>{gateway}</code>"
            )
        await state.clear()
        await safe_answer_callback(callback, "تم إرسال الطلب للمراجعة!")


    finally:
        _release_lock(callback.from_user.id)

# ================================================================
# السحب من البوت (بدون تغيير)
# ================================================================

@router.callback_query(F.data == "withdraw_bot")
async def withdraw_bot_callback(callback: CallbackQuery, state: FSMContext):
    await start_withdraw_flow(callback.message, callback.from_user.id, state, edit=True)
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("wit_curr_"), BotStates.selecting_withdraw_currency)
async def process_withdraw_currency(callback: CallbackQuery, state: FSMContext):
    currency = callback.data.split("_")[2]
    await state.update_data(withdraw_currency=currency)

    if currency == 'syp':
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🔹 Syriatel Cash", callback_data="wit_gate_syriatel")],
            [premium_button(text="📲 Sham Cash (SYP)", callback_data="wit_gate_sham_syp")],
            [premium_button(text="↩️ القائمة", callback_data="withdraw_bot")]
        ])
        await callback.message.edit_text("🇸🇾 <b>سحب بالليرة السورية الجديدة</b>\n\nاختار وسيلة السحب المناسبة:", reply_markup=keyboard, parse_mode="HTML")
    else:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="📲 Sham Cash (USD)", callback_data="wit_gate_sham_usd")],
            [premium_button(text="💸 Wish Money (USD)", callback_data="wit_gate_wish_usd")],
            [premium_button(text="🪙 USDT - TRC20", callback_data="wit_gate_usdt_trc")],
            [premium_button(text="🪙 USDT - BEP20", callback_data="wit_gate_usdt_bep")],
            [premium_button(text="↩️ القائمة", callback_data="withdraw_bot")]
        ])
        await callback.message.edit_text("🇺🇸 <b>سحب بالدولار الأمريكي</b>\n\nاختار وسيلة السحب المناسبة:", reply_markup=keyboard, parse_mode="HTML")

    await state.set_state(BotStates.selecting_withdraw_gateway)
    await callback.answer()


@router.callback_query(F.data.startswith("wit_gate_"), BotStates.selecting_withdraw_gateway)
async def process_withdraw_gateway(callback: CallbackQuery, state: FSMContext):
    gateway = callback.data.replace("wit_gate_", "")
    if gateway == 'mtn':
        await callback.answer("⚠️ طريقة MTN Cash غير متاحة حالياً. اختر وسيلة دفع أخرى.", show_alert=True)
        return
    await state.update_data(
        withdraw_gateway=gateway,
        **({"withdraw_currency": "usd"} if gateway == "wish_usd" else {}),
    )

    prompt = {
        'syriatel': "🔹 <b>سحب سيريتل كاش:</b>\n\nيرجى إدخال رقم الهاتف المستلم:",
        'sham_syp': "📲 <b>سحب شام كاش (ليرة):</b>\n\nيرجى إدخال رقم حساب شام كاش المستلم:",
        'sham_usd': "📲 <b>سحب شام كاش (دولار):</b>\n\nيرجى إدخال رقم حساب شام كاش بالدولار المستلم:",
        'wish_usd': "💸 <b>سحب Wish Money (USD):</b>\n\nيرجى إدخال معرّف أو رقم حساب Wish Money المستلم:",
        'usdt_trc': "🪙 <b>سحب USDT (TRC-20):</b>\n\nيرجى إدخال عنوان المحفظة بدقة:",
        'usdt_bep': "🪙 <b>سحب USDT (BEP-20):</b>\n\nيرجى إدخال عنوان المحفظة بدقة:"
    }.get(gateway, "الرجاء إدخال تفاصيل المستلم:")

    await callback.message.edit_text(prompt, parse_mode="HTML")
    await state.set_state(BotStates.entering_withdraw_recipient)
    await callback.answer()


@router.callback_query(F.data.startswith("ai_pay:"))
async def ai_payment_shortcut_callback(callback: CallbackQuery, state: FSMContext):
    """Open an allowlisted existing payment screen; never create or confirm a transaction here."""
    route_key = callback.data.split(":", 1)[1]
    route = AI_PAYMENT_SHORTCUTS.get(route_key)
    if not route:
        await callback.answer("طريقة الدفع المطلوبة غير معروفة.", show_alert=True)
        return

    flow, currency, gateway = route
    if flow == "deposit":
        started = await start_deposit_flow(callback.message, callback.from_user.id, state, edit=True)
        if not started:
            await callback.answer()
            return
        await state.update_data(deposit_currency=currency)
        await state.set_state(BotStates.selecting_deposit_gateway)
        routed_callback = callback.model_copy(update={"data": f"dep_gate_{gateway}"})
        await process_deposit_gateway(routed_callback, state)
        return

    started = await start_withdraw_flow(callback.message, callback.from_user.id, state, edit=True)
    if not started:
        await callback.answer()
        return
    current = await state.get_data()
    if currency == "usd" and current.get("withdraw_currency") == "syp":
        await callback.answer(
            "السحب بالدولار غير متاح حالياً؛ شاشة السحب تعرض الطرق المتاحة لك.",
            show_alert=True,
        )
        return
    await state.update_data(withdraw_currency=currency)
    await state.set_state(BotStates.selecting_withdraw_gateway)
    routed_callback = callback.model_copy(update={"data": f"wit_gate_{gateway}"})
    await process_withdraw_gateway(routed_callback, state)


@router.message(BotStates.entering_withdraw_recipient)
async def process_withdraw_recipient(message: Message, state: FSMContext):
    recipient = message.text.strip()
    data = await state.get_data()
    gateway = data.get('withdraw_gateway')

    is_valid, error_message = validate_recipient_by_gateway(gateway, recipient)
    if not is_valid:
        await message.answer(error_message)
        return

    await state.update_data(withdraw_recipient=recipient)

    currency = data.get('withdraw_currency')
    if currency == 'usd':
        prompt = "💳 <b>أدخل المبلغ الذي تريد سحبه بالليرة السورية الجديدة من رصيدك:</b>"
    else:
        prompt = "💳 <b>أدخل المبلغ الذي تريد سحبه بالليرة السورية الجديدة:</b>"

    await message.answer(prompt, parse_mode="HTML")
    await state.set_state(BotStates.entering_withdraw_amount)


@router.message(BotStates.entering_withdraw_amount)
async def process_withdraw_amount(message: Message, state: FSMContext):
    amount_text = message.text.strip().replace(',', '')
    try:
        entered_syp = int(Decimal(amount_text))
        if entered_syp <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل مبلغاً أكبر من صفر.", parse_mode="HTML")
        return

    if Decimal(amount_text) != Decimal(entered_syp):
        await message.answer("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل مبلغاً صحيحاً بالليرة الجديدة دون كسور.", parse_mode="HTML")
        return

    if entered_syp < _get_min_withdraw_syp():
        await message.answer(f"⚠️ <b>المبلغ أقل من الحد الأدنى</b>\n\nالحد الأدنى للسحب هو <code>{_get_min_withdraw_syp():,} ل.س جديدة</code>.", parse_mode="HTML")
        return
    if entered_syp > MAX_WITHDRAW_SYP:
        await message.answer(f"⚠️ <b>المبلغ أعلى من الحد المسموح</b>\n\nالحد الأعلى للسحب هو <code>{MAX_WITHDRAW_SYP:,} ل.س جديدة</code>.", parse_mode="HTML")
        return

    telegram_id = str(message.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    data = await state.get_data()
    currency = data.get('withdraw_currency')
    gateway = data.get('withdraw_gateway')
    recipient = data.get('withdraw_recipient')

    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
    usd_sell_rate = Decimal(str(bot_settings.get('usd_sell_rate') or 0))
    withdraw_commission = Decimal(str(bot_settings.get('withdraw_commission') or 0))
    wheel_commission_active = await asyncio.to_thread(repo.has_user_wheel_first_withdraw_commission, message.from_user.id)
    withdraw_commission = Decimal(str(await asyncio.to_thread(repo.get_user_wheel_withdraw_commission, message.from_user.id, float(withdraw_commission))))

    if entered_syp > safe_balance(user):
        await message.answer(f"⛔ رصيدك غير كافٍ! رصيدك الحالي: <code>{safe_balance(user):,} ل.س جديدة</code>. أعد إدخال المبلغ:", parse_mode="HTML")
        return

    if currency == 'usd':
        if usd_sell_rate <= 0:
            await message.answer("⚠️ <b>تعذّر إتمام السحب</b>\n\nيوجد خطأ في سعر بيع الدولار. تواصل مع الدعم.", parse_mode="HTML")
            await state.clear()
            return
        usd_quantum = Decimal("0.01")
        usd_value = (Decimal(entered_syp) / usd_sell_rate).quantize(usd_quantum, rounding=ROUND_HALF_UP)
        commission_value = (usd_value * withdraw_commission / Decimal(100)).quantize(usd_quantum, rounding=ROUND_HALF_UP)
        net_value = (usd_value - commission_value).quantize(usd_quantum, rounding=ROUND_HALF_UP)
        rate_display = f"1 USD = {usd_sell_rate:,.2f} ل.س جديدة"
        currency_label = "USD"
        commission_label = f"{commission_value:,.2f} USD"
        net_label = f"{net_value:,.2f} USD"
        gross_label = f"{usd_value:,.2f} USD"

        # 🌟 تحقق من أدنى سحب بالدولار
        min_usd = _get_min_withdraw_usd()
        if net_value < Decimal(str(min_usd)):
            await message.answer(
                f"⚠️ <b>مبلغ السحب أقل من الحد الأدنى</b>\n\n"
                f"• الحد الأدنى: <code>${min_usd}</code>\n"
                f"• الصافي بعد العمولة: <code>${net_value:,.2f}</code>\n\n"
                "زِد مبلغ السحب ثم أعد المحاولة.",
                parse_mode="HTML"
            )
            return
    else:
        commission_value = (
            Decimal(entered_syp) * withdraw_commission / Decimal(100)
        ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        net_value = Decimal(entered_syp) - commission_value
        rate_display = "—"
        currency_label = "SYP"
        commission_label = f"{commission_value:,.0f} SYP"
        net_label = f"{net_value:,.0f} SYP"
        gross_label = f"{entered_syp:,.0f} SYP"

    # Persist exactly the payout amount displayed to the user and admins.
    if currency_label == "USD":
        net_value = float(net_value)
        commission_value = float(commission_value)
    else:
        payout_quantum = Decimal("1")
        net_value = float(Decimal(str(net_value)).quantize(payout_quantum, rounding=ROUND_HALF_UP))
        commission_value = float(commission_value)
    net_label = f"{net_value:,.2f} USD" if currency_label == "USD" else f"{net_value:,.0f} SYP"

    await state.update_data(
        entered_syp=entered_syp,
        commission_value=commission_value,
        net_value=net_value,
        rate_display=rate_display,
        currency_label=currency_label,
        commission_label=commission_label,
        net_label=net_label,
        gross_label=gross_label,
        wheel_commission_percent=float(withdraw_commission) if wheel_commission_active else 0,
        exchange_rate=str(usd_sell_rate) if currency_label == "USD" else None,
    )

    confirm_msg = (
        "📋 <b>مراجعة طلب السحب</b>\n\nتأكد من بيانات المستلم والمبلغ والعمولة قبل تأكيد الطلب:\n\n"
        f"💹 <b>العملة:</b> {currency_label}\n"
        f"💳 <b>طريقة السحب:</b><code>{gateway.upper()}</code>\n"
        f"🧑‍💼 <b>معلومات الاستلام:</b><code>{html.escape(str(recipient))}</code>\n"
        f"🪙 <b>المبلغ المخصوم من رصيدك:</b>{_fmt_syp_dual(entered_syp)}\n"
        f"📈 <b>سعر الصرف المعتمد:</b><code>{rate_display}</code>\n"
        f"🧮 <b>القيمة قبل العمولة:</b><code>{gross_label}</code>\n"
        f"🏷️ <b>العمولة ({withdraw_commission}%):</b><code>{commission_label}</code>\n"
        f"🧧 <b>الصافي الذي سيصلك:</b><code>{net_label}</code>\n\n"
        "<b>هل تريد تأكيد طلب السحب؟</b>"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✔️ تأكيد السحب", callback_data="confirm_my_withdraw")],
        [premium_button(text="⛔ إلغاء", callback_data="cancel_my_withdraw")]
    ])

    await message.answer(confirm_msg, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(BotStates.confirming_withdraw)


@router.callback_query(F.data == "confirm_my_withdraw", BotStates.confirming_withdraw)
async def confirm_withdraw_callback(callback: CallbackQuery, state: FSMContext):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, 'withdraw')
    if not allowed:
        await callback.message.answer(f"🛡️ <b>الخدمة غير متاحة</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
        await state.clear()
        await safe_answer_callback(callback, reason, show_alert=True)
        return
    data = await state.get_data()
    if not data:
        await send_expired_flow_message(callback.message, callback.from_user.id)
        await safe_answer_callback(callback, "🚧 انتهت صلاحية الطلب.", show_alert=True)
        return

    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await send_expired_flow_message(callback.message, callback.from_user.id)
        await state.clear()
        await safe_answer_callback(callback)
        return

    entered_syp = data.get('entered_syp')
    gateway = data.get('withdraw_gateway')
    recipient = data.get('withdraw_recipient')
    gross_label = data.get('gross_label')
    commission_label = data.get('commission_label')
    net_label = data.get('net_label')
    net_value = data.get('net_value')
    currency_label = data.get('currency_label')

    if entered_syp is None or not gateway or not recipient:
        await send_expired_flow_message(callback.message, callback.from_user.id)
        await state.clear()
        await safe_answer_callback(callback, "🚧 بيانات الطلب غير مكتملة.", show_alert=True)
        return

    if gateway in {'sham_syp', 'sham_usd', 'wish_usd'}:
        expected_currency = 'USD' if gateway in {'sham_usd', 'wish_usd'} else 'SYP'
        try:
            net_value = Decimal(str(net_value))
        except (InvalidOperation, TypeError, ValueError):
            net_value = Decimal('0')
        if net_value <= 0 or currency_label != expected_currency:
            await callback.message.answer(
                "⚠️ <b>بيانات صافي السحب غير مكتملة أو غير صالحة.</b> لم يُخصم أي رصيد؛ أعد إنشاء طلب السحب.",
                parse_mode="HTML",
            )
            await state.clear()
            await safe_answer_callback(callback, "بيانات السحب غير مكتملة.", show_alert=True)
            return

    short_tx_code = "JUDE-W-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))

    # خصم الرصيد وإنشاء طلب السحب داخل عملية ذرية واحدة في قاعدة البيانات.
    # هذا يمنع الضغط المزدوج ويضمن عدم خصم الرصيد بدون إنشاء طلب.
    atomic_result = await asyncio.to_thread(repo.create_withdraw_transaction_atomic, telegram_id=telegram_id,
        amount=entered_syp,
        payment_method=gateway,
        transfer_number=f"Code: {short_tx_code} | Recipient: {recipient}" + (f" | WheelCommission={float(data.get('wheel_commission_percent') or 0):g}%" if float(data.get('wheel_commission_percent') or 0) > 0 else ''),
        withdraw_recipient=recipient if gateway in {'sham_syp', 'sham_usd', 'wish_usd'} else None,
        withdraw_net_amount=net_value if gateway in {'sham_syp', 'sham_usd', 'wish_usd'} else None,
        withdraw_currency=currency_label if gateway in {'sham_syp', 'sham_usd', 'wish_usd'} else None,
    )

    if not atomic_result.get('success'):
        reason = atomic_result.get('reason')
        if reason == 'pending':
            await callback.message.answer(
                "⏳ <b>لديك طلب سحب قيد المراجعة</b>\n\nانتظر اكتمال مراجعته قبل إرسال طلب جديد.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML"
            )
        elif reason == 'insufficient':
            current_balance = int(atomic_result.get('old_balance', 0))
            await callback.message.answer(
                f"⛔ لا يمكن تنفيذ الطلب لأن الرصيد أصبح غير كافٍ.\n"
                f"🔷 رصيدك الحالي: <code>{current_balance:,} ل.س جديدة</code>\n"
                "يرجى المحاولة مجدداً.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id),
                parse_mode="HTML"
            )
        else:
            await callback.message.answer(
                "⚠️ <b>تعذّر إنشاء طلب السحب</b>\n\nلم يُخصم أي رصيد. حاول مجدداً لاحقاً.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML"
            )
        await state.clear()
        await safe_answer_callback(callback)
        return

    tx_id = atomic_result['tx_id']
    user_balance_before = atomic_result['old_balance']

    await safe_delete_message(callback.message)

    success_text = (
        "✅ <b>طلب السحب قيد المراجعة</b>\n\nاحتفظ برقم الطلب؛ رح نبلغك لما تتحدث حالته:\n\n"
        f"🗝️ <b>رمز المعاملة:</b><code>{short_tx_code}</code>\n"
        f"📍 <b>رقم الطلب:</b><code>#{tx_id}</code>\n"
        f"🪙 <b>المبلغ المخصوم:</b>{_fmt_syp_dual(entered_syp)}\n"
        f"🏷️ <b>العمولة:</b><code>{commission_label}</code>\n"
        f"🧧 <b>الصافي:</b><code>{net_label}</code>\n"
        f"📲 <b>المستلم:</b><code>{html.escape(str(recipient))}</code>\n\n"
        "⏳ سيتم مراجعة الطلب من قبل المشرفين."
    )
    await callback.message.answer(success_text, reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")

    withdrawal_tx = await asyncio.to_thread(repo.get_transaction_by_id, tx_id) or {}
    withdraw_summary = await asyncio.to_thread(repo.get_withdraw_admin_summary, telegram_id)
    request_created_at = withdrawal_tx.get('created_at')
    request_time = request_created_at.strftime('%Y-%m-%d %H:%M') if hasattr(request_created_at, 'strftime') else None
    admin_text = format_withdraw_admin_message(
        tx_id=tx_id,
        telegram_id=telegram_id,
        username=callback.from_user.username,
        entered_syp=entered_syp,
        gateway=gateway,
        recipient=recipient,
        gross_label=gross_label,
        commission_label=commission_label,
        net_label=net_label,
        user_balance_before=atomic_result.get('new_balance', 0),
        player_id=user.get('player_id'),
        ichancy_username=user.get('ichancy_username'),
        display_name=' '.join(part for part in [getattr(callback.from_user, 'first_name', None), getattr(callback.from_user, 'last_name', None)] if part),
        summary=withdraw_summary,
        bonus_balance=user.get('bonus_balance', 0),
        request_time=request_time,
        exchange_rate=data.get('exchange_rate'),
    )
    copy_wd_label = _fmt_syp_copy_label(entered_syp)
    # 🌟 (Update 5) زر نسخ ذكي ينسخ الصافي بعد العمولة، حسب نوع الوسيلة
    net_value_num = data.get('net_value') or 0
    currency_label = data.get('currency_label') or 'SYP'
    if currency_label == 'USD':
        # سحب بالدولار → نسخ الصافي بالدولار
        net_usd = float(net_value_num)
        copy_wd_label = f"🗒️ نسخ {net_usd:,.2f} USD"
        copy_wd_data = f"copy_usd_{net_usd:.2f}"
    else:
        # سحب بالليرة → نسخ الصافي بالليرة الجديدة
        net_new = int(net_value_num)
        copy_wd_label = f"🗒️ نسخ {format_new(net_new)} ل.س جديدة"
        copy_wd_data = f"copy_amt_{net_new}"
    if gateway in {'sham_syp', 'sham_usd'}:
        decision_rows = [
            [
                premium_button(text="✅ موافق (سحب أوتو)", callback_data=f"transfer_withdraw_{tx_id}"),
                premium_button(text="✅ موافق (سحب يدوي)", callback_data=f"manual_approve_withdraw_{tx_id}"),
            ],
            [premium_button(text="👍 قبول مبدئي", callback_data=f"preapprove_withdraw_{tx_id}"),
             premium_button(text="⏳ قيد التجهيز", callback_data=f"processing_withdraw_{tx_id}")],
            [premium_button(text="⛔ رفض", callback_data=f"reject_withdraw_{tx_id}")],
        ]
    else:
        decision_rows = [
            [premium_button(text="✅ تم التحويل يدوياً", callback_data=f"approve_withdraw_{tx_id}"),
             premium_button(text="👍 قبول مبدئي", callback_data=f"preapprove_withdraw_{tx_id}")],
            [premium_button(text="⏳ قيد التجهيز", callback_data=f"processing_withdraw_{tx_id}"),
             premium_button(text="⛔ رفض", callback_data=f"reject_withdraw_{tx_id}")],
        ]
    admin_keyboard = InlineKeyboardMarkup(inline_keyboard=decision_rows + [
        [premium_button(text="📝 ملاحظة", callback_data=f"withdraw_note_{tx_id}"),
         premium_button(text="✉️ مراسلة", callback_data=f"withdraw_message_{tx_id}")],
        [premium_button(text="🧑‍💼 تفاصيل المستخدم", callback_data=f"user_details_{telegram_id}")],
        [premium_button(text=copy_wd_label, callback_data=copy_wd_data)]
    ])

    from telegram_bot.group_setup import withdrawal_group
    target_chat = withdrawal_group(gateway)
    try:
        if target_chat:
            await callback.bot.send_message(chat_id=target_chat, text=group_text(admin_text), reply_markup=admin_keyboard, parse_mode="HTML")
        else:
            await notify_admins(callback.bot, admin_text, reply_markup=admin_keyboard, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Failed to post to withdrawal channel/admin: {e}")

    await send_log_message(
        callback.bot,
        "📬 <b>طلب سحب جديد</b>\n\n"
        f"🧑‍💼 المستخدم: @{callback.from_user.username if callback.from_user.username else callback.from_user.first_name}\n"
        f"🔖 الآيدي: <code>{telegram_id}</code>\n"
        f"📍 رقم الطلب: <code>#{tx_id}</code>\n"
        f"🪙 المبلغ المخصوم: {_fmt_syp_dual(entered_syp)}\n"
        f"🧧 الصافي: <code>{net_label}</code>\n"
        f"💳 الوسيلة: <code>{gateway}</code>"
    )
    await state.clear()
    await safe_answer_callback(callback, "تم إرسال الطلب.")

# 🌟 معالج زر نسخ المبلغ (للمشرف)
@router.callback_query(F.data.startswith("copy_amt_"))
async def copy_amount_callback(callback: CallbackQuery):
    """زر نسخ الصافي بالليرة الجديدة — أرقام فقط للّصق السهل في المحفظة."""
    try:
        amount_new = int(float(callback.data.split("copy_amt_")[1]))
        copy_val = format_new(amount_new)
        await callback.answer(copy_val, show_alert=True)
    except Exception as e:
        logger.warning(f"copy_amount_callback failed: {e}")
        await callback.answer("🚧 تعذر النسخ", show_alert=True)


@router.callback_query(F.data.startswith("copy_usd_"))
async def copy_usd_callback(callback: CallbackQuery):
    """زر نسخ الصافي بالدولار — أرقام فقط للّصق السهل."""
    try:
        copy_val = callback.data.split("copy_usd_")[1]
        await callback.answer(copy_val, show_alert=True)
    except Exception as e:
        logger.warning(f"copy_usd_callback failed: {e}")
        await callback.answer("🚧 تعذر النسخ", show_alert=True)

@router.callback_query(F.data == "cancel_my_withdraw", BotStates.confirming_withdraw)
async def cancel_withdraw_callback(callback: CallbackQuery, state: FSMContext):
    await callback.message.edit_text("🛑 <b>تم إلغاء طلب السحب</b>\n\nلم يتم تنفيذ الطلب.", reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
    await callback.answer("✅ تم إلغاء طلب السحب.")
    await state.clear()


# ================================================================
# باقي المعالجات (الإدارة، الرسائل، الأقسام القادمة)
# ================================================================

@router.callback_query(F.data == "admin_panel")
async def admin_panel_callback(callback: CallbackQuery):
    if not is_admin_user(callback.from_user.id):
        await safe_answer_callback(callback, "⛔ هذه اللوحة للمشرفين فقط.", show_alert=True)
        return
    try:
        from telegram_bot.handlers.admin import caesar_control_panel
        await caesar_control_panel(callback)
    except Exception as e:
        logger.error(f"admin_panel_callback failed: {e}")
        await safe_edit_text(
            callback.message,
            "🚧 تعذر فتح لوحة الأدمن الآن. تأكد من إعدادات المشرفين ثم حاول مجدداً.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)


@router.callback_query(F.data == "message_admin")
async def message_admin_callback(callback: CallbackQuery, state: FSMContext):
    await safe_edit_text(
        callback.message,
        "✔️ <b>تم فتح محادثة مع الإدارة.</b>\n\n"
        "🖋️ يمكنك الآن إرسال رسائلك، صورك، أو ملفاتك بحرية.\n"
        "سيرد عليك فريق الدعم في أقرب وقت.\n\n"
        "🔻 لإنهاء المحادثة، اضغط الزر أدناه.",
        reply_markup=get_support_chat_keyboard(),
        parse_mode="HTML"
    )
    try:
        await asyncio.to_thread(repo.get_or_create_support_ticket, callback.from_user.id)
    except Exception as e:
        logger.warning(f"Could not create support ticket on open: {e}")
    await state.set_state(BotStates.support_chat_active)
    await safe_answer_callback(callback, "تم فتح محادثة الدعم.")


@router.callback_query(F.data == "end_support_chat")
async def end_support_chat_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await asyncio.to_thread(repo.close_open_support_ticket_for_user, callback.from_user.id)
    except Exception as e:
        logger.warning(f"Could not close support ticket: {e}")
    await safe_edit_text(
        callback.message,
        "✔️ <b>تم إنهاء محادثة الدعم.</b>\n\nيمكنك العودة للقائمة الرئيسية أو فتح محادثة جديدة في أي وقت.",
        reply_markup=get_user_menu_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback, "تم إنهاء المحادثة.")


@router.message(BotStates.support_chat_active)
async def process_support_chat_message(message: Message, state: FSMContext):
    try:
        ticket = await asyncio.to_thread(repo.get_or_create_support_ticket, message.from_user.id)
        msg_text = message.text or message.caption or f"[{getattr(message, 'content_type', 'message')}]"
        if ticket:
            await asyncio.to_thread(repo.add_support_message, ticket_id=ticket['id'],
                sender_type='user',
                sender_id=message.from_user.id,
                message_text=msg_text,
                content_type=str(getattr(message, 'content_type', 'message')),
                telegram_message_id=message.message_id
            )
    except Exception as e:
        logger.warning(f"Could not save support message: {e}")
    sent = await forward_support_message_to_admins(message)
    if sent:
        await message.answer(
            "✅ <b>وصلت رسالتك للإدارة</b>\n\n"
            "فيك تبعت رسالة تانية أو تنهي المحادثة من الزر بالأسفل.",
            reply_markup=get_support_chat_keyboard(), parse_mode="HTML"
        )
    else:
        await message.answer(
            "⚠️ <b>تعذّر إرسال رسالتك الآن</b>\n\n"
            "حاول مرة تانية بعد شوي، أو افتح الدعم الرسمي.",
            reply_markup=get_support_chat_keyboard(), parse_mode="HTML"
        )


@router.message(BotStates.entering_admin_message)
async def process_admin_message(message: Message, state: FSMContext):
    # توافق خلفي مع الحالة القديمة: أي رسالة هنا تُعامل كرسالة دعم مباشر.
    await state.set_state(BotStates.support_chat_active)
    await process_support_chat_message(message, state)


@router.callback_query(F.data.startswith("reply_user_"))
async def reply_user_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin_user(callback.from_user.id):
        await safe_answer_callback(callback, "⛔ هذا الزر للمشرفين فقط.", show_alert=True)
        return

    target_user_id = callback.data.replace("reply_user_", "", 1).strip()
    if not target_user_id.isdigit():
        await safe_answer_callback(callback, "🚧 معرف المستخدم غير صالح.", show_alert=True)
        return

    await state.update_data(reply_target_user_id=target_user_id)
    await state.set_state(BotStates.replying_to_user)
    await callback.message.answer(
        f"↩️ <b>رد على المستخدم</b>\n\n"
        f"🔖 Telegram ID: <code>{target_user_id}</code>\n\n"
        "اكتب ردك الآن. يمكنك إرسال نص أو صورة أو ملف.",
        parse_mode="HTML"
    )
    await safe_answer_callback(callback, "اكتب ردك الآن.")


@router.message(BotStates.replying_to_user)
async def process_admin_reply_to_user(message: Message, state: FSMContext):
    if not is_admin_user(message.from_user.id):
        await state.clear()
        await message.answer("⛔ <b>غير مسموح</b>\n\nلا يمكنك استخدام الرد الإداري.", parse_mode="HTML")
        return

    data = await state.get_data()
    target_user_id = data.get('reply_target_user_id')
    if not target_user_id:
        await state.clear()
        await message.answer("🚧 <b>انتهت صلاحية الرد</b>\n\nاضغط زر الرد من جديد.", parse_mode="HTML")
        return

    try:
        await message.bot.send_message(
            chat_id=target_user_id,
            text="📨 <b>رد من الإدارة</b>",
            parse_mode="HTML"
        )
        await message.bot.copy_message(
            chat_id=target_user_id,
            from_chat_id=message.chat.id,
            message_id=message.message_id
        )
        try:
            ticket = await asyncio.to_thread(repo.get_or_create_support_ticket, target_user_id)
            msg_text = message.text or message.caption or f"[{getattr(message, 'content_type', 'message')}]"
            if ticket:
                await asyncio.to_thread(repo.add_support_message, ticket_id=ticket['id'],
                    sender_type='admin',
                    sender_id=message.from_user.id,
                    message_text=msg_text,
                    content_type=str(getattr(message, 'content_type', 'message')),
                    telegram_message_id=message.message_id
                )
        except Exception as e:
            logger.warning(f"Could not save admin support reply: {e}")
        await message.answer("✅ <b>تم إرسال الرد</b>\n\nوصل ردك إلى المستخدم.", parse_mode="HTML")
    except Exception as e:
        logger.warning(f"process_admin_reply_to_user failed: {e}")
        await message.answer("⚠️ <b>تعذّر إرسال الرد</b>\n\nقد يكون المستخدم حظر البوت أو لم يبدأ المحادثة.", parse_mode="HTML")
    finally:
        await state.clear()


@router.callback_query(F.data == "contact_us")
async def contact_us_callback(callback: CallbackQuery):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🗂️ رسالة للإدارة", callback_data="message_admin")],
        [premium_button(text="☎️ فتح الدعم", url=settings.SUPPORT_LINK)],
        [premium_button(text="↩️ رجوع", callback_data="back_to_main_menu")]
    ])
    await safe_edit_text(
        callback.message,
        "📨 <b>تواصل معنا</b>\n\n"
        "نحن هنا لمساعدتك ✨\n"
        "اختر الطريقة المناسبة:",
        reply_markup=keyboard,
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data == "contests_menu")
async def contests_menu_callback(callback: CallbackQuery):
    contests = await asyncio.to_thread(repo.get_open_contests, limit=10)
    if not contests:
        await safe_edit_text(
            callback.message,
            "✨ <b>مسابقات Jude Robert</b>\n\nلا توجد مسابقات مفتوحة حالياً. تابعنا لمعرفة الجديد.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return
    await safe_edit_text(
        callback.message,
        "✨ <b>مسابقات Jude Robert</b>\n\nاختر المسابقة التي ترغب بالمشاركة فيها:",
        reply_markup=get_contests_list_keyboard(contests),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("contest_detail:"))
async def contest_detail_callback(callback: CallbackQuery):
    contest_id = int(callback.data.split(':', 1)[1])
    contest = await asyncio.to_thread(repo.get_contest, contest_id)
    if not contest:
        await safe_answer_callback(callback, "المسابقة غير موجودة", show_alert=True)
        return
    my_entry = await asyncio.to_thread(repo.get_contest_entry, contest_id, str(callback.from_user.id))
    joined_text = f"\n✔️ لقد أرسلت مشاركتك بالفعل وحالتها: <code>{my_entry.get('status')}</code>\n" if my_entry else ""
    text = (
        f"✨ <b>{html.escape(str(contest.get('title') or 'مسابقة'))}</b>\n\n"
        f"🖋️ <b>الوصف:</b>\n{html.escape(str(contest.get('description') or '—'))}\n\n"
        f"🏅 <b>نوع الجائزة:</b> <code>{contest.get('reward_type')}</code>\n"
        f"🪙 <b>قيمة الجائزة:</b> <code>{int(contest.get('reward_amount') or 0):,} ل.س جديدة</code>\n"
        f"🧑‍🤝‍🧑 <b>عدد الفائزين:</b> <code>{int(contest.get('winners_limit') or 1)}</code>\n"
        f"📎 <b>إثبات مطلوب:</b> <code>{'نعم' if contest.get('requires_proof') else 'لا'}</code>\n"
        f"{joined_text}"
    )
    keyboard = get_user_menu_keyboard(callback.from_user.id) if my_entry else get_contest_submit_keyboard(contest_id)
    await safe_edit_text(callback.message, text, reply_markup=keyboard, parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("contest_submit:"))
async def contest_submit_callback(callback: CallbackQuery, state: FSMContext):
    contest_id = int(callback.data.split(':', 1)[1])
    contest = await asyncio.to_thread(repo.get_contest, contest_id)
    if not contest:
        await safe_answer_callback(callback, "المسابقة غير موجودة", show_alert=True)
        return
    await state.update_data(contest_id=contest_id)
    await safe_edit_text(
        callback.message,
        "📨 <b>إرسال مشاركة للمسابقة</b>\n\n"
        "• ابعت نصاً أو رابطاً أو صورة أو ملفاً كإثبات.\n\n"
        "رح تُحفظ المشاركة لمراجعتها من الإدارة.",
        reply_markup=get_user_menu_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await state.set_state(BotStates.entering_contest_proof)
    await safe_answer_callback(callback)


@router.message(BotStates.entering_contest_proof)
async def process_contest_proof(message: Message, state: FSMContext):
    data = await state.get_data()
    contest_id = int(data.get('contest_id') or 0)
    if not contest_id:
        await message.answer("⚠️ <b>تعذّر تحديد المسابقة</b>\n\nابدأ المشاركة من صفحة المسابقة مجدداً.", parse_mode="HTML")
        await state.clear()
        return

    proof_text = (message.text or message.caption or '').strip()
    proof_type = 'text'
    proof_file_id = None

    if message.photo:
        proof_type = 'photo'
        proof_file_id = message.photo[-1].file_id
        if not proof_text:
            proof_text = 'صورة مرفقة كإثبات مشاركة'
    elif message.document:
        proof_type = 'document'
        proof_file_id = message.document.file_id
        if not proof_text:
            proof_text = f"ملف مرفق: {message.document.file_name or 'document'}"
    elif message.text:
        proof_type = 'text'
    else:
        await message.answer("⚠️ <b>المشاركة غير صالحة</b>\n\nأرسل نصاً أو صورة أو ملفاً للمسابقة.", parse_mode="HTML")
        return

    result = await asyncio.to_thread(repo.add_contest_entry, contest_id,
        str(message.from_user.id),
        proof_text=proof_text,
        proof_type=proof_type,
        proof_file_id=proof_file_id
    )
    reasons = {
        'contest_not_found': 'المسابقة غير موجودة.',
        'contest_closed': 'تم إغلاق المسابقة.',
        'already_joined': 'لقد شاركت مسبقاً في هذه المسابقة.',
        'not_saved': 'تعذر حفظ المشاركة.'
    }
    if not result.get('ok'):
        await message.answer(f"⛔ <b>تعذّر تسجيل المشاركة</b>\n\n{html.escape(str(reasons.get(result.get('reason'), 'تعذر تسجيل المشاركة.')))}", parse_mode="HTML")
        await state.clear()
        return

    # ✔️ إرسال إشعار إلى قناة المسابقات
    entry_id = result.get('entry_id')
    contest = await asyncio.to_thread(repo.get_contest, contest_id)
    user = await asyncio.to_thread(repo.get_user, str(message.from_user.id))

    if contest and entry_id:
        channel_id = getattr(settings, 'CONTEST_CHANNEL_ID', None)
        if channel_id:
            # بناء رسالة الإشعار
            username = user.get('telegram_username') or message.from_user.first_name or 'مستخدم'
            username_text = f"@{username}" if user.get('telegram_username') else username

            admin_text = (
                "━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✨ <b>مشاركة جديدة في المسابقة</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"🏅 <b>المسابقة:</b> {contest.get('title')}\n"
                f"🔖 <b>رقم المسابقة:</b> <code>#{contest_id}</code>\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                "🧑‍💼 <b>بيانات المشارك:</b>\n"
                f"├─ 🏷️ الاسم: {username_text}\n"
                f"├─ 🔖 Telegram ID: <code>{message.from_user.id}</code>\n"
                f"├─ 🕹️ Player ID: <code>{user.get('player_id') or 'غير مرتبط'}</code>\n"
                f"└─ 🔷 رصيد البوت: <code>{int(user.get('bot_balance') or 0):,} ل.س جديدة</code>\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"📎 <b>نوع المشاركة:</b> <code>{proof_type}</code>\n"
                f"🖋️ <b>نص المشاركة:</b> {proof_text}\n\n"
                f"⏰ <b>الوقت:</b> {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                f"📍 <b>رقم المشاركة:</b> <code>#{entry_id}</code>\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━━"
            )

            # أزرار القبول/الرفض
            admin_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [
                    premium_button(text="✔️ قبول المشاركة", callback_data=f"approve_contest_{entry_id}"),
                    premium_button(text="⛔ رفض المشاركة", callback_data=f"reject_contest_{entry_id}")
                ],
                [premium_button(text="🧑‍💼 تفاصيل المستخدم", callback_data=f"user_details_{message.from_user.id}")]
            ])

            try:
                # إرسال الصورة إذا كانت موجودة
                if proof_type == 'photo' and proof_file_id:
                    await message.bot.send_photo(
                        chat_id=channel_id,
                        photo=proof_file_id,
                        caption=admin_text,
                        reply_markup=admin_keyboard,
                        parse_mode="HTML"
                    )
                elif proof_type == 'document' and proof_file_id:
                    await message.bot.send_document(
                        chat_id=channel_id,
                        document=proof_file_id,
                        caption=admin_text,
                        reply_markup=admin_keyboard,
                        parse_mode="HTML"
                    )
                else:
                    await message.bot.send_message(
                        chat_id=channel_id,
                        text=admin_text,
                        reply_markup=admin_keyboard,
                        parse_mode="HTML"
                    )
            except Exception as e:
                logger.warning(f"Failed to send contest notification to channel: {e}")

    await message.answer(
        "✅ <b>وصلتنا مشاركتك</b>\n\nرح تراجعها الإدارة، وإذا فزت بتوصلك الجائزة أو كود الهدية مباشرة.",
        reply_markup=get_user_menu_keyboard(message.from_user.id),
        parse_mode="HTML",
    )
    await state.clear()


@router.callback_query(F.data == "jackpot_menu")
async def jackpot_menu_callback(callback: CallbackQuery):
    await send_coming_soon(callback, "✨ مسابقات Jude Robert")


@router.callback_query(F.data == "offers_menu")
async def offers_menu_callback(callback: CallbackQuery):
    """عرض البونصات والعروض الفعالة للمستخدم."""
    try:
        rules = await asyncio.to_thread(repo.get_active_bonus_rules)
    except Exception as e:
        logger.error(f"offers_menu failed to load bonus rules: {e}")
        rules = []

    if not rules:
        text = (
            "🧧 <b>العروض والبونصات</b>\n\n"
            "لا توجد عروض فعّالة حالياً.\n"
            "تابعنا؛ سنضيف عروضاً جديدة قريباً."
        )
    else:
        method_labels = {
            'all': 'كل طرق الإيداع',
            'syriatel': 'Syriatel Cash',
            'sham_syp': 'Sham Cash SYP',
            'sham_usd': 'Sham Cash USD',
            'usdt_trc': 'USDT TRC20',
            'usdt_bep': 'USDT BEP20',
        }
        text = (
            "🧧 <b>العروض والبونصات الفعّالة</b>\n\n"
            "🔆 يتم تطبيق البونص تلقائياً عند قبول طلب الإيداع إذا كانت شروط العرض مطابقة.\n"
            "إذا انطبق أكثر من عرض، تحصل على أعلى بونص فقط.\n\n"
        )
        for rule in rules[:10]:
            method = method_labels.get(rule.get('payment_method'), rule.get('payment_method') or 'كل الطرق')
            min_amount = float(rule.get('min_amount_syp') or 0)
            max_bonus = float(rule.get('max_bonus_syp') or 0)
            text += (
                f"🏷️ <b>{rule.get('title')}</b>\n"
                f"📈 البونص: <code>{float(rule.get('percent') or 0):g}%</code>\n"
                f"💳 طريقة الإيداع: <code>{method}</code>\n"
            )
            if min_amount > 0:
                text += f"🪙 الحد الأدنى: <code>{min_amount:,.0f} ل.س جديدة</code>\n"
            else:
                text += "🪙 الحد الأدنى: <code>بدون حد أدنى</code>\n"
            if max_bonus > 0:
                text += f"🛡️ الحد الأعلى للبونص: <code>{max_bonus:,.0f} ل.س جديدة</code>\n"
            text += "\n"

        text += "📨 للاستفادة من العرض، اختر <b>شحن رصيد</b> من القائمة الرئيسية."

    await safe_edit_text(
        callback.message,
        text,
        reply_markup=get_user_menu_keyboard(callback.from_user.id),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)



@router.callback_query(F.data == "weekly_leaderboard_menu")
async def weekly_leaderboard_menu_callback(callback: CallbackQuery):
    """🌟 (Update 18) لوحة المتصدرين الأسبوعية حسب دوران المراهنات في iChancy."""
    back_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🔁 تحديث العرض", callback_data="weekly_leaderboard_menu")],
        [premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")],
    ])
    try:
        feats = await asyncio.to_thread(repo.get_user_features_settings)
        enabled = bool(feats.get('leaderboard_enabled', True))
        weekly_mode = str(feats.get('leaderboard_type') or 'all_time') == 'weekly'
        cfg = await asyncio.to_thread(repo.get_lb_config)

        if not enabled or not weekly_mode:
            text = (
                "🏅 <b>لوحة المتصدرين الأسبوعية</b>\n\n"
                "المسابقة الأسبوعية غير مفعّلة حالياً.\n"
                "ترقّب إعلان الإدارة لانطلاق جولات الدوران 🎲"
            )
            await safe_edit_text(callback.message, text, reply_markup=back_keyboard, parse_mode="HTML")
            await safe_answer_callback(callback)
            return

        lb = await asyncio.to_thread(repo.get_weekly_turnover_leaderboard, limit=10, telegram_id=callback.from_user.id)
        last_refresh = await asyncio.to_thread(repo.get_lb_last_refresh)
        refresh_txt = last_refresh.strftime('%Y-%m-%d %H:%M') if last_refresh else 'قريباً بعد أول تحديث'

        rank_emoji = {1: '🏆', 2: '🎖️', 3: '🏵️'}
        text = (
            "🏅 <b>المتصدرون الأسبوعيون — دوران المراهنات 🎲</b>\n"
            f"🕰️ آخر تحديث: <code>{refresh_txt}</code>\n"
        )
        if cfg['min_weekly_turnover'] > 0:
            text += f"🧿 حد التأهل: <code>{cfg['min_weekly_turnover']:,}</code> نقطة دوران\n"

        prizes = []
        if cfg['prize_1'] > 0:
            prizes.append(f"🏆 {cfg['prize_1']:,}")
        if cfg['prize_2'] > 0:
            prizes.append(f"🎖️ {cfg['prize_2']:,}")
        if cfg['prize_3'] > 0:
            prizes.append(f"🏵️ {cfg['prize_3']:,}")
        if prizes:
            text += f"🧧 جوائز الأسبوع: <b>{' | '.join(prizes)}</b> SYP 💳\n"

        top = lb.get('top') or []
        if not top:
            text += (
                "\nلا يوجد متسابقون متتبَّعون بعد.\n"
                "أنشئ حساب iChancy والعب — سيظهر اسمك هنا تلقائياً ✨\n"
            )
        else:
            text += "\n"
            for entry in top[:10]:
                medal = rank_emoji.get(entry['rank'], f"#{entry['rank']}")
                text += f"{medal} <b>{entry['username']}</b> — <code>{entry['weekly_turnover']:,}</code>\n"

        my_rank = lb.get('my_rank')
        if my_rank:
            qualify_txt = "✔️ متأهل" if lb.get('qualifies') else "⏳ دون حد التأهل"
            text += f"\n📍 <b>مركزك:</b> #{my_rank} — <code>{lb.get('my_score', 0):,}</code> ({qualify_txt})"
        elif lb.get('my_score') is not None:
            text += "\n📍 لم تدخل السباق بعد — العب في iChancy لتحجز مقعدك!"

        last = await asyncio.to_thread(repo.get_lb_last_results, limit=3)
        if last.get('results'):
            wk = last['week_start']
            wk_txt = wk.strftime('%Y-%m-%d') if hasattr(wk, 'strftime') else str(wk)
            text += f"\n\n━━━━ 🏅 نتائج الأسبوع الماضي ({wk_txt}) ━━━━\n"
            for r in last['results']:
                medal = rank_emoji.get(r['rank'], f"#{r['rank']}")
                prize_txt = f" (+{int(r['prize_syp']):,} 💳)" if r.get('prize_syp') else ""
                text += f"{medal} {r['username']} — <code>{int(r['weekly_turnover']):,}</code>{prize_txt}\n"

        await safe_edit_text(callback.message, text, reply_markup=back_keyboard, parse_mode="HTML")
        await safe_answer_callback(callback)
    except Exception as e:
        logger.error(f"weekly_leaderboard_menu error: {e}", exc_info=True)
        await safe_answer_callback(callback, "🚧 تعذّر تحميل اللوحة الآن، حاول لاحقاً.", show_alert=True)


@router.callback_query(F.data == "prediction_cards_menu")
async def prediction_cards_menu_callback(callback: CallbackQuery):
    """عرض بطاقات التوقع المفتوحة للمستخدم."""
    cards = await asyncio.to_thread(repo.get_open_prediction_cards, limit=10)
    if not cards:
        text = (
            "🎟️ <b>بطاقات التوقع</b>\n\n"
            "لا توجد بطاقات توقع مفتوحة حالياً.\n"
            "تابعنا لاحقاً عند فتح مباريات جديدة ✨"
        )
        await safe_edit_text(callback.message, text, reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
        await safe_answer_callback(callback)
        return

    text = (
        "🎟️ <b>بطاقات التوقع المفتوحة</b>\n\n"
        "اختر بطاقة للمشاركة.\n"
        "🚧 يمكنك تثبيت توقع واحد فقط لكل بطاقة."
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=get_prediction_cards_list_keyboard(cards),
        parse_mode="HTML"
    )
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("prediction_card_detail:"))
async def prediction_card_detail_callback(callback: CallbackQuery):
    card_id = int(callback.data.split(':', 1)[1])
    card = await asyncio.to_thread(repo.get_prediction_card, card_id)
    if not card:
        await safe_answer_callback(callback, "البطاقة غير موجودة", show_alert=True)
        return
    import json
    try:
        options = json.loads(card.get('options_json') or '[]')
    except Exception:
        options = []
    summary = await asyncio.to_thread(repo.get_prediction_card_summary, card_id)
    total_entries = sum(int(x.get('count') or 0) for x in summary)
    my_entry = await asyncio.to_thread(repo.get_user_prediction_entry, card_id, str(callback.from_user.id))
    my_text = f"\n✔️ توقعك الحالي: <code>{my_entry.get('selected_option')}</code>\n" if my_entry else "\n"
    limit_text = f"{int(card.get('max_predictions') or 0):,}" if int(card.get('max_predictions') or 0) > 0 else "بدون حد"
    closes_at = card.get('closes_at')
    closes_label = closes_at.strftime('%Y-%m-%d %H:%M') if closes_at else 'غير محدد'
    options_text = "\n".join([f"• <code>{o}</code>" for o in options]) if options else "—"
    text = (
        f"🎟️ <b>{card.get('title')}</b>\n\n"
        f"⚽ <b>المباراة:</b> <code>{card.get('team_a')}</code> × <code>{card.get('team_b')}</code>\n"
        f"📍 <b>الحالة:</b> <code>{card.get('status')}</code>\n"
        f"🎟️️ <b>عدد البطاقات:</b> <code>{limit_text}</code>\n"
        f"🧑‍🤝‍🧑 <b>المشاركات الحالية:</b> <code>{total_entries}</code>\n"
        f"🪙 <b>الجائزة لكل فائز:</b> <code>{int(card.get('reward_syp') or 0):,} ل.س جديدة</code>\n"
        f"🕰️ <b>الإغلاق:</b> <code>{closes_label}</code>\n"
        f"{my_text}"
        f"\n🧿 <b>خيارات التوقع:</b>\n{options_text}"
    )
    keyboard = get_user_menu_keyboard(callback.from_user.id) if my_entry or str(card.get('status')) != 'open' else get_prediction_card_options_keyboard(card_id, options, callback.from_user.id)
    await safe_edit_text(callback.message, text, reply_markup=keyboard, parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("predict_select:"))
async def prediction_select_callback(callback: CallbackQuery):
    _, card_id, selected_option = callback.data.split(':', 2)
    result = await asyncio.to_thread(repo.add_prediction_entry_safe, int(card_id), str(callback.from_user.id), selected_option)
    reasons = {
        'card_not_found': 'البطاقة غير موجودة.',
        'card_closed': 'تم إغلاق هذه البطاقة أو انتهى وقتها.',
        'already_predicted': 'لقد ثبّت توقعك مسبقاً لهذه البطاقة.',
        'limit_reached': 'اكتمل عدد البطاقات المتاحة.',
        'invalid_option': 'الخيار المحدد غير صالح.',
        'not_saved': 'تعذر حفظ التوقع، حاول لاحقاً.',
    }
    if not result.get('ok'):
        await safe_answer_callback(callback, reasons.get(result.get('reason'), 'تعذر تسجيل التوقع.'), show_alert=True)
        return

    # ✔️ إرسال إشعار إلى قناة المسابقات عند التوقع
    channel_id = getattr(settings, 'CONTEST_CHANNEL_ID', None)
    if channel_id:
        try:
            card = await asyncio.to_thread(repo.get_prediction_card, int(card_id))
            user = await asyncio.to_thread(repo.get_user, str(callback.from_user.id))
            if card and user:
                username = user.get('telegram_username') or callback.from_user.first_name or 'مستخدم'
                username_text = f"@{username}" if user.get('telegram_username') else username

                summary = await asyncio.to_thread(repo.get_prediction_card_summary, int(card_id))
                total_entries = sum(int(x.get('count') or 0) for x in summary)

                notification_text = (
                    "━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "🎟️ <b>توقع جديد</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"⚽ <b>المباراة:</b> <code>{card.get('team_a')}</code> × <code>{card.get('team_b')}</code>\n"
                    f"🎟️ <b>البطاقة:</b> {card.get('title')}\n"
                    f"🧿 <b>التوقع:</b> <code>{selected_option}</code>\n\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"🧑‍💼 <b>المشارك:</b> {username_text}\n"
                    f"🔖 <b>Telegram ID:</b> <code>{callback.from_user.id}</code>\n"
                    f"🕹️ <b>Player ID:</b> <code>{user.get('player_id') or 'غير مرتبط'}</code>\n\n"
                    f"⏰ <b>الوقت:</b> {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                    f"🧑‍🤝‍🧑 <b>إجمالي التوقعات:</b> <code>{total_entries}</code>\n\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━"
                )

                await callback.bot.send_message(
                    chat_id=channel_id,
                    text=notification_text,
                    parse_mode="HTML"
                )
        except Exception as e:
            logger.warning(f"Failed to send prediction notification to channel: {e}")

    await safe_answer_callback(callback, '✔️ تم تثبيت توقعك بنجاح', show_alert=True)
    callback.data = f'prediction_card_detail:{card_id}'
    await prediction_card_detail_callback(callback)


@router.callback_query(F.data == "deposit_game_acc")
async def deposit_game_acc_callback(callback: CallbackQuery, state: FSMContext):
    """شحن حساب اللعبة: تحويل رصيد البوت (SYP) إلى رصيد اللعبة (ل.س جديدة) — فوري."""
    if not await _ensure_service_gate(callback.message, callback.from_user.id, 'game', edit=True):
        await safe_answer_callback(callback)
        return
    if not await require_ichancy_registered(callback):
        return

    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await safe_edit_text(
            callback.message,
            "⛔ <b>تعذّر العثور على حسابك.</b>\n\nارجع للقائمة الرئيسية وحاول مرة ثانية.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    bot_settings = await asyncio.to_thread(repo.get_bot_settings)
    game_min_deposit = int(bot_settings.get('game_min_deposit_syp') or 20000)
    bot_balance = int(safe_balance(user))
    cashback_pending = int(user.get('cashback_pending_balance') or 0)
    checkin_pending = int(user.get('checkin_pending_balance') or 0)
    promo_pending = int(user.get('promo_pending_balance') or 0)
    restricted_pending = cashback_pending + checkin_pending + promo_pending
    cached_game_balance = await asyncio.to_thread(repo.get_user_game_balance, telegram_id)

    # أكواد الشحن وأرصدة المكافآت تُحوّل مباشرة إلى اللعبة ولا تُعامل كرصد نقدي قابل للسحب.
    if bot_balance <= 0 and restricted_pending > 0:
        await state.update_data(
            game_deposit_syp=0,
            game_deposit_nsp=restricted_pending,
            game_deposit_cash_nsp=0,
            game_deposit_bonus=0,
            game_deposit_cashback=cashback_pending,
            game_deposit_checkin=checkin_pending,
            game_deposit_promo=promo_pending,
            game_deposit_cached_balance=cached_game_balance,
            game_min_deposit_syp=game_min_deposit,
        )
        confirmation_text = (
            "🎟️ <b>شحن رصيد الأكواد إلى حساب اللعبة</b>\n\n"
            "رصيد الأكواد مخصّص لشحن iChancy فقط؛ لا يلزم وجود رصيد نقدي في البوت ولا يمكن سحبه نقداً.\n\n"
            f"🎟️ رصيد الأكواد: <code>{format_new(promo_pending)} ل.س جديدة</code>\n"
            f"🎁 أرصدة أخرى مخصصة للشحن: <code>{format_new(cashback_pending + checkin_pending)} ل.س جديدة</code>\n"
            f"🕹️ الإجمالي الذي سيصل لحساب اللعبة: <code>{format_new(restricted_pending)} ل.س جديدة</code>\n"
            f"🕹️ حساب اللعبة المسجل: <code>{html.escape(str(user.get('player_id') or '—'))}</code>\n\n"
            "أكد العملية ليتم تحويل الرصيد المقيّد إلى حسابك في iChancy."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="✔️ تأكيد شحن رصيد الأكواد", callback_data="confirm_game_deposit")],
            [premium_button(text="⛔ إلغاء", callback_data="back_to_main_menu")],
        ])
        await safe_edit_text(callback.message, confirmation_text, reply_markup=keyboard, parse_mode="HTML")
        await state.set_state(BotStates.confirming_game_deposit)
        await safe_answer_callback(callback)
        return

    if bot_balance <= 0:
        await safe_edit_text(
            callback.message,
            "⛔ <b>ما في رصيد متاح لشحن اللعبة حالياً.</b>\n\nإذا استرديت كود شحن، رح يظهر رصيده هون ويصير بإمكانك تحويله لحساب iChancy. الرصيد المقيّد للشحن لا يمكن سحبه نقداً.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    if bot_balance + restricted_pending < game_min_deposit:
        await safe_edit_text(
            callback.message,
            f"⛔ <b>رصيدك الحالي لا يكفي لشحن حساب اللعبة.</b>\n\n"
            f"🔷 رصيدك النقدي: <code>{bot_balance:,} ل.س جديدة</code>\n"
            f"🎟️ الرصيد المقيّد للشحن: <code>{restricted_pending:,} ل.س جديدة</code>\n"
            f"🚧 الحد الأدنى للشحنة: <code>{game_min_deposit:,} ل.س جديدة</code>\n\n"
            "يمكن استخدام رصيد الأكواد للشحن حتى لو لم يكن قابلاً للسحب؛ أضف رصيداً أو استرد أكواداً حتى يبلغ الإجمالي الحد الأدنى.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    await state.update_data(game_deposit_cached_balance=cached_game_balance, game_min_deposit_syp=game_min_deposit)

    text = (
        f"📨 <b>شحن حساب اللعبة (iChancy)</b>\n\n"
        f"🔷 <b>رصيدك في البوت:</b> <code>{bot_balance:,} ل.س جديدة</code>\n"
        f"🎟️ <b>رصيد أكواد محجوز لشحن اللعبة:</b> <code>{promo_pending:,} ل.س جديدة</code>\n"
        f"🕹️ <b>رصيد اللعبة المسجل:</b> <code>{cached_game_balance:,} ل.س جديدة</code>\n"
        f"💹 <b>التحويل:</b> <code>1 ل.س جديدة = 1 ل.س جديدة</code>\n"
        f"🚧 <b>الحد الأدنى للشحن:</b> <code>{format_new(game_min_deposit)} ل.س جديدة</code>\n\n"
        f"📈 <b>أقصى مساهمة نقدية:</b> <code>{format_new(bot_balance)} ل.س جديدة</code>\n"
        f"🎟️ رصيد الأكواد والمكافآت المقيّد يُضاف تلقائياً للشحنة ولا يحتاج رصيداً نقدياً مقابله.\n\n"
        f"اكتب المبلغ النقدي الذي تريد تحويله <b>بالليرة السورية الجديدة</b> ↘️\n"
        f"<i>ملاحظة: لا ننتظر تحديث رصيد اللعبة من الموقع هنا لتبقى العملية أسرع.</i>"
    )
    await safe_edit_text(callback.message, text, parse_mode="HTML")
    await state.set_state(BotStates.entering_game_deposit_amount)
    await safe_answer_callback(callback)


async def _pending_deposit_amount(message: Message, state: FSMContext):
    return bool((await state.get_data()).get('deposit_prompt'))


@router.callback_query(F.data == "deposit_followup_cancel")
async def cancel_followup(callback: CallbackQuery, state: FSMContext):
    await state.update_data(deposit_prompt=False)
    await callback.message.edit_reply_markup(reply_markup=None)
    await safe_answer_callback(callback, "تم إلغاء الشحن. رصيدك محفوظ في البوت.")


@router.callback_query(F.data == "deposit_full_balance")
async def full_balance_followup(callback: CallbackQuery, state: FSMContext):
    if await state.get_state() not in (None, BotStates.entering_game_deposit_amount.state):
        await safe_answer_callback(callback, "أنهِ العملية الحالية أولاً أو أرسل /cancel.", show_alert=True)
        return
    await safe_answer_callback(callback)
    await _prepare_game_deposit(callback.message, state, callback.from_user.id, None)


@router.message(StateFilter(None), F.chat.type == "private", F.text.regexp(r"^[\d,\s]+$"), _pending_deposit_amount)
@router.message(BotStates.entering_game_deposit_amount)
async def process_game_deposit_amount(message: Message, state: FSMContext):
    try:
        amount_syp = int((message.text or '').strip().replace(',', ''))
        if amount_syp <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⛔ <b>المبلغ غير صالح</b>\n\nأرسل مبلغاً رقمياً صحيحاً.", parse_mode="HTML")
        return

    await _prepare_game_deposit(message, state, message.from_user.id, amount_syp)


async def _prepare_game_deposit(message, state, user_id, amount_syp):
    if not await _ensure_service_gate(message, user_id, 'game'):
        return
    telegram_id = str(user_id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user or not user.get('player_id'):
        await message.answer("اربط حساب iChancy أولاً.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="إنشاء حساب iChancy", callback_data="create_ichancy_account", style="success")]
        ]))
        return
    if amount_syp is None:
        amount_syp = int(safe_balance(user))
        if amount_syp <= 0:
            await message.answer("لا يوجد رصيد متاح للشحن.")
            return
    data = await state.get_data()
    game_min_deposit = int(data.get('game_min_deposit_syp') or (await asyncio.to_thread(repo.get_bot_settings)).get('game_min_deposit_syp') or 20000)
    if amount_syp > int(safe_balance(user)):
        await message.answer(f"⚠️ <b>الرصيد النقدي غير كافٍ</b>\n\nرصيدك النقدي: <code>{int(safe_balance(user)):,} ل.س جديدة</code>. أدخل مساهمة نقدية أقل؛ رصيد الأكواد يُضاف تلقائياً.", parse_mode="HTML")
        return

    # أرصدة الأكواد والمكافآت تضاف للشحنة، وتُحتسب مع المساهمة النقدية عند تطبيق الحد الأدنى.
    amount_nsp = amount_syp
    bonus_to_apply = await asyncio.to_thread(repo.calculate_game_bonus_for_deposit, amount_syp)
    cashback_pending = int(user.get('cashback_pending_balance') or 0)
    checkin_pending = int(user.get('checkin_pending_balance') or 0)
    promo_pending = int(user.get('promo_pending_balance') or 0)
    total_new = amount_syp + bonus_to_apply + cashback_pending + checkin_pending + promo_pending
    if total_new < game_min_deposit:
        await message.answer(
            f"⛔ إجمالي الشحنة أقل من الحد الأدنى <code>{game_min_deposit:,} ل.س جديدة</code>.\n\n"
            f"المساهمة النقدية ورصيد الأكواد/المكافآت معاً: <code>{total_new:,} ل.س جديدة</code>.\n"
            "أدخل مساهمة أكبر أو استرد أكواداً إضافية؛ رصيد الأكواد يُحتسب للشحن ولا يلزم أن يكون نقدياً.",
            parse_mode="HTML"
        )
        return
    data = await state.get_data()
    await state.update_data(
        deposit_prompt=False,
        game_deposit_syp=amount_syp,
        game_deposit_nsp=total_new,
        game_deposit_cash_nsp=amount_syp,
        game_deposit_bonus=bonus_to_apply,
        game_deposit_cashback=cashback_pending,
        game_deposit_checkin=checkin_pending,
        game_deposit_promo=promo_pending,
        game_deposit_cached_balance=int(data.get('game_deposit_cached_balance') or await asyncio.to_thread(repo.get_user_game_balance, telegram_id)),
    )

    bonus_line = ""
    if bonus_to_apply > 0:
        bonus_line = f"🧧 بونص الشحن: <code>{format_new(bonus_to_apply)} ل.س جديدة</code> — رصيد طبيعي كامل\n"
    else:
        bonus_line = "🧧 لا يوجد بونص شحن مفعّل حالياً.\n"

    cash_confirmation_line = (
        f"🎟️ الشحنة ممولة من الرصيد المقيّد فقط: <code>{format_new(total_new)} ل.س جديدة</code>\n"
        if amount_syp == 0
        else f"💹 مساهمة نقدية: <code>{format_new(amount_syp)} ل.س جديدة</code>\n"
    )
    confirm_text = (
        f"🗒️ <b>تأكيد شحن حساب اللعبة</b>\n\n"
        f"{cash_confirmation_line}"
        f"{bonus_line}"
        f"🕹️ الإجمالي الذي سيصل للعبة: <code>{format_new(total_new)} ل.س جديدة</code>\n"
        f"🎟️ رصيد الأكواد المضاف للشحنة: <code>{format_new(promo_pending)} ل.س جديدة</code>\n"
        f"📈 التحويل: 1 ل.س جديدة = 1 ل.س جديدة\n"
        f"🔷 رصيدك النقدي بعد العملية: <code>{int(safe_balance(user)) - amount_syp:,} ل.س جديدة</code>\n"
        f"💰 المبلغ المدفوع من رصيد البوت: <code>{amount_syp:,} ل.س جديدة</code>\n\n"
        f"✅ <b>البونص يصل كرصد طبيعي كامل ويمكن سحبه من اللعبة دون خصم.</b>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✔️ تأكيد الشحن", callback_data="confirm_game_deposit")],
        [premium_button(text="⛔ إلغاء", callback_data="back_to_main_menu")]
    ])
    await message.answer(confirm_text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(BotStates.confirming_game_deposit)


@router.callback_query(F.data == "confirm_game_deposit", BotStates.confirming_game_deposit)
async def confirm_game_deposit_callback(callback: CallbackQuery, state: FSMContext):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, 'game')
    if not allowed:
        await callback.message.answer(f"🛡️ <b>الخدمة غير متاحة</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
        await state.clear()
        await safe_answer_callback(callback, reason, show_alert=True)
        return
    data = await state.get_data()
    if not data or 'game_deposit_syp' not in data:
        await send_expired_flow_message(callback.message, callback.from_user.id)
        await state.clear()
        await safe_answer_callback(callback, "🚧 انتهت صلاحية الطلب.", show_alert=True)
        return

    amount_syp = Decimal(str(data['game_deposit_syp']))
    await state.clear()
    await safe_edit_text(
        callback.message,
        "⏳ <b>عم ننفّذ عملية الشحن</b>\n\nعم نتواصل مع iChancy، استنى شوي وما تعيد إرسال الطلب.",
        parse_mode="HTML"
    )

    result = await deposit_to_player_game(
        user_id=str(callback.from_user.id),
        amount_syp=amount_syp,
        bot=callback.bot
    )
    success = result.get('success') if isinstance(result, dict) else bool(result)

    if success:
        user = {
            'bot_balance': int(result.get('bot_balance') or 0),
            'game_bonus_amount': int(result.get('game_bonus_amount') or 0),
        }
        new_game = int(result.get('game_balance') or 0)
        cash_amount = int(result.get('cash_amount') or amount_syp) if isinstance(result, dict) else int(amount_syp)
        bonus_amount = int(result.get('bonus_amount') or 0) if isinstance(result, dict) else 0
        promo_amount = int(result.get('promo_amount') or 0) if isinstance(result, dict) else 0
        total_to_game = int(result.get('total_to_game') or data['game_deposit_nsp']) if isinstance(result, dict) else int(data['game_deposit_nsp'])
        bonus_success_line = f"🧧 بونص اللعب المرفق: <code>{bonus_amount:,} ل.س جديدة</code>\n" if bonus_amount > 0 else ""
        promo_success_line = f"🎟️ رصيد الأكواد المستخدم: <code>{promo_amount:,} ل.س جديدة</code>\n" if promo_amount > 0 else ""
        await safe_edit_text(
            callback.message,
            f"✅ <b>تم شحن حساب اللعبة بنجاح</b>\n\nهاي تفاصيل العملية ورصيدك بعد الشحن:\n\n"
            f"💹 من رصيدك: <code>{cash_amount:,} ل.س جديدة</code> → <code>{cash_amount:,} ل.س جديدة</code>\n"
            f"{bonus_success_line}"
            f"{promo_success_line}"
            f"🕹️ الإجمالي الذي وصل إلى iChancy: <code>{total_to_game:,} ل.س جديدة</code>\n"
            f"🔷 رصيد البوت الآن: {_fmt_syp_dual(safe_balance(user))}\n"
            f"🧧 بونص اللعب النشط داخل اللعبة: <code>{int(user.get('game_bonus_amount') or 0):,} ل.س جديدة</code>\n"
            f"🕹️ رصيد iChancy المسجل: <code>{new_game:,} ل.س جديدة</code>\n\n"
            f"🏡 يمكنك العودة إلى القائمة الرئيسية أدناه.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback, "تم الشحن بنجاح!")
    else:
        if isinstance(result, dict) and result.get('reason') in ('player_not_linked','link_unverified'):
            text = ("حسابك ما ظهر بنفس الاسم والآيدي عند الوكيل الحالي. تواصل مع الدعم لمراجعة الربط."
                    if result['reason']=='player_not_linked' else "تعذّر التحقق من ربط حسابك حالياً. جرّب بعد شوي.")
            await safe_edit_text(callback.message, "⚠️ "+text+"\nما خصمنا شي من رصيدك.",
                                 reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
            await safe_answer_callback(callback, "ما تم الشحن.")
            return
        if isinstance(result, dict) and result.get('uncertain'):
            await safe_edit_text(
                callback.message,
                "🚧 <b>عملية الشحن قيد التحقق اليدوي</b>\n\n"
                "أرسل iChancy نتيجة غير مؤكدة: قد يكون الشحن تم فعلاً لكن لم نتمكن من تأكيد تغير الرصيد فوراً.\n"
                "تم إبقاء العملية معلّقة وسيقوم المشرف بمراجعتها. لم يتم رد الرصيد تلقائياً لحماية حسابك من أي تضارب.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id),
                parse_mode="HTML"
            )
            await safe_answer_callback(callback, "قيد التحقق", show_alert=True)
        else:
            await safe_edit_text(
                callback.message,
                "⛔ <b>فشلت عملية الشحن!</b>\n\nتمت إعادة الرصيد إذا لم يتم تنفيذ العملية. قد يكون السبب:\n"
                "• فشل الاتصال بخوادم iChancy\n• خطأ مؤقت في الجلسة أو الشبكة\n\nحاول مجدداً بعد قليل.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id),
                parse_mode="HTML"
            )
            await safe_answer_callback(callback, "فشل الشحن.", show_alert=True)


@router.callback_query(F.data == "withdraw_game_acc")
async def withdraw_game_acc_callback(callback: CallbackQuery, state: FSMContext):
    """سحب من حساب iChancy بالليرة الجديدة إلى رصيد البوت بنسبة 1=1."""
    if not await _ensure_service_gate(callback.message, callback.from_user.id, 'game', edit=True):
        await safe_answer_callback(callback)
        return
    if not await require_ichancy_registered(callback):
        return

    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await callback.message.edit_text("⚠️ <b>ما لقينا حسابك</b>\n\nابدأ من جديد باستخدام /start.", parse_mode="HTML")
        await callback.answer()
        return

    # جلب رصيد اللعبة الفعلي مرة واحدة فقط، ثم استخدامه خلال نفس العملية لتقليل البطء.
    await safe_edit_text(callback.message, "⏳ <b>عم نجيب رصيدك الفعلي باللعبة</b>\n\nلحظات من فضلك…", parse_mode="HTML")
    api_balance = await ichancy_api_client.get_player_balance(user['player_id'])
    if api_balance is not None:
        game_balance = int(api_balance)
        await asyncio.to_thread(repo.update_user_game_balance, telegram_id, game_balance)
    else:
        game_balance = await asyncio.to_thread(repo.get_user_game_balance, telegram_id)
        logger.warning(f"Could not fetch live balance for user {telegram_id}, falling back to DB cached: {game_balance}")
    await state.update_data(game_withdraw_balance=game_balance)

    if game_balance <= 0:
        await safe_edit_text(
            callback.message,
            f"⛔ <b>لا يوجد رصيد في حساب iChancy حالياً.</b>\n\nرصيدك في iChancy: <code>{game_balance:,} ل.س جديدة</code>\n"
            "توجّه إلى اللعبة وحقق بعض النقاط، ثم عُد لسحبها إلى البوت.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback)
        return

    net_if_full = int(game_balance)
    bonus_info_line = ""

    text = (
        f"📬 <b>سحب من حساب اللعبة (iChancy)</b>\n\n"
        f"🕹️ <b>رصيدك الفعلي في iChancy:</b> <code>{game_balance:,} ل.س جديدة</code>\n"
        f"{bonus_info_line}"
        f"🔷 <b>رصيدك في البوت:</b> <code>{int(safe_balance(user)):,} ل.س جديدة</code>\n"
        f"💹 <b>التحويل:</b> <code>1 ل.س جديدة = 1 ل.س جديدة</code>\n\n"
        f"📈 <b>الصافي إذا سحبت كامل الرصيد:</b> <code>{net_if_full:,} ل.س جديدة</code>\n\n"
        f"اكتب المبلغ الذي تريد سحبه <b>بالليرة السورية الجديدة</b> ↘️"
    )
    await safe_edit_text(callback.message, text, parse_mode="HTML")
    await state.set_state(BotStates.entering_game_withdraw_amount)
    await safe_answer_callback(callback)


@router.message(BotStates.entering_game_withdraw_amount)
async def process_game_withdraw_amount(message: Message, state: FSMContext):
    try:
        amount_nsp = int(message.text.strip().replace(',', ''))
        if amount_nsp <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل مبلغاً رقمياً صحيحاً بالليرة السورية الجديدة.", parse_mode="HTML")
        return

    telegram_id = str(message.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)

    data = await state.get_data()
    game_balance = int(data.get('game_withdraw_balance') or await asyncio.to_thread(repo.get_user_game_balance, telegram_id))

    if amount_nsp > game_balance:
        await message.answer(f"⚠️ <b>رصيد اللعبة غير كافٍ</b>\n\nرصيدك الفعلي: <code>{game_balance:,} ل.س جديدة</code>. أدخل مبلغاً أقل.", parse_mode="HTML")
        return

    # المستخدم يدخل الليرة الجديدة، ورصيد البوت يُضاف بنفس القيمة (1=1).
    amount_syp = amount_nsp
    bonus_deducted = 0
    cash_to_credit = amount_syp
    await state.update_data(
        game_withdraw_nsp=amount_nsp,
        game_withdraw_syp=cash_to_credit,
        game_withdraw_gross_syp=amount_syp,
        game_withdraw_bonus_deducted=bonus_deducted,
        game_withdraw_balance=game_balance,
    )

    bonus_line = ""

    confirm_text = (
        f"🗒️ <b>تأكيد السحب من حساب اللعبة</b>\n\n"
        f"💹 سيتم سحب: <code>{amount_nsp:,} ل.س جديدة</code> من حساب iChancy\n"
        f"{bonus_line}"
        f"🔷 المبلغ الكامل الذي سيضاف لرصيد البوت: <code>{format_new(cash_to_credit)} ل.س جديدة</code>\n"
        f"📈 التحويل: 1 ل.س جديدة = 1 ل.س جديدة\n"
        f"🔷 رصيد البوت بعد العملية: <code>{format_new(int(safe_balance(user)) + cash_to_credit)} ل.س جديدة</code>\n\n"
        f"✅ <b>كل الرصيد داخل اللعبة طبيعي وقابل للسحب بالكامل.</b>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✔️ تأكيد السحب", callback_data="confirm_game_withdraw")],
        [premium_button(text="⛔ إلغاء", callback_data="back_to_main_menu")]
    ])
    await message.answer(confirm_text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(BotStates.confirming_game_withdraw)


@router.callback_query(F.data == "confirm_game_withdraw", BotStates.confirming_game_withdraw)
async def confirm_game_withdraw_callback(callback: CallbackQuery, state: FSMContext):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, 'game')
    if not allowed:
        await callback.message.answer(f"🛡️ <b>الخدمة غير متاحة</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
        await state.clear()
        await safe_answer_callback(callback, reason, show_alert=True)
        return
    data = await state.get_data()
    if not data or 'game_withdraw_nsp' not in data:
        await send_expired_flow_message(callback.message, callback.from_user.id)
        await state.clear()
        await safe_answer_callback(callback, "🚧 انتهت صلاحية الطلب.", show_alert=True)
        return

    amount_nsp = Decimal(str(data['game_withdraw_nsp']))
    await state.clear()
    await safe_edit_text(
        callback.message,
        "⏳ <b>عم ننفّذ السحب من اللعبة</b>\n\nعم نتواصل مع iChancy، استنى شوي وما تعيد إرسال الطلب.",
        parse_mode="HTML"
    )

    result = await withdraw_from_player_game(
        user_id=str(callback.from_user.id),
        amount_nsp=amount_nsp,
        bot=callback.bot
    )
    success = result.get('success') if isinstance(result, dict) else bool(result)

    if success:
        user = {
            'bot_balance': int(result.get('new_balance') or 0),
            'game_bonus_amount': int(result.get('game_bonus_amount') or 0),
        }
        new_game = int(result.get('new_game_balance') or 0)
        cash_credited = int(result.get('cash_credited') or 0) if isinstance(result, dict) else int(data.get('game_withdraw_syp') or 0)
        bonus_deducted = int(result.get('bonus_deducted') or 0) if isinstance(result, dict) else int(data.get('game_withdraw_bonus_deducted') or 0)
        bonus_line = ""
        await safe_edit_text(
            callback.message,
            f"✅ <b>تم سحب رصيد اللعبة بنجاح</b>\n\nهاي تفاصيل العملية وأرصدتك الحالية:\n\n"
            f"💹 تم سحب: <code>{int(amount_nsp):,} ل.س جديدة</code> من iChancy\n"
            f"{bonus_line}"
            f"🔷 الصافي المضاف لرصيد البوت: <code>{format_new(cash_credited)} ل.س جديدة</code>\n"
            f"🔷 رصيد البوت الآن: {_fmt_syp_dual(safe_balance(user))}\n"
            f"🕹️ رصيد iChancy المسجل: <code>{new_game:,} ل.س جديدة</code>\n\n"
            f"🏡 يمكنك العودة إلى القائمة الرئيسية أدناه.",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback, "تم السحب بنجاح!")
    else:
        if isinstance(result, dict) and result.get('uncertain'):
            await safe_edit_text(
                callback.message,
                "🚧 <b>السحب قيد المراجعة</b>\n\n"
                "تعذّر تأكيد اكتمال العملية محليًا، وقد يكون المبلغ خُصم من حساب اللعبة. أبقينا الطلب معلّقًا للمطابقة، "
                "ولم نعد إرسال السحب حتى لا يتكرر. ستتم مراجعة رصيدك وسجل الحركة.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id),
                parse_mode="HTML"
            )
            await safe_answer_callback(callback, "العملية قيد المراجعة", show_alert=True)
        else:
            await safe_edit_text(
                callback.message,
                "⛔ <b>فشلت عملية السحب من اللعبة!</b>\n\nرفضت iChancy العملية أو لم تؤكدها. لم نضف رصيدًا للبوت. راجع الدعم إذا استمر الخطأ.",
                reply_markup=get_user_menu_keyboard(callback.from_user.id),
                parse_mode="HTML"
            )
            await safe_answer_callback(callback, "فشل السحب.", show_alert=True)


# ================================================================
# ✔️ معالجات الإحالات والسجل والهدايا (كانت مفقودة - أزرار ميتة)
# ================================================================

@router.callback_query(F.data == "referral_menu")
async def referral_menu_callback(callback: CallbackQuery):
    """عرض رابط الإحالة وعدد الإحالات النشطة."""
    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await callback.message.edit_text("⚠️ <b>لم نعثر على حسابك بعد</b>\n\nابدأ من جديد باستخدام /start.", parse_mode="HTML")
        await callback.answer()
        return

    registered = await asyncio.to_thread(repo.get_referrals_count, telegram_id)
    active = await asyncio.to_thread(repo.get_active_referrals_count, telegram_id)
    percent = await asyncio.to_thread(repo.get_affiliate_percent_by_active_count, active)
    total_earnings = int(user.get('affiliate_balance') or 0)
    referrals_enabled = await asyncio.to_thread(repo.are_referrals_enabled)
    me = await callback.bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{telegram_id}"

    status_text = "🔹 مفعّل" if referrals_enabled else "🔻 متوقف حالياً"
    if active < 5:
        next_level = "المستوى القادم: 5 إحالات نشطة = 10%"
    elif active < 15:
        next_level = "المستوى القادم: 15 إحالة نشطة = 12%"
    else:
        next_level = "أنت في أعلى مستوى إحالات حالياً ✨"

    text = (
        "🤝 <b>نظام الإحالات</b>\n\n"
        "شارك رابطك مع أصدقائك واربح من صافي خسارتهم الأسبوعية في اللعبة كأنك شريك في البوت.\n\n"
        "🧿 <b>شرائح أرباح الإحالات القابلة للسحب:</b>\n"
        "• من 0 إلى 4 إحالات نشطة = 7%\n"
        "• من 5 إلى 14 إحالة نشطة = 10%\n"
        "• 15 إحالة نشطة فأكثر = 12%\n\n"
        "✔️ <b>الإحالة النشطة:</b> من سجّل عبر رابطك وأكمل أول إيداع مقبول.\n"
        "🔆 الأرباح تُحسب أسبوعياً من خسارة المحالين في اللعبة، وتضاف إلى رصيد أرباح إحالات قابل للسحب.\n\n"
        f"🛠️ <b>حالة النظام:</b> {status_text}\n"
        f"🧑‍🤝‍🧑 <b>الإحالات المسجلة:</b> <code>{registered}</code>\n"
        f"✔️ <b>الإحالات النشطة:</b> <code>{active}</code>\n"
        f"📈 <b>نسبتك الحالية:</b> <code>{percent}%</code>\n"
        f"💳 <b>رصيد أرباح الإحالات القابل للسحب:</b> <code>{total_earnings:,} ل.س جديدة</code>\n"
        f"→ <b>{next_level}</b>\n\n"
        f"🧷 <b>رابط الإحالة الخاص بك:</b>\n<code>{ref_link}</code>\n\n"
        "انسخ الرابط وشاركه مع أصدقائك."
    )
    rows = []
    if total_earnings > 0:
        rows.append([premium_button(text="💳 تحويل أرباح الإحالات إلى رصيد البوت للسحب", callback_data="transfer_affiliate_balance")])
    rows.append([premium_button(text="🏡 القائمة الرئيسية", callback_data="back_to_main_menu")])
    await safe_edit_text(callback.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "transfer_affiliate_balance")
async def transfer_affiliate_balance_callback(callback: CallbackQuery):
    telegram_id = str(callback.from_user.id)
    result = await asyncio.to_thread(repo.transfer_affiliate_balance_to_bot, telegram_id)
    if result.get('ok'):
        await safe_edit_text(
            callback.message,
            f"✔️ <b>تم تحويل أرباح الإحالات إلى رصيد البوت.</b>\n\n💳 المبلغ: <code>{int(result.get('amount') or 0):,} ل.س جديدة</code>\n🔷 رصيد البوت الجديد: <code>{int(result.get('new_bot_balance') or 0):,} ل.س جديدة</code>",
            reply_markup=get_user_menu_keyboard(callback.from_user.id),
            parse_mode="HTML"
        )
        await safe_answer_callback(callback, "تم التحويل")
    else:
        await safe_answer_callback(callback, "لا يوجد رصيد إحالات قابل للتحويل", show_alert=True)


@router.callback_query(F.data == "history_menu")
async def history_menu_callback(callback: CallbackQuery):
    """عرض آخر معاملات المستخدم."""
    telegram_id = str(callback.from_user.id)
    history = await asyncio.to_thread(repo.get_user_transactions_history, telegram_id, limit=10)

    if not history:
        text = "🔁 <b>سجل المعاملات</b>\n\nلا توجد معاملات بعد."
    else:
        status_emoji = {'approved': '🔹', 'pending': '🔸', 'rejected': '🔻'}
        lines = ["🔁 <b>آخر معاملاتك:</b>\n"]
        for tx in history:
            e = status_emoji.get(tx.get('status'), '⚪️')
            lines.append(
                f"{e} <code>#{tx['id']}</code> {tx.get('type', '')} — "
                f"<code>{float(tx.get('amount', 0)):,.0f}</code> "
                f"[{tx.get('status', '')}]"
            )
        text = "\n".join(lines)

    await safe_edit_text(callback.message, text, reply_markup=get_user_menu_keyboard(callback.from_user.id), parse_mode="HTML")
    await safe_answer_callback(callback)


@router.callback_query(F.data == "gift_send")
async def gift_send_callback(callback: CallbackQuery, state: FSMContext):
    await start_gift_flow(callback.message, callback.from_user.id, state, edit=True)
    await safe_answer_callback(callback)


@router.message(BotStates.entering_gift_amount)
async def process_gift_amount(message: Message, state: FSMContext):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, None)
    if not allowed:
        await message.answer(f"🛡️ <b>الخدمة غير متاحة لحسابك حالياً</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(message.from_user.id), parse_mode="HTML")
        await state.clear()
        return
    try:
        amount = int((message.text or '').strip().replace(',', ''))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ <b>المبلغ غير صحيح</b>\n\nأدخل مبلغاً رقمياً صحيحاً.", parse_mode="HTML")
        return
    if amount < 500:
        await message.answer("⛔ الحد الأدنى لكود الهدية هو 500 ل.س.", parse_mode="HTML")
        return

    code = "JUDE-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))
    success, msg = await asyncio.to_thread(repo.create_gift, str(message.from_user.id), amount, code)
    if not success:
        await message.answer(f"⛔ <b>تعذّر إنشاء كود الهدية</b>\n\n{html.escape(str(msg))}", reply_markup=get_user_menu_keyboard(message.from_user.id), parse_mode="HTML")
        await state.clear()
        return

    await message.answer(
        f"🎁 <b>كود الهدية جاهز</b>\n\n"
        f"• الكود: <code>{code}</code>\n"
        f"• المبلغ المخصوم: <code>{amount:,} ل.س</code>\n"
        f"• العمولة: <code>{amount // 10:,} ل.س</code>\n"
        f"• قيمة الكود للمستلم: <code>{repo.gift_net_amount(amount):,} ل.س</code>\n\n"
        "شارك الكود مع الشخص اللي بدك تهديه. تم خصم المبلغ من رصيدك.",
        reply_markup=get_user_menu_keyboard(message.from_user.id),
        parse_mode="HTML"
    )
    await state.clear()


@router.callback_query(F.data == "gift_redeem")
async def gift_redeem_callback(callback: CallbackQuery, state: FSMContext):
    """بدء عملية استرداد كود هدية."""
    if not await _ensure_service_gate(callback.message, callback.from_user.id, None, edit=True):
        await safe_answer_callback(callback)
        return
    await safe_edit_text(
        callback.message,
        "🎟️ <b>استرداد كود هدية</b>\n\nأرسل الآن الكود الذي تريد استرداده.\nهدايا المستخدمين محدودة بعمليتين يومياً للإرسال والاستلام معاً بتوقيت سوريا.\n يُسمح باسترداد كود إداري واحد فقط خلال كل 24 ساعة لكل معرّف تيليغرام. أكواد دفعات الأدمن تضيف قيمتها فوراً إلى رصيد البوت العادي القابل للسحب:",
        parse_mode="HTML"
    )
    await state.set_state(BotStates.entering_gift_code_to_redeem)
    await safe_answer_callback(callback)


@router.message(BotStates.entering_gift_code_to_redeem)
async def process_gift_redeem(message: Message, state: FSMContext):
    allowed, reason = await asyncio.to_thread(repo.service_gate_status, None)
    if not allowed:
        await message.answer(f"🛡️ <b>الخدمة غير متاحة لحسابك حالياً</b>\n\n{html.escape(str(reason))}", reply_markup=get_user_menu_keyboard(message.from_user.id), parse_mode="HTML")
        await state.clear()
        return
    code = message.text.strip()
    success, msg = await asyncio.to_thread(repo.redeem_gift, code, str(message.from_user.id))
    if success:
        try:
            user = await asyncio.to_thread(repo.get_user, str(message.from_user.id)) or {}
            player_name = message.from_user.full_name or message.from_user.first_name or '—'
            player_username = message.from_user.username or user.get('telegram_username') or ''
            gift_data = await asyncio.to_thread(repo.get_gift_by_code, code)
            if not gift_data:
                gift_data = await asyncio.to_thread(repo.get_campaign_code_info, code) or {}
            sender_id = gift_data.get('sender_telegram_id', 'غير معروف')
            amount = int(gift_data.get('amount') or gift_data.get('reward_amount') or 0)
            normalized_code = str(code).strip().upper()
            type_label = "رصيد البوت المتاح للشحن والسحب"
            total_uses = int(
                gift_data.get('code_max_redemptions')
                or gift_data.get('max_redemptions')
                or 1
            )
            recorded_uses = gift_data.get('code_redemptions_count')
            if recorded_uses is None:
                recorded_uses = gift_data.get('redemptions_count')
            if recorded_uses is None:
                recorded_uses = 1 if gift_data.get('is_redeemed') else 0
            remaining_uses = max(0, total_uses - int(recorded_uses or 0))
            game_username = user.get('ichancy_username') or user.get('player_id') or ''
            redeemed_at = repo.get_syria_now().strftime('%Y-%m-%d %H:%M:%S')
            alert_text = format_code_redemption_alert(
                code=normalized_code,
                player_name=player_name,
                player_username=player_username,
                player_id=message.from_user.id,
                game_username=game_username,
                amount=amount,
                reward_label=type_label,
                issuer=sender_id,
                total_uses=total_uses,
                remaining_uses=remaining_uses,
                redeemed_at=redeemed_at,
            )
            await send_game_log_message(message.bot, alert_text)
        except Exception as log_err:
            logger.warning(f"Failed to log gift redemption: {log_err}")

    emoji = "✔️" if success else "⛔"
    await message.answer(
        f"{emoji} {html.escape(str(msg))}",
        reply_markup=get_user_menu_keyboard(message.from_user.id),
        parse_mode="HTML"
    )
    await state.clear()
