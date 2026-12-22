import asyncio
import html
import logging
import time
from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery
from typing import Callable, Dict, Any, Awaitable
import database.repository as repo
from config import settings
from telegram_bot.keyboards.premium import premium_button, PREMIUM_EMOJI
from telegram_bot.middlewares.captcha import (
    is_captcha_solved,
    captcha_needs_refresh,
    start_captcha,
    is_captcha_locked,
    verify_captcha,
    regenerate_captcha,
)
from telegram_bot.button_editor import make_keyboard_markup as InlineKeyboardMarkup
from telegram_bot.phone_verification import (
    is_own_contact,
    normalize_contact_phone,
)

logger = logging.getLogger(__name__)


# 🛠️ إصلاح: قائمة الأدمن ليتجاوزوا فحص الشروط
ADMIN_IDS = [item.strip() for item in str(getattr(settings, "ADMIN_IDS", settings.ADMIN_ID)).split(",") if item.strip()]

# 🌟 (Update 20 / Perf) كاش قبول الشروط الإيجابي:
# كان الميدلوير ينفّذ get_user على كل رسالة وكل نقرة زر لأي مستخدم.
# نخزّن القبول فقط (الاتجاه الآمن): غير المقبول يُفحص دائماً من القاعدة،
# فلا يوجد أي تأخير على من وافق للتو، والحذف يُبطل الكاش صراحةً.
_TERMS_TTL = 60.0
_terms_accepted_cache = {}  # telegram_id -> expires_at
_SUBSCRIPTION_TTL = max(30, int(getattr(settings, 'FORCE_SUBSCRIPTION_CACHE_TTL_SECONDS', 300)))
_SUBSCRIPTION_NEGATIVE_TTL = max(
    0,
    int(getattr(settings, 'FORCE_SUBSCRIPTION_NEGATIVE_CACHE_TTL_SECONDS', 8)),
)
_subscription_cache = {}  # telegram_id -> (subscribed, expires_at)
_USER_STATUS_TTL = 30.0
_user_status_cache = {}  # telegram_id -> (is_banned, terms_accepted, expires_at)
_PHONE_TTL = 60.0
_phone_verified_cache = {}  # positive-only: telegram_id -> expires_at


def invalidate_terms_cache(telegram_id=None):
    """إبطال كاش القبول (يُستدعى بعد حذف الحساب أو تصفير القاعدة)."""
    if telegram_id is None:
        _terms_accepted_cache.clear()
    else:
        _terms_accepted_cache.pop(str(telegram_id), None)


def _is_admin(user_id) -> bool:
    return str(user_id) in ADMIN_IDS


def invalidate_subscription_cache(telegram_id=None):
    if telegram_id is None:
        _subscription_cache.clear()
    else:
        _subscription_cache.pop(str(telegram_id), None)


def invalidate_user_status_cache(telegram_id=None):
    """إبطال كاش حالة المستخدم فور تغييرات الإدارة."""
    if telegram_id is None:
        _user_status_cache.clear()
        _phone_verified_cache.clear()
    else:
        _user_status_cache.pop(str(telegram_id), None)
        _phone_verified_cache.pop(str(telegram_id), None)


async def is_force_subscribed(bot, telegram_id) -> bool:
    chat_id = str(getattr(settings, 'FORCE_SUBSCRIPTION_CHAT_ID', '') or '').strip()
    if not chat_id:
        return True
    tid = str(telegram_id)
    now = time.time()
    cached = _subscription_cache.get(tid)
    if isinstance(cached, tuple):
        subscribed, expires_at = cached
        if expires_at > now:
            return bool(subscribed)
    elif cached and cached > now:
        # Backward compatibility with a cache entry made before this deploy.
        return True
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=int(tid))
        status = str(member.status)
        subscribed = status in {'creator', 'administrator', 'member'} or (
            status == 'restricted' and bool(getattr(member, 'is_member', False))
        )
        ttl = _SUBSCRIPTION_TTL if subscribed else _SUBSCRIPTION_NEGATIVE_TTL
        if ttl:
            _subscription_cache[tid] = (subscribed, time.time() + ttl)
        return subscribed
    except Exception:
        logger.exception('Force-subscription membership check failed for chat %s', chat_id)
        return False


def get_force_subscription_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [premium_button(
            text='📢 اشترك بالقناة الآن',
            url=getattr(settings, 'FORCE_SUBSCRIPTION_INVITE_URL', 'https://t.me/+0WYPXoqqbj1hNWI0'),
        )],
        [premium_button(text='✅ تحقق من الاشتراك', callback_data='force_sub_check')],
    ])


def get_force_subscription_text() -> str:
    return (
        f'<tg-emoji emoji-id="{PREMIUM_EMOJI["security"]}">🔒</tg-emoji> '
        '<b>الاشتراك بالقناة مطلوب</b>\n\n'
        'للاستفادة من خدمات <b>Jude Robert</b>، اشترك بالقناة الرسمية أولاً.\n\n'
        '• اضغط <b>اشترك بالقناة الآن</b>.\n'
        '• بعد الاشتراك، اضغط <b>تحقق من الاشتراك</b>.\n\n'
        f'<tg-emoji emoji-id="{PREMIUM_EMOJI["info"]}">ℹ️</tg-emoji> '
        '<i>إذا ما ظهر الاشتراك مباشرةً، انتظر شوي وأعد التحقق.</i>'
    )


def get_terms_text() -> str:
    return (
        "📜 <b>قبل ما تبلّش، راجع الشروط</b>\n\n"
        "يرجى قراءة البنود والموافقة عليها قبل استخدام البوت:\n\n"
        "• ✅ <b>الموافقة:</b> بالموافقة، بتأكد إنك قرأت الشروط وقبلتها كاملةً.\n\n"
        "• 💳 <b>وسائل الدفع:</b> ممنوع تبديل وسائل الشحن والسحب بقصد التلاعب.\n\n"
        "• 👥 <b>أرباح الإحالات:</b> 7% حتى ٤ إحالات نشطة، 10% من ٥، و12% من ١٥.\n\n"
        "• 🛡️ <b>مكافحة الاحتيال:</b> محاولات الاحتيال أو التلاعب ممكن تؤدي لحظر الحساب ومصادرة الرصيد.\n\n"
        "✅ <b>للمتابعة:</b> وافق على الشروط لتأكيد اطلاعك عليها وقبولك بها."
    )


def get_captcha_prompt_text(telegram_id: str) -> str:
    """نص رسالة الكابتشا (الكابشن المرافق للصورة)."""
    from telegram_bot.captcha_ui import captcha_caption
    return captcha_caption(telegram_id)


# أحداث تمرّ للـ handlers حتى لو لم يحل المستخدم الكابتشا:
# /start (يسجّل الإحالة ويعرض الكابتشا)، وأوامر الحذف/الإدارة، وأزرار الكابتشا نفسها.
_CAPTCHA_PASS_COMMANDS = ('/start', '/admin', '/delete')
_CAPTCHA_PASS_CALLBACKS = {'captcha_refresh', 'captcha_reveal', 'delete_confirm', 'delete_cancel'}


async def _run_captcha_gate(event, data, telegram_id: str):
    """بوابة الكابتشا للمستخدم الجديد (قبل الاشتراك الإجباري والشروط)."""
    from telegram_bot import captcha_ui

    bot = data.get('bot') or getattr(event, 'bot', None)
    chat_id = event.chat.id if isinstance(event, Message) else event.message.chat.id
    from telegram_bot.keyboards.inline import get_captcha_keyboard

    if isinstance(event, Message) and event.text and not event.text.startswith('/'):
        text_input = event.text.strip()
        if len(text_input) > 20:
            await event.answer(
                "🔐 <b>صيغة الجواب غير صحيحة</b>\n\n"
                "اكتب الرمز أو رقم الجواب فقط، من غير كلمات إضافية.",
                reply_markup=get_captcha_keyboard(),
                parse_mode="HTML",
            )
            return
        if captcha_needs_refresh(telegram_id):
            await captcha_ui.send_captcha(bot, chat_id, telegram_id, fresh=True,
                                          note="⏳ <b>انتهت صلاحية التحدي السابق</b> — هاد تحدٍّ جديد.")
            return

        result = verify_captcha(telegram_id, text_input)
        if result.get('ok'):
            await captcha_ui.proceed_after_captcha(bot, chat_id, telegram_id)
            return

        reason = result.get('reason')
        if reason == 'locked':
            wait = captcha_ui.format_wait(result.get('wait', 60))
            await event.answer(
                "⏳ <b>وصلت للحد المسموح من المحاولات</b>\n\n"
                "• المحاولات المسموحة: ٣ بالدقيقة.\n"
                f"• مدة الانتظار: <code>{wait}</code> ثانية.\n\n"
                "🔄 بعد انتهاء المهلة اضغط «صورة جديدة» أو أعد المحاولة.",
                reply_markup=get_captcha_keyboard(),
                parse_mode="HTML",
            )
        elif reason == 'expired':
            await captcha_ui.send_captcha(bot, chat_id, telegram_id, fresh=True,
                                          note="⏳ <b>انتهت صلاحية التحدي</b> — جهّزنا لك تحدٍّ جديد.")
        elif reason == 'wrong':
            left = html.escape(str(result.get('attempts_left', 0)))
            await event.answer(
                "❌ <b>الجواب مو صحيح</b>\n\n"
                f"• المحاولات المتبقية خلال هالدقيقة: <code>{left}</code>\n\n"
                "🔍 دقّق بالصورة وحاول مرة تانية، أو اضغط «صورة جديدة».",
                reply_markup=get_captcha_keyboard(),
                parse_mode="HTML",
            )
        else:
            await captcha_ui.send_captcha(bot, chat_id, telegram_id, fresh=True)
        return

    # أي حدث آخر (زر قديم، ملصق، صورة...): اعرض التحدي
    locked, wait = is_captcha_locked(telegram_id)
    if locked:
        lock_text = (
            "⏳ <b>وصلت للحد المسموح من المحاولات</b>\n\n"
            f"• مدة الانتظار: <code>{captcha_ui.format_wait(wait)}</code> ثانية."
        )
        if isinstance(event, CallbackQuery):
            await event.answer("⏳ انتظر انتهاء المهلة، ثم جرّب من جديد.", show_alert=True)
        await bot.send_message(chat_id, lock_text, reply_markup=get_captcha_keyboard(), parse_mode="HTML")
        return
    await captcha_ui.send_captcha(bot, chat_id, telegram_id)
    if isinstance(event, CallbackQuery):
        await event.answer("🛡️ كمّل التحقق الأمني أولاً.", show_alert=True)



class TermsCheckMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Any, Dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: Dict[str, Any]
    ) -> Any:
        user = data.get('event_from_user')
        if not user:
            return await handler(event, data)

        # 🛠️ إصلاح: المشرفون يتجاوزون فحص الشروط بالكامل
        # (ضروري لأن أزرار الموافقة/الرفض تُنقر من داخل القنوات)
        if _is_admin(user.id):
            return await handler(event, data)

        telegram_id = str(user.id)
        username = user.username

        # الحظر أولوية مطلقة: يجب ألا يرى المحظور أي أزرار، حتى أزرار الاشتراك أو القائمة.
        cached_status = _user_status_cache.get(telegram_id)
        if cached_status and cached_status[2] > time.time():
            if cached_status[0]:
                blocked_text = (
                    '⛔ <b>الحساب محظور حالياً</b>\n\n'
                    'ما فيك تستخدم خدمات البوت بهالحالة.\n\n'
                    '• الحالة: الحساب محظور.\n\n'
                    '📩 <b>إذا بتعتقد إن الحظر صار بالغلط، تواصل مع الدعم.</b>'
                )
                if isinstance(event, Message):
                    await event.answer(blocked_text, parse_mode='HTML')
                elif isinstance(event, CallbackQuery):
                    try:
                        await event.message.edit_text(blocked_text, reply_markup=None, parse_mode='HTML')
                    except Exception:
                        pass
                    await event.answer('⛔ حسابك محظور حالياً. تواصل مع الدعم إذا كان الحظر بالغلط.', show_alert=True)
                return
            if (
                cached_status[1]
                and _terms_accepted_cache.get(telegram_id, 0) > time.time()
            ):
                data['terms_user'] = None
                return await handler(event, data)

        db_user = await asyncio.to_thread(repo.get_user, telegram_id)
        if db_user and db_user.get('is_banned'):
            blocked_text = (
                '⛔ <b>الحساب محظور حالياً</b>\n\n'
                'ما فيك تستخدم خدمات البوت بهالحالة.\n\n'
                '• الحالة: الحساب محظور.\n\n'
                '📩 <b>إذا بتعتقد إن الحظر صار بالغلط، تواصل مع الدعم.</b>'
            )
            if isinstance(event, Message):
                await event.answer(blocked_text, parse_mode='HTML')
            elif isinstance(event, CallbackQuery):
                try:
                    await event.message.edit_text(blocked_text, reply_markup=None, parse_mode='HTML')
                except Exception:
                    pass
                await event.answer('⛔ حسابك محظور حالياً. تواصل مع الدعم إذا كان الحظر بالغلط.', show_alert=True)
            return
        if db_user:
            _user_status_cache[telegram_id] = (
                bool(db_user.get('is_banned')),
                bool(db_user.get('terms_accepted')),
                time.time() + _USER_STATUS_TTL,
            )
            if db_user.get('phone_number'):
                _phone_verified_cache[telegram_id] = time.time() + _PHONE_TTL

        # 🛡️ الكابتشا أولاً للمستخدم الجديد: قبل الاشتراك الإجباري وقبل الشروط.
        # الترتيب: كابتشا ← اشتراك إجباري ← شروط ← إنشاء حساب iChancy.
        if (not db_user or not db_user.get('terms_accepted')) and not is_captcha_solved(telegram_id):
            if isinstance(event, Message) and event.text and event.text.startswith(_CAPTCHA_PASS_COMMANDS):
                return await handler(event, data)
            if isinstance(event, CallbackQuery) and event.data in _CAPTCHA_PASS_CALLBACKS:
                return await handler(event, data)
            await _run_captcha_gate(event, data, telegram_id)
            return

        # Force subscription is checked before terms and database work.
        # The verification callback itself must reach its handler.
        if getattr(settings, 'FORCE_SUBSCRIPTION_CHAT_ID', '').strip():
            if not (isinstance(event, CallbackQuery) and event.data == 'force_sub_check'):
                bot = data.get('bot') or getattr(event, 'bot', None)
                if bot and not await is_force_subscribed(bot, user.id):
                    prompt = get_force_subscription_text()
                    keyboard = get_force_subscription_keyboard()
                    if isinstance(event, Message):
                        await event.answer(prompt, reply_markup=keyboard, parse_mode='HTML')
                    elif isinstance(event, CallbackQuery):
                        await event.message.answer(prompt, reply_markup=keyboard, parse_mode='HTML')
                        await event.answer('📢 اشترك بالقناة، ثم اضغط «تحقق من الاشتراك».', show_alert=True)
                    return

        # إنشاء سجل المستخدم بعد اجتياز فحص الحظر والاشتراك.
        if not db_user:
            await asyncio.to_thread(repo.create_user, telegram_id, username)
            db_user = await asyncio.to_thread(repo.get_user, telegram_id)

        # رقم الهاتف اختياري؛ إن شارك المستخدم جهة اتصاله الصحيحة طوعاً نخزنها.
        if isinstance(event, Message) and event.contact:
            if is_own_contact(event.contact, user.id):
                phone = normalize_contact_phone(event.contact.phone_number)
                if phone:
                    stored = await asyncio.to_thread(repo.record_user_phone, telegram_id, phone)
                    db_user = await asyncio.to_thread(repo.get_user, telegram_id)
                    if db_user and db_user.get('phone_number'):
                        invalidate_user_status_cache(telegram_id)
                        _phone_verified_cache[telegram_id] = time.time() + _PHONE_TTL
                        data['phone_was_saved'] = bool(stored)
            # جهات الاتصال غير الصالحة لا تمنع بقية استخدام البوت.

        # 🌟 مسار الكاش السريع: مقبول مسبقاً خلال 60 ثانية.
        if _terms_accepted_cache.get(telegram_id, 0) > time.time():
            data['terms_user'] = db_user
            return await handler(event, data)

        is_bypass = False

        if isinstance(event, Message):
            if event.contact and data.get('phone_was_saved'):
                is_bypass = True
            if event.text and (
                event.text.startswith('/start') or
                event.text.startswith('/admin') or
                event.text.startswith('/delete')
            ):
                is_bypass = True
        elif isinstance(event, CallbackQuery):
            if event.data in [
                'accept_terms',
                'reject_terms',
                'show_terms_only',
                'delete_confirm',
                'delete_cancel',
                'force_sub_check',
            ]:
                is_bypass = True

        if not is_bypass and db_user and not db_user.get('terms_accepted'):
            from telegram_bot.keyboards.inline import get_terms_keyboard

            terms_text = get_terms_text()

            if isinstance(event, Message):
                await event.answer(terms_text, reply_markup=get_terms_keyboard(), parse_mode="HTML")
            elif isinstance(event, CallbackQuery):
                await event.message.answer(terms_text, reply_markup=get_terms_keyboard(), parse_mode="HTML")
                await event.answer("📜 وافق على الشروط أولاً للمتابعة.", show_alert=True)
            return

        # 🌟 المستخدم مقبول → خزّن القبول في الكاش لتتخطى الأحداث التالية الاستعلام
        if db_user and db_user.get('terms_accepted'):
            _terms_accepted_cache[telegram_id] = time.time() + _TERMS_TTL

        # Pass the already-fetched record to handlers to avoid a duplicate
        # database round-trip on /start and other first interactions.
        data['terms_user'] = db_user
        return await handler(event, data)
