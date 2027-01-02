import asyncio
import html

import database.repository as repo
from config.currency import format_new


def _time(value):
    if hasattr(value, "astimezone"):
        return value.astimezone(repo.SYRIA_TZ).strftime("%Y-%m-%d %H:%M")
    return html.escape(str(value or "—"))


def _syp(amount):
    return f"<code>{format_new(int(amount or 0))} ل.س جديدة</code>"


def _external_balances(snapshot):
    if not snapshot or not snapshot.get('ok'):
        return "غير متاح من مزود الدفع"
    balances = snapshot.get('balances') or {snapshot.get('currency', 'SYP'): snapshot.get('balance')}
    values = []
    for currency, amount in sorted(balances.items()):
        if amount is None:
            continue
        try:
            formatted = f"{float(amount):,.2f}"
        except (TypeError, ValueError):
            formatted = html.escape(str(amount))
        values.append(f"<code>{formatted} {html.escape(str(currency))}</code>")
    merchant_balance = snapshot.get('merchant_balance')
    if merchant_balance is not None:
        try:
            merchant_text = f"{float(merchant_balance):,.2f} SYP"
        except (TypeError, ValueError):
            merchant_text = html.escape(str(merchant_balance))
        values.append(f"رصيد التاجر: <code>{merchant_text}</code>")
    return "\n".join(values) or "غير متاح من مزود الدفع"


def _recent_transaction_line(transaction):
    transaction_id = html.escape(str(transaction.get('id') or '—'))
    method = str(transaction.get('payment_method') or transaction.get('type') or '—')
    method_labels = {
        'sham_syp': 'ShamCash SYP', 'sham_usd': 'ShamCash USD',
        'syriatel': 'Syriatel Cash', 'wish_usd': 'Wish Money USD',
        'usdt_trc': 'USDT TRC20', 'usdt_bep': 'USDT BEP20',
    }
    method = html.escape(method_labels.get(method, method))
    status = str(transaction.get('status') or '—')
    status_labels = {
        'approved': 'مقبول', 'pending': 'معلّق', 'rejected': 'مرفوض',
        'completed': 'مكتمل', 'failed': 'فشل',
    }
    status = html.escape(status_labels.get(status, status))
    amount = float(transaction.get('original_amount') or transaction.get('amount') or 0)
    currency = str(transaction.get('original_currency') or '').upper()
    if not currency:
        currency = 'USD' if 'usd' in method.lower() else 'USDT' if 'usdt' in method.lower() else 'ل.س جديدة'
    amount_label = (
        f"{amount:,.2f} {html.escape(currency)}"
        if currency in {'USD', 'USDT'}
        else f"{int(amount):,} {html.escape(currency)}"
    )
    created_at = _time(transaction.get('created_at'))
    return f"• <code>#{transaction_id}</code> — {method} — {status} — <code>{amount_label}</code> — <code>{created_at}</code>"


async def build_deposit_audit_block(
    transaction,
    approval_result,
    user_before=None,
    user_after=None,
    cashier_before=None,
    cashier_after=None,
):
    """Return an HTML audit block for an approved deposit; reporting only, no balance mutation."""
    telegram_id = str(transaction.get('user_telegram_id') or '')
    if user_after is None:
        try:
            user_after = await asyncio.to_thread(repo.get_user, telegram_id)
        except Exception:
            user_after = None
    user_after = user_after or {}
    user_before = user_before or {}
    try:
        stats, history = await asyncio.gather(
            asyncio.to_thread(repo.get_transaction_stats_for_user, telegram_id),
            asyncio.to_thread(repo.get_user_transactions_history, telegram_id, 2),
        )
        stats = stats or {}
        history = history or []
    except Exception:
        stats, history = {}, []

    deposit_added = int(approval_result.get('deposit_added', transaction.get('amount') or 0) or 0)
    bonus_added = int(approval_result.get('bonus_added') or 0)
    balance_after = int(approval_result.get('new_balance', user_after.get('bot_balance') or 0) or 0)
    balance_before = balance_after - deposit_added - bonus_added
    bonus_before = int(user_before.get('bonus_balance') or 0)
    bonus_after = int(approval_result.get('new_bonus_balance', user_after.get('bonus_balance') or 0) or 0)
    game_before = int(user_before.get('game_balance') or 0)
    game_after = int(user_after.get('game_balance') or 0)

    recent_lines = [_recent_transaction_line(item) for item in history[:2]]
    recent_text = "\n".join(recent_lines) if recent_lines else "لا توجد عمليات مسجلة."
    username = html.escape(str(user_after.get('telegram_username') or user_before.get('telegram_username') or 'بدون اسم مستخدم'))
    game_username = html.escape(str(user_after.get('ichancy_username') or user_before.get('ichancy_username') or 'غير مرتبط'))
    player_id = html.escape(str(user_after.get('player_id') or user_before.get('player_id') or 'غير مرتبط'))
    created_at = _time(user_after.get('created_at') or user_before.get('created_at'))
    vip_tier = html.escape(str(user_after.get('vip_tier') if user_after.get('vip_tier') is not None else user_before.get('vip_tier', '—')))
    gateway = str(transaction.get('payment_method') or '—')
    cashier_before_text = _external_balances(cashier_before)
    cashier_after_text = _external_balances(cashier_after)
    if cashier_before is None and cashier_after is None and gateway not in {'sham_syp', 'sham_usd'}:
        cashier_before_text = cashier_after_text = "غير متاح لهذه البوابة"

    return (
        "\n━━━━━━━━━━━━━━━\n👤 <b>ملف اللاعب</b>\n"
        f"• اسم تيليغرام: <code>{username}</code>\n"
        f"• Player ID: <code>{player_id}</code>\n"
        f"• اسم حساب اللعبة: <code>{game_username}</code>\n"
        f"• تاريخ إنشاء الحساب: <code>{created_at}</code>\n• مستوى VIP: <code>{vip_tier}</code>\n"
        "━━━━━━━━━━━━━━━\n💰 <b>تفاصيل الإضافة والأرصدة</b>\n"
        f"• قيمة الإيداع المضافة: {_syp(deposit_added)}\n"
        f"• قيمة البونص الفعلية: {_syp(bonus_added)}\n"
        f"• إجمالي ما أضيف لرصيد البوت: {_syp(deposit_added + bonus_added)}\n"
        f"• محفظة البوت النقدية قبل: {_syp(balance_before)}\n"
        f"• محفظة البوت النقدية بعد: {_syp(balance_after)}\n"
        f"• محفظة المكافآت قبل / بعد: {_syp(bonus_before)} ← {_syp(bonus_after)}\n"
        f"• رصيد اللعبة قبل / بعد: {_syp(game_before)} ← {_syp(game_after)}\n"
        "━━━━━━━━━━━━━━━\n🏦 <b>رصيد الكاشير لدى مزود الدفع</b>\n"
        f"• قبل الاعتماد: {cashier_before_text}\n"
        f"• بعد الاعتماد: {cashier_after_text}\n"
        "━━━━━━━━━━━━━━━\n📊 <b>سجل اللاعب</b>\n"
        f"• إجمالي العمليات: <code>{int(stats.get('total') or 0)}</code>\n"
        f"• مقبولة: <code>{int(stats.get('approved') or 0)}</code>\n• معلّقة: <code>{int(stats.get('pending') or 0)}</code>\n• مرفوضة: <code>{int(stats.get('rejected') or 0)}</code>\n"
        f"• آخر عمليتين:\n{recent_text}"
    )
