import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from database import repository as repo
from telegram_bot.deposit_notice import deposit_notice, mark_deposit_prompt
from telegram_bot.handlers import admin, menu, start
from telegram_bot.keyboards.inline import get_main_menu_keyboard, get_deposit_followup_keyboard


class JudeFlows(unittest.IsolatedAsyncioTestCase):
    def test_keyboard_and_shortcuts(self):
        with patch.object(repo, "get_button_link", return_value="https://example.com"):
            rows = get_main_menu_keyboard().inline_keyboard
        self.assertEqual([len(row) for row in rows], [1, 2, 2, 1, 2, 2, 2, 1, 2])
        self.assertEqual(rows[0][0].text, "مساعد Jude")
        self.assertEqual(rows[7][0].url, "https://t.me/juderobert")
        self.assertEqual(rows[4][0].text, "JudeSpin")
        self.assertEqual(rows[4][1].callback_data, "jcb_me")
        self.assertEqual([b.style for b in rows[1]], ["danger", "success"])
        follow = get_deposit_followup_keyboard().inline_keyboard
        self.assertEqual([r[0].style for r in follow], ["success", "danger"])
        for row in rows + follow:
            for button in row:
                self.assertTrue(button.icon_custom_emoji_id, button.text)
        for text, action in [("شحن", "deposit_bot"), ("سحب", "withdraw_bot"),
                             ("شحن ايشانسي", "deposit_game_acc"), ("كود", "gift_redeem")]:
            self.assertEqual(start.get_ai_action_keyboard(text).inline_keyboard[0][0].callback_data, action)

    def test_withdrawal_review(self):
        summary = dict(deposits_count=3, deposits_total=6000, game_count=4,
                       game_total=5500, codes_count=12, codes_total=7200)
        text = menu.format_withdraw_admin_message(
            1, "22", "test", 500, "syriatel", "098", "500", "0", "500", 200,
            summary=summary)
        for value in ("6,000", "5,500", "7,200", "الأكواد المستردة:</b> 12", "شحنات iChancy:</b> 4"):
            self.assertIn(value, text)

    def test_gifts(self):
        with patch.object(repo, "DatabaseManager") as db:
            self.assertFalse(repo.create_gift(1, 499, "X")[0])
            db.get_connection.assert_not_called()
            conn = db.get_connection.return_value
            cur = conn.cursor.return_value
            cur.fetchone.side_effect = [(900,), (1,), (400,), (900,), (2,)]
            self.assertTrue(repo.create_gift(1, 500, "A")[0])
            self.assertEqual(cur.execute.call_args.args[1][-1], 450)
            self.assertEqual(cur.execute.call_args_list[-2].args[1][0], 500)
            self.assertFalse(repo.create_gift(1, 500, "B")[0])
            conn.commit.assert_called_once()
            conn.rollback.assert_called_once()

    def test_tiers(self):
        for count, percent in [(0, 7), (4, 7), (5, 10), (14, 10), (15, 12), (50, 12)]:
            self.assertEqual(repo.get_affiliate_percent_by_active_count(count), percent)

    async def test_receipt_and_confirmation(self):
        text = deposit_notice(dict(deposit_added=1000, bonus_added=100, new_balance=1100), "#10")
        for part in ("1,000", "10%", "1,100", "iChancy"):
            self.assertIn(part, text)
        bot = Bot("12345:dummy")
        bot.deposit_fsm = Dispatcher().fsm
        state = bot.deposit_fsm.get_context(bot=bot, chat_id=7, user_id=7)
        await mark_deposit_prompt(bot, "7")
        self.assertTrue(await menu._pending_deposit_amount(None, state))
        with patch.object(menu, "_ensure_service_gate", AsyncMock(return_value=True)), \
             patch.object(repo, "get_user", return_value=dict(bot_balance=1100, player_id=2)), \
             patch.object(repo, "get_bot_settings", return_value=dict(game_min_deposit_syp=500)), \
             patch.object(repo, "calculate_game_bonus_for_deposit", return_value=0), \
             patch.object(repo, "get_user_game_balance", return_value=0):
            for amount in (700, None):
                await menu._prepare_game_deposit(SimpleNamespace(answer=AsyncMock()), state, 7, amount)
                self.assertEqual((await state.get_data())["game_deposit_syp"], amount or 1100)
                self.assertEqual(await state.get_state(), menu.BotStates.confirming_game_deposit.state)
                await mark_deposit_prompt(bot, 7)
                self.assertFalse(await menu._pending_deposit_amount(None, state))
                await state.clear()

    async def test_broadcast_uses_preview_for_photo_and_formatted_text(self):
        for photo, text in [(True, None), (True, "caption"), (False, "title")]:
            bot = AsyncMock()
            bot.copy_message.return_value.message_id = 20
            state = AsyncMock()
            data = {}
            state.update_data.side_effect = lambda **values: data.update(values)
            message = SimpleNamespace(
                chat=SimpleNamespace(id=1), message_id=10, bot=bot, photo=photo,
                text=None if photo else text, caption=text if photo else None,
                media_group_id=None, html_text=text, answer=AsyncMock(),
            )
            with patch.object(admin, "ensure_admin_message", AsyncMock(return_value=True)):
                await admin.admin_broadcast_message_message(message, state)
            bot.copy_message.assert_awaited_once_with(1, 1, 10)
            data["broadcast_audience"] = "all"
            with patch.object(admin, "repo") as db:
                db.get_broadcast_targets.return_value = ["2"]
                self.assertEqual(await admin._send_admin_broadcast(bot, data, 1), (1, 1, 0))
            bot.copy_message.assert_awaited_with(chat_id="2", from_chat_id=1, message_id=20)
