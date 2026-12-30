import gzip
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_bot import backup


class DatabaseBackupTests(unittest.TestCase):
    def test_progress_bar_is_bounded_and_has_percentage(self):
        self.assertIn("0%", backup.progress_text(-10, "بدء"))
        self.assertIn("100%", backup.progress_text(120, "اكتمل"))
        self.assertIn("جميع الجداول", backup.progress_text(50, "جاري العمل"))

    def test_create_backup_compresses_dump_and_cleans_with_helper(self):
        def fake_run(command, **kwargs):
            sql_file = Path(command[command.index("--file") + 1])
            sql_file.write_text("CREATE TABLE users (id integer);\n", encoding="utf-8")
            class Result:
                returncode = 0
                stdout = ""
                stderr = ""
            return Result()

        with patch.object(backup.shutil, "which", return_value="/usr/bin/pg_dump"), \
                patch.object(backup.subprocess, "run", side_effect=fake_run), \
                patch.object(backup.settings, "DATABASE_URL", "postgresql://example/db"):
            path, size = backup.create_database_backup()
            self.assertGreater(size, 0)
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                self.assertIn("CREATE TABLE users", stream.read())
            backup.cleanup_backup_file(path)
            self.assertFalse(Path(path).exists())


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_backup_group_change_and_clear(self):
        from unittest.mock import AsyncMock
        from telegram_bot import group_setup as groups
        self.assertIn('/setbackup', groups.HELP)
        bot = AsyncMock()
        with patch.object(backup.settings, 'BACKUP_CHANNEL_ID', '-1000'), patch.object(
            backup.settings, 'BACKUP_CHANNEL_ID_BOUND', False, create=True
        ), patch.object(backup, 'create_database_backup') as create:
            for chat, trigger in [('-1001','manual'),('-1002','scheduled')]:
                groups.apply('setbackup', chat)
                folder = Path(tempfile.mkdtemp(prefix="jude_backup_test_"))
                archive = folder / 'test.sql.gz'
                archive.write_bytes(b"test")
                create.return_value = (str(archive), 4)
                self.assertTrue(await backup.run_backup_and_send(bot, trigger=trigger))
                self.assertEqual(bot.send_document.await_args.kwargs['chat_id'], chat)
            groups.apply('setbackup', None)
            self.assertFalse(await backup.run_backup_and_send(bot))
            self.assertEqual(create.call_count, 2)
            self.assertEqual(bot.send_document.await_count, 2)

    async def test_split_reassemble_and_ignore_progress_failure(self):
        from unittest.mock import AsyncMock
        folder = Path(tempfile.mkdtemp(prefix="jude_backup_test_"))
        archive = folder / "test.sql.gz"
        payload = gzip.compress("جود 🎁".encode())
        archive.write_bytes(payload)
        sent = []

        async def send(chat_id, document, **options):
            self.assertEqual(chat_id, backup.settings.BACKUP_CHANNEL_ID)
            sent.append(Path(document.path).read_bytes())

        bot, progress = AsyncMock(), AsyncMock()
        bot.send_document.side_effect = send
        progress.edit_text.side_effect = RuntimeError("unavailable")
        with patch.object(backup, "PART_BYTES", 10), patch.object(
            backup, "create_database_backup", return_value=(str(archive), len(payload))
        ):
            self.assertTrue(await backup.run_backup_and_send(bot, progress))
        self.assertGreater(len(sent), 1)
        self.assertEqual(b"".join(sent), payload)
        self.assertFalse(folder.exists())

    async def test_delivery_error_redacted_and_cleaned(self):
        from unittest.mock import AsyncMock
        folder = Path(tempfile.mkdtemp(prefix="jude_backup_test_"))
        archive = folder / "test.sql.gz"
        archive.write_bytes(b"test")
        bot, progress = AsyncMock(), AsyncMock()
        bot.send_document.side_effect = RuntimeError("secret-token")
        with patch.object(backup, "create_database_backup", return_value=(str(archive), 4)), \
                self.assertLogs(backup.logger, "ERROR") as logs:
            self.assertFalse(await backup.run_backup_and_send(bot, progress))
        self.assertIn("تعذّر إرسالها", progress.edit_text.await_args.args[0])
        self.assertNotIn("secret-token", str(logs.output) + str(progress.edit_text.await_args))
        self.assertFalse(folder.exists())

    def test_failed_cli_replaced_by_portable_dump(self):
        from types import SimpleNamespace
        def write_dump(url, path):
            path.write_text("SELECT 'جود';", encoding="utf-8")

        with patch.object(backup.shutil, "which", return_value="pg_dump"), \
                patch.object(backup.settings, "DATABASE_URL", "postgresql://example/db"), \
                patch.object(backup.subprocess, "run", return_value=SimpleNamespace(returncode=1)), \
                patch.object(backup, "_portable_sql_dump", side_effect=write_dump):
            path, _ = backup.create_database_backup()
        self.addCleanup(backup.cleanup_backup_file, path)
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "SELECT 'جود';")


if __name__ == "__main__":
    unittest.main()
