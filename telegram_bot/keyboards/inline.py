from telegram_bot.keyboards.premium import premium_button, PREMIUM_EMOJI
from aiogram.types import InlineKeyboardButton, WebAppInfo
from config import settings
import database.repository as repo
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup


def get_terms_keyboard():
    keyboard = [
        [premium_button(text="✅ موافق على الشروط", callback_data="accept_terms", icon_custom_emoji_id=PREMIUM_EMOJI["success"], style="success")],
        [premium_button(text="📄 قراءة الشروط", callback_data="show_terms_only")],
        [premium_button(text="❌ إلغاء", callback_data="reject_terms")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_captcha_keyboard():
    keyboard = [
        [premium_button(
            text="🔄 صورة جديدة",
            callback_data="captcha_refresh",
            icon_custom_emoji_id=PREMIUM_EMOJI["loading"],
            style="primary",
        )],
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_captcha_revealed_keyboard():
    # بقي الاسم للتوافق: لم يعد هناك إظهار/إخفاء للرمز.
    return get_captcha_keyboard()


def get_user_app_url():
    """🌟 Mini App للمستخدم عبر مسار جديد لكسر كاش Telegram WebView نهائياً."""
    base = getattr(settings, 'RENDER_EXTERNAL_URL', 'https://ichancy100.onrender.com')
    return f"{base}/user-app-pingo?v=caesar-handoff-v8-20260715"


def get_guides_url():
    """💬 رابط Mini App الشروحات (مع cache-buster لكسر كاش Telegram WebView)."""
    base = getattr(settings, 'RENDER_EXTERNAL_URL', 'https://ichancy100.onrender.com')
    return f"{base}/guides.html?v=guides-miniapp-v2-20260801"


def get_wheel_url():
    """رابط Mini App عجلة الحظ مع كاسر كاش صريح."""
    base = getattr(settings, 'RENDER_EXTERNAL_URL', 'https://ichancy100.onrender.com')
    return f"{base}/wheel?v=jude-wheel-v1"


def get_main_menu_keyboard(is_admin=False):
    keyboard = [
        [premium_button(text="مساعد Jude", callback_data="ai_assistant_open", style="success", icon_custom_emoji_id="6192766679559185650")],
        [
            premium_button(text="💸 سحب من البوت", callback_data="withdraw_bot", style="danger", icon_custom_emoji_id="5949580468708973688"),
            premium_button(text="➕ شحن البوت", callback_data="deposit_bot", style="success", icon_custom_emoji_id="5949676517062613621"),
        ],
        [
            premium_button(text="سحب من iChancy", callback_data="withdraw_game_acc", style="danger", icon_custom_emoji_id="5949437596621872513"),
            premium_button(text="شحن iChancy", callback_data="deposit_game_acc", style="success", icon_custom_emoji_id="5949437596621872513"),
        ],
        [premium_button(text="حساب iChancy", callback_data="ichancy_menu", style="primary", icon_custom_emoji_id="5949437596621872513")],
        [premium_button(text="JudeSpin", callback_data="wheel_menu", icon_custom_emoji_id="5859717477860122503", style="success"), premium_button(text="💎 التعويض",callback_data="jcb_me")],
        [
            premium_button(text="🧧 إهداء رصيد", callback_data="gift_send", style="success"),
            premium_button(text="🎟️ كود هدية", callback_data="gift_redeem", style="success"),
        ],
        [
            premium_button(text="🪙 الإحالات", callback_data="referral_menu", style="primary"),
            premium_button(text="🔁 السجل", callback_data="history_menu", style="primary"),
        ],
        [premium_button(text="🗂️ رسالة للإدارة", url=settings.SUPPORT_LINK, style="primary")],
        [
            premium_button(text="🧭 فتح الموقع", web_app=WebAppInfo(url=repo.get_button_link('website_url')), style="primary"),
            premium_button(text="📚 Facebook البوت", url=repo.get_button_link('betting_url'), style="primary"),
        ],
    ]
    if is_admin:
        keyboard.append([premium_button(text="🛠️ لوحة تحكم الإدارة", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_deposit_followup_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="شحن كامل الرصيد في حساب iChancy", callback_data="deposit_full_balance",
                        style="success", icon_custom_emoji_id="5949437596621872513")],
        [premium_button(text="⛔ إلغاء", callback_data="deposit_followup_cancel", style="danger")],
    ])


def get_ichancy_submenu(has_account=False):
    keyboard = []

    if not has_account:
        keyboard.append([
            premium_button(text="🌟 إنشاء حساب جديد", callback_data="create_ichancy_account")
        ])
    else:
        keyboard.append([
            premium_button(text="➕ شحن اللعبة", callback_data="deposit_game_acc"),
            premium_button(text="💸 سحب من اللعبة", callback_data="withdraw_game_acc")
        ])

    keyboard.append([
        premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_prediction_card_options_keyboard(card_id, options, user_id=None):
    rows = []
    for opt in options:
        rows.append([premium_button(text=f"🧿 {opt}", callback_data=f"predict_select:{card_id}:{opt}")])
    rows.append([premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_prediction_cards_list_keyboard(cards):
    rows = []
    for c in cards:
        label = f"🎟️ #{c.get('id')} {c.get('team_a')} × {c.get('team_b')}"
        rows.append([premium_button(text=label[:64], callback_data=f"prediction_card_detail:{c.get('id')}")])
    rows.append([premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_contests_list_keyboard(contests):
    rows = []
    for c in contests:
        rows.append([premium_button(text=f"✨ #{c.get('id')} {c.get('title')}"[:64], callback_data=f"contest_detail:{c.get('id')}")])
    rows.append([premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_contest_submit_keyboard(contest_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(text="✔️ إرسال المشاركة", callback_data=f"contest_submit:{contest_id}")],
        [premium_button(text="🏡 العودة للقائمة الرئيسية", callback_data="back_to_main_menu")],
    ])
