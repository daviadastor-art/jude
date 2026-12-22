from telegram_bot.keyboards.premium import premium_button, PREMIUM_EMOJI
import asyncio
import html
import logging
import re
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, ReactionTypeEmoji, WebAppInfo, ReplyKeyboardRemove
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.filters import Command, CommandObject, StateFilter
from config import settings
from config.currency import format_new
import database.repository as repo
from telegram_bot.keyboards.inline import (
    get_main_menu_keyboard,
    get_terms_keyboard,
    get_captcha_keyboard,
    get_captcha_revealed_keyboard,
)
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup
from telegram_bot.middlewares.terms_check import (
    get_terms_text,
    is_force_subscribed,
    invalidate_subscription_cache,
)
from telegram_bot.miniapp_shortcuts import resolve_miniapp_shortcut
from telegram_bot.game_logs import send_game_log_message

router = Router()
logger = logging.getLogger(__name__)


class AIAssistantState(StatesGroup):
    waiting_for_question = State()


def _normalize_ai_intent_text(text: str) -> str:
    """Normalize common Arabic spelling variants before matching service intents."""
    text = (text or "").casefold().translate(str.maketrans({
        "أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ـ": "",
    }))
    text = re.sub(r"[\u064b-\u065f\u0670]", "", text)
    return re.sub(r"[^\w]+", " ", text).strip()


AI_ACTION_KEYWORDS = {
    "support": ("تواصل مع الدعم", "اتواصل مع الدعم", "احكي مع الدعم", "احكيلي مع الدعم", "اتصل بالدعم", "كلم الدعم", "بدي الدعم", "الدعم الفني", "خدمة العملاء", "خدمة الزبائن", "موظف الدعم", "customer service", "support", "contact support"),
    # Payment-provider intents precede generic wallet actions to avoid routing to deposit_bot.
    "deposit_syriatel": ("اشحن سيريتل كاش", "شحن سيريتل كاش", "بدي اشحن سيريتل كاش", "اشحن سرياتيل كاش", "شحن سرياتيل كاش", "بدي اشحن سرياتيل كاش", "ايداع سيريتل كاش", "ايداع سرياتيل كاش", "deposit syriatel cash"),
    "deposit_sham_syp": ("شحن شام كاش ليرة", "اشحن شام كاش ليرة", "شحن شام كاش بالليرة", "اشحن شام كاش بالليرة", "ايداع شام كاش ليرة", "شحن sham cash syp"),
    "deposit_sham_usd": ("شحن شام كاش دولار", "اشحن شام كاش دولار", "شحن شام كاش بالدولار", "اشحن شام كاش بالدولار", "ايداع شام كاش دولار", "شحن sham cash usd"),
    "deposit_wish_usd": ("شحن ويش موني", "اشحن ويش موني", "شحن wish money", "اشحن wish money", "اشحن عبر wish money", "ايداع wish money"),
    "deposit_usdt_polygon": ("شحن usdt polygon", "اشحن usdt polygon", "ايداع usdt polygon"),
    "deposit_usdt_trc": ("شحن usdt trc", "اشحن usdt trc", "شحن usdt trc20", "اشحن usdt trc20", "ايداع usdt trc20"),
    "deposit_usdt_bep": ("شحن usdt bep", "اشحن usdt bep", "شحن usdt bep20", "اشحن usdt bep20", "ايداع usdt bep20"),
    "deposit_usdt": ("شحن usdt", "اشحن usdt", "بدي اشحن usdt", "ايداع usdt", "شحن تيثر", "اشحن تيثر", "ايداع تيثر"),
    "withdraw_syriatel": ("سحب سيريتل كاش", "اسحب سيريتل كاش", "سحب سرياتيل كاش", "اسحب سرياتيل كاش", "سحب عبر سيريتل", "اسحب عبر سيريتل كاش", "withdraw syriatel cash"),
    "withdraw_sham_syp": ("سحب شام كاش ليرة", "اسحب شام كاش ليرة", "سحب شام كاش بالليرة", "سحب sham cash syp"),
    "withdraw_sham_usd": ("سحب شام كاش دولار", "اسحب شام كاش دولار", "سحب شام كاش بالدولار", "سحب sham cash usd"),
    "withdraw_usdt_trc": ("سحب usdt trc", "اسحب usdt trc", "سحب usdt trc20", "اسحب usdt trc20", "withdraw usdt trc20"),
    "withdraw_usdt_bep": ("سحب usdt bep", "اسحب usdt bep", "سحب usdt bep20", "اسحب usdt bep20", "withdraw usdt bep20"),
    "create_account": ("انشاء حساب", "اعمل حساب", "بعمل حساب", "عمل حساب جديد", "فتح حساب", "حساب جديد", "سجل حساب", "تسجيل حساب", "انشاء حساب ايشانسي", "حساب جديد ichancy"),
    "deposit_game": ("شحن حساب ichancy", "اشحن حساب ichancy", "بدي اشحن حساب ichancy", "شحن رصيد حساب ichancy", "شحن حساب ايشانسي", "اشحن حساب ايشانسي", "بدي اشحن حساب ايشانسي", "شحن رصيد ايشانسي", "شحن ichancy", "اشحن ichancy", "بدي اشحن ايشانسي", "شحن ايشانسي", "اشحن ايشانسي", "شحن اي شانسي", "شحن اي تشانسي", "شحن اللعبة", "اشحن اللعبة", "بدي اشحن اللعبة", "شحن حساب اللعبة", "ايداع اللعبة", "ايداع ichancy", "اشحن حسابي باللعبة", "عبي حساب اللعبه"),
    "withdraw_game": ("سحب من ichancy", "اسحب من ichancy", "بدي اسحب من ichancy", "سحب ichancy", "سحب ايشانسي", "اسحب ايشانسي", "بدي اسحب ايشانسي", "سحب اللعبة", "اسحب اللعبة", "اسحب من اللعبة", "بدي اسحب من اللعبة", "سحب من اللعبة", "سحب حساب اللعبة", "سحب حسابي باللعبة", "طلعلي رصيدي من اللعبة"),
    "deposit_bot": ("شحن رصيد البوت", "شحن البوت", "اشحن البوت", "ايداع البوت", "ايداع رصيد البوت", "شحن رصيدي", "اشحن رصيدي", "شحن رصيد", "اشحن رصيد", "بدي اشحن", "بدي شحن", "بدي اعبي رصيد", "عبيلي رصيد", "عبّي رصيد", "تعبئة رصيد", "تعبئة رصيد البوت", "اضافة رصيد", "زيد رصيدي", "زود رصيد", "اودع رصيد", "بدي اودع"),
    "withdraw_bot": ("سحب رصيد البوت", "سحب من البوت", "اسحب من البوت", "اسحب رصيد البوت", "سحب رصيدي", "اسحب رصيدي", "بدي اسحب", "بدي سحب", "كيف بسحب", "بسحب مصاري", "سحب رصيد", "سحب مصاري", "اسحب مصاري", "سحب مصاري من البوت", "سحب فلوس", "حول الرصيد لحسابي", "تحويل الرصيد لحسابي"),
    "ichancy_menu": ("حساب ichancy", "حساب ايشانسي", "حساب اي شانسي", "حساب اللعبة", "حسابي باللعبة", "بيانات حساب اللعبة", "ربط حساب اللعبة", "ichancy account"),
    "gift_send": ("اهداء رصيد", "اهدي رصيد", "ارسل رصيد لصديق", "ابعت رصيد لصديق", "ابعت رصيد لصاحبي", "ابعت رصيد لصديقي", "حول رصيد لصديق", "تحويل رصيد لصديق", "ارسال رصيد", "حول رصيد", "حول لصاحبي", "حول لصديقي", "تحويل رصيد", "هدية رصيد"),
    "gift_redeem": ("كود هدية", "كود هديه", "استرداد كود", "استخدم كود", "تفعيل كود", "استبدال كود هدية", "عندي كود", "redeem code"),
    "referrals": ("احالات", "دعوة اصدقاء", "ادعو صديق", "رابط الدعوة", "رابط الاحالة", "كود احالة", "ارباح الاحالات", "referral", "invite friends"),
    "history": ("سجل العمليات", "سجل المعاملات", "سجل الحساب", "العمليات السابقة", "اخر عملياتي", "تاريخ معاملاتي", "الحركات المالية", "history", "transaction history"),
    "wheel": ("عجلة الحظ", "عجله الحظ", "لعبة العجلة", "لفه مجانية", "لفة مجانية", "لفاتي", "جرب حظي", "حظي", "فرصتي بالعجلة", "jude spin", "judespin"),
    "contests": ("مسابقة", "مسابقات", "اريد اشترك بمسابقة", "المسابقات", "contest", "competitions"),
    "offers": ("عروض", "العروض", "بونص", "بونصات", "مكافاة", "مكافآت", "كاش باك", "خصم", "bonus", "offers"),
    "leaderboard": ("المتصدرين", "المتصدرون", "ترتيب اللاعبين", "قائمة المتصدرين", "ترتيبي الاسبوعي", "لوحة الصدارة", "leaderboard", "rankings"),
    "predictions": ("بطاقات التوقع", "بطاقة توقع", "توقع مباراة", "توقعات المباريات", "توقع نتيجة", "التوقعات", "prediction cards", "predictions"),
    "games": ("العاب ichancy", "العاب ايشانسي", "افتح الالعاب", "الالعاب", "العب ichancy", "games"),
    "guides": ("شرح البوت", "شروحات البوت", "طريقة استخدام البوت", "كيف استخدم البوت", "دليل الاستخدام", "مساعدة البوت", "guides", "tutorial"),
    "terms": ("الشروط والاحكام", "شروط الاستخدام", "اقرا الشروط", "سياسة الاستخدام", "terms", "conditions"),
    "website": ("موقع البوت", "افتح الموقع", "الموقع الرسمي", "website", "site"),
    "app": ("تحميل التطبيق", "نزل التطبيق", "رابط التطبيق", "تنزيل التطبيق", "app download", "download app"),
    "facebook": ("فيسبوك", "facebook", "صفحة البوت", "صفحة الفيس"),
}

# intent -> (existing gateway callback, button label, flow, currency)
AI_PAYMENT_ROUTES = {
    "deposit_syriatel": ("dep_gate_syriatel", "🔹 Syriatel Cash", "deposit", "syp"),
    "deposit_sham_syp": ("dep_gate_sham_syp", "Sham Cash (SYP)", "deposit", "syp"),
    "deposit_sham_usd": ("dep_gate_sham_usd", "Sham Cash (USD)", "deposit", "usd"),
    "deposit_wish_usd": ("dep_gate_wish_usd", "💸 Wish Money (USD)", "deposit", "usd"),
    "deposit_usdt_polygon": ("dep_gate_usdt_polygon", "USDT - Polygon", "deposit", "usd"),
    "deposit_usdt_trc": ("dep_gate_usdt_trc", "USDT - TRC20", "deposit", "usd"),
    "deposit_usdt_bep": ("dep_gate_usdt_bep", "USDT - BEP20", "deposit", "usd"),
    "withdraw_syriatel": ("wit_gate_syriatel", "🔹 Syriatel Cash", "withdraw", "syp"),
    "withdraw_sham_syp": ("wit_gate_sham_syp", "Sham Cash (SYP)", "withdraw", "syp"),
    "withdraw_sham_usd": ("wit_gate_sham_usd", "Sham Cash (USD)", "withdraw", "usd"),
    "withdraw_usdt_trc": ("wit_gate_usdt_trc", "USDT - TRC20", "withdraw", "usd"),
    "withdraw_usdt_bep": ("wit_gate_usdt_bep", "USDT - BEP20", "withdraw", "usd"),
}


def get_ai_action_intent(question: str):
    """Return the single best-matching supported bot action for a user request."""
    normalized = _normalize_ai_intent_text(question)
    simple = {
        "شحن": "deposit_bot", "اشحن": "deposit_bot", "ايداع": "deposit_bot",
        "سحب": "withdraw_bot", "اسحب": "withdraw_bot", "سحب رصيد": "withdraw_bot",
        "شحن ايشانسي": "deposit_game", "شحن المنصه": "deposit_game", "شحن المنصة": "deposit_game",
        "سحب ايشانسي": "withdraw_game", "سحب من المنصة": "withdraw_game",
        "اهداء": "gift_send", "كود": "gift_redeem", "هدية": "gift_redeem",
        "احالات": "referrals", "سجل": "history", "دعم": "support", "judespin": "wheel",
    }
    if normalized in simple:
        return simple[normalized]
    text = f" {normalized} "
    has_money_action = any(
        f" {_normalize_ai_intent_text(word)} " in text
        for word in ("شحن", "اشحن", "سحب", "اسحب", "ايداع", "اودع", "عبي")
    )
    for intent, keywords in AI_ACTION_KEYWORDS.items():
        if intent == "create_account" and has_money_action:
            continue
        if intent == "support":
            # Avoid routing general questions about support to contact buttons.
            if any(_normalize_ai_intent_text(key) in text for key in keywords):
                return intent
            if any(term in text for term in ("دعم", "الدعم", "خدمة العملاء", "خدمة الزبائن")) and any(
                word in text for word in ("احكي", "تواصل", "اتصل", "كلم", "اريد", "بدي", "محتاج")
            ):
                return intent
            continue
        if any(f" {_normalize_ai_intent_text(key)} " in text for key in keywords):
            return intent
    return None


def get_ai_action_keyboard(question: str):
    """Offer one safe, relevant next step matched from supported keywords."""
    from telegram_bot.keyboards.premium import premium_button

    intent = get_ai_action_intent(question)
    if not intent:
        return None
    normalized_question = _normalize_ai_intent_text(question)
    if intent == "wheel" and any(
        phrase in f" {normalized_question} "
        for phrase in (" شو هي ", " ما هي ", " شو يعني ", " اشرح لي ")
    ):
        return None
    if intent == "deposit_usdt":
        return InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text=AI_PAYMENT_ROUTES[key][1], callback_data=f"ai_pay:{key}")]
            for key in ("deposit_usdt_polygon", "deposit_usdt_trc", "deposit_usdt_bep")
        ])
    payment_route = AI_PAYMENT_ROUTES.get(intent)
    if payment_route:
        _callback_data, label, _flow, _currency = payment_route
        return InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text=label, callback_data=f"ai_pay:{intent}")
        ]])
    callbacks = {
        "create_account": ("create_ichancy_account", "إنشاء حساب iChancy"),
        "deposit_game": ("deposit_game_acc", "شحن حساب iChancy"),
        "withdraw_game": ("withdraw_game_acc", "سحب من iChancy"),
        "deposit_bot": ("deposit_bot", "شحن رصيد البوت"),
        "withdraw_bot": ("withdraw_bot", "سحب رصيد البوت"),
        "ichancy_menu": ("ichancy_menu", "حساب iChancy"),
        "gift_send": ("gift_send", "إهداء رصيد"),
        "gift_redeem": ("gift_redeem", "استخدام كود هدية"),
        "referrals": ("referral_menu", "الإحالات ودعوة الأصدقاء"),
        "history": ("history_menu", "سجل العمليات"),
        "wheel": ("wheel_menu", "عجلة الحظ JudeSpin"),
        "contests": ("contests_menu", "مسابقات Jude Robert"),
        "offers": ("offers_menu", "العروض والبونصات"),
        "leaderboard": ("weekly_leaderboard_menu", "المتصدرون الأسبوعيون"),
        "predictions": ("prediction_cards_menu", "بطاقات التوقع"),
        "terms": ("show_terms_only", "الشروط والأحكام"),
    }
    if intent == "support":
        return InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="📲 تواصل مع الدعم", url=settings.SUPPORT_LINK)],
            [premium_button(text="🏠 عرض القائمة الرئيسية", callback_data="back_to_main_menu")],
        ])
    if intent in callbacks:
        callback_data, label = callbacks[intent]
        return InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text=label, callback_data=callback_data)
        ]])

    from telegram_bot.keyboards.inline import get_guides_url
    if intent == "guides":
        return InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text="شروحات البوت", web_app=WebAppInfo(url=get_guides_url()))
        ]])
    external_actions = {
        "games": ("ألعاب iChancy", repo.get_button_link("games_url")),
        "website": ("فتح الموقع الرسمي", repo.get_button_link("website_url")),
        "app": ("تحميل التطبيق", repo.get_button_link("app_download_url")),
        "facebook": ("صفحة البوت على Facebook", repo.get_button_link("betting_url")),
    }
    if intent in external_actions:
        label, url = external_actions[intent]
        if not url:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text=label, url=url)
        ]])
    return None


def enforce_ai_payment_action_line(answer: str, question: str) -> str:
    """Keep the assistant's final payment instruction aligned with its button(s)."""
    intent = get_ai_action_intent(question)
    lines = (answer or "").strip().splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and any(token in lines[-1].casefold() for token in ("👈", "اضغط", "اكبس", "زر ", "كبسة")):
        lines.pop()
    if intent == "deposit_usdt":
        lines.append("👈 اختر شبكة USDT المناسبة من الأزرار أدناه: Polygon أو TRC20 أو BEP20.")
        return "\n".join(lines)
    route = AI_PAYMENT_ROUTES.get(intent)
    if not route:
        return answer
    _callback_data, label, flow, _currency = route
    flow_label = "الشحن" if flow == "deposit" else "السحب"
    lines.append(f"👈 اضغط زر «{label}» لفتح شاشة {flow_label}.")
    return "\n".join(lines)

# 🛠️ إصلاح: قائمة الأدمن مع التسامح مع عدم وجود ADMIN_IDS في الإعدادات
ADMIN_IDS = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]


def is_admin_user(user_id) -> bool:
    return str(user_id) in ADMIN_IDS


def get_user_menu_keyboard(user_id):
    return get_main_menu_keyboard(is_admin=is_admin_user(user_id))


async def send_log_message(bot, text, parse_mode="HTML"):
    """إرسال رسالة سجل إلى قناة Log"""
    log_channel_id = getattr(settings, "MISC_LOG_GROUP_ID", None)
    if not log_channel_id:
        return False
    try:
        await bot.send_message(chat_id=log_channel_id, text=text, parse_mode=parse_mode)
        return True
    except Exception as e:
        logger.error(f"⛔ send_log_message failed: {e}")
        return False


# ================================================================
# 🔹 دالة موحّدة لعرض القائمة الرئيسية الكاملة (15 زراً)
# ================================================================
async def show_main_menu(message: Message, user_id, edit: bool = False, user_record=None):
    """تعرض بطاقة الحساب الحية والقائمة الرئيسية الكاملة."""
    if user_record is None:
        user, history_rows = await asyncio.gather(
            asyncio.to_thread(repo.get_user, str(user_id)),
            asyncio.to_thread(repo.get_user_transactions_history, str(user_id), 1),
        )
    else:
        user = user_record
        try:
            history_rows = await asyncio.to_thread(repo.get_user_transactions_history, str(user_id), 1)
        except Exception as exc:
            logger.warning("Could not load last operation for welcome card: %s", exc)
            history_rows = []
    bot_balance = int(user['bot_balance']) if user and user.get('bot_balance') is not None else 0
    # game_balance is already returned in the users row; avoid a second get_user query.
    game_balance = int(user.get('game_balance') or 0) if user else 0
    telegram_username = str((user or {}).get('telegram_username') or '').strip()
    ichancy_username = str((user or {}).get('ichancy_username') or '').strip()
    player_id = str((user or {}).get('player_id') or '').strip()
    last = history_rows[0] if history_rows else None

    type_labels = {
        'deposit_bot': 'شحن رصيد البوت',
        'withdraw_bot': 'سحب من رصيد البوت',
        'deposit_game': 'شحن حساب iChancy',
        'game_deposit': 'شحن حساب iChancy',
        'withdraw_game': 'سحب من حساب iChancy',
        'game_withdraw': 'سحب من حساب iChancy',
        'gift_send': 'إهداء رصيد',
        'gift_redeem': 'استرداد كود هدية',
    }
    status_labels = {'approved': 'مكتملة', 'pending': 'قيد المعالجة', 'rejected': 'مرفوضة', 'failed': 'فشلت'}
    if last:
        operation_name = type_labels.get(str(last.get('type') or ''), str(last.get('type') or 'عملية'))
        operation_status = status_labels.get(str(last.get('status') or '').lower(), str(last.get('status') or 'غير معروف'))
        operation_amount = last.get('converted_amount_syp') or last.get('amount') or 0
        operation_date = last.get('created_at')
        operation_date = operation_date.strftime('%Y-%m-%d %H:%M') if hasattr(operation_date, 'strftime') else ''
        last_operation = f"{operation_name} — {int(operation_amount):,} ل.س — {operation_status}"
        if operation_date:
            last_operation += f" — {operation_date}"
    else:
        last_operation = "لا توجد عمليات مسجلة حتى الآن"

    account_line = html.escape(f"@{telegram_username}" if telegram_username else "بدون اسم مستخدم")
    ichancy_line = html.escape(ichancy_username if ichancy_username else "غير مربوط")
    player_line = html.escape(player_id if player_id else "غير متوفر")

    # نستخدم إيموجيات Unicode واضحة دائماً كي لا تختفي البطاقة عند رفض Telegram
    # لوسوم الإيموجيات المخصصة.
    text = (
        "✨ <b>أهلاً بك في Jude Robert</b>\n"
        "\n"
        "حسابك وخدماتك في مكان واحد — اختر ما تحتاجه من القائمة أدناه.\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "💰 <b>الأرصدة</b>\n"
        "<blockquote>"
        f"💎 رصيد البوت: <code>{bot_balance:,} ل.س جديدة</code>\n"
        f"🎮 رصيد iChancy: <code>{game_balance:,} ل.س جديدة</code>"
        "</blockquote>\n"
        "👤 <b>الحساب</b>\n"
        "<blockquote>"
        f"🆔 Telegram ID: <code>{html.escape(str(user_id))}</code>\n"
        f"👤 حسابك: {account_line}\n"
        f"🔗 اسم حساب iChancy: <code>{ichancy_line}</code>\n"
        f"🪪 iChancy ID: <code>{player_line}</code>"
        "</blockquote>\n"
        "🕘 <b>آخر نشاط</b>\n"
        f"<blockquote>{html.escape(last_operation)}</blockquote>\n"
        "👇 <i>اختر الخدمة التي تريدها من الأزرار بالأسفل</i>\n"
        "━━━━━━━━━━━━━━━━━━"
    )

    keyboard = get_user_menu_keyboard(user_id)

    if edit:
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
            return
        except Exception:
            # Keep the account card visible if Telegram rejects a custom entity.
            plain_text = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', '', text)
            try:
                await message.edit_text(plain_text, reply_markup=keyboard, parse_mode="HTML")
                return
            except Exception:
                pass
    try:
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Premium welcome-card entities were rejected: %s", exc)
        # No ordinary-emoji fallback: preserve the text card without an orphaned banner.
        plain_text = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', '', text)
        try:
            await message.answer(plain_text, reply_markup=keyboard, parse_mode="HTML")
        except Exception as fallback_exc:
            logger.error("Welcome-card fallback failed: %s", fallback_exc)


async def open_miniapp_shortcut_flow(message: Message, user_id, state: FSMContext, action: str):
    """Route a whitelisted Mini App shortcut into the existing safe bot flow."""
    # Local import avoids coupling the router modules during application startup.
    from telegram_bot.handlers.menu import (
        start_deposit_flow,
        start_gift_flow,
        start_withdraw_flow,
    )

    openers = {
        'deposit': start_deposit_flow,
        'withdraw': start_withdraw_flow,
        'gift': start_gift_flow,
    }
    opener = openers.get(action)
    if not opener:
        return False
    await opener(message, user_id, state, edit=False)
    return True


# ================================================================
# ✔️ معالجات الموافقة على الشروط (كانت مفقودة بالكامل!)
# ================================================================

@router.callback_query(F.data == "accept_terms")
async def accept_terms_callback(callback: CallbackQuery, state: FSMContext):
    """عند الموافقة على الشروط: نسجّل القبول ثم ننتقل لخطوة إنشاء حساب iChancy."""
    telegram_id = str(callback.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await asyncio.to_thread(repo.create_user, telegram_id, callback.from_user.username)
    await asyncio.to_thread(repo.update_user_terms, telegram_id, accepted=True)
    user = await asyncio.to_thread(repo.get_user, telegram_id)

    try:
        await callback.message.delete()
    except Exception:
        pass

    if user and (user.get("ichancy_username") or user.get("player_id")):
        await show_main_menu(callback.message, callback.from_user.id)
    else:
        # الخطوة الأخيرة: عرض بيانات الحساب المقترحة (أوافق / تغيير البيانات)
        from telegram_bot.handlers.onboarding import show_account_proposal
        await show_account_proposal(callback.message, callback.from_user, state, user_record=user)
    await callback.answer("✔️ شكراً لموافقتك على الشروط!")


@router.callback_query(F.data == "reject_terms")
async def reject_terms_callback(callback: CallbackQuery):
    """عند رفض الشروط."""
    await callback.message.edit_text(
        "⛔ <b>ما وافقت على الشروط</b>\n\n"
        "ما فيك تستخدم البوت قبل الموافقة على الشروط.\n\n"
        "🔁 <b>بدك تعيد المحاولة؟</b> اضغط على /start.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            premium_button(text="🔁 المحاولة مجدداً", callback_data="show_terms_only")
        ]])
    )
    await callback.answer()


@router.callback_query(F.data == "show_terms_only")
async def show_terms_only_callback(callback: CallbackQuery):
    """عرض نص الشروط مع زر الموافقة."""
    terms_text = get_terms_text()
    await callback.message.edit_text(terms_text, reply_markup=get_terms_keyboard(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "force_sub_check")
async def force_subscription_check_callback(callback: CallbackQuery):
    """التحقق من الاشتراك ثم عرض الشروط أو القائمة الرئيسية."""
    telegram_id = str(callback.from_user.id)
    invalidate_subscription_cache(telegram_id)
    if not await is_force_subscribed(callback.bot, telegram_id):
        await callback.answer("⚠️ ما تأكد اشتراكك بعد. اشترك بالقناة وحاول من جديد.", show_alert=True)
        return

    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if user and user.get('terms_accepted'):
        await show_main_menu(callback.message, telegram_id, edit=True, user_record=user)
    else:
        await callback.message.edit_text(
            get_terms_text(),
            reply_markup=get_terms_keyboard(),
            parse_mode='HTML',
        )
    await callback.answer("✅ تم التأكد من اشتراكك بنجاح.")


# ================================================================
# ✔️ أمر /start — يعرض القائمة الرئيسية دائماً
# ================================================================
@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext, command: CommandObject, terms_user=None):
    """معالج أمر البدء — يعرض القائمة الرئيسية دائماً."""
    await state.clear()
    try:
        await message.bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji="❤️")],
        )
    except Exception as exc:
        # Failure to apply an optional reaction must never interrupt /start.
        logger.debug("Could not react to /start message: %s", exc)
    user_id = message.from_user.id
    telegram_id = str(user_id)

    args = (command.args or '').strip()
    shortcut_action = resolve_miniapp_shortcut(args)

    # معالجة الإحالة: /start ref_123456
    if args.startswith("ref_"):
        referrer_id = args[4:].strip()
        existing = await asyncio.to_thread(repo.get_user, telegram_id)
        if not existing:
            await asyncio.to_thread(repo.create_user, telegram_id, message.from_user.username)
        if referrer_id and referrer_id != telegram_id:
            await asyncio.to_thread(repo.add_referral, referrer_id, telegram_id)

    # Reuse the middleware record when available to avoid a duplicate query.
    user = terms_user or await asyncio.to_thread(repo.get_user, telegram_id)
    if not user:
        await asyncio.to_thread(repo.create_user, telegram_id, message.from_user.username)
        user = await asyncio.to_thread(repo.get_user, telegram_id)

    # المستخدم العادي لا يرى القائمة الرئيسية قبل قبول الشروط
    if not is_admin_user(user_id) and user and not user.get('terms_accepted'):
        # ─── الكابتشا أولاً: كابتشا ← اشتراك إجباري ← شروط ← إنشاء حساب ───
        from telegram_bot.middlewares.captcha import is_captcha_solved as _captcha_solved
        if not _captcha_solved(telegram_id):
            from telegram_bot import captcha_ui
            await captcha_ui.send_captcha(message.bot, message.chat.id, telegram_id)
            return
        # الكابتشا محلول → اعرض الشروط
        await message.answer(get_terms_text(), reply_markup=get_terms_keyboard(), parse_mode="HTML")
        return

    # اختصارات Mini App لا تنفذ أي حركة مالية؛ تفتح فقط أول شاشة
    # من مسار البوت الحالي بعد التحقق من المستخدم والشروط.
    if shortcut_action:
        await open_miniapp_shortcut_flow(message, user_id, state, shortcut_action)
        return

    await show_main_menu(message, user_id, user_record=user)


@router.message(F.contact)
async def handle_shared_phone(message: Message, state: FSMContext, terms_user=None, phone_was_saved=False):
    """Continue onboarding after the middleware accepts the owner's Telegram contact."""
    user = terms_user or await asyncio.to_thread(repo.get_user, str(message.from_user.id))
    if not user or not user.get('phone_number'):
        await message.answer('تعذر التحقق من جهة الاتصال.')
        return
    await state.clear()
    status_text = (
        '✅ <b>تم تسجيل رقمك بأمان</b>، وما فيك تغيّره أو تحذفه من البوت.'
        if phone_was_saved else '✅ رقم هاتفك مسجّل مسبقاً بملفك.'
    )
    if not user.get('terms_accepted'):
        await message.answer(status_text, reply_markup=ReplyKeyboardRemove(), parse_mode='HTML')
        await message.answer(get_terms_text(), reply_markup=get_terms_keyboard(), parse_mode='HTML')
        return
    await message.answer(status_text, reply_markup=ReplyKeyboardRemove(), parse_mode='HTML')
    await show_main_menu(message, message.from_user.id, user_record=user)


# ================================================================
# ✔️ معالجات الأوامر المنشورة في قائمة الأوامر (كانت بلا معالجات)
# ================================================================

@router.message(Command("home"))
async def cmd_home(message: Message, state: FSMContext):
    """العودة إلى القائمة الرئيسية."""
    await state.clear()
    await show_main_menu(message, message.from_user.id)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    """إلغاء أي عملية جارية والعودة للقائمة الرئيسية."""
    await state.clear()
    await show_main_menu(message, message.from_user.id)


@router.message(Command("delete"))
async def cmd_delete(message: Message):
    """حذف الحساب مع تأكيد."""
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        premium_button(text="🧹 نعم، احذف حسابي نهائياً", callback_data="delete_confirm"),
        premium_button(text="⛔ إلغاء", callback_data="delete_cancel"),
    ]])
    await message.answer(
        "⚠️ <b>تأكيد حذف الحساب</b>\n\n"
        "حذف الحساب إجراء نهائي وما في إمكانية للتراجع.\n"
        "• رح تنحذف كل بياناتك وأرصدتك ومعاملاتك.\n\n"
        "👇 اختار إذا بدك تكمل أو تلغي:",
        reply_markup=keyboard,
        parse_mode="HTML"
    )


@router.callback_query(F.data == "delete_confirm")
async def delete_confirm_callback(callback: CallbackQuery):
    telegram_id = str(callback.from_user.id)
    deleted_user = await asyncio.to_thread(repo.get_user, telegram_id) or {}
    await asyncio.to_thread(repo.delete_user_completely, telegram_id)
    # 🌟 (Update 20 / Perf) إبطال كاش قبول الشروط فوراً حتى لا يمر حساب محذوف من الميدلوير
    from telegram_bot.middlewares.terms_check import invalidate_terms_cache, invalidate_user_status_cache
    invalidate_terms_cache(telegram_id)
    invalidate_user_status_cache(telegram_id)
    from telegram_bot.middlewares.captcha import clear_captcha
    clear_captcha(telegram_id)
    await send_game_log_message(
        callback.bot,
        "🧹 <b>حذف حساب المستخدم من البوت</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 تيليغرام: @{html.escape(str(callback.from_user.username or callback.from_user.first_name or '—'))}\n"
        f"🔢 Telegram ID: <code>{telegram_id}</code>\n"
        f"🎮 حساب iChancy المرتبط: <code>{html.escape(str(deleted_user.get('ichancy_username') or '—'))}</code>\n"
        f"🕹️ Player ID: <code>{html.escape(str(deleted_user.get('player_id') or '—'))}</code>\n"
        "📌 الإجراء: حُذفت بيانات المستخدم وأرصدته ومعاملاته من البوت.\n"
        "ℹ️ هذا السجل لا يعني حذف الحساب من منصة iChancy."
    )
    await callback.message.edit_text(
        "✅ <b>تم حذف حسابك</b>\n\n"
        "انحذفت بيانات الحساب وأرصدته ومعاملاته.\n\n"
        "🌱 إذا بدك تبدأ من جديد، اضغط على /start.",
        parse_mode="HTML"
    )
    await callback.answer("✅ تم حذف الحساب.")


@router.callback_query(F.data == "delete_cancel")
async def delete_cancel_callback(callback: CallbackQuery):
    await show_main_menu(callback.message, callback.from_user.id, edit=True)
    await callback.answer("↩️ تم الإلغاء.")


# ================================================================
# ✔️ بيانات Mini App (web_app_data) — زر "العودة للقائمة الرئيسية"
# ================================================================
# عندما يضغط المستخدم زر "🏡 العودة للقائمة الرئيسية" داخل Mini App
# الشروحات، يرسل الـ Mini App البيانات '/start' عبر WebApp.sendData()،
# فيستقبلها البوت هنا كرسالة من نوع web_app_data ويعرض القائمة مباشرة.

@router.message(F.web_app_data)
async def handle_web_app_data(message: Message):
    data = ""
    try:
        data = (message.web_app_data.data or "").strip()
    except Exception:
        pass
    telegram_id = str(message.from_user.id)
    user = await asyncio.to_thread(repo.get_user, telegram_id)
    if data in ("/start", "main_menu"):
        if user and user.get("terms_accepted"):
            await show_main_menu(message, telegram_id, edit=False)
        else:
            await message.answer(get_terms_text(), reply_markup=get_terms_keyboard(), parse_mode="HTML")


# ================================================================
# ✔️ كابتشا — إظهار الكود، كود جديد، والتحقق من إدخال المستخدم
# ================================================================

@router.callback_query(F.data.in_({"captcha_refresh", "captcha_reveal"}))
async def captcha_refresh_callback(callback: CallbackQuery):
    """زر 🔄 صورة جديدة (وأزرار الإظهار القديمة تعمل بنفس الطريقة)."""
    telegram_id = str(callback.from_user.id)
    from telegram_bot import captcha_ui
    from telegram_bot.middlewares.captcha import is_captcha_solved

    if is_captcha_solved(telegram_id):
        await callback.answer("✅ تم التحقق مسبقاً، كمّل الخطوات.", show_alert=True)
        return
    await captcha_ui.refresh_captcha_message(callback.message, telegram_id)
    await callback.answer("🔄 صورة جديدة جاهزة.")


# ================================================================
# 🤖 المساعد الذكي «جود» — مدعوم بـ Groq AI
# ================================================================

def get_ai_welcome_keyboard():
    """واجهة المساعد: اقتراحات سريعة ملوّنة (أخضر = إيداع/إنشاء، أحمر = سحب، أزرق = معلومات)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            premium_button(text="💳 شحن رصيد البوت", callback_data="ai_quick:deposit", style="success"),
            premium_button(text="💸 سحب رصيدي", callback_data="ai_quick:withdraw", style="danger"),
        ],
        [premium_button(text="⚡ شحن iChancy", callback_data="ai_quick:game", style="success")],
        [
            premium_button(text="🎡 عجلة الحظ", callback_data="ai_quick:wheel", style="primary"),
            premium_button(text="🪙 الإحالات", callback_data="ai_quick:referral", style="primary"),
        ],
        [premium_button(text="📲 تواصل مع الدعم", url=settings.SUPPORT_LINK, style="primary")],
        [premium_button(text="🏠 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")],
    ])


def get_ai_answer_keyboard(question: str):
    """أزرار ما بعد الرد: الإجراء المطابق للطلب (إن وجد) + متابعة المحادثة + الدعم + الرئيسية."""
    rows = []
    action = get_ai_action_keyboard(question)
    if action:
        rows.extend(action.inline_keyboard)
    existing = {
        (getattr(b, "callback_data", None) or getattr(b, "url", None))
        for row in rows for b in row
    }
    follow_row = [premium_button(text="💬 سؤال آخر", callback_data="ai_assistant_continue", style="success")]
    if settings.SUPPORT_LINK not in existing:
        follow_row.append(premium_button(text="📲 تواصل مع الدعم", url=settings.SUPPORT_LINK, style="primary"))
    rows.append(follow_row)
    if "back_to_main_menu" not in existing:
        rows.append([premium_button(text="🏠 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_ai_fallback_keyboard(question: str):
    """عند تعذّر المساعد: لا نترك المستخدم عالقاً — الإجراء المناسب أو الدعم والقائمة."""
    action = get_ai_action_keyboard(question)
    if action:
        rows = list(action.inline_keyboard)
        if not any(
            getattr(b, "callback_data", None) == "back_to_main_menu" for row in rows for b in row
        ):
            rows.append([premium_button(text="🏠 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")])
        return InlineKeyboardMarkup(inline_keyboard=rows)
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="📲 تواصل مع الدعم", url=settings.SUPPORT_LINK, style="primary")],
        [premium_button(text="🏠 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")],
    ])


def format_ai_answer_html(answer: str, intent: str = None, sensitive: bool = False) -> str:
    """يحوّل ردّ النموذج لرسالة HTML أنيقة: عنوان عريض + متن + تذكير أمان عند الحاجة."""
    from telegram_bot.ai_assistant import AI_SENSITIVE_NOTICE, FINANCIAL_INTENTS

    lines = answer.strip().split("\n", 1)
    title = html.escape(lines[0].strip())
    if len(lines) == 2 and 0 < len(lines[0].strip()) <= 60:
        body = html.escape(lines[1].strip())
        text = f"<b>{title}</b>\n\n{body}" if body else f"<b>{title}</b>"
    else:
        text = html.escape(answer.strip())
    footers = []
    if intent in FINANCIAL_INTENTS:
        footers.append("🔒 <i>ما رح يتنفّذ أي إجراء مالي إلا بعد مراجعتك وتأكيدك بنفسك.</i>")
    if sensitive:
        footers.append(f"<i>{html.escape(AI_SENSITIVE_NOTICE)}</i>")
    if footers:
        text += "\n\n" + "\n".join(footers)
    return text


AI_WELCOME_TEXT = (
    "🤖 <b>أهلاً فيك، أنا «جود» — مساعدك الذكي</b>\n\n"
    "اكتب طلبك بأسلوبك العادي وأنا بفهمك وبوجّهك للخطوة الصح:\n"
    "• شحن وسحب رصيد البوت\n"
    "• شحن حساب iChancy والسحب منه\n"
    "• إنشاء حساب، الهدايا، الإحالات والعروض\n"
    "• أي سؤال عن خدمات البوت\n\n"
    "<blockquote>🔒 لأمان حسابك: ما رح يتنفّذ أي إجراء مالي قبل ما تراجعه وتضغط بنفسك على زر التأكيد.</blockquote>\n"
    "✍️ <b>اكتب سؤالك هون</b>، أو اختار من الاقتراحات السريعة 👇"
)


@router.callback_query(F.data == "ai_assistant_open")
async def ai_assistant_open_callback(callback: CallbackQuery, state: FSMContext):
    """فتح واجهة المساعد الذكي."""
    telegram_id = str(callback.from_user.id)
    from telegram_bot.ai_assistant import clear_conversation

    # مسح أي محادثة سابقة عند فتح المساعد من جديد
    clear_conversation(telegram_id)

    await state.set_state(AIAssistantState.waiting_for_question)

    keyboard = get_ai_welcome_keyboard()
    try:
        await callback.message.edit_text(AI_WELCOME_TEXT, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
        except Exception:
            pass
        await callback.message.answer(AI_WELCOME_TEXT, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer("🤖 جاهز! اكتب سؤالك.")


@router.callback_query(F.data == "ai_assistant_continue")
async def ai_assistant_continue_callback(callback: CallbackQuery, state: FSMContext):
    """متابعة المحادثة مع المساعد مع الاحتفاظ بسياق الأسئلة السابقة."""
    await state.set_state(AIAssistantState.waiting_for_question)
    await callback.message.answer(
        "💬 <b>تفضّل، أنا سامعك</b>\n\n"
        "اكتب سؤالك التالي وبكمّل معك من وين وقفنا ✍️",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [premium_button(text="🏠 القائمة الرئيسية", callback_data="back_to_main_menu", style="primary")],
        ]),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ai_quick:"))
async def ai_quick_callback(callback: CallbackQuery, state: FSMContext):
    """أزرار الاقتراحات السريعة: تُرسل سؤالاً جاهزاً للمساعد مباشرة."""
    from telegram_bot.ai_assistant import QUICK_QUESTIONS

    question = QUICK_QUESTIONS.get(callback.data.split(":", 1)[1])
    if not question:
        await callback.answer()
        return
    await callback.answer("🤖 لحظة، عم جهّز جوابك…")
    await _deliver_ai_answer(callback.message, state, str(callback.from_user.id), question)


@router.message(AIAssistantState.waiting_for_question)
async def ai_assistant_answer_handler(message: Message, state: FSMContext):
    """استقبال سؤال المستخدم وإرساله إلى Groq AI."""
    telegram_id = str(message.from_user.id)
    question = (message.text or '').strip()

    if not question:
        return

    if question.startswith('/'):
        # أمر → الخروج من وضع المساعد
        await state.clear()
        return

    await _deliver_ai_answer(message, state, telegram_id, question)


async def _deliver_ai_answer(message: Message, state: FSMContext, telegram_id: str, question: str):
    """المنطق المشترك: توجيه الدعم، حدّ المعدّل، الاستدعاء، ثم رسالة منسّقة مع أزرار ملوّنة."""
    from telegram_bot.ai_assistant import (
        AI_BUSY_MESSAGE,
        AI_RATE_LIMIT_MESSAGE,
        AI_UNAVAILABLE_MESSAGE,
        GROQ_API_KEY,
        add_to_conversation,
        ask_groq,
        build_intent_hint,
        check_rate_limit,
        get_conversation,
        has_sensitive_data,
        mark_inflight,
        sanitize_user_text,
    )

    intent = get_ai_action_intent(question)

    # Support routing is a deterministic bot action, not an AI-generated instruction.
    if intent == "support":
        await state.clear()
        await message.answer(
            "🔔 <b>فريق الدعم جاهز لمساعدتك!</b>\n\n"
            "اضغط الزر تحت وراسلهم مباشرة، وبيردّوا عليك بأقرب وقت.",
            reply_markup=get_ai_action_keyboard(question),
            parse_mode="HTML",
        )
        return

    if not GROQ_API_KEY:
        await state.clear()
        await message.answer(
            html.escape(AI_UNAVAILABLE_MESSAGE),
            reply_markup=get_ai_fallback_keyboard(question),
            parse_mode="HTML",
        )
        return

    blocked = check_rate_limit(telegram_id)
    if blocked == "busy":
        # لا نمسح الحالة: المستخدم يقدر يعيد الإرسال بعد ثواني.
        await message.answer(html.escape(AI_BUSY_MESSAGE), parse_mode="HTML")
        return
    if blocked == "limit":
        await state.clear()
        await message.answer(
            html.escape(AI_RATE_LIMIT_MESSAGE),
            reply_markup=get_ai_fallback_keyboard(question),
            parse_mode="HTML",
        )
        return

    # A failed typing indicator must never prevent the actual answer.
    try:
        await message.answer_chat_action(action="typing")
    except Exception:
        logger.debug("Could not send AI typing indicator", exc_info=True)

    # Send the question to Groq; fail closed with a user-facing message.
    mark_inflight(telegram_id, True)
    try:
        history = get_conversation(telegram_id)
        answer = await ask_groq(
            question,
            conversation_history=history,
            intent_hint=build_intent_hint(intent),
        )
    except Exception:
        logger.exception("AI assistant request failed")
        answer = AI_UNAVAILABLE_MESSAGE
    finally:
        mark_inflight(telegram_id, False)

    # Answer one question per turn; «سؤال آخر» reopens the chat with the saved context.
    await state.clear()
    ok = answer != AI_UNAVAILABLE_MESSAGE
    if ok:
        answer = enforce_ai_payment_action_line(answer, question)
        add_to_conversation(telegram_id, "user", sanitize_user_text(question))
        add_to_conversation(telegram_id, "assistant", answer)
        text = format_ai_answer_html(answer, intent=intent, sensitive=has_sensitive_data(question))
        keyboard = get_ai_answer_keyboard(question)
    else:
        text = html.escape(AI_UNAVAILABLE_MESSAGE)
        keyboard = get_ai_fallback_keyboard(question)
    try:
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        await message.answer(answer if ok else AI_UNAVAILABLE_MESSAGE, reply_markup=keyboard)


@router.message(StateFilter(None), F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def private_service_shortcut(message: Message, state: FSMContext):
    from aiogram.dispatcher.event.bases import SkipHandler

    text = _normalize_ai_intent_text(message.text)
    if text in {"رصيد", "رصيدي", "كم رصيدي", "القائمة", "القائمه", "مرحبا", "هلا", "السلام عليكم"}:
        await cmd_home(message, state)
        return
    keyboard = get_ai_action_keyboard(message.text)
    if not keyboard:
        raise SkipHandler
    intent = get_ai_action_intent(message.text)
    reply = {
        "deposit_bot": "لشحن رصيد البوت اضغط الزر واختار وسيلة الإيداع 👇",
        "withdraw_bot": "لسحب رصيدك من البوت اختار وسيلة السحب من هون 👇",
        "deposit_game": "لشحن حسابك من رصيد البوت اضغط هون 👇",
        "withdraw_game": "لسحب رصيد iChancy إلى البوت اضغط هون 👇",
        "gift_redeem": "اضغط الزر ثم أرسل كود الهدية 🎁",
        "gift_send": "الحد الأدنى 500 ل.س، مرتان يومياً، وعمولة 10% من الهدية.",
    }.get(intent, "تفضل، فيك تتابع من هون 👇")
    await message.answer(reply, reply_markup=keyboard)
