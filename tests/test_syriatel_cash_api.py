import asyncio
import unittest
from datetime import datetime, timezone

from integrations import syriatel_cash as api


class IncomingTests(unittest.IsolatedAsyncioTestCase):
    async def test_number_only_then_bound_confirmation(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock,patch
        from decimal import Decimal
        from telegram_bot.handlers import menu
        from aiogram import Bot, Dispatcher
        bot = Bot("12345:dummy")
        state = Dispatcher().fsm.get_context(bot=bot,chat_id=123,user_id=123)
        user = SimpleNamespace(id=123,username="example",first_name="Player")
        message = SimpleNamespace(from_user=user,reply=AsyncMock(),answer=AsyncMock(),edit_text=AsyncMock(),
                                  edit_reply_markup=AsyncMock(),text="123456")
        callback = SimpleNamespace(from_user=user,message=message,answer=AsyncMock(),bot=bot)
        for gateway,currency,value,credit in [("sham_usd","USD","25.50",2550),("sham_syp","SYP","1234",1234),
                                              ("syriatel","SYP","2500",2500)]:
            callback.data="dep_gate_"+gateway
            await state.update_data(deposit_currency=currency.lower())
            match=dict(ok=True,currency=currency,amount=Decimal(value),external_ref="123456",expires=time.time()+60)
            with patch.object(menu.repo,"get_payment_routing_context",return_value={"address":"0933123456"}), \
                 patch.object(menu.repo,"get_payment_qr_file_id",return_value=None), \
                 patch.object(menu.repo,"get_bot_settings",return_value=dict(usd_buy_rate=100,min_deposit_syp=100,
                     shamcash_auto_mode="auto_approve",syriatel_auto_mode="auto_approve")), \
                 patch.object(menu,"recent_incoming",AsyncMock(return_value=match)), \
                 patch.object(menu.repo,"is_external_ref_used",return_value=False), \
                 patch.object(menu.repo,"service_gate_status",return_value=(True,"")), \
                 patch.object(menu,"has_pending_transaction",return_value=False), \
                 patch.object(menu.repo,"create_transaction",return_value=45) as create, \
                 patch.object(menu,"send_log_message",AsyncMock()) as log, \
                 patch.object(menu,"auto_approve_cash_deposit",AsyncMock(return_value={"ok":True})) as approve:
                await menu.process_deposit_gateway(callback,state)
                self.assertEqual(await state.get_state(),menu.BotStates.entering_deposit_proof.state)
                await menu.process_deposit_proof(message,state)
                create.assert_not_called()
                callback.data="confirm_my_deposit:old"
                await menu.confirm_my_deposit_callback(callback,state)
                create.assert_not_called()
                callback.data=message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                await menu.confirm_my_deposit_callback(callback,state)
                self.assertEqual(create.call_args.kwargs["amount"],credit)
                self.assertEqual(create.call_args.kwargs["external_ref"],"123456")
                approve.assert_awaited_once()
                log.assert_not_awaited()

    async def test_recent_only(self):
        from unittest.mock import AsyncMock,patch
        from decimal import Decimal
        now=datetime(2027,1,1,0,10,tzinfo=timezone.utc)
        for gateway,unit,value in [('sham_syp','SYP','600'),('sham_usd','USD','25.75'),('syriatel','SYP','1234')]:
            fn='get_incoming_history' if gateway=='syriatel' else 'get_shamcash_logs'
            tx=dict(tran_id='456123',transaction_no='456123',date='2027-01-01 02:40:00',currency=unit,amount=value)
            async def verify(**changes):
                with patch.object(api,fn,AsyncMock(return_value=dict(ok=True,transactions=[dict(tx,**changes)]))):
                    return await api.recent_incoming(gateway,'456123','0933123456',now)
            self.assertEqual((await verify())['amount'],Decimal(value))
            self.assertTrue((await verify(date='2026-12-31T23:41:00Z'))['ok'])
            for bad in [dict(date='2027-01-01 02:39:59'),dict(date='2027-01-01 03:10:01'),
                        dict(date=None),dict(currency="EUR"),dict(direction="outgoing"),
                        dict(status="pending"),dict(amount="-10"),dict(tran_id="789",transaction_no="789")]:
                self.assertFalse((await verify(**bad))['ok'],bad)


class SyriatelCashApiTests(unittest.TestCase):
    def test_transaction_number_match_requires_exact_amount(self):
        tx = {"transaction_no": "123456", "amount": "25000", "date": "2026-09-21 08:00:00"}
        result = api.find_matching_transaction([tx], 25000, "123-456")
        self.assertTrue(result["ok"])
        self.assertEqual(result["external_ref"], "123456")
        self.assertFalse(api.find_matching_transaction([tx], 25001, "123456")["ok"])

    def test_phone_match_uses_api_from_field(self):
        tx = {"transaction_no": "123456", "amount": "25000", "from": "0933123456"}
        self.assertTrue(api.find_matching_transaction([tx], 25000, "0933 123456")["ok"])
        self.assertFalse(api.find_matching_transaction([tx], 25000, "0933123457")["ok"])

    def test_invalid_transaction_number_is_rejected_before_api_call(self):
        original = api._request
        calls = []

        async def fake_request(params):
            calls.append(params)
            return {"ok": True, "data": {}}

        api._request = fake_request
        try:
            result = asyncio.run(api.find_transaction("abc", query="0933123456"))
        finally:
            api._request = original
        self.assertEqual(result["reason"], "invalid_transaction_number")
        self.assertEqual(calls, [])

    def test_find_tx_response_validates_amount_and_time(self):
        original = api._request
        old_token = getattr(api.settings, "SYRIATEL_API_TOKEN", None)
        old_query = getattr(api.settings, "SYRIATEL_API_QUERY", None)
        api.settings.SYRIATEL_API_TOKEN = "test-token"
        api.settings.SYRIATEL_API_QUERY = "0933123456"

        async def fake_request(params):
            return {
                "ok": True,
                "data": {
                    "success": True,
                    "data": {
                        "found": True,
                        "transaction": {
                            "transaction_no": "123456",
                            "amount": "25000",
                            "date": "2026-09-21 08:00:00",
                        },
                    },
                },
            }

        api._request = fake_request
        try:
            ok = asyncio.run(api.verify_incoming_deposit(
                25000, "123456", datetime(2026, 9, 21, 8, 0, tzinfo=timezone.utc)
            ))
            bad = asyncio.run(api.verify_incoming_deposit(
                25001, "123456", datetime(2026, 9, 21, 8, 0, tzinfo=timezone.utc)
            ))
        finally:
            api._request = original
            api.settings.SYRIATEL_API_TOKEN = old_token
            api.settings.SYRIATEL_API_QUERY = old_query
        self.assertTrue(ok["ok"])
        self.assertEqual(bad["reason"], "amount_mismatch")

    def test_shamcash_match_requires_currency_and_amount(self):
        tx = {
            "tran_id": "987654321",
            "currency": "SYP",
            "amount": 25000,
            "datetime": "2026-09-21 08:00:00",
        }
        ok = api.find_matching_shamcash_transaction([tx], 25000, "SYP", user_reference="987654321")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["external_ref"], "987654321")
        self.assertEqual(
            api.find_matching_shamcash_transaction([tx], 25, "USD", user_reference="987654321")["reason"],
            "not_found",
        )

    def test_shamcash_find_tx_uses_account_address(self):
        original = api._request

        async def fake_request(params):
            self.assertEqual(params["resource"], "shamcash")
            self.assertEqual(params["action"], "find_tx")
            self.assertEqual(params["account_address"], "251a-test")
            return {
                "ok": True,
                "data": {"success": True, "data": {"found": False, "tran_id": "987654321"}},
            }

        api._request = fake_request
        try:
            result = asyncio.run(api.find_shamcash_transaction("987654321", "251a-test"))
        finally:
            api._request = original
        self.assertEqual(result["reason"], "not_found")

    def test_reads_syriatel_balance_using_cash_account_query(self):
        original = api._request
        calls = []

        async def fake_request(params):
            calls.append(params)
            return {"ok": True, "data": {"success": True, "data": {"balance": "8.50"}}}

        api._request = fake_request
        try:
            result = asyncio.run(api.get_syriatel_cash_balance("0930000001"))
        finally:
            api._request = original

        self.assertEqual(calls, [{"resource": "syriatel", "action": "balance", "gsm": "0930000001"}])
        self.assertEqual(result["balance"], api.Decimal("8.50"))

    def test_reads_only_syp_shamcash_balance_and_rejects_missing_currency(self):
        original = api._request

        async def fake_request(params):
            self.assertEqual(params, {
                "resource": "shamcash",
                "action": "balance",
                "account_address": "sham-address",
            })
            return {
                "ok": True,
                "data": {
                    "success": True,
                    "data": {
                        "balances": [
                            {"currency": "USD", "balance": "2.5"},
                            {"currency": "SYP", "balance": 100},
                        ]
                    },
                },
            }

        api._request = fake_request
        try:
            result = asyncio.run(api.get_shamcash_balance("sham-address", currency="SYP"))
            missing = asyncio.run(api.get_shamcash_balance("sham-address", currency="EUR"))
        finally:
            api._request = original

        self.assertTrue(result["ok"])
        self.assertEqual(result["balance"], api.Decimal("100"))
        self.assertEqual(missing["reason"], "currency_not_found")


if __name__ == "__main__":
    unittest.main()
