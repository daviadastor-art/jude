import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import database.repository as repo
from telegram_bot.handlers import admin


class IchancyAccountRepositoryTests(unittest.TestCase):
    def test_get_account_user_ids_includes_any_stored_identity_field(self):
        with patch.object(repo.DatabaseManager, "execute_query", return_value=[("100",), (200,)]) as execute:
            self.assertEqual(repo.get_ichancy_account_user_ids(), ["100", "200"])
        query = execute.call_args.args[0]
        self.assertIn("ichancy_username", query)
        self.assertIn("ichancy_password", query)
        self.assertIn("ichancy_email", query)
        self.assertIn("player_id", query)

    def test_clear_batch_only_removes_local_ichancy_fields(self):
        with patch.object(repo.DatabaseManager, "execute_query", return_value=[("100",), ("200",)]) as execute:
            self.assertEqual(repo.clear_ichancy_account_user_ids([100, "200"]), 2)
        query, params = execute.call_args.args
        for field in ("ichancy_username", "ichancy_password", "ichancy_email", "player_id", "ichancy_created_at"):
            self.assertIn(f"{field} = NULL", query)
        self.assertNotIn("game_balance =", query)
        self.assertNotIn("bot_balance =", query)
        self.assertEqual(params, (["100", "200"],))

    def test_clear_empty_batch_does_not_touch_database(self):
        with patch.object(repo.DatabaseManager, "execute_query") as execute:
            self.assertEqual(repo.clear_ichancy_account_user_ids([]), 0)
        execute.assert_not_called()


class IchancyAccountAdminTests(unittest.IsolatedAsyncioTestCase):
    def _callback(self, data):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=123456),
            message=SimpleNamespace(),
            answer=AsyncMock(),
        )

    async def test_preview_shows_current_count_and_explicit_confirmation(self):
        callback = self._callback("adm_ichancy_accounts_delete")
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "get_ichancy_account_user_ids", return_value=["1", "2", "3"]), \
             patch.object(admin, "safe_edit_text", new=AsyncMock()) as edit, \
             patch.object(admin, "safe_answer_callback", new=AsyncMock()):
            await admin.adm_ichancy_accounts_delete_preview(callback)

        text = edit.await_args.args[1]
        keyboard = edit.await_args.kwargs["reply_markup"].inline_keyboard
        callbacks = [button.callback_data for row in keyboard for button in row]
        self.assertIn("3", text)
        self.assertIn("adm_ichancy_accounts_delete_confirm", callbacks)

    async def test_confirmation_clears_in_batches_and_reports_progress(self):
        callback = self._callback("adm_ichancy_accounts_delete_confirm")
        user_ids = [str(value) for value in range(120)]
        safe_edit = AsyncMock()
        clear_batch = Mock(side_effect=lambda batch: len(batch))
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "get_ichancy_account_user_ids", return_value=user_ids), \
             patch.object(admin.repo, "clear_ichancy_account_user_ids", new=clear_batch), \
             patch.object(admin, "safe_edit_text", new=safe_edit), \
             patch.object(admin, "safe_answer_callback", new=AsyncMock()):
            await admin.adm_ichancy_accounts_delete_confirm(callback)

        self.assertEqual(clear_batch.call_count, 3)
        self.assertEqual([len(call.args[0]) for call in clear_batch.call_args_list], [50, 50, 20])
        texts = [call.args[1] for call in safe_edit.await_args_list]
        self.assertTrue(any("41%" in text for text in texts))
        self.assertTrue(any("83%" in text for text in texts))
        self.assertIn("120", texts[-1])
        self.assertIn("يمكن للمستخدمين بدء إنشاء حسابات جديدة", texts[-1])

    async def test_unauthorized_preview_never_queries_accounts(self):
        callback = self._callback("adm_ichancy_accounts_delete")
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=False)), \
             patch.object(admin.repo, "get_ichancy_account_user_ids") as get_ids:
            await admin.adm_ichancy_accounts_delete_preview(callback)
        get_ids.assert_not_called()


if __name__ == "__main__":
    unittest.main()
