import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from telegram_bot.handlers import menu


class AutoShamCashAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_shamcash_has_one_destination(self):
        from telegram_bot.handlers import admin
        bot = AsyncMock()
        with patch.object(menu, "get_shamcash_auto_config", return_value=("off", "-123")), \
             patch.object(admin, "send_log_message", new=AsyncMock()) as misc:
            for method in ("sham_syp", "sham_usd"):
                tx = {"payment_method":method}
                await admin.send_deposit_result(bot, tx, -123, "done")
                bot.send_message.assert_not_awaited()
                await admin.send_deposit_result(bot, tx, None, "done")
                bot.send_message.assert_awaited_once_with(chat_id="-123", text="done", parse_mode="HTML")
                bot.reset_mock()
            misc.assert_not_awaited()

    async def test_auto_syriatel_approval_sends_full_audit_to_channel(self):
        before_user = {
            "telegram_username": "syriatel_player",
            "player_id": "P-702",
            "ichancy_username": "game_702",
            "bot_balance": 2000,
            "bonus_balance": 0,
            "game_balance": 125,
        }
        after_user = {**before_user, "bot_balance": 3100}
        tx = {
            "id": 702,
            "user_telegram_id": "8540063668",
            "status": "pending",
            "amount": 1000,
            "payment_method": "syriatel",
            "payment_destination": "cashier-number",
        }
        bot = type("Bot", (), {"send_message": AsyncMock()})()
        channel_report = AsyncMock()
        provider_snapshots = [
            {"ok": True, "currency": "SYP", "balance": Decimal("25000")},
            {"ok": True, "currency": "SYP", "balance": Decimal("25000")},
        ]
        with (
            patch.object(menu.repo, "get_transaction_by_id", return_value=tx),
            patch.object(menu.repo, "is_external_ref_used", return_value=False),
            patch.object(menu.repo, "set_transaction_external_ref"),
            patch.object(menu.repo, "calculate_best_deposit_bonus", return_value={"bonus_amount": 100, "rule": {"title": "مكافأة إيداع"}}),
            patch.object(menu.repo, "get_vip_settings", return_value={"vip_enabled": False, "tiers": []}),
            patch.object(menu.repo, "approve_deposit_atomic", return_value={
                "ok": True, "already_approved": False, "deposit_added": 1000,
                "bonus_added": 100, "new_balance": 3100, "new_bonus_balance": 0,
            }),
            patch.object(menu.repo, "are_referrals_enabled", return_value=False),
            patch.object(menu.repo, "get_user", side_effect=[before_user, after_user]),
            patch.object(menu.repo, "get_transaction_stats_for_user", return_value={"total": 7, "approved": 5, "pending": 1, "rejected": 1}),
            patch.object(menu.repo, "get_user_transactions_history", return_value=[
                {"id": 702, "payment_method": "syriatel", "status": "approved", "amount": 1000, "created_at": "2026-12-09 07:00"},
                {"id": 690, "payment_method": "sham_syp", "status": "approved", "amount": 500, "created_at": "2026-12-08 07:00"},
            ]),
            patch.object(menu, "get_syriatel_cash_balance", new=AsyncMock(side_effect=provider_snapshots)),
            patch.object(menu, "send_log_message", new=AsyncMock()) as log_message,
            patch.object(menu, "send_syriatel_auto_message", new=channel_report),
        ):
            result = await menu.auto_approve_cash_deposit(
                bot, 702, external_ref="600624451876", provider_label="Syriatel Cash", reviewer="auto_syriatel"
            )

        self.assertTrue(result["ok"])
        report = log_message.await_args.args[1]
        self.assertEqual(channel_report.await_args.args[1], report)
        for expected in (
            "ملف اللاعب", "P-702", "تفاصيل الإضافة والأرصدة", "رصيد الكاشير لدى مزود الدفع",
            "قبل الاعتماد", "بعد الاعتماد", "إجمالي العمليات", "آخر عمليتين", "#690",
        ):
            self.assertIn(expected, report)

    async def test_auto_approval_log_contains_wallets_player_stats_and_latest_transactions(self):
        before_user = {
            "telegram_username": "player_test",
            "player_id": "P-123",
            "ichancy_username": "game_user",
            "bot_balance": 10000,
            "bonus_balance": 5,
            "game_balance": 600,
        }
        after_user = {
            **before_user,
            "bot_balance": 13850,
            "bonus_balance": 5,
            "game_balance": 600,
        }
        tx = {
            "id": 693,
            "user_telegram_id": "7742759287",
            "status": "pending",
            "amount": 3500,
            "payment_method": "sham_syp",
            "payment_destination": "cashier-address",
        }
        bot = type("Bot", (), {"send_message": AsyncMock()})()
        provider_snapshots = [
            {"ok": True, "currency": "SYP", "balance": Decimal("10000"), "balances": {"SYP": Decimal("10000"), "USD": Decimal("50")}},
            {"ok": True, "currency": "SYP", "balance": Decimal("10000"), "balances": {"SYP": Decimal("10000"), "USD": Decimal("50")}},
        ]
        history = [
            {"id": 693, "payment_method": "sham_syp", "status": "approved", "amount": 3500, "created_at": "2026-12-08 20:30"},
            {"id": 680, "payment_method": "syriatel", "status": "approved", "amount": 2000, "created_at": "2026-12-07 18:10"},
        ]
        balance_reader = AsyncMock(side_effect=provider_snapshots)
        with (
            patch.object(menu.repo, "get_transaction_by_id", return_value=tx),
            patch.object(menu.repo, "is_external_ref_used", return_value=False),
            patch.object(menu.repo, "set_transaction_external_ref"),
            patch.object(menu.repo, "calculate_best_deposit_bonus", return_value={"bonus_amount": 350, "rule": {"title": "عرض ترحيبي"}}),
            patch.object(menu.repo, "get_vip_settings", return_value={"vip_enabled": False, "tiers": []}),
            patch.object(menu.repo, "approve_deposit_atomic", return_value={
                "ok": True, "already_approved": False, "deposit_added": 3500,
                "bonus_added": 350, "new_balance": 13850, "new_bonus_balance": 5,
            }),
            patch.object(menu.repo, "are_referrals_enabled", return_value=False),
            patch.object(menu.repo, "get_user", side_effect=[before_user, after_user]),
            patch.object(menu.repo, "get_transaction_stats_for_user", return_value={"total": 12, "approved": 8, "pending": 2, "rejected": 2}),
            patch.object(menu.repo, "get_user_transactions_history", return_value=history),
            patch.object(menu, "get_shamcash_balance", new=balance_reader),
            patch.object(menu, "send_log_message", new=AsyncMock()) as log_message,
            patch.object(menu, "send_shamcash_auto_message", new=AsyncMock()) as channel_message,
        ):
            result = await menu.auto_approve_cash_deposit(
                bot, 693, external_ref="657182393", provider_label="ShamCash", reviewer="auto_shamcash"
            )

        self.assertTrue(result["ok"])
        log_message.assert_not_awaited()
        channel_message.assert_awaited_once()
        report = channel_message.await_args.args[1]
        self.assertIn("<tg-emoji", report)
        self.assertIn("رصيد الكاشير لدى مزود الدفع", report)
        self.assertIn("قبل الاعتماد", report)
        self.assertIn("بعد الاعتماد", report)
        self.assertIn("10,000.00 SYP", report)
        self.assertIn("50.00 USD", report)
        self.assertIn("إجمالي ما أضيف لرصيد البوت", report)
        self.assertIn("3,500 ل.س جديدة", report)
        self.assertIn("3,850 ل.س جديدة", report)
        self.assertIn("محفظة البوت النقدية قبل", report)
        self.assertIn("محفظة البوت النقدية بعد", report)
        self.assertIn("P-123", report)
        self.assertIn("إجمالي العمليات", report)
        self.assertIn("12", report)
        self.assertIn("#693", report)
        self.assertIn("#680", report)
        self.assertEqual(balance_reader.await_count, 2)


if __name__ == "__main__":
    unittest.main()
