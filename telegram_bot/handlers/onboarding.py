"""الخطوة الأخيرة للمستخدم الجديد: إنشاء حساب iChancy بضغطة زر.

التدفق:
  1) بعد الموافقة على الشروط يظهر كرت «خطوتك الأخيرة نحو التألق» ببيانات مقترحة
     (يوزر = يوزر تيليغرام + إضافة بسيطة، أو اسم عشوائي إذا ما عنده يوزر، + كلمة سر عشوائية).
  2) زر «أوافق» ينشئ الحساب ويربطه بالمستخدم تلقائياً.
  3) زر «تغيير» يسمح له بإدخال يوزر/كلمة سر بنفسه، ثم يضغط «إنشاء الحساب».
"""
from __future__ import annotations

import asyncio
import html
import logging
import random
import re
import secrets
import string

from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import database.repository as repo
from ichancy_api.client import ichancy_api_client
from telegram_bot.game_logs import send_game_log_message
from telegram_bot.keyboards.premium import PREMIUM_EMOJI, premium_button
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup

router = Router()
logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"[a-z0-9]{4,20}")
PASSWORD_RE = re.compile(r"[A-Za-z0-9!@#$%^&*._\-]{6,32}")
_NAME_WORDS = ("royal", "lion", "falcon", "nova", "ace", "star", "wolf", "king", "storm", "blaze")
_DUPLICATE_MARKERS = ('already exists', 'already registered', 'duplicate', 'مسجل مسبقاً', 'موجود مسبقاً')

# حماية من الضغط المزدوج أثناء إنشاء الحساب
_creating: set[str] = set()


class OnboardingStates(StatesGroup):
    entering_username = State()
    entering_password = State()


# ─────────────────────────────────────────────────────────
# توليد وفحص البيانات
# ─────────────────────────────────────────────────────────
def generate_password(length: int = 10) -> str:
    """كلمة سر عشوائية: حرف كبير + صغير + رقم على الأقل، بلا رموز ملتبسة."""
    upper = "ABCDEFGHJKMNPQRTUVWXY"
    lower = "abcdefghijkmnpqrstuvwxy"
    digits = "346789"
    chars = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits)]
    pool = upper + lower + digits
    chars += [secrets.choice(pool) for _ in range(length - 3)]
    random.SystemRandom().shuffle(chars)
    return "".join(chars)


def generate_username(telegram_username: str | None = None) -> str:
    """يوزر تيليغرام (أحرف وأرقام فقط) + 3 أرقام عشوائية؛ وإن لم يوجد اسم عشوائي."""
    base = re.sub(r"[^a-z0-9]", "", (telegram_username or "").lower())[:12]
    if len(base) >= 3:
        return f"{base}{random.randint(100, 999)}"
    return f"{random.choice(_NAME_WORDS)}{random.randint(1000, 9999)}"


def refresh_username_suffix(username: str) -> str:
    """يغيّر الإضافة الرقمية عند تعارض الاسم."""
    base = re.sub(r"\d+$", "", username) or random.choice(_NAME_WORDS)
    return f"{base[:14]}{random.randint(1000, 99999)}"


def validate_username(raw: str) -> str | None:
    value = (raw or "").strip().lower()
    return value if USERNAME_RE.fullmatch(value) else None


def validate_password(raw: str) -> str | None:
    value = (raw or "").strip()
    return value if PASSWORD_RE.fullmatch(value) else None


# ─────────────────────────────────────────────────────────
# النصوص والأزرار
# ─────────────────────────────────────────────────────────
def _credentials_block(username: str, password: str) -> str:
    return (
        "<blockquote>"
        f"👤 <b>اسم المستخدم:</b> <code>{html.escape(username)}</code>\n"
        f"🔑 <b>كلمة السر:</b> <code>{html.escape(password)}</code>"
        "</blockquote>"
    )


def proposal_text(username: str, password: str, reviewing: bool = False, note: str | None = None) -> str:
    head = f"{note}\n\n" if note else ""
    if reviewing:
        title = "🧾 <b>مراجعة أخيرة قبل الإنشاء</b>\n\nهاي بياناتك الجديدة، اضغط «إنشاء الحساب» لما تكون جاهز:"
    else:
        title = (
            "🌟 <b>خطوتك الأخيرة نحو التألق</b>\n\n"
            "هل توافق على إنشاء حسابك في <b>iChancy</b> بهذه البيانات؟"
        )
    return (
        f"{head}{title}\n\n"
        f"{_credentials_block(username, password)}\n"
        "🔗 رح ينربط الحساب ببوتك تلقائياً.\n"
        "💡 <i>اضغط على أي قيمة لنسخها، واحفظ كلمة السر بمكان آمن.</i>"
    )


def proposal_keyboard(reviewing: bool = False) -> InlineKeyboardMarkup:
    if reviewing:
        return InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🚀 إنشاء الحساب", callback_data="reg_confirm",
                            icon_custom_emoji_id=PREMIUM_EMOJI["confirm"], style="success")],
            [premium_button(text="✏️ تعديل من جديد", callback_data="reg_edit",
                            icon_custom_emoji_id=PREMIUM_EMOJI["settings"], style="primary")],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✅ أوافق وأنشئ حسابي", callback_data="reg_confirm",
                        icon_custom_emoji_id=PREMIUM_EMOJI["confirm"], style="success")],
        [premium_button(text="✏️ تغيير اليوزر أو كلمة السر", callback_data="reg_edit",
                        icon_custom_emoji_id=PREMIUM_EMOJI["settings"], style="primary")],
    ])


def _username_step_text(current: str, note: str | None = None) -> str:
    head = f"{note}\n\n" if note else ""
    return (
        f"{head}✏️ <b>تخصيص بيانات الحساب</b>\n"
        "<b>الخطوة ١ من ٢ — اسم المستخدم</b>\n\n"
        "أرسل اسم المستخدم اللي بدك ياه:\n"
        "• أحرف إنجليزية صغيرة وأرقام فقط\n"
        "• من ٤ إلى ٢٠ خانة، بلا مسافات\n\n"
        f"الحالي: <code>{html.escape(current)}</code>"
    )


def _username_step_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="⏭️ إبقاء الاسم الحالي", callback_data="reg_keep_username",
                        icon_custom_emoji_id=PREMIUM_EMOJI["success"], style="primary")],
        [premium_button(text="↩️ رجوع", callback_data="reg_back",
                        icon_custom_emoji_id=PREMIUM_EMOJI["back"])],
    ])


def _password_step_text(current: str, note: str | None = None) -> str:
    head = f"{note}\n\n" if note else ""
    return (
        f"{head}🔐 <b>تخصيص بيانات الحساب</b>\n"
        "<b>الخطوة ٢ من ٢ — كلمة السر</b>\n\n"
        "أرسل كلمة السر اللي بدك ياها:\n"
        "• من ٦ إلى ٣٢ خانة، بلا مسافات\n"
        "• أحرف إنجليزية وأرقام ورموز مثل ! @ # . _ -\n\n"
        f"الحالية: <code>{html.escape(current)}</code>\n"
        "🧹 <i>رح نحذف رسالتك بعد استلامها لحماية كلمة السر.</i>"
    )


def _password_step_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="⏭️ إبقاء كلمة السر الحالية", callback_data="reg_keep_password",
                        icon_custom_emoji_id=PREMIUM_EMOJI["success"], style="primary")],
        [premium_button(text="🎲 كلمة سر عشوائية جديدة", callback_data="reg_random_password",
                        icon_custom_emoji_id=PREMIUM_EMOJI["security"], style="success")],
        [premium_button(text="↩️ رجوع", callback_data="reg_back",
                        icon_custom_emoji_id=PREMIUM_EMOJI["back"])],
    ])


# ─────────────────────────────────────────────────────────
# أدوات التعديل على الكرت
# ─────────────────────────────────────────────────────────
async def _show_card(bot, chat_id: int, state: FSMContext, text: str, keyboard) -> None:
    """يعدّل كرت التسجيل، وإذا فُقدت الرسالة يرسل كرتاً جديداً."""
    data = await state.get_data()
    msg_id = data.get("reg_msg_id")
    if msg_id:
        try:
            await bot.edit_message_text(text=text, chat_id=chat_id, message_id=msg_id,
                                        reply_markup=keyboard, parse_mode="HTML")
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.debug("Registration card edit failed, sending a new one: %s", exc)
    sent = await bot.send_message(chat_id, text, reply_markup=keyboard, parse_mode="HTML")
    await state.update_data(reg_msg_id=sent.message_id)


async def _ensure_credentials(state: FSMContext, tg_username: str | None) -> tuple[str, str]:
    data = await state.get_data()
    username, password = data.get("reg_username"), data.get("reg_password")
    if not username or not password:
        username, password = generate_username(tg_username), generate_password()
        await state.update_data(reg_username=username, reg_password=password, reg_custom=False)
    return username, password


async def show_account_proposal(message: Message, from_user, state: FSMContext, user_record=None, edit: bool = False):
    """يعرض كرت «خطوتك الأخيرة» ببيانات مقترحة جديدة."""
    telegram_id = str(from_user.id)
    user = user_record or await asyncio.to_thread(repo.get_user, telegram_id)
    if user and (user.get("ichancy_username") or user.get("player_id")):
        text = (
            "✅ <b>حسابك في iChancy مرتبط مسبقاً</b>\n\n"
            f"👤 اسم المستخدم: <code>{html.escape(str(user.get('ichancy_username') or '-'))}</code>"
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🧭 حساب iChancy", callback_data="ichancy_menu", style="primary")],
            [premium_button(text="🏡 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")],
        ])
        if edit:
            try:
                await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
                return
            except Exception:
                pass
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        return

    await state.clear()
    username, password = generate_username(getattr(from_user, "username", None)), generate_password()
    text = proposal_text(username, password)
    keyboard = proposal_keyboard()
    sent = None
    if edit:
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
            sent = message
        except Exception:
            sent = None
    if sent is None:
        sent = await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    await state.update_data(reg_username=username, reg_password=password, reg_custom=False,
                            reg_msg_id=sent.message_id)


# ─────────────────────────────────────────────────────────
# أزرار الكرت
# ─────────────────────────────────────────────────────────
@router.callback_query(F.data == "reg_back")
async def reg_back_callback(callback: CallbackQuery, state: FSMContext):
    username, password = await _ensure_credentials(state, callback.from_user.username)
    await state.set_state(None)
    await state.update_data(reg_msg_id=callback.message.message_id)
    await _show_card(callback.bot, callback.message.chat.id, state,
                     proposal_text(username, password), proposal_keyboard())
    await callback.answer()


@router.callback_query(F.data == "reg_edit")
async def reg_edit_callback(callback: CallbackQuery, state: FSMContext):
    username, _ = await _ensure_credentials(state, callback.from_user.username)
    await state.update_data(reg_msg_id=callback.message.message_id)
    await state.set_state(OnboardingStates.entering_username)
    await _show_card(callback.bot, callback.message.chat.id, state,
                     _username_step_text(username), _username_step_keyboard())
    await callback.answer("✏️ أرسل اسم المستخدم الجديد")


async def _go_password_step(bot, chat_id: int, state: FSMContext, note: str | None = None):
    data = await state.get_data()
    await state.set_state(OnboardingStates.entering_password)
    await _show_card(bot, chat_id, state,
                     _password_step_text(data.get("reg_password", ""), note), _password_step_keyboard())


async def _go_review(bot, chat_id: int, state: FSMContext, note: str | None = None):
    data = await state.get_data()
    await state.set_state(None)
    await _show_card(bot, chat_id, state,
                     proposal_text(data["reg_username"], data["reg_password"], reviewing=True, note=note),
                     proposal_keyboard(reviewing=True))


@router.callback_query(F.data == "reg_keep_username")
async def reg_keep_username_callback(callback: CallbackQuery, state: FSMContext):
    await _ensure_credentials(state, callback.from_user.username)
    await state.update_data(reg_msg_id=callback.message.message_id)
    await _go_password_step(callback.bot, callback.message.chat.id, state)
    await callback.answer()


@router.callback_query(F.data == "reg_keep_password")
async def reg_keep_password_callback(callback: CallbackQuery, state: FSMContext):
    await _ensure_credentials(state, callback.from_user.username)
    await state.update_data(reg_msg_id=callback.message.message_id)
    await _go_review(callback.bot, callback.message.chat.id, state)
    await callback.answer()


@router.callback_query(F.data == "reg_random_password")
async def reg_random_password_callback(callback: CallbackQuery, state: FSMContext):
    await _ensure_credentials(state, callback.from_user.username)
    await state.update_data(reg_password=generate_password(), reg_msg_id=callback.message.message_id)
    await _go_review(callback.bot, callback.message.chat.id, state)
    await callback.answer("🎲 جهّزنا كلمة سر جديدة")


async def _delete_quietly(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


@router.message(OnboardingStates.entering_username, F.text)
async def reg_username_message(message: Message, state: FSMContext):
    await _delete_quietly(message)
    username = validate_username(message.text or "")
    if not username:
        data = await state.get_data()
        await _show_card(
            message.bot, message.chat.id, state,
            _username_step_text(data.get("reg_username", ""),
                                note="⛔ <b>اسم غير صالح</b> — أحرف إنجليزية وأرقام فقط، من ٤ إلى ٢٠ خانة."),
            _username_step_keyboard(),
        )
        return
    await state.update_data(reg_username=username, reg_custom=True)
    await _go_password_step(message.bot, message.chat.id, state)


@router.message(OnboardingStates.entering_password, F.text)
async def reg_password_message(message: Message, state: FSMContext):
    await _delete_quietly(message)  # لا نترك كلمة السر ظاهرة بالمحادثة
    password = validate_password(message.text or "")
    if not password:
        data = await state.get_data()
        await _show_card(
            message.bot, message.chat.id, state,
            _password_step_text(data.get("reg_password", ""),
                                note="⛔ <b>كلمة سر غير صالحة</b> — من ٦ إلى ٣٢ خانة، أحرف وأرقام ورموز بسيطة، بلا مسافات."),
            _password_step_keyboard(),
        )
        return
    await state.update_data(reg_password=password)
    await _go_review(message.bot, message.chat.id, state)


# ─────────────────────────────────────────────────────────
# إنشاء الحساب فعلياً
# ─────────────────────────────────────────────────────────
def _is_duplicate_error(result) -> bool:
    error_text = str(result.get('error', '')).lower() if isinstance(result, dict) else ''
    return any(marker in error_text for marker in _DUPLICATE_MARKERS)


@router.callback_query(F.data == "reg_confirm")
async def reg_confirm_callback(callback: CallbackQuery, state: FSMContext):
    telegram_id = str(callback.from_user.id)
    if telegram_id in _creating:
        await callback.answer("⏳ عم ننشئ حسابك، استنى لحظات…")
        return

    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if user and (user.get("ichancy_username") or user.get("player_id")):
        await state.clear()
        await show_account_proposal(callback.message, callback.from_user, state, user_record=user, edit=True)
        await callback.answer()
        return

    data = await state.get_data()
    username, password = data.get("reg_username"), data.get("reg_password")
    if not username or not password:
        # فُقدت الجلسة (إعادة تشغيل مثلاً): لا ننشئ ببيانات لم يشاهدها المستخدم.
        await show_account_proposal(callback.message, callback.from_user, state, user_record=user, edit=True)
        await callback.answer("🔄 جهّزنا لك بيانات جديدة، راجعها وأكّد.", show_alert=True)
        return

    _creating.add(telegram_id)
    try:
        await state.set_state(None)
        await state.update_data(reg_msg_id=callback.message.message_id)
        await callback.answer("🚀 جاري إنشاء حسابك…")
        await _show_card(
            callback.bot, callback.message.chat.id, state,
            "⏳ <b>جاري إنشاء حسابك…</b>\n\n"
            "• نجهّز حسابك في iChancy\n"
            "• نربطه ببوتك تلقائياً\n\n"
            "<i>لحظات وبيكون جاهز ✨</i>",
            None,
        )
        await _create_account(callback, state, user, username, password, bool(data.get("reg_custom")))
    finally:
        _creating.discard(telegram_id)


async def _create_account(callback: CallbackQuery, state: FSMContext, user, username: str, password: str, custom: bool):
    bot = callback.bot
    chat_id = callback.message.chat.id
    telegram_id = str(callback.from_user.id)
    email = f"{username}@gmail.com"

    try:
        result = await ichancy_api_client.register_account(username, password, email)
    except Exception:
        logger.exception("iChancy registration crashed for %s", telegram_id)
        result = {"success": False, "error": "تعذّر الاتصال بخدمة iChancy حالياً."}

    # يوزر مولَّد تلقائياً وحصل تعارض: نجرّب إضافة رقمية جديدة بدل إزعاج المستخدم.
    attempts = 0
    while not result.get('success') and not custom and _is_duplicate_error(result) and attempts < 3:
        attempts += 1
        username = refresh_username_suffix(username)
        email = f"{username}@gmail.com"
        try:
            result = await ichancy_api_client.register_account(username, password, email)
        except Exception:
            logger.exception("iChancy registration retry crashed for %s", telegram_id)
            result = {"success": False, "error": "تعذّر الاتصال بخدمة iChancy حالياً."}

    if not result.get('success'):
        if custom and _is_duplicate_error(result):
            await state.update_data(reg_username=username, reg_password=password)
            await state.set_state(OnboardingStates.entering_username)
            await _show_card(
                bot, chat_id, state,
                _username_step_text(username, note="⛔ <b>اسم المستخدم محجوز</b> — اختار اسماً تانياً."),
                _username_step_keyboard(),
            )
            return
        error_msg = html.escape(str(result.get('error', 'خطأ غير معروف')))
        await state.update_data(reg_username=username, reg_password=password)
        await _show_card(
            bot, chat_id, state,
            "⛔ <b>تعذّر إنشاء الحساب</b>\n\n"
            f"التفاصيل: <b>{error_msg}</b>\n\n"
            "ما صار شي بحسابك، فيك تعيد المحاولة أو تفتح القائمة الرئيسية.",
            InlineKeyboardMarkup(inline_keyboard=[
                [premium_button(text="🔄 إعادة المحاولة", callback_data="reg_confirm",
                                icon_custom_emoji_id=PREMIUM_EMOJI["loading"], style="success")],
                [premium_button(text="✏️ تغيير البيانات", callback_data="reg_edit",
                                icon_custom_emoji_id=PREMIUM_EMOJI["settings"], style="primary")],
                [premium_button(text="🏡 القائمة الرئيسية", callback_data="back_to_main_menu")],
            ]),
        )
        return

    player_id = result.get('player_id')
    await asyncio.to_thread(repo.update_user_ichancy_details, telegram_id, username, password, email, player_id)
    await state.clear()

    if not player_id:
        # معرّف اللاعب قد يتأخر ظهوره بالبحث؛ نزامنه بالخلفية دون إبطاء المستخدم.
        async def sync_player_id_later():
            try:
                synced = await ichancy_api_client.get_player_id(username)
                if synced:
                    await asyncio.to_thread(repo.update_user_ichancy_details, telegram_id, username, password, email, synced)
                    logger.info("iChancy player id synchronized for %s", username)
            except Exception:
                logger.exception("Delayed iChancy player id synchronization failed for %s", username)

        asyncio.create_task(sync_player_id_later())

    player_line = (f"\n🪪 <b>معرّف اللاعب:</b> <code>{html.escape(str(player_id))}</code>"
                   if player_id else "\n🪪 <b>معرّف اللاعب:</b> <i>قيد المزامنة…</i>")
    success_text = (
        "🎉 <b>تم إنشاء حسابك بنجاح!</b>\n"
        "أهلاً فيك بعالم التألق ✨\n\n"
        "<blockquote>"
        f"👤 <b>اسم المستخدم:</b> <code>{html.escape(username)}</code>\n"
        f"🔑 <b>كلمة السر:</b> <code>{html.escape(password)}</code>\n"
        f"📨 <b>الإيميل:</b> <code>{html.escape(email)}</code>"
        f"{player_line}"
        "</blockquote>\n"
        "🔗 حسابك مرتبط ببوتك الآن، وجاهز للشحن واللعب.\n"
        "💡 <i>احفظ بيانات الدخول بمكان آمن.</i>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="🏡 القائمة الرئيسية", callback_data="back_to_main_menu",
                        icon_custom_emoji_id=PREMIUM_EMOJI["home"], style="success")],
        [premium_button(text="🧭 حساب iChancy", callback_data="ichancy_menu", style="primary")],
    ])
    try:
        await callback.message.edit_text(success_text, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        await bot.send_message(chat_id, success_text, reply_markup=keyboard, parse_mode="HTML")

    tg_name = callback.from_user.username or callback.from_user.first_name or "-"
    await send_game_log_message(
        bot,
        "📒 <b>سجل iChancy</b> — 🆕 حساب جديد\n\n"
        f"👤 {html.escape(str(tg_name))} • <code>{telegram_id}</code>\n"
        f"🎮 اسم الحساب: <code>{html.escape(username)}</code> • <code>{html.escape(str(player_id)) if player_id else 'قيد المزامنة'}</code>",
        uid=telegram_id,
    )
