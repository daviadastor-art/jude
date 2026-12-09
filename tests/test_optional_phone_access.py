import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Message

from telegram_bot.middlewares import terms_check
from telegram_bot.handlers import start


class OptionalPhoneAccessTests(unittest.IsolatedAsyncioTestCase):
    def make_message(self, *, text="hello", user_id=98273451):
        message = Message.model_validate({
            "message_id": 7,
            "date": "2025-01-01T00:00:00+00:00",
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test", "username": "phone_optional_test"},
            "text": text,
        })
        return message

    async def test_middleware_passes_user_without_phone_after_requirements(self):
        message = self.make_message(text="hello")
        event_user = message.from_user
        record = {"telegram_id": str(event_user.id), "is_banned": False, "terms_accepted": True, "phone_number": None}
        reached = AsyncMock(return_value="reached")
        data = {"event_from_user": event_user}

        with patch.object(Message, "answer", new=AsyncMock()), \
             patch.object(terms_check.repo, "get_user", return_value=record), \
             patch.object(terms_check.settings, "FORCE_SUBSCRIPTION_CHAT_ID", ""), \
             patch.object(terms_check, "is_captcha_solved", return_value=True):
            result = await terms_check.TermsCheckMiddleware()(reached, message, data)

        self.assertEqual(result, "reached")
        reached.assert_awaited_once_with(message, data)
        self.assertIsNone(record["phone_number"])

    async def test_start_does_not_send_contact_request_keyboard(self):
        message = self.make_message(text="/start", user_id=98273452)
        bot = SimpleNamespace(set_message_reaction=AsyncMock())
        state = SimpleNamespace(clear=AsyncMock())
        command = SimpleNamespace(args=None)
        user = {"telegram_id": "98273452", "is_banned": False, "terms_accepted": True, "phone_number": None}

        with patch.object(Message, "bot", new_callable=lambda: property(lambda _self: bot)), \
             patch.object(Message, "answer", new=AsyncMock()) as answer, \
             patch.object(start, "is_admin_user", return_value=False), \
             patch.object(start, "show_main_menu", new=AsyncMock()) as show_menu:
            await start.cmd_start(message, state, command, terms_user=user)

        self.assertEqual(answer.await_count, 0)
        show_menu.assert_awaited_once()
        for call in answer.await_args_list:
            self.assertNotIn("request_contact", repr(call.kwargs.get("reply_markup")))


if __name__ == "__main__":
    unittest.main()
