import unittest

from telegram_bot.gift_code_messages import (
    format_code_redemption_alert,
    format_game_code_batch_announcements,
    format_single_code_announcement,
)
from unittest.mock import patch

from database import repository


class FakeCursor:
    def __init__(self, fetch_results=(), fail_on_execute=None):
        self.fetch_results = list(fetch_results)
        self.executed = []
        self.fail_on_execute = fail_on_execute

    def execute(self, query, params=None):
        normalized = " ".join(query.split())
        self.executed.append((normalized, params))
        if self.fail_on_execute and self.fail_on_execute in normalized:
            raise RuntimeError("simulated database error")

    def fetchone(self):
        if not self.fetch_results:
            raise AssertionError("unexpected fetchone")
        return self.fetch_results.pop(0)

    def close(self):
        pass


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class AdminGameCodeTests(unittest.TestCase):
    def _db_patches(self, connection):
        return (
            patch.object(repository.DatabaseManager, "get_connection", return_value=connection),
            patch.object(repository.DatabaseManager, "put_connection"),
        )

    def test_batch_creation_is_unique_and_committed_as_one_transaction(self):
        cursor = FakeCursor([(41,)])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection, patch.object(repository.secrets, "token_hex", side_effect=["AAA111", "BBB222"]):
            result = repository.create_admin_game_code_batch(7, 2, 50, 3)

        self.assertTrue(result["ok"])
        self.assertEqual(result["codes"], ["JUDE-PLAY-C41-AAA111", "JUDE-PLAY-C41-BBB222"])
        self.assertEqual(result["total_uses"], 6)
        self.assertEqual(result["total_budget"], 300)
        inserts = [entry for entry in cursor.executed if "INSERT INTO gift_campaign_codes" in entry[0]]
        self.assertEqual(len(inserts), 2)
        self.assertTrue(connection.committed)
        self.assertFalse(connection.rolled_back)

    def test_batch_creation_accepts_value_of_34(self):
        cursor = FakeCursor([(43,)])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection, patch.object(repository.secrets, "token_hex", return_value="ABC123"):
            result = repository.create_admin_game_code_batch(7, 1, 34, 1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["amount"], 34)
        self.assertEqual(result["total_budget"], 34)
        self.assertTrue(connection.committed)

    def test_batch_creation_rolls_back_if_a_code_insert_fails(self):
        cursor = FakeCursor([(42,)], fail_on_execute="INSERT INTO gift_campaign_codes")
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.create_admin_game_code_batch(7, 1, 50, 1)

        self.assertFalse(result["ok"])
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_delete_unused_removes_only_codes_without_redemptions(self):
        cursor = FakeCursor([(5,), (2,)])
        cursor.rowcount = 3
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.delete_admin_game_code_batch_unused(41)

        self.assertTrue(result["ok"])
        self.assertEqual(result["deleted_count"], 3)
        self.assertEqual(result["remaining_count"], 2)
        delete_query = next((sql, params) for sql, params in cursor.executed if sql.startswith("DELETE FROM gift_campaign_codes"))
        self.assertIn("redemptions_count=0", delete_query[0])
        self.assertEqual(delete_query[1], (41, "JUDE-PLAY-%"))
        self.assertTrue(connection.committed)
        self.assertFalse(connection.rolled_back)

    def test_delete_full_batch_scopes_to_jude_prefix_and_cascades_codes(self):
        cursor = FakeCursor([(4,)])
        cursor.rowcount = 4
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.delete_admin_game_code_batch(41)

        self.assertTrue(result["ok"])
        self.assertEqual(result["deleted_count"], 4)
        delete_query = next((sql, params) for sql, params in cursor.executed if sql.startswith("DELETE FROM gift_campaign_codes"))
        self.assertEqual(delete_query[1], (41, "JUDE-PLAY-%"))
        self.assertTrue(any("UPDATE gift_campaigns SET status='closed'" in sql for sql, _ in cursor.executed))
        self.assertTrue(connection.committed)

    def test_full_batch_delete_rolls_back_if_delete_fails(self):
        cursor = FakeCursor([(4,)], fail_on_execute="DELETE FROM gift_campaign_codes")
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.delete_admin_game_code_batch(41)

        self.assertFalse(result["ok"])
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_daily_limit_is_checked_after_locking_user_by_telegram_id(self):
        cursor = FakeCursor([
            (91, 41, 1, 0, True, "game batch", "bonus", 50, 5, False, "active", None, None),
            (0, "player-1"),
            (123,),
        ])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.redeem_campaign_code("JUDE-PLAY-C41-AAA111", 123456)

        self.assertEqual(result["reason"], "daily_limit")
        lock_queries = [sql for sql, params in cursor.executed if "FROM users WHERE telegram_id=%s FOR UPDATE" in sql]
        self.assertTrue(lock_queries)
        daily_query = next((sql, params) for sql, params in cursor.executed if "gift_campaign_redemptions r" in sql)
        self.assertEqual(daily_query[1], ("123456",))
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)
        self.assertFalse(any("UPDATE users SET promo_pending_balance" in sql for sql, _ in cursor.executed))

    def test_successful_code_redemption_credits_only_restricted_promo_balance(self):
        cursor = FakeCursor([
            (91, 41, 1, 0, True, "game batch", "bonus", 50, 5, False, "active", None, None),
            (0, "player-1"),
            None,  # no prior qualifying promo code in the previous 24 hours
            None,  # no legacy admin bonus gift in the previous 24 hours
            None,  # no prior redemption in this campaign
            (0,),  # campaign-wide usage count
            (50,),  # resulting restricted balance
        ])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            result = repository.redeem_campaign_code("JUDE-PLAY-C41-AAA111", "123456")

        self.assertTrue(result["ok"])
        self.assertEqual(result["amount"], 50)
        self.assertEqual(result["reward_type"], "bonus")
        self.assertTrue(connection.committed)
        self.assertTrue(any("UPDATE users SET promo_pending_balance" in sql for sql, _ in cursor.executed))
        self.assertFalse(any("UPDATE users SET bot_balance" in sql for sql, _ in cursor.executed))

    def test_game_deposit_reserves_and_failure_refund_preserves_restricted_balance(self):
        reserve_cursor = FakeCursor([(10_000, 0, 0, 2500), (5000,), (77,)])
        reserve_connection = FakeConnection(reserve_cursor)
        get_connection, put_connection = self._db_patches(reserve_connection)
        with get_connection, put_connection, patch.object(repository, "calculate_game_bonus_for_deposit", return_value=0):
            reserved = repository.reserve_game_deposit_atomic("123456", 5000, "player-1")

        self.assertTrue(reserved["success"])
        self.assertEqual(reserved["promo_amount"], 2500)
        self.assertEqual(reserved["total_to_game"], 7500)
        self.assertTrue(reserve_connection.committed)
        reserve_update = next(sql for sql, _ in reserve_cursor.executed if "UPDATE users" in sql)
        self.assertIn("promo_pending_balance = 0", reserve_update)
        transaction_insert = next((sql, params) for sql, params in reserve_cursor.executed if "INSERT INTO transactions" in sql)
        self.assertIn("promo_amount_syp", transaction_insert[0])
        self.assertEqual(transaction_insert[1][-1], 2500)

        refund_cursor = FakeCursor([("123456", "deposit_to_game", 7500, "pending", 5000, 0, "", 0, 0, 2500)])
        refund_connection = FakeConnection(refund_cursor)
        get_connection, put_connection = self._db_patches(refund_connection)
        with get_connection, put_connection:
            refunded = repository.revert_game_transaction(77)

        self.assertTrue(refunded)
        refund_update = next((sql, params) for sql, params in refund_cursor.executed if "UPDATE users SET bot_balance" in sql)
        self.assertIn("promo_pending_balance = COALESCE(promo_pending_balance, 0) + %s", refund_update[0])
        self.assertEqual(refund_update[1], (5000, 0, 0, 2500, "123456"))
        self.assertTrue(refund_connection.committed)



    def test_code_balance_can_fund_game_deposit_without_cash(self):
        cursor = FakeCursor([(0, 0, 0, 50), (0,), (77,)])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection, patch.object(repository, "calculate_game_bonus_for_deposit", return_value=0):
            reserved = repository.reserve_game_deposit_atomic("123456", 0, "player-1")

        self.assertTrue(reserved["success"])
        self.assertEqual(reserved["cash_amount"], 0)
        self.assertEqual(reserved["promo_amount"], 50)
        self.assertEqual(reserved["total_to_game"], 50)
        self.assertTrue(connection.committed)
        update = next((sql, params) for sql, params in cursor.executed if "UPDATE users" in sql)
        self.assertEqual(update[1], (0, "123456", 0))
        self.assertIn("promo_pending_balance = 0", update[0])

    def test_zero_cash_game_deposit_without_restricted_credit_is_rejected(self):
        cursor = FakeCursor([(0, 0, 0, 0)])
        connection = FakeConnection(cursor)
        get_connection, put_connection = self._db_patches(connection)
        with get_connection, put_connection:
            reserved = repository.reserve_game_deposit_atomic("123456", 0, "player-1")

        self.assertFalse(reserved["success"])
        self.assertEqual(reserved["reason"], "invalid_amount")
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_batch_amount_limits_include_10_and_200_and_reject_outside(self):
        for amount in (10, 200):
            cursor = FakeCursor([(51,)])
            connection = FakeConnection(cursor)
            get_connection, put_connection = self._db_patches(connection)
            with get_connection, put_connection, patch.object(repository.secrets, "token_hex", return_value="ABC123"):
                result = repository.create_admin_game_code_batch(7, 1, amount, 1)
            self.assertTrue(result["ok"])
            self.assertEqual(result["amount"], amount)
        for amount in (9, 201):
            self.assertEqual(
                repository.create_admin_game_code_batch(7, 1, amount, 1),
                {"ok": False, "reason": "invalid_values"},
            )

    def test_single_admin_gift_amount_limits_include_10_and_200_and_reject_outside(self):
        for amount in (10, 200):
            with patch.object(repository.DatabaseManager, "execute_query") as execute_query:
                ok, _ = repository.create_bot_gift(7, amount, "JUDE-BONUS-TEST")
            self.assertTrue(ok)
            execute_query.assert_called_once()
        for amount in (9, 201):
            with patch.object(repository.DatabaseManager, "execute_query") as execute_query:
                ok, _ = repository.create_bot_gift(7, amount, "JUDE-BONUS-TEST")
            self.assertFalse(ok)
            execute_query.assert_not_called()

    def test_batch_announcement_is_copy_ready_and_identifies_restricted_balance(self):
        messages = format_game_code_batch_announcements(
            ["JUDE-PLAY-C1-AAA111", "JUDE-PLAY-C1-BBB222"], 50, 3
        )
        self.assertEqual(len(messages), 1)
        self.assertIn("50 ل.س جديدة", messages[0])
        self.assertIn("2 أكواد", messages[0])
        self.assertIn("3 مستفيدين", messages[0])
        self.assertIn("رصيد الشحن المقيّد", messages[0])
        self.assertIn("لا يمكن سحبه نقداً", messages[0])
        self.assertIn("JUDE-PLAY-C1-AAA111", messages[0])
        self.assertIn("كيف تستلم هديتك؟", messages[0])

    def test_batch_announcement_splits_long_lists_under_telegram_limit(self):
        codes = [f"JUDE-PLAY-C1-{index:08d}" for index in range(180)]
        messages = format_game_code_batch_announcements(codes, 10, 1)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 3800 for message in messages))
        self.assertTrue(all("كل كود لشخص واحد فقط" in message for message in messages))
        for code in codes:
            self.assertTrue(any(code in message for message in messages))

    def test_single_announcement_names_reward_destination_and_one_use(self):
        bonus = format_single_code_announcement("JUDE-BONUS-ABC12345", 10, "bonus")
        cash = format_single_code_announcement("MEGA-CASH-ABC12345", 200, "cash")
        self.assertIn("صالح لأول مستفيد فقط", bonus)
        self.assertIn("رصيد مكافآت اللعب", bonus)
        self.assertIn("رصيد البوت النقدي القابل للسحب", cash)
        self.assertIn("10 ل.س جديدة", bonus)
        self.assertIn("200 ل.س جديدة", cash)

    def test_redemption_alert_reports_player_amount_and_remaining_uses(self):
        alert = format_code_redemption_alert(
            code="JUDE-PLAY-C1-AAA111", player_name="Player", player_username="tester",
            player_id=123, game_username="game-user", amount=50,
            reward_label="رصيد مقيّد لشحن iChancy", issuer="ADMIN:7",
            total_uses=3, remaining_uses=2, redeemed_at="2026-12-18 20:00:00",
        )
        self.assertIn("Player", alert)
        self.assertIn("JUDE-PLAY-C1-AAA111", alert)
        self.assertIn("50 ل.س جديدة", alert)
        self.assertIn("2 من 3", alert)
        self.assertIn("game-user", alert)
        self.assertIn("2026-12-18 20:00:00", alert)


if __name__ == "__main__":
    unittest.main()
