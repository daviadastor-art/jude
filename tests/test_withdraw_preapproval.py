import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram_bot.handlers import admin, menu


class PreliminaryWithdrawalNoticeTests(unittest.TestCase):
    def make_callback(self, bot, callback_data="preapprove_withdraw_41"):
        return SimpleNamespace(
            data=callback_data,
            from_user=SimpleNamespace(id=12345),
            bot=bot,
            message=SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock()),
            answer=AsyncMock(),
        )

    def test_preliminary_notice_does_not_transfer_or_remove_action_keyboard(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        callback = self.make_callback(bot)
        tx = {
            "id": 41,
            "type": "withdraw_bot",
            "status": "pending",
            "user_telegram_id": "777001",
            "amount": 8000,
            "withdraw_transfer_state": "ready",
        }
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "claim_withdraw_preliminary_notification", return_value={"success": True, "transaction": tx}), \
             patch.object(admin.repo, "reset_withdraw_preliminary_notification") as reset:
            asyncio.run(admin.preapprove_withdraw_callback(callback))

        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], "777001")
        notice = bot.send_message.await_args.kwargs["text"]
        self.assertIn("موافقة مبدئياً", notice)
        self.assertIn("لم يتم تنفيذ التحويل بعد", notice)
        self.assertIn("فور اكتمال عملية السحب", notice)
        callback.message.edit_text.assert_not_awaited()
        callback.message.edit_reply_markup.assert_not_awaited()
        reset.assert_not_called()

    def test_already_notified_request_does_not_send_duplicate_notice(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        callback = self.make_callback(bot)
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "claim_withdraw_preliminary_notification", return_value={"success": False, "reason": "already_notified"}):
            asyncio.run(admin.preapprove_withdraw_callback(callback))
        bot.send_message.assert_not_awaited()
        callback.message.edit_text.assert_not_awaited()

    def test_failed_notice_releases_idempotency_claim_for_retry(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("blocked")))
        callback = self.make_callback(bot)
        tx = {"id": 41, "type": "withdraw_bot", "status": "pending", "user_telegram_id": "777001"}
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "claim_withdraw_preliminary_notification", return_value={"success": True, "transaction": tx}), \
             patch.object(admin.repo, "reset_withdraw_preliminary_notification") as reset:
            asyncio.run(admin.preapprove_withdraw_callback(callback))
        reset.assert_called_once_with(41)
        callback.message.edit_text.assert_not_awaited()

    def test_admin_summary_format_includes_financial_breakdown_and_action_explanations(self):
        text = menu.format_withdraw_admin_message(
            tx_id=41,
            telegram_id=777001,
            username="player",
            entered_syp=8000,
            gateway="sham_syp",
            recipient="account-address",
            gross_label="8,000 SYP",
            commission_label="0 SYP",
            net_label="8,000 SYP",
            user_balance_before=0,
            player_id="796590771",
            ichancy_username="user562764",
            display_name="Asad Player",
            summary={"deposits_count": 5, "deposits_total": 5955, "withdrawals_total": 1000, "paid_withdrawals_count": 1},
            bonus_balance=0,
            request_time="2026-12-08 08:00",
        )
        for expected in ("طلب سحب #41", "المبلغ المخصوم", "المطلوب تحويله", "رصيده المتاح بعد الحجز", "إيداعات مقبولة", "إجمالي السحوبات المدفوعة", "قبول مبدئي", "قيد التجهيز", "ملاحظة", "مراسلة"):
            self.assertIn(expected, text)
        self.assertIn("ليس إجمالي المكافآت التاريخي", text)


if __name__ == "__main__":
    unittest.main()
