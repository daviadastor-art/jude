import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.dispatcher.event.bases import UNHANDLED
from telegram_bot.handlers import chat_replies as chat


def incoming(text):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=12), message_id=55,
                           chat=SimpleNamespace(id=12, type="private"), answer=AsyncMock(),
                           bot=SimpleNamespace(set_message_reaction=AsyncMock()))


class AutoReplies(unittest.IsolatedAsyncioTestCase):
    def test_topics(self):
        for text, expected in [
            ("شحن حسابي بالبوت", "deposit_bot"), ("سحب USDT", "withdraw_bot"),
            ("مرحباً", "greet"), ("السلام عليكم", "greet"), ("يسلمو", "thanks"),
            ("بدي اشحن", "deposit"), ("شو طريقة السحب؟", "withdraw"),
            ("شلون بشحن عالمنصة", "deposit_game"), ("سحب من ايشانسي", "withdraw_game"),
            ("شو صار بطلب السحب المعلق", "history"), ("يا ادمن بدي مساعدة", "support"),
            ("كم رصيدي بالبوت", "balance"), ("الاحالات", "referrals"),
            ("بدي اهدي رصيد", "gift_send"), ("معي كوبون", "gift_redeem"),
            ("نسيت كلمة السر", "password"), ("بدي لفات", "wheel"),
            ("بدي اشحن سيريتل", "deposit_syriatel"), ("شحن شام كاش", "deposit_sham"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(chat.topic_for(text), expected)

    async def test_private_idle_only(self):
        for text, flow, kind in [("500", "BotStates:entering_game_deposit_amount", "private"),
                                 ("شحن", "AdminStates:broadcast_message", "private"),
                                 ("شكرا", None, "group"), ("/admin", None, "private")]:
            msg = incoming(text)
            msg.chat.type = kind
            result = await chat.router.message.trigger(msg, state=AsyncMock(), raw_state=flow)
            self.assertIs(result, UNHANDLED)
            msg.answer.assert_not_awaited()
            msg.bot.set_message_reaction.assert_not_awaited()

    async def test_buttons_and_reactions(self):
        for text, expected in [("شحن", ["deposit_bot", "deposit_game_acc"]),
                               ("سحب", ["withdraw_bot", "withdraw_game_acc"])]:
            msg = incoming(text)
            msg.bot.set_message_reaction.side_effect = RuntimeError("disabled")
            await chat.router.message.trigger(msg, state=AsyncMock(), raw_state=None)
            msg.bot.set_message_reaction.assert_awaited_once()
            msg.answer.assert_awaited_once()
            buttons = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0]
            self.assertEqual([b.callback_data for b in buttons], expected)

    async def test_live_balances(self):
        msg = incoming("قديش معي")
        with patch.object(chat.repo, "get_user", return_value={"bot_balance": 1200, "player_id": 77}) as user, \
             patch("ichancy_api.client.ichancy_api_client.get_player_balance", AsyncMock(return_value=2400)) as live:
            await chat.respond(msg, AsyncMock())
            user.assert_called_once_with("12")
            live.assert_awaited_once_with(77)
        self.assertIn("1,200", msg.answer.await_args.args[0])
        self.assertIn("2,400", msg.answer.await_args.args[0])

    async def test_unknown_sensitive_and_media(self):
        with patch.object(chat.ai_assistant, "GROQ_API_KEY", "test"), \
             patch.object(chat.start, "_deliver_ai_answer", AsyncMock()) as ai:
            for text in ("1234", "MEGA-ABC123", "JUDE-BONUS-XYZ", None, "👍"):
                msg = incoming(text)
                await chat.router.message.trigger(msg, state=AsyncMock(), raw_state=None)
                msg.answer.assert_awaited_once()
                msg.bot.set_message_reaction.assert_awaited_once()
            ai.assert_not_awaited()
            await chat.respond(incoming("شو بتنصحني اعمل اذا علقت الصفحة؟"), AsyncMock())
            ai.assert_awaited_once()

    async def test_minimum_and_missing_key(self):
        with patch.object(chat.repo, "get_bot_settings", return_value={"min_deposit_syp": 550}):
            msg = incoming("شو اقل مبلغ شحن")
            await chat.respond(msg, AsyncMock())
            self.assertIn("550", msg.answer.await_args.args[0])
        with patch.object(chat.ai_assistant, "GROQ_API_KEY", ""):
            msg = incoming("سؤال غريب")
            await chat.respond(msg, AsyncMock())
            msg.answer.assert_awaited_once()
