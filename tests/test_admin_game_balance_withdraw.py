import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

from telegram_bot.handlers import admin, menu


class FakeStatusMessage:
    async def edit_text(self, *args, **kwargs):
        return None


class FakeTargetMessage:
    async def answer(self, *args, **kwargs):
        return FakeStatusMessage()


class GameBalanceWithdrawPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_uses_live_balance_instead_of_cached_game_balance(self):
        state = Mock()
        state.update_data = AsyncMock()
        state.set_state = AsyncMock()
        users = [
            {"telegram_id": "101", "player_id": "501", "ichancy_username": "alice", "game_balance": 999999},
            {"telegram_id": "102", "player_id": "502", "ichancy_username": "bob", "game_balance": 999999},
        ]
        with patch.object(admin.ichancy_api_client, "get_player_balance", new=AsyncMock(side_effect=[125, 0])) as live_read:
            await admin._scan_game_withdraw_candidates(FakeTargetMessage(), state, users, [], "test")

        live_read.assert_any_await("501")
        live_read.assert_any_await("502")
        update = state.update_data.await_args.kwargs
        self.assertEqual(update["game_withdraw_candidates"], [{
            "telegram_id": "101",
            "player_id": "501",
            "username": "alice",
            "preview_balance": 125,
        }])
        self.assertEqual(update["game_withdraw_zero_count"], 1)
        self.assertEqual(update["game_withdraw_failures"], [])

    async def test_failed_live_read_is_recorded_as_failure_not_zero_balance(self):
        state = Mock()
        state.update_data = AsyncMock()
        state.set_state = AsyncMock()
        users = [{"telegram_id": "101", "player_id": "501", "game_balance": 100000}]
        with patch.object(admin.ichancy_api_client, "get_player_balance", new=AsyncMock(return_value=None)):
            await admin._scan_game_withdraw_candidates(FakeTargetMessage(), state, users, [], "test")

        update = state.update_data.await_args.kwargs
        self.assertEqual(update["game_withdraw_candidates"], [])
        self.assertEqual(update["game_withdraw_zero_count"], 0)
        self.assertIn("تعذرت قراءة الرصيد الحي", update["game_withdraw_failures"][0]["reason"])

    def test_progress_bar_reports_percentage_without_cached_amounts(self):
        rendered = admin._game_withdraw_progress(3, 4, "العملية 3")
        self.assertIn("75%", rendered)
        self.assertIn("3/4", rendered)
        self.assertIn("العملية 3", rendered)


class GameWithdrawSettlementTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_ichancy_withdrawal_never_credits_bot_balance(self):
        user = {"player_id": "501", "telegram_username": "alice"}
        with patch.object(menu.repo, "get_user", return_value=user), \
                patch.object(menu.repo, "create_transaction", return_value=77), \
                patch.object(menu.repo, "update_transaction_status") as update_status, \
                patch.object(menu.repo, "update_transaction_rejection_reason"), \
                patch.object(menu.repo, "settle_game_withdraw_with_active_bonus") as settle, \
                patch.object(menu.ichancy_api_client, "withdraw_from_player", new=AsyncMock(return_value={
                    "success": False, "message": "Player belongs to another agent",
                })), \
                patch.object(menu, "send_game_log_message", new=AsyncMock()):
            result = await menu.withdraw_from_player_game(
                101, Decimal(50), Mock(), player_balance_before=50, audit_balances=False,
            )

        self.assertFalse(result)
        update_status.assert_called_once_with(77, "failed")
        settle.assert_not_called()

    async def test_confirmed_withdrawal_is_settled_before_bot_credit_is_reported(self):
        user = {"player_id": "501", "telegram_username": "alice"}
        settlement = {
            "ok": True, "cash_credited": 50, "bonus_deducted": 0,
            "old_balance": 0, "new_balance": 50,
        }
        with patch.object(menu.repo, "get_user", return_value=user), \
                patch.object(menu.repo, "create_transaction", return_value=78), \
                patch.object(menu.repo, "settle_game_withdraw_with_active_bonus", return_value=settlement) as settle, \
                patch.object(menu.ichancy_api_client, "withdraw_from_player", new=AsyncMock(return_value={"success": True})), \
                patch.object(menu.ichancy_api_client, "get_player_balance", new=AsyncMock()) as balance_read, \
                patch.object(menu.ichancy_api_client, "get_admin_balance", new=AsyncMock()) as agent_read, \
                patch.object(menu, "send_game_log_message", new=AsyncMock()):
            result = await menu.withdraw_from_player_game(
                101, Decimal(50), Mock(), player_balance_before=50, audit_balances=False,
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["cash_credited"], 50)
        settle.assert_called_once_with(101, Decimal(50), tx_id=78)
        balance_read.assert_not_awaited()
        agent_read.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
