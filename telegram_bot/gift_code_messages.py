"""Copy-ready Telegram messages and redemption alerts for admin gift codes."""
from __future__ import annotations

import html

MAX_TELEGRAM_MESSAGE_CHARS = 3800


def _safe_text(value):
    return html.escape(str(value if value is not None else "—"), quote=False)


def format_single_code_announcement(code, amount, gift_type="bonus"):
    amount = int(amount)
    if gift_type == "cash":
        reward_line = f"💰 الكود يضيف <b>{amount:,} ل.س جديدة</b> مجاناً إلى رصيدك النقدي في البوت."
        wallet_line = "ℹ️ تضاف الهدية إلى رصيد البوت النقدي القابل للسحب."
    else:
        reward_line = f"💰 الكود يضيف <b>{amount:,} ل.س جديدة</b> مجاناً إلى رصيد مكافآت اللعب."
        wallet_line = "ℹ️ الهدية مخصصة للعب ولا تُضاف إلى رصيد السحب النقدي."
    return (
        "🎁✨ هدية مجانية وصلت! ✨🎁\n"
        "━━━━━━━━━━━━━━━\n"
        f"{reward_line}\n"
        "🎟️ كود واحد — صالح لأول مستفيد فقط.\n"
        "━━━━━━━━━━━━━━━\n"
        "👇 اضغط على الكود لنسخه:\n\n"
        f"<code>{_safe_text(code)}</code>\n\n"
        "━━━━━━━━━━━━━━━\n"
        "📲 <b>كيف تستلم هديتك؟</b>\n"
        "1️⃣ افتح البوت.\n"
        "2️⃣ من القائمة الرئيسية اختر <b>🎟️ كود هدية</b>.\n"
        "3️⃣ أرسل الكود الذي نسخته.\n"
        "4️⃣ تظهر لك نتيجة الاسترداد فوراً ✅\n"
        f"{wallet_line}\n"
        "⏰ العرض متاح حتى يسترد شخص واحد الكود.\n"
        "⚡ الكود يُستخدم مرة واحدة فقط — الأسرع يحصل عليه! 🍀"
    )


def format_game_code_batch_announcements(codes, amount, uses_per_code):
    codes = [str(code) for code in codes]
    if not codes:
        return []
    amount = int(amount)
    uses_per_code = int(uses_per_code)
    total_codes = len(codes)
    capacity_line = (
        "🎟️ كل كود لشخص واحد فقط!"
        if uses_per_code == 1
        else f"🎟️ كل كود صالح حتى <b>{uses_per_code:,} مستفيدين</b>؛ وكل استخدام يضيف المبلغ الموضّح."
    )
    footer = (
        "━━━━━━━━━━━━━━━\n"
        "📲 <b>كيف تستلم هديتك؟</b>\n"
        "1️⃣ افتح البوت.\n"
        "2️⃣ من القائمة الرئيسية اختر <b>🎟️ كود هدية</b>.\n"
        "3️⃣ أرسل الكود الذي نسخته.\n"
        "4️⃣ يُضاف المبلغ فوراً إلى رصيد البوت العادي القابل للسحب ✅\n"
        "ℹ️ يمكن استخدام الرصيد مثل أي رصيد عادي في البوت.\n"
        "⏰ العرض مستمر حتى تنفد مرات الاستخدام المتاحة.\n"
        "⚠️ يُسمح لكل حساب تيليغرام باسترداد كود إداري واحد فقط خلال كل 24 ساعة.\n"
        "⚡ بادر قبل نفاد الأكواد — بالتوفيق للجميع! 🍀"
    )
    base_header = (
        "🎁✨ هدايا رصيد البوت المجانية وصلت! ✨🎁\n"
        "━━━━━━━━━━━━━━━\n"
        f"💰 كل استخدام ناجح يضيف <b>{amount:,} ل.س جديدة</b> مجاناً إلى رصيد البوت العادي القابل للسحب 🔥\n"
        f"🎟️ الدفعة تضم <b>{total_codes:,} أكواد</b> — {capacity_line}\n"
        "━━━━━━━━━━━━━━━\n"
        "👇 اضغط على أي كود لنسخه:\n"
    )
    continuation_header = (
        "🎁✨ تابع أكواد هدايا رصيد البوت ✨🎁\n"
        "━━━━━━━━━━━━━━━\n"
        f"💰 قيمة كل استخدام: <b>{amount:,} ل.س جديدة</b> • إجمالي الدفعة: <b>{total_codes:,} أكواد</b>\n"
        f"{capacity_line}\n"
        "👇 اضغط على أي كود لنسخه:\n"
    )

    # Reserve room for a repeated header and the complete instructions in each part.
    reserved = max(len(base_header), len(continuation_header)) + len(footer) + 80
    codes_budget = max(250, MAX_TELEGRAM_MESSAGE_CHARS - reserved)
    pages = []
    page_lines = []
    page_length = 0
    for index, code in enumerate(codes, start=1):
        line = f"{index}. <code>{_safe_text(code)}</code>"
        addition_length = len(line) + (1 if page_lines else 0)
        if page_lines and page_length + addition_length > codes_budget:
            pages.append(page_lines)
            page_lines = []
            page_length = 0
        page_lines.append(line)
        page_length += len(line) + (1 if len(page_lines) > 1 else 0)
    if page_lines:
        pages.append(page_lines)

    messages = []
    for page_index, lines in enumerate(pages):
        header = base_header if page_index == 0 else continuation_header
        if len(pages) > 1:
            header += f"📄 الجزء <b>{page_index + 1}/{len(pages)}</b>\n"
        body = header + "\n".join(lines) + "\n\n" + footer
        # The safety reserve above should keep every part under Telegram's limit.
        if len(body) > MAX_TELEGRAM_MESSAGE_CHARS:
            raise ValueError("Generated announcement exceeds Telegram message limit")
        messages.append(body)
    return messages


def format_code_redemption_alert(
    *, code, player_name, player_username, player_id, game_username,
    amount, reward_label, issuer, total_uses, remaining_uses, redeemed_at,
):
    total_uses = max(1, int(total_uses or 1))
    remaining_uses = max(0, min(int(remaining_uses or 0), total_uses))
    remaining_line = (
        f"🔄 <b>الاستخدامات المتبقية:</b> <code>{remaining_uses:,} من {total_uses:,}</code>"
        if remaining_uses
        else f"🔒 <b>حالة الكود:</b> اكتملت الاستخدامات (<code>{total_uses:,}/{total_uses:,}</code>) ولم يعد متاحاً."
    )
    username = str(player_username or "").strip()
    username_line = f"@{_safe_text(username)}" if username else "بدون اسم مستخدم"
    game_line = f"\n🎮 <b>حساب اللعبة:</b> <code>{_safe_text(game_username)}</code>" if game_username else ""
    return (
        "🎟️ <b>تم استخدام كود هدية بنجاح</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>اللاعب:</b> {_safe_text(player_name)} ({username_line})\n"
        f"🆔 <b>معرّف تيليغرام:</b> <code>{_safe_text(player_id)}</code>{game_line}\n"
        f"🏷️ <b>نوع الرصيد:</b> {_safe_text(reward_label)}\n"
        f"🎟️ <b>الكود المستخدم:</b> <code>{_safe_text(code)}</code>\n"
        f"💰 <b>المبلغ المضاف:</b> <code>{int(amount or 0):,} ل.س جديدة</code>\n"
        f"✨ <b>المُصدر:</b> <code>{_safe_text(issuer)}</code>\n"
        f"{remaining_line}\n"
        f"⏰ <b>وقت الاسترداد:</b> <code>{_safe_text(redeemed_at)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━"
    )
