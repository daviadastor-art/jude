import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import repository as repo
from telegram_bot.handlers import admin, menu
from telegram_bot.keyboards import premium


WISH_EMOJI_ID = "5427118703835625983"


class WishMoneySettingsTests(unittest.TestCase):
    def test_method_is_registered_as_an_editable_payment_address(self):
        self.assertIn("wish_usd", repo.PAYMENT_METHOD_LABELS)
        self.assertEqual(repo.PAYMENT_METHOD_LABELS["wish_usd"], "💸 Wish Money USD")

    def test_feature_defaults_to_disabled_when_database_setting_is_missing(self):
        with patch.object(repo, "get_bot_settings", return_value={}):
            self.assertFalse(repo.get_wish_money_enabled())

    def test_enabling_requires_an_address(self):
        with (
            patch.object(repo, "get_payment_address", return_value=""),
            patch.object(repo.DatabaseManager, "execute_query") as execute,
        ):
            self.assertFalse(repo.set_wish_money_enabled(True))
        execute.assert_not_called()

    def test_toggle_persists_and_invalidates_settings_cache(self):
        with (
            patch.object(repo, "get_payment_address", return_value="wish-account-123"),
            patch.object(repo.DatabaseManager, "execute_query") as execute,
            patch.object(repo.DatabaseManager, "invalidate_settings_cache") as invalidate,
        ):
            self.assertTrue(repo.set_wish_money_enabled(True))
        execute.assert_called_once_with(
            "UPDATE bot_settings SET wish_money_enabled = %s WHERE id = 1", (True,)
        )
        invalidate.assert_called_once_with()

    def test_wish_money_uses_the_supplied_custom_emoji(self):
        self.assertEqual(premium.PREMIUM_EMOJI["wish_money"], WISH_EMOJI_ID)
        self.assertEqual(premium._icon_for_text("💸 Wish Money (USD)"), WISH_EMOJI_ID)
        with (
            patch.object(premium, "get_button_override", return_value={}),
            patch.object(premium, "register_button"),
            patch.object(premium, "CUSTOM_EMOJI_BUTTONS_ENABLED", True),
        ):
            button = premium.premium_button(
                text="💸 Wish Money (USD)",
                callback_data="dep_gate_wish_usd",
                icon_custom_emoji_id=WISH_EMOJI_ID,
            )
        self.assertEqual(button.icon_custom_emoji_id, WISH_EMOJI_ID)


class WishMoneyDepositFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_usd_gateway_menu_shows_wish_only_when_enabled(self):
        callback = SimpleNamespace(
            data="dep_curr_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with patch.object(menu.repo, "get_wish_money_enabled", return_value=True):
            await menu.process_deposit_currency(callback, state)
        keyboard = callback.message.edit_text.await_args.kwargs["reply_markup"]
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        wish = next(button for button in buttons if button.callback_data == "dep_gate_wish_usd")
        self.assertEqual(wish.icon_custom_emoji_id, WISH_EMOJI_ID)

    async def test_wish_money_rejects_text_when_screenshot_is_required(self):
        state = SimpleNamespace(get_data=AsyncMock(return_value={"deposit_gateway": "wish_usd"}))
        state.update_data = AsyncMock()
        message = SimpleNamespace(
            from_user=SimpleNamespace(username="customer", first_name="Customer"),
            text="123456",
            photo=None,
            reply=AsyncMock(),
        )
        await menu.process_deposit_proof(message, state)
        self.assertIn("لقطة الشاشة مطلوبة", message.reply.await_args.args[0])
        state.update_data.assert_not_awaited()

    async def test_wish_money_accepts_photo_and_attaches_it_to_confirmation(self):
        state_data = {
            "deposit_gateway": "wish_usd",
            "deposit_currency": "usd",
            "deposit_amount": 25.0,
            "deposit_amount_in_syp": 350000,
        }
        state = SimpleNamespace(
            get_data=AsyncMock(return_value=state_data),
            update_data=AsyncMock(),
        )
        message = SimpleNamespace(
            from_user=SimpleNamespace(username="customer", first_name="Customer"),
            photo=[SimpleNamespace(file_id="wish-proof-file-id")],
            text=None,
            reply=AsyncMock(),
            answer_photo=AsyncMock(),
        )
        await menu.process_deposit_proof(message, state)
        state.update_data.assert_awaited_once()
        self.assertEqual(state.update_data.await_args.kwargs["photo_id"], "wish-proof-file-id")
        self.assertEqual(state.update_data.await_args.kwargs["transfer_number"], "إثبات بصورة Wish Money")
        caption = message.answer_photo.await_args.kwargs["caption"]
        self.assertIn("Wish Money (USD)", caption)
        self.assertIn("صورة مرفقة", caption)

    async def test_review_target_is_dedicated_and_does_not_fall_through_to_general_deposits(self):
        with (
            patch.object(menu.settings, "WISH_MONEY_REVIEW_GROUP_ID", "-100wish-review"),
            patch.object(menu.settings, "DEPOSIT_GROUP_ID", "-100general-deposits"),
        ):
            self.assertEqual(
                menu.get_deposit_review_target("wish_usd", provider_review_channel="-100shamcash"),
                "-100wish-review",
            )
            with patch.object(menu.settings, "WISH_MONEY_REVIEW_GROUP_ID", None):
                self.assertIsNone(menu.get_deposit_review_target("wish_usd", "-100shamcash"))
            self.assertEqual(
                menu.get_deposit_review_target("sham_usd", "-100shamcash"),
                "-100shamcash",
            )

    async def test_review_alert_sends_the_receipt_photo_with_actions_to_group(self):
        bot = SimpleNamespace(send_photo=AsyncMock())
        keyboard = object()
        await menu._send_deposit_review_alert(
            bot, "-100wish-review", "pending deposit", keyboard, "wish-proof-file-id"
        )
        bot.send_photo.assert_awaited_once_with(
            chat_id="-100wish-review",
            photo="wish-proof-file-id",
            caption="pending deposit",
            reply_markup=keyboard,
            parse_mode="HTML",
        )

    async def test_admin_approval_uses_standard_deposit_review_and_notifies_wish_user(self):
        tx = {
            "id": 501, "status": "pending", "payment_method": "wish_usd",
            "amount": 500, "user_telegram_id": "1001", "external_ref": None,
        }
        callback = SimpleNamespace(
            data="approve_dep_501",
            from_user=SimpleNamespace(id=8312300160),
            message=SimpleNamespace(html_text="Wish Money request"),
            bot=SimpleNamespace(),
        )

        async def consume(operation, label):
            return await operation

        with (
            patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)),
            patch.object(admin.repo, "get_transaction_by_id", return_value=tx),
            patch.object(admin.repo, "calculate_best_deposit_bonus", return_value={"bonus_amount": 0}),
            patch.object(admin.repo, "get_vip_settings", return_value={"vip_enabled": False, "tiers": []}),
            patch.object(admin.repo, "approve_deposit_atomic", return_value={"ok": True, "new_balance": 500}) as approve_atomic,
            patch.object(admin.repo, "get_bot_settings", return_value={"withdraw_commission": 0}),
            patch.object(admin.repo, "are_referrals_enabled", return_value=False),
            patch.object(admin, "safe_answer_callback", new=AsyncMock()),
            patch.object(admin, "safe_edit_status_message", new=AsyncMock()),
            patch.object(admin, "notify_user_about_transaction", new=AsyncMock()) as notify_approval,
            patch.object(admin, "send_log_message", new=AsyncMock()),
            patch.object(admin, "_send_with_retry", new=AsyncMock(side_effect=consume)),
        ):
            await admin.approve_dep_callback(callback)

        approve_atomic.assert_called_once()
        notify_approval.assert_awaited_once()
        self.assertIn("تم قبول طلب الإيداع", notify_approval.await_args.args[2])

    async def test_admin_rejection_notifies_wish_user_with_reason(self):
        tx = {"id": 502, "status": "pending", "payment_method": "wish_usd", "user_telegram_id": "1002"}
        callback = SimpleNamespace(
            data="dep_reject_reason|not_clear|502",
            from_user=SimpleNamespace(id=8312300160),
            message=SimpleNamespace(chat=SimpleNamespace(id="-100wish"), message_id=77),
            bot=SimpleNamespace(),
        )

        async def consume(operation, label):
            return await operation

        with (
            patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)),
            patch.object(admin.repo, "get_transaction_by_id", return_value=tx),
            patch.object(admin.repo, "update_transaction_status") as update_status,
            patch.object(admin.repo, "update_transaction_rejection_reason") as update_reason,
            patch.object(admin, "map_reason_code", return_value="الصورة غير واضحة"),
            patch.object(admin, "safe_answer_callback", new=AsyncMock()),
            patch.object(admin, "safe_edit_text", new=AsyncMock()),
            patch.object(admin, "notify_user_about_transaction", new=AsyncMock()) as notify_rejection,
            patch.object(admin, "send_log_message", new=AsyncMock()),
            patch.object(admin, "_send_with_retry", new=AsyncMock(side_effect=consume)),
        ):
            await admin.dep_reject_reason_callback(callback, SimpleNamespace())

        update_status.assert_called_once_with(502, "rejected", reviewed_by=8312300160)
        update_reason.assert_called_once_with(502, "الصورة غير واضحة")
        notify_rejection.assert_awaited_once()
        self.assertIn("الصورة غير واضحة", notify_rejection.await_args.args[2])


class WishMoneyWithdrawalFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_usd_withdrawal_menu_uses_the_same_wish_custom_emoji(self):
        callback = SimpleNamespace(
            data="wit_curr_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        await menu.process_withdraw_currency(callback, state)
        buttons = [
            button
            for row in callback.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        wish = next(button for button in buttons if button.callback_data == "wit_gate_wish_usd")
        self.assertEqual(wish.icon_custom_emoji_id, WISH_EMOJI_ID)

    async def test_user_without_previous_usd_deposit_can_choose_wish_from_syp_balance(self):
        target = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with (
            patch.object(menu, "_ensure_service_gate", new=AsyncMock(return_value=True)),
            patch.object(menu.repo, "get_user", return_value={"bot_balance": 100000, "player_id": "player-1"}),
            patch.object(menu, "safe_balance", return_value=100000),
            patch.object(menu, "has_pending_transaction", return_value=False),
            patch.object(menu, "has_usd_deposits_approved", return_value=False),
        ):
            self.assertTrue(await menu.start_withdraw_flow(target, 501, state))
        buttons = [
            button
            for row in target.answer.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("wit_gate_wish_usd", [button.callback_data for button in buttons])

    async def test_wish_withdrawal_sets_usd_and_prompts_for_account(self):
        callback = SimpleNamespace(
            data="wit_gate_wish_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        await menu.process_withdraw_gateway(callback, state)
        state.update_data.assert_awaited_once_with(
            withdraw_gateway="wish_usd", withdraw_currency="usd"
        )
        self.assertIn("Wish Money", callback.message.edit_text.await_args.args[0])

    async def test_wish_recipient_validation_rejects_short_or_empty_ids(self):
        self.assertFalse(menu.validate_recipient_by_gateway("wish_usd", "123")[0])
        self.assertTrue(menu.validate_recipient_by_gateway("wish_usd", "wish-account-123")[0])

    async def test_usd_withdrawal_uses_sell_rate_and_decimal_cent_rounding(self):
        message = SimpleNamespace(
            text="30000",
            from_user=SimpleNamespace(id=501, username="wish_user", first_name="Wish"),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={
                "withdraw_currency": "usd",
                "withdraw_gateway": "wish_usd",
                "withdraw_recipient": "wish-account-123",
            }),
            update_data=AsyncMock(),
            set_state=AsyncMock(),
        )
        with (
            patch.object(menu.repo, "get_user", return_value={"bot_balance": 100000}),
            patch.object(menu.repo, "get_bot_settings", return_value={
                "usd_sell_rate": "30000", "withdraw_commission": "10"
            }),
            patch.object(menu.repo, "has_user_wheel_first_withdraw_commission", return_value=False),
            patch.object(menu.repo, "get_user_wheel_withdraw_commission", return_value=10),
            patch.object(menu, "safe_balance", return_value=100000),
            patch.object(menu, "_get_min_withdraw_syp", return_value=1),
            patch.object(menu, "_get_min_withdraw_usd", return_value=0),
        ):
            await menu.process_withdraw_amount(message, state)

        saved = state.update_data.await_args.kwargs
        self.assertEqual(saved["gross_label"], "1.00 USD")
        self.assertEqual(saved["commission_label"], "0.10 USD")
        self.assertEqual(saved["net_value"], 0.9)
        self.assertEqual(saved["exchange_rate"], "30000")
        self.assertIn("1 USD = 30,000.00 ل.س جديدة", message.answer.await_args.args[0])

    async def test_admin_withdrawal_message_contains_full_wish_usd_breakdown(self):
        text = menu.format_withdraw_admin_message(
            tx_id=601,
            telegram_id=501,
            username="wish_user",
            entered_syp=30000,
            gateway="wish_usd",
            recipient="wish-account-123",
            gross_label="1.00 USD",
            commission_label="0.10 USD",
            net_label="0.90 USD",
            user_balance_before=70000,
            exchange_rate="30000",
        )
        for expected in (
            "Wish Money",
            "1 USD = 30,000.00 ل.س جديدة",
            "30,000 ل.س جديدة",
            "1.00 USD",
            "0.10 USD",
            "0.90 USD",
            "wish-account-123",
            "يتطلب تأكيد التحويل اليدوي",
        ):
            self.assertIn(expected, text)

    async def test_atomic_withdrawal_persists_wish_usd_payout_data_without_api_transfer_state(self):
        class Cursor:
            def __init__(self):
                self.rows = [(50000,), None, (20000,), (88,)]
                self.queries = []

            def execute(self, query, params=None):
                self.queries.append((query, params))

            def fetchone(self):
                return self.rows.pop(0)

            def close(self):
                pass

        class Connection:
            def __init__(self, cursor):
                self._cursor = cursor
                self.committed = False

            def cursor(self):
                return self._cursor

            def commit(self):
                self.committed = True

            def rollback(self):
                pass

        cursor = Cursor()
        connection = Connection(cursor)
        with (
            patch.object(repo.DatabaseManager, "get_connection", return_value=connection),
            patch.object(repo.DatabaseManager, "put_connection"),
        ):
            result = repo.create_withdraw_transaction_atomic(
                telegram_id="501",
                amount=30000,
                payment_method="wish_usd",
                transfer_number="Code: JUDE-W-TEST | Recipient: wish-account-123",
                withdraw_recipient="wish-account-123",
                withdraw_net_amount=0.90,
                withdraw_currency="USD",
            )
        self.assertTrue(result["success"])
        self.assertTrue(connection.committed)
        insert_params = cursor.queries[-1][1]
        self.assertEqual(insert_params[4], "wish-account-123")
        self.assertEqual(str(insert_params[5]), "0.9")
        self.assertEqual(insert_params[6], "USD")
        self.assertIsNone(insert_params[7])
        self.assertEqual(insert_params[8], "not_applicable")

    async def test_admin_manual_approval_reports_usd_and_never_calls_payout_api(self):
        tx = {
            "id": 88,
            "type": "withdraw_bot",
            "payment_method": "wish_usd",
            "status": "pending",
            "amount": 30000,
            "withdraw_net_amount": 0.90,
            "withdraw_currency": "USD",
            "withdraw_recipient": "wish-account-123",
            "user_telegram_id": "501",
            "transfer_number": "Code: JUDE-W-TEST | Recipient: wish-account-123",
        }
        callback = SimpleNamespace(
            data="approve_withdraw_88",
            from_user=SimpleNamespace(id=900),
            message=SimpleNamespace(html_text="Wish Money request"),
            bot=object(),
        )

        async def consume(operation, label):
            return await operation

        with (
            patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)),
            patch.object(admin.repo, "get_transaction_by_id", return_value=tx),
            patch.object(admin.repo, "update_transaction_status") as update_status,
            patch.object(admin, "safe_answer_callback", new=AsyncMock()),
            patch.object(admin, "safe_edit_status_message", new=AsyncMock()),
            patch.object(admin, "notify_user_about_transaction", new=AsyncMock()) as notify_user,
            patch.object(admin, "send_log_message", new=AsyncMock()) as send_log,
            patch.object(admin, "_send_with_retry", new=AsyncMock(side_effect=consume)),
            patch.object(admin, "transfer_shamcash") as transfer_api,
        ):
            await admin.approve_withdraw_callback(callback)

        update_status.assert_called_once_with(88, "approved", reviewed_by=900)
        transfer_api.assert_not_called()
        user_text = notify_user.await_args.args[2]
        self.assertIn("0.90 USD", user_text)
        self.assertIn("wish-account-123", user_text)
        log_text = send_log.await_args.args[1]
        self.assertIn("0.90 USD", log_text)


if __name__ == "__main__":
    unittest.main()
