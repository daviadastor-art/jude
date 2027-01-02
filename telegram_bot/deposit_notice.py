"""Private receipts for confirmed wallet and iChancy transactions."""
import asyncio
import html
import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from database.connection import DatabaseManager
from telegram_bot.keyboards.inline import get_deposit_followup_keyboard

log = logging.getLogger(__name__)


def receipt(title, lines, balance, *, enter_amount=False):
    if balance <= 0:
        hint = "بعد ما تضيف رصيد، فيك تشحن حساب iChancy من الزر بالأسفل."
    elif enter_amount:
        hint = "اكتب المبلغ اللي بدك تشحنه بحساب iChancy، أو اختار شحن كامل الرصيد 👇"
    else:
        hint = "لشحن كامل رصيدك المتاح بحساب iChancy، اضغط الزر وأكّد المبلغ 👇"
    return "\n".join([
        f"✅ <b>{title}</b>", "",
        *lines,
        "━━━━━━━━━━━━━━━",
        f"👛 رصيد البوت بعد العملية: <b>{balance:,} ل.س</b>", "", hint,
    ])


def wallet_notice(amount, balance):
    return receipt("انضاف رصيد لمحفظتك", [f"💰 المبلغ المضاف: <b>{amount:,} ل.س</b>"], balance)


def deposit_notice(result, reference):
    amount = int(result.get("deposit_added") or 0)
    bonus = int(result.get("bonus_added") or 0)
    balance = int(result.get("new_balance") or 0)
    lines = [f"💰 مبلغ الإيداع: <b>{amount:,} ل.س</b>"]
    if bonus and amount:
        percent = f"{bonus * 100 / amount:.2f}".rstrip("0").rstrip(".")
        lines.append(f"🎁 بونص {percent}%: <b>{bonus:,} ل.س</b>")
    lines.append(f"🧾 المرجع: <code>{html.escape(str(reference or '—'))}</code>")
    return receipt("تم قبول طلب الإيداع", lines, balance, enter_amount=True)


def game_notice(result):
    lines = [f"🎮 وصل لحسابك: <b>{int(result['total_to_game']):,} ل.س</b>"]
    for key, label in [
        ("cash_amount", "💵 من رصيد البوت"), ("bonus_amount", "🎁 بونص الشحن"),
        ("promo_amount", "🎟 رصيد الأكواد"), ("cashback_amount", "💎 التعويض"),
        ("checkin_amount", "📅 الحضور"), ("game_bonus_amount", "🧧 بونص اللعب النشط"),
    ]:
        value = int(result.get(key) or 0)
        if value:
            lines.append(f"{label}: <code>{value:,} ل.س</code>")
    if result.get("game_balance") is not None:
        lines.append(f"🎮 رصيد iChancy المسجّل: <b>{int(result['game_balance']):,} ل.س</b>")
    return receipt("تم شحن حساب iChancy بنجاح", lines, int(result.get("bot_balance") or 0))


def claim_receipts():
    # A short lease prevents simultaneous sends during a rolling deployment.
    return DatabaseManager.execute_query("""
        WITH due AS (
            SELECT id FROM wallet_receipts WHERE ready_at <= now()
            ORDER BY ready_at,id LIMIT 10 FOR UPDATE SKIP LOCKED
        )
        UPDATE wallet_receipts r SET ready_at=now()+interval '5 minutes', attempts=attempts+1
        FROM due WHERE r.id=due.id RETURNING r.id,r.uid,r.amount,r.balance,r.attempts,r.kind
    """, fetch="all") or []


async def deliver_receipt(bot, row):
    rid, uid, amount, balance, attempts, kind = row
    delay = None
    try:
        if kind in ("spins","welcome_spin","daily_spin"):
            from aiogram.types import InlineKeyboardMarkup
            from telegram_bot.keyboards.premium import premium_button
            title = {"spins":"وصلتك هدية من الإدارة!", "welcome_spin":"وصلتك لفّة ترحيبية!",
                     "daily_spin":"وصلتك لفّة الـ 24 ساعة!"}[kind]
            text = (f"🎡 <b>{title}</b>\n\n🎁 عدد اللفات المجانية: <b>{amount:,}</b>\n"
                    f"🎟 لفاتك بعد الهدية: <b>{balance:,}</b>")
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                premium_button(text="🎡 عجلة الحظ", callback_data="wheel_menu")]])
        else:
            keyboard = get_deposit_followup_keyboard()
            if kind == "welcome":
                text = receipt("أهلاً فيك بجود!", [
                    "🎮 تأكّد حسابك الأول على iChancy.",
                    f"🎁 هديتك الترحيبية: <b>{amount:,} ل.س</b>",
                ], balance)
            else:
                text = wallet_notice(amount, balance)
        await bot.send_message(chat_id=int(uid), text=text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramRetryAfter as exc:
        delay = exc.retry_after + 1
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        log.warning("Wallet receipt %s rejected: %s", rid, type(exc).__name__)
    except Exception as exc:
        log.warning("Wallet receipt %s attempt %s failed: %s", rid, attempts, type(exc).__name__)
        if attempts < 5:
            delay = 5 * 2 ** attempts
    if delay is None:
        await asyncio.to_thread(DatabaseManager.execute_query,
                                "DELETE FROM wallet_receipts WHERE id=%s AND attempts=%s", (rid, attempts))
    else:
        await asyncio.to_thread(DatabaseManager.execute_query,
            "UPDATE wallet_receipts SET ready_at=now()+%s*interval '1 second' WHERE id=%s AND attempts=%s",
            (delay, rid, attempts))


async def deliver_wallet_receipts(bot):
    while True:
        try:
            rows = await asyncio.to_thread(claim_receipts)
            for row in sorted(rows):
                await deliver_receipt(bot, row)
            await asyncio.sleep(0.5 if rows else 3)
        except Exception:
            log.exception("Wallet receipt worker failed")
            await asyncio.sleep(10)


async def mark_deposit_prompt(bot, user_id):
    # A background approval must never replace an active conversation.
    fsm = getattr(bot, "deposit_fsm", None)
    if fsm is not None:
        uid = int(user_id)
        state = fsm.get_context(bot=bot, chat_id=uid, user_id=uid)
        if await state.get_state() is None:
            await state.update_data(deposit_prompt=True)
