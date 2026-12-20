import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram_bot.handlers import admin


class IndividualIchancyAccountDeleteTests(unittest.IsolatedAsyncioTestCase):
    def _callback(self, data):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=123456),
            message=SimpleNamespace(),
            answer=AsyncMock(),
        )

    def _buttons(self, markup):
        return [button for row in markup.inline_keyboard for button in row]

    def _user(self, **overrides):
        user = {
            "telegram_id": "42",
            "telegram_username": "player42",
            "ichancy_username": "game42",
            "ichancy_password": "secret",
            "ichancy_email": "player42@example.test",
            "player_id": "9001",
            "is_banned": False,
            "bot_balance": 900,
            "game_balance": 1200,
            "terms_accepted": True,
        }
        user.update(overrides)
        return user

    def test_profile_has_delete_button_only_when_account_is_linked(self):
        linked_buttons = self._buttons(admin._admin_user_keyboard(self._user()))
        delete_button = next(button for button in linked_buttons if button.text == "🗑️ حذف حساب iChancy")
        self.assertEqual(delete_button.callback_data, "admuser_ichancy_delete_preview_42")

        unlinked_buttons = self._buttons(admin._admin_user_keyboard(self._user(
            ichancy_username=None, ichancy_password=None, ichancy_email=None, player_id=None,
        )))
        self.assertFalse(any(button.text == "🗑️ حذف حساب iChancy" for button in unlinked_buttons))

    async def test_preview_shows_individual_scope_and_confirmation(self):
        callback = self._callback("admuser_ichancy_delete_preview_42")
        user = self._user()
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "get_user", return_value=user), \
             patch.object(admin, "safe_edit_text", new=AsyncMock()) as edit, \
             patch.object(admin, "safe_answer_callback", new=AsyncMock()):
            await admin.admin_user_ichancy_delete_preview(callback)

        text = edit.await_args.args[1]
        buttons = self._buttons(edit.await_args.kwargs["reply_markup"])
        callbacks = [button.callback_data for button in buttons]
        self.assertIn("42", text)
        self.assertIn("لهذا المستخدم فقط", text)
        self.assertIn("لن يُحذف الحساب الخارجي", text)
        self.assertIn("admuser_ichancy_delete_confirm_42", callbacks)
        self.assertIn("admuser_view_42", callbacks)

    async def test_confirm_clears_only_target_and_refreshes_balances(self):
        callback = self._callback("admuser_ichancy_delete_confirm_42")
        before = self._user()
        after = self._user(
            ichancy_username=None, ichancy_password=None, ichancy_email=None,
            player_id=None, ichancy_created_at=None,
        )
        safe_edit = AsyncMock()
        with patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)), \
             patch.object(admin.repo, "get_user", side_effect=[before, after]), \
             patch.object(admin.repo, "clear_ichancy_account_user_ids", return_value=1) as clear_one, \
             patch.object(admin, "safe_edit_text", new=safe_edit), \
             patch.object(admin, "safe_answer_callback", new=AsyncMock()):
            await admin.admin_user_ichancy_delete_confirm(callback)

        clear_one.assert_called_once_with(["42"])
        final_text = safe_edit.await_args.args[1]
        self.assertIn("900 SYP", final_text)
        self.assertIn("1,200 ل.س جديدة", final_text)
        self.assertIn("غير مرتبط", final_text)
        self.assertFalse(any(
            button.text == "🗑️ حذف حساب iChancy"
            for button in self._buttons(safe_edit.await_args.kwargs["reply_markup"])
        ))


if __name__ == "__main__":
    unittest.main()
