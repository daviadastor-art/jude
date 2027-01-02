"""Private chat replies. Registered after transaction, support and admin handlers."""
import asyncio
import logging
import re

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.types import ReactionTypeEmoji

from config import settings
from database import repository as repo
from telegram_bot import ai_assistant
from telegram_bot.button_editor import make_keyboard_markup
from telegram_bot.handlers import start
from telegram_bot.keyboards.premium import premium_button

router = Router()
log = logging.getLogger(__name__)
BRAND = "Jude"

ACTIONS = {
    "deposit_bot": ("شحن البوت", "deposit_bot", "success"),
    "deposit_game": ("شحن iChancy", "deposit_game_acc", "success"),
    "withdraw_bot": ("سحب من البوت", "withdraw_bot", "danger"),
    "withdraw_game": ("سحب من iChancy", "withdraw_game_acc", "danger"),
    "account": ("حساب iChancy", "ichancy_menu", "primary"),
    "create_account": ("إنشاء حساب iChancy", "create_ichancy_account", "success"),
    "gift_send": ("إهداء رصيد", "gift_send", "success"),
    "gift_redeem": ("كود هدية", "gift_redeem", "success"),
    "referrals": ("الإحالات", "referral_menu", "primary"),
    "wheel": ("🎡 " + BRAND + "Spin", "wheel_menu", "success"),
    "history": ("السجل", "history_menu", "primary"),
    "offers": ("🎁 العروض", "offers_menu", "success"),
    "terms": ("📖 الشروط", "show_terms_only", "primary"),
    "home": ("🏠 القائمة الرئيسية", "back_to_main_menu", "primary"),
}


def keyboard(*rows):
    def button(key):
        if key == "support":
            return premium_button(text="💬 تواصل مع الدعم", url=settings.SUPPORT_LINK, style="primary")
        title, callback, color = ACTIONS[key]
        return premium_button(text=title, callback_data=callback, style=color)
    return make_keyboard_markup(inline_keyboard=[[button(k) for k in row.split()] for row in rows])


def topic_for(question):
    text = start._normalize_ai_intent_text(question).replace("ة", "ه").replace("ؤ", "و")
    text = re.sub(r"([^\d\s])\1{2,}", r"\1", text)
    words = set(text.split())
    words |= {w[1:] for w in words if w.startswith(("و", "ب", "ل"))}
    words |= {w[2:] for w in words if w.startswith("ال")}

    def has(choices):
        return not words.isdisjoint(choices.split())

    if not text:
        if any(ch in question for ch in "❤🙏👍😍🥰"):
            return "thanks"
        return "unclear"
    if text in ("القائمه", "قائمه", "رجوع", "البدايه", "menu", "الرئيسيه"):
        return "menu"
    if has("دعم ادمن اداره موظف شكوي مسوول تواصل احتيال نصب امان support مساعدة مساعده"):
        return "support"
    if any(k in text for k in ("كلمه سر", "كلمه السر", "كلمه المرور", "باسوورد", "باسورد", "password")):
        return "password"
    if has("احاله احالات احالاتي دعوتي رابطي ادعو ريفرال") or "رابط الدعوه" in text:
        return "referrals"
    if has("اهداء اهدي اهداءك") or any(k in text for k in ("ارسل رصيد", "ابعت رصيد", "حول رصيد لصديق", "تحويل لصديق")):
        return "gift_send"
    if has("كوبون كوبونات كود اكواد هديه هدايا برومو"):
        return "gift_redeem"
    if has("سجل سجلي طلباتي عملياتي معاملاتي حوالتي طلبي") or any(k in text for k in ("ما وصل", "ماوصل", "تاخر", "تأخر", "معلق", "وين طلبي", "انرفض")):
        return "history"
    if has("عجله لفه لفات لفاتي دولاب spin " + BRAND.lower() + "spin"):
        return "wheel"
    if has("بونص بونس عروض عرض مكافاه مكافات بونصات بونصاتي"):
        return "offers"
    if has("شروط احكام قوانين"):
        return "terms"
    intent = start.get_ai_action_intent(question)
    game = has("منصه لعبه موقع حسابي باللعبه للعبه للمنصه عالمنصه عاللعبه عالموقع") or any(
        k in text for k in ("ichancy", "ايشان", "ايشنسي", "ايتشان", "اي شان", "اتشانسي"))
    take = has("سحب اسحب اسحبلي سحبه سحبي سحوبات استلام قبض withdraw")
    pay = has("شحن اشحن اشحنلي شحنلي شحني ايداع اودع اعبي عبي تعبيه حواله deposit")
    if has("usdt تيذر كريبتو بينانس"):
        if take and intent not in ("withdraw_usdt_trc", "withdraw_usdt_bep"):
            return "withdraw_bot"
        if pay and intent not in start.AI_PAYMENT_ROUTES:
            return "deposit_bot"
    if intent in start.AI_PAYMENT_ROUTES or intent == "deposit_usdt":
        return intent
    if take and pay:
        return "payment"
    if take or pay:
        flow = "withdraw" if take else "deposit"
        if game and not has("بوت") and "حسابي بالبوت" not in text:
            return flow + "_game"
        if has("بوت محفظه محفظتي بالبوت للبوت"):
            return flow + "_bot"
        if has("سيريتل سيرياتيل سرياتيل syriatel"):
            return flow + "_syriatel"
        if has("شامكاش شام sham"):
            return flow + "_sham"
        return flow
    if has("رصيد رصيدي محفظتي فلوسي balance مصرياتي") or "كم معي" in text or "قديش معي" in text:
        return "balance"
    if intent:
        return intent
    if game or has("حساب اكونت تسجيل انشاء اشتراك"):
        return "account"
    if has("سيريتل سيرياتيل سيرياتل شامكاش شام usdt بينانس تيذر"):
        return "payment"
    if any(k in text for k in ("مين انت", "شو اسمك", "مين معي", "من انت", "انت مين")):
        return "who"
    if has("شكرا شكرن مشكور تسلم شكراا يسلمو ممنون thanks ثانكس") or "يعطيك العافيه" in text:
        return "thanks"
    if has("باي وداعا bye") or "مع السلامه" in text or "تصبح علي خير" in text:
        return "bye"
    if has("سلام مرحبا مرحب مرحبتين اهلا اهلين هلا هلو هاي صباح مساء كيفك شلونك hi hello") and len(text.split()) <= 5:
        return "greet"
    if text in ("تمام", "اوك", "اوكي", "ok", "ماشي", "طيب", "حلو", "ممتاز"):
        return "ok"
    return None


ANSWERS = {
    "greet": (f"أهلاً فيك بـ {BRAND} 👋 شو حابب تعمل اليوم؟ فيك تكتبلي سؤالك مباشرة.", "deposit_bot withdraw_bot", "account home"),
    "who": (f"أنا مساعد {BRAND} 🤖 اسألني عن رصيدك أو طريقة الشحن والسحب أو أي خدمة بالبوت.", "home support"),
    "thanks": ("العفو ❤️ إذا عندك سؤال تاني أنا هون.", "home"),
    "bye": ("الله معك 👋 منلتقي على خير.", "home"),
    "ok": ("تمام 👌 فيك تكتبلي أي سؤال تاني هون.", "home"),
    "payment": ("بدك تودع أو تسحب؟ اختار العملية لتشوف وسائل الدفع المتاحة.", "deposit_bot withdraw_bot"),
    "deposit": ("شو بدك تشحن؟ 👇\nشحن البوت بيضيف مصاري لمحفظتك، وشحن iChancy بينقل من المحفظة لحساب اللعبة.", "deposit_bot deposit_game"),
    "withdraw": ("من وين بدك تسحب؟ 👇\nمن iChancy بيرجع الرصيد للبوت، ومن البوت بتختار وسيلة استلامك.", "withdraw_bot withdraw_game"),
    "deposit_bot": ("اختار وسيلة الدفع، حدّد المبلغ واتبع تعليمات التحويل. بعد قبول الإيداع بيوصلك إشعار بالرصيد.", "deposit_bot"),
    "withdraw_bot": ("اختار وسيلة الاستلام، دخّل بياناتك والمبلغ وراجع الصافي قبل التأكيد.", "withdraw_bot"),
    "deposit_game": ("اضغط شحن iChancy وحدّد المبلغ من رصيد البوت، وبعدين راجع التفاصيل وأكّد.", "deposit_game"),
    "withdraw_game": ("حدّد المبلغ اللي بدك ترجعه من حساب اللعبة لمحفظة البوت وأكّد الطلب.", "withdraw_game"),
    "account": ("من حساب iChancy فيك تشوف تفاصيل حسابك أو تنشئ حساب إذا ما عندك.", "account"),
    "create_account": ("افتح حساب iChancy واتبع خطوات إنشاء الحساب إذا ما عندك حساب مرتبط.", "account"),
    "password": ("افتح حساب iChancy لتشوف بياناتك بالخاص. لا تبعت كلمة السر أو رمز التحقق بالمحادثة.", "account support"),
    "support": ("فريق الدعم جاهز لمساعدتك 💬 اضغط الزر لتتواصل مع الإدارة مباشرة.", "support", "home"),
    "gift_send": ("إلك عمليتين هدايا للإرسال والاستلام مع بعض باليوم بتوقيت سوريا. أقل مبلغ 500 ل.س، والعمولة 10% من الهدية. إذا أرسلت 500 بيوصل 450.", "gift_send"),
    "gift_redeem": ("اضغط «كود هدية» وبعدين ابعت الكود. بعد الاسترداد بينضاف لرصيد البوت المتاح للشحن والسحب.", "gift_redeem"),
    "referrals": ("شارك رابطك من زر الإحالات. بتنشط الإحالة مع أول إيداع مقبول، والأرباح من صافي الخسارة الأسبوعية.\nحتى 4 إحالات نشطة 7%\nمن 5 إلى 14 نسبة 10%\nمن 15 وفوق 12%", "referrals"),
    "wheel": ("افتح العجلة لتشوف لفاتك المتاحة والجوائز.", "wheel"),
    "offers": ("من هون بتشوف العروض والبونصات المتاحة وشروط كل عرض.", "offers"),
    "history": ("افتح السجل لتشوف حالة آخر عملياتك. إذا في مشكلة، راسل الدعم برقم الطلب فقط.", "history support"),
    "terms": ("راجع شروط استخدام البوت من هون 👇", "terms"),
    "unclear": ("اكتبلي شو بدك بكلمتين، مثلاً «شحن البوت»، «سحب من اللعبة» أو «رصيدي».", "deposit_bot withdraw_bot", "home support"),
    "media": ("وصلتني رسالتك 👋 فيك تكتبلي سؤالك كنص؟ إذا هاد إثبات حوالة، ابعته ضمن خطوات الإيداع.", "deposit_bot history", "support"),
}


async def balance(user_id):
    user = await asyncio.to_thread(repo.get_user, str(user_id))
    if not user:
        return "ما قدرت أقرأ حسابك. جرّب /start أولاً."
    lines = [f"💰 رصيد البوت: {int(user.get('bot_balance') or 0):,} ل.س"]
    if user.get("player_id"):
        from ichancy_api.client import ichancy_api_client
        try:
            value = await asyncio.wait_for(ichancy_api_client.get_player_balance(user["player_id"]), 4)
        except Exception:
            value = None
        lines.append(f"🎮 رصيد iChancy: {int(value):,} ل.س" if value is not None else "🎮 رصيد iChancy غير متاح حالياً.")
    else:
        lines.append("ما عندك حساب iChancy مرتبط بعد.")
    return "\n".join(lines)


async def payment_detail(question, topic, user_id):
    text = start._normalize_ai_intent_text(question)
    minimum = any(k in text for k in ("اقل", "ادني", "مينيموم", "حدود"))
    fee = any(k in text for k in ("عمول", "رسوم", "نسبه", "نسبة"))
    if not minimum and not fee:
        return None
    try:
        config = await asyncio.to_thread(repo.get_bot_settings)
        if fee and topic in ("withdraw", "withdraw_bot"):
            rate = await asyncio.to_thread(repo.get_user_wheel_withdraw_commission,
                                           user_id, float(config["withdraw_commission"]))
            return f"عمولة السحب من البوت لحسابك {rate:g}%. راجع الصافي قبل التأكيد."
        if minimum and topic != "withdraw_game":
            key = "game_min_deposit_syp" if topic == "deposit_game" else (
                "min_withdraw_syp" if topic.startswith("withdraw") else "min_deposit_syp")
            label = {"game_min_deposit_syp": "لشحن iChancy", "min_withdraw_syp": "للسحب من البوت",
                     "min_deposit_syp": "لشحن البوت"}[key]
            if config.get(key) and int(config[key]) > 0:
                return f"الحد الأدنى {label} بالليرة السورية {int(config[key]):,} ل.س."
    except Exception:
        log.debug("Could not read payment settings")
    return "اختار العملية لتراجع الشروط والمبلغ قبل التأكيد."


async def react(message, topic):
    emoji = {"thanks": "❤️", "greet": "❤️", "withdraw": "👌", "deposit": "⚡",
             "wheel": "🔥", "gift": "🎉", "support": "🙏", "bye": "❤️"}.get(
                 (topic or "").split("_")[0], "👍")
    try:
        await message.bot.set_message_reaction(chat_id=message.chat.id, message_id=message.message_id,
                                               reaction=[ReactionTypeEmoji(emoji=emoji)], request_timeout=3)
    except Exception:
        log.debug("Chat reaction unavailable")


async def respond(message, state, *, explicit=False):
    question = (message.text or "").strip()
    topic = topic_for(question) if question else "media"
    if explicit and topic:
        await state.clear()
    reaction = asyncio.create_task(react(message, topic))
    try:
        await send_reply(message, state, question, topic, explicit)
    finally:
        await reaction


async def send_reply(message, state, question, topic, explicit):
    if topic == "menu":
        return await start.cmd_home(message, state)
    if topic == "balance":
        try:
            body = await balance(message.from_user.id)
        except Exception:
            body = "تعذّر جلب الرصيد حالياً. جرّب مرة تانية أو تواصل مع الدعم."
        return await message.answer(body, reply_markup=keyboard("deposit_bot deposit_game", "withdraw_bot account"))
    if topic in ("deposit", "withdraw", "deposit_bot", "withdraw_bot", "deposit_game", "withdraw_game"):
        description = await payment_detail(question, topic, message.from_user.id)
        if description:
            return await message.answer(description, reply_markup=keyboard(*ANSWERS[topic][1:]))
    if topic in ANSWERS:
        body, *rows = ANSWERS[topic]
        return await message.answer(body, reply_markup=keyboard(*rows))
    if topic in ("deposit_sham", "withdraw_sham", "deposit_syriatel", "withdraw_syriatel"):
        flow, provider = topic.split("_")
        choices = [topic] if provider == "syriatel" else [topic + "_syp", topic + "_usd"]
        buttons = [premium_button(text=start.AI_PAYMENT_ROUTES[k][1], callback_data="ai_pay:" + k)
                   for k in choices if k in start.AI_PAYMENT_ROUTES]
        if buttons:
            return await message.answer("اختار وسيلة العملية 👇", reply_markup=make_keyboard_markup(inline_keyboard=[buttons]))
    if topic:
        markup = start.get_ai_action_keyboard(question)
        if markup:
            return await message.answer("فيك تتابع طلبك من هون 👇", reply_markup=markup)
    if topic is None and (len(question.strip()) < 3 or len(set(question.strip())) < 2):
        return await message.answer(ANSWERS["unclear"][0], reply_markup=keyboard("home support"))
    if (not ai_assistant.GROQ_API_KEY or not re.search(r"[a-zA-Zء-ي]", question)
            or re.search(r"(?:\d[ .-]?){4}|@|https?://|(?:JUDE|MEGA|CAESAR)-|[a-zA-Z0-9_-]{16,}", question, re.I)
            or re.fullmatch(r"(?=.*[a-zA-Z])(?=.*\d)\S+", question)
            or ai_assistant.has_sensitive_data(question)):
        if explicit and not topic:
            await state.clear()
        body, *rows = ANSWERS["unclear"]
        return await message.answer(body, reply_markup=keyboard(*rows))
    await start._deliver_ai_answer(message, state, str(message.from_user.id), question, idle=not explicit)


@router.message(StateFilter(None), F.chat.type == "private", lambda message: not (message.text or "").startswith("/"))
async def private_chat(message, state):
    await respond(message, state)
