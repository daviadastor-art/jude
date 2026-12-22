"""Shared receipt for successful deposits, including webhook approvals."""
import html


def deposit_notice(result, reference):
    amount = int(result.get("deposit_added") or 0)
    bonus = int(result.get("bonus_added") or 0)
    balance = int(result.get("new_balance") or 0)
    bonus_line = ""
    if bonus and amount:
        percent = f"{bonus * 100 / amount:.2f}".rstrip("0").rstrip(".")
        bonus_line = f"🎁 حصلت على بونص {percent}% بقيمة <code>{bonus:,} ل.س</code>\n"
    return (
        f"✅ <b>تم قبول طلب الإيداع</b> بقيمة <code>{amount:,} ل.س</code>\n"
        f"{bonus_line}"
        f"💰 رصيدك الآن <code>{balance:,} ل.س</code>\n"
        f"🧾 المرجع <code>{html.escape(str(reference or '—'))}</code>\n\n"
        "أدخل المبلغ المراد إيداعه في حساب iChancy أو اختر شحن كامل الرصيد 👇"
    )


async def mark_deposit_prompt(bot, user_id):
    # A background approval must never replace an active conversation.
    fsm = getattr(bot, "deposit_fsm", None)
    if fsm is not None:
        uid = int(user_id)
        state = fsm.get_context(bot=bot, chat_id=uid, user_id=uid)
        if await state.get_state() is None:
            await state.update_data(deposit_prompt=True)
