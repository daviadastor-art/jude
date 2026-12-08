import unittest
from unittest.mock import AsyncMock, patch

from telegram_bot import main


class CashierAlertRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_low_cashier_balance_alert_is_sent_only_to_operations_group(self):
        bot = AsyncMock()
        with patch.object(
            main.repo,
            "get_bot_settings",
            return_value={"agent_balance": 0, "agent_balance_alert_threshold": 10},
        ), patch.object(main.repo, "get_payment_address", return_value=""), patch.object(
            main, "get_shamcash_balance", AsyncMock(return_value={"ok": False, "reason": "not_configured"})
        ), patch.object(
            main, "get_syriatel_cash_balance", AsyncMock(return_value={"ok": False, "reason": "not_configured"})
        ), patch.object(main.settings, "GAME_LOG_GROUP_ID", "-100-test-group"), patch.object(
            main.settings, "ADMIN_IDS", "111,222", create=True
        ):
            await main.check_agent_balance_and_alert(bot)

        bot.send_message.assert_awaited_once()
        kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], "-100-test-group")
        self.assertIn("رصيد منخفض عند الكاشير", kwargs["text"])
        self.assertIn("رصيد وكيل iChancy: 0", kwargs["text"])
        self.assertIn("Texas: غير متاح", kwargs["text"])

    async def test_api_provider_balance_alerts_use_configured_thresholds(self):
        bot = AsyncMock()
        sham_balance = AsyncMock(return_value={"ok": True, "balance": 100})
        syriatel_balance = AsyncMock(return_value={"ok": True, "balance": 8.5})
        with patch.object(
            main.repo,
            "get_bot_settings",
            return_value={
                "agent_balance": 50000,
                "agent_balance_alert_threshold": 10000,
                "shamcash_balance_alert_threshold": 5000,
                "syriatel_balance_alert_threshold": 5000,
            },
        ), patch.object(main.repo, "get_payment_address", side_effect=["sham-address", "0930000001"]), patch.object(
            main, "get_shamcash_balance", sham_balance
        ), patch.object(main, "get_syriatel_cash_balance", syriatel_balance), patch.object(
            main.settings, "GAME_LOG_GROUP_ID", "-100-test-group"
        ):
            await main.check_agent_balance_and_alert(bot)

        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("رصيد شام كاش: 100 (الحد الأدنى 5,000)", text)
        self.assertIn("رصيد سيريتيل كاش: 8.50 (الحد الأدنى 5,000)", text)
        self.assertNotIn("رصيد وكيل iChancy", text.split("💼")[0])
        self.assertEqual(sham_balance.await_args.kwargs["currency"], "SYP")

    async def test_unavailable_provider_balances_do_not_trigger_false_warning(self):
        bot = AsyncMock()
        with patch.object(
            main.repo,
            "get_bot_settings",
            return_value={
                "agent_balance": 50000,
                "agent_balance_alert_threshold": 10000,
                "shamcash_balance_alert_threshold": 5000,
                "syriatel_balance_alert_threshold": 5000,
            },
        ), patch.object(main.repo, "get_payment_address", return_value=""), patch.object(
            main, "get_shamcash_balance", AsyncMock(return_value={"ok": False, "reason": "network_error"})
        ), patch.object(
            main, "get_syriatel_cash_balance", AsyncMock(return_value={"ok": False, "reason": "network_error"})
        ), patch.object(main.settings, "GAME_LOG_GROUP_ID", "-100-test-group"):
            sent = await main.check_agent_balance_and_alert(bot)

        self.assertFalse(sent)
        bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
