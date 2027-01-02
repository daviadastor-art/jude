"""Dedicated game-operations logging and daily report formatting."""
from __future__ import annotations

import re
import logging
import asyncio
import html
from decimal import Decimal, InvalidOperation

from config import settings

logger = logging.getLogger(__name__)


# Same line-leading custom emoji as the reference bot. Leave user data and code untouched.
_GROUP_ICONS = {'ℹ': '5938227611720225823',
 '⏳': '5305251768475592088',
 '⚠': '4956611513369494230',
 '⚡': '5949437596621872513',
 '⛔': '4956337889593000947',
 '✅': '5958332254848556524',
 '✔': '5816958664656819009',
 '❌': '5958675130677729434',
 '🆔': '5841276284155467413',
 '🎁': '5949305796960459634',
 '🎟': '5431653802753159903',
 '🎡': '6105002016457625114',
 '🎮': '5409125874651903587',
 '🏦': '5008131840813303418',
 '👛': '5215420556089776398',
 '👤': '5260399854500191689',
 '💎': '5787435351521889877',
 '💰': '4958926882994127612',
 '💳': '5267300544094948794',
 '💵': '5949625256627936027',
 '💸': '6235445786759402354',
 '💼': '5445221832074483553',
 '📈': '5244837092042750681',
 '📊': '5346141991732273337',
 '📋': '5289888859436366020',
 '📒': '5346132860631791153',
 '📤': '5859743058685337405',
 '📥': '5859418526661483121',
 '🔄': '5940430530511114301',
 '🔍': '5188217332748527444',
 '🔢': '5226929552319594190',
 '🕒': '5440621591387980068',
 '🗑': '4958534924278694938',
 '🧑\u200d💼': '5256143829672672750',
 '🧾': '5444856076954520455'}
_GROUP_ICON = re.compile(r"^(<b>)?(" + "|".join(map(re.escape, sorted(_GROUP_ICONS, key=len, reverse=True))) + ")", re.M)


def group_text(text):
    def replace(match):
        icon = match[2]
        return f'{match[1] or ""}<tg-emoji emoji-id="{_GROUP_ICONS[icon]}">{icon}</tg-emoji>'
    return _GROUP_ICON.sub(replace, text)


def _format_amount(value):
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return "0"


def _format_live_amount(value):
    if value is None:
        return "غير متاح"
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return "غير متاح"
        return f"{amount:,.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return "غير متاح"


async def send_game_log_message(bot, text, parse_mode="HTML", uid=None, destination="GAME_LOG_GROUP_ID"):
    """Send a game-operation event only to the configured game log group."""
    chat_id = getattr(settings, destination, getattr(settings, "GAME_LOG_GROUP_ID", None))
    if not chat_id:
        return False
    try:
        kwargs = {}
        if uid:
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
            kwargs["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📒 سجل iChancy",callback_data=f"jlog:{uid}")]])
        await bot.send_message(chat_id=chat_id, text=group_text(text) if parse_mode=="HTML" else text, parse_mode=parse_mode, **kwargs)
        return True
    except Exception as exc:
        logger.warning("send_game_log_message failed: %s", exc)
        return False


def format_game_daily_report(stats, report_date):
    """Render a game-only daily report; deliberately excludes cash deposits/withdrawals."""
    stats = stats or {}
    return (
        f"📊 <b>تقرير عمليات اللعبة — {report_date}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👥 اللاعبون الجدد: <code>{_format_amount(stats.get('new_players'))}</code>"
        f"\n👥 النشطون على اللعبة: <code>{_format_amount(stats.get('active_players'))}</code>\n"
        f"🎮 حسابات iChancy الجديدة اليوم: <code>{_format_amount(stats.get('accounts_created_today'))}</code>"
        f"\n🎮 الإجمالي المرتبط: <code>{_format_amount(stats.get('accounts_total'))}</code>\n\n"
        "🎰 <b>عمليات iChancy</b>\n"
        f"├─ شحن الحسابات: <code>{_format_amount(stats.get('game_load_count'))} عملية</code>\n    المبلغ: <code>{_format_amount(stats.get('game_load_amount'))} ل.س</code>\n"
        f"├─ السحب من الحسابات: <code>{_format_amount(stats.get('game_withdraw_count'))} عملية</code>\n    المبلغ: <code>{_format_amount(stats.get('game_withdraw_amount'))} ل.س</code>\n"
        f"└─ عمليات كبيرة (≥ 1,000,000 ل.س): <code>{_format_amount(stats.get('large_game_operations'))}</code>\n\n"
        f"⏳ عمليات شحن لعبة معلّقة: <code>{_format_amount(stats.get('pending_game_load_count'))}</code>\n    المبلغ: <code>{_format_amount(stats.get('pending_game_load_amount'))} ل.س</code>\n"
        f"👛 أرصدة اللاعبين في البوت: <code>{_format_amount(stats.get('player_wallet_balance'))} ل.س</code>\n"
        f"🎮 الأرصدة المسجلة لحسابات اللعبة: <code>{_format_amount(stats.get('game_wallet_balance'))} ل.س</code>\n"
        f"💼 رصيد وكيل iChancy الحي: <code>{_format_live_amount(stats.get('agent_balance'))} ل.س</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━"
    )


async def wheel_event(bot, uid, result):
    try:
        from database import repository as repo
        user = await asyncio.to_thread(repo.get_user, str(uid)) or {}
        name = html.escape(str(user.get('telegram_username') or '—'))
        if 'price' in result:
            title = f"🎡 شراء لفّة • {result['price']:,} ل.س"
            detail = f"👛 الرصيد {result['new_balance']:,} ل.س"
        else:
            title = f"🎡 لفّة #{result['spin_id']} • {'مجانية' if result['source']=='free' else 'مدفوعة'}"
            detail = "🎁 "+html.escape(str(result['label']))
            if result.get('prize_type')=='item':
                detail += ' • بانتظار التسليم'
            elif result.get('reward_amount') and result.get('prize_type')!='cash':
                detail += f" • {result['reward_amount']:,} ل.س"
        text = f"<b>{title}</b>\n\n👤 {name} • آيدي <code>{uid}</code>\n{detail}\n🎟 اللفات المتبقية: {result['current_spins']}"
        return await send_game_log_message(bot, text, destination="WHEEL_GROUP_ID")
    except Exception:
        logger.warning("Wheel notification unavailable")
        return False


async def last_deposit(uid):
    try:
        from database.connection import DatabaseManager
        row=await asyncio.to_thread(DatabaseManager.execute_query,
            """SELECT amount,payment_method,original_currency,created_at,id FROM transactions
               WHERE user_telegram_id=%s AND type='deposit_bot' AND status IN ('completed','approved')
               ORDER BY coalesce(reviewed_at,created_at) DESC LIMIT 1""",(str(uid),),'one')
        if row:
            from database.repository import SYRIA_TZ
            return (f"\n━━━━━━━━━━━━━━━\n📥 <b>آخر إيداع له</b> (طلب #{row[4]})\n🏦 الوسيلة: {html.escape(str(row[1]))}\n💰 المبلغ: "
                    f"{row[0]:,} ل.س • {row[3].astimezone(SYRIA_TZ):%m-%d %H:%M}\n")
    except Exception:
        logger.warning("Deposit summary unavailable")
    return "\n"
