import unittest
from datetime import timedelta
from unittest.mock import patch

from database import repository


class DashboardUserCountTests(unittest.TestCase):
    def test_total_counts_only_activated_and_not_banned_bot_users(self):
        with patch.object(repository.DatabaseManager, "execute_query", return_value=(17,)) as query:
            count = repository.get_total_users_count()

        self.assertEqual(count, 17)
        sql = query.call_args.args[0]
        self.assertIn("terms_accepted IS TRUE", sql)
        self.assertIn("COALESCE(is_banned, FALSE) = FALSE", sql)

    def test_new_users_uses_activated_filter_and_syria_day_bounds(self):
        with patch.object(repository.DatabaseManager, "execute_query", return_value=(3,)) as query:
            count = repository.get_new_users_today()

        self.assertEqual(count, 3)
        sql, params = query.call_args.args[:2]
        self.assertIn("terms_accepted IS TRUE", sql)
        self.assertIn("COALESCE(is_banned, FALSE) = FALSE", sql)
        self.assertIn("created_at >= %s AND created_at < %s", sql)
        start, end = params
        self.assertEqual(start.tzinfo, repository.SYRIA_TZ)
        self.assertEqual((start.hour, start.minute, start.second), (0, 0, 0))
        self.assertEqual(end - start, timedelta(days=1))
        self.assertEqual(start.utcoffset(), timedelta(hours=3))


if __name__ == "__main__":
    unittest.main()
