"""Database backup generation and Telegram delivery helpers."""
from __future__ import annotations

import asyncio
import gzip
import html
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from psycopg2 import OperationalError, connect

from config import settings

logger = logging.getLogger(__name__)
BACKUP_LOCK = asyncio.Lock()


def _backup_name() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"jude_database_backup_{stamp}.sql.gz"


def _ident(name):
    return '"' + name.replace('"', '""') + '"'


def _portable_sql_dump(database_url: str, sql_path: Path) -> None:
    """Stream Jude's PostgreSQL tables into a script for psql on an empty database."""
    connection = connect(database_url, connect_timeout=15)
    try:
        connection.set_client_encoding("UTF8")
        connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with connection.cursor() as cursor, sql_path.open("w", encoding="utf-8", newline="\n") as output:
            cursor.execute("SET LOCAL DateStyle TO ISO")
            cursor.execute("SET LOCAL lock_timeout TO '20s'")
            cursor.execute("""
                SELECT n.nspname, c.relname, c.oid
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname !~ '^pg_' AND has_schema_privilege(n.oid, 'USAGE')
                ORDER BY 1, 2
            """)
            tables = cursor.fetchall()
            if not tables:
                raise RuntimeError("No accessible tables")
            output.write("-- Jude portable table backup. Restore with psql into an empty database.\n"
                         "BEGIN;\nSET client_encoding = 'UTF8';\nSET standard_conforming_strings = on;\n")
            for schema in sorted({s for s, _, _ in tables}):
                output.write(f"CREATE SCHEMA IF NOT EXISTS {_ident(schema)};\n")
            constraints, indexes, foreign_keys = [], [], []
            for schema, table, oid in tables:
                qualified = f"{_ident(schema)}.{_ident(table)}"
                cursor.execute("""
                    SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                           pg_get_expr(d.adbin, d.adrelid), a.attgenerated,
                           pg_get_serial_sequence(%s, a.attname)
                    FROM pg_attribute a
                    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                    WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
                    ORDER BY a.attnum
                """, (qualified, oid))
                definitions, names, sequences = [], [], []
                for name, type_name, not_null, default, generated, sequence in cursor.fetchall():
                    quoted = _ident(name)
                    definition = f"{quoted} {type_name}"
                    if not generated:
                        names.append(quoted)
                    if sequence:
                        # PostgreSQL returns a quoted identifier, including the schema if needed.
                        cursor.execute(f"SELECT last_value, is_called FROM {sequence}")
                        value, called = cursor.fetchone()
                        literal = cursor.mogrify("%s", (sequence,)).decode("utf-8")
                        output.write(f"CREATE SEQUENCE {sequence};\n")
                        definition += f" DEFAULT nextval({literal}::regclass)"
                        sequences.append(f"ALTER SEQUENCE {sequence} OWNED BY {qualified}.{quoted};\n"
                                         f"SELECT setval({literal}, {int(value)}, {str(called).lower()});\n")
                    elif generated:
                        definition += f" GENERATED ALWAYS AS ({default}) STORED"
                    elif default:
                        definition += f" DEFAULT {default}"
                    definitions.append(definition + (" NOT NULL" if not_null else ""))
                output.write(f"CREATE TABLE {qualified} (\n  " + ",\n  ".join(definitions) + "\n);\n")
                output.writelines(sequences)
                target = f"{qualified} ({', '.join(names)})"
                output.write(f"COPY {target} FROM STDIN;\n")
                cursor.copy_expert(f"COPY {target} TO STDOUT", output)
                output.write("\\.\n")
                cursor.execute("""
                    SELECT conname, contype, pg_get_constraintdef(oid)
                    FROM pg_constraint WHERE conrelid = %s AND contype IN ('p','u','c','x','f')
                """, (oid,))
                for name, kind, definition in cursor.fetchall():
                    destination = foreign_keys if kind == 'f' else constraints
                    destination.append(f"ALTER TABLE {qualified} ADD CONSTRAINT {_ident(name)} {definition};\n")
                cursor.execute("""
                    SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i
                    WHERE i.indrelid = %s AND i.indisvalid AND NOT EXISTS (
                        SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid
                          AND c.contype IN ('p','u','x'))
                """, (oid,))
                indexes.extend(row[0] + ";\n" for row in cursor.fetchall())
            output.writelines(constraints)
            output.writelines(indexes)
            output.writelines(foreign_keys)
            output.write("COMMIT;\n")
    finally:
        connection.close()


def create_database_backup() -> tuple[str, int]:
    """Create a compressed plain SQL dump containing every database object/data row."""
    database_url = getattr(settings, "DATABASE_URL", None) or os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL غير مضبوط")
    pg_dump = os.getenv("PG_DUMP_PATH") or shutil.which("pg_dump")
    temp_dir = Path(tempfile.mkdtemp(prefix="jude_backup_"))
    sql_path = temp_dir / "database.sql"
    archive_path = temp_dir / _backup_name()
    try:
        dumped = False
        if pg_dump:
            command = [
                pg_dump, "--dbname", database_url, "--format=plain", "--no-password",
                "--no-owner", "--no-privileges", "--encoding=UTF8",
                "--file", str(sql_path),
            ]
            try:
                result = subprocess.run(command, capture_output=True, timeout=900)
                dumped = result.returncode == 0 and sql_path.exists() and sql_path.stat().st_size > 0
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("pg_dump unavailable (%s)", type(exc).__name__)
        if not dumped:
            logger.warning("Using portable PostgreSQL table backup")
            _portable_sql_dump(database_url, sql_path)
        if sql_path.stat().st_size == 0:
            raise RuntimeError("Empty SQL dump")
        with sql_path.open("rb") as source, gzip.open(archive_path, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        size = archive_path.stat().st_size
        if size <= 0:
            raise RuntimeError("ملف النسخ الناتج فارغ")
        return str(archive_path), size
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_backup_file(path: str) -> None:
    path_obj = Path(path)
    shutil.rmtree(path_obj.parent, ignore_errors=True)


def _progress_bar(percent: int, width: int = 20) -> str:
    percent = max(0, min(100, int(percent)))
    filled = round(width * percent / 100)
    return f"[{'█' * filled}{'░' * (width - filled)}] {percent}%"


def progress_text(percent: int, stage: str) -> str:
    return (
        "🗄️ <b>النسخ الاحتياطي لقاعدة البيانات</b>\n\n"
        "⏳ <b>عم نجهّز النسخة ونرسلها بأمان.</b>\n\n"
        f"{_progress_bar(percent)}\n"
        f"🔄 <b>المرحلة:</b> {html.escape(stage)}\n\n"
        "📦 رح تشمل النسخة <b>جميع الجداول والبيانات</b>."
    )


PART_BYTES = 45 * 1024 * 1024


async def _progress(message, text):
    if message:
        try:
            await message.edit_text(text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Backup progress unavailable (%s)", type(exc).__name__)


async def _deliver(bot, path, size, trigger, destination):
    archive = Path(path)
    count = (size + PART_BYTES - 1) // PART_BYTES
    caption = (
        "🗄️ <b>نسخة احتياطية لقاعدة بيانات جود</b>\n"
        f"📅 <code>{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}</code>\n"
        f"📦 الحجم المضغوط <code>{size / (1024 * 1024):.2f} MB</code>\n"
        f"🔁 المصدر <code>{html.escape(trigger)}</code>"
    )
    with archive.open("rb") as source:
        for index in range(1, count + 1):
            part, label = archive, caption
            if count > 1:
                part = archive.with_name(f"{archive.name}.{index:03d}")
                data = await asyncio.to_thread(source.read, PART_BYTES)
                await asyncio.to_thread(part.write_bytes, data)
                del data
                label += (f"\n📎 الجزء {index} من {count}\n"
                          "احفظ كل الأجزاء بنفس المجلد وافتح الملف 001 باستخدام 7-Zip.")
            if not destination or settings.BACKUP_CHANNEL_ID != destination:
                raise RuntimeError("Backup destination changed during delivery")
            await bot.send_document(chat_id=destination, document=FSInputFile(part),
                                    caption=label, parse_mode="HTML", request_timeout=300)
            if count > 1:
                part.unlink()


async def run_backup_and_send(bot: Bot, progress_message=None, trigger: str = "يدوي") -> bool:
    if BACKUP_LOCK.locked():
        await _progress(progress_message, "⏳ في نسخة احتياطية قيد التنفيذ، جرّب بعد شوي.")
        return False
    async with BACKUP_LOCK:
        destination = settings.BACKUP_CHANNEL_ID
        if not destination:
            await _progress(progress_message, "حدّد مجموعة النسخ أولاً بأمر /setbackup داخل المجموعة.")
            return False
        path = None
        stage = "database"
        try:
            await _progress(progress_message, progress_text(20, "قراءة الجداول وضغط البيانات"))
            path, size = await asyncio.to_thread(create_database_backup)
            stage = "telegram"
            await _progress(progress_message, progress_text(85, "إرسال الملف إلى وجهة النسخ"))
            await _deliver(bot, path, size, trigger, destination)
            await _progress(progress_message, progress_text(100, "اكتمل النسخ والإرسال بنجاح ✅"))
            return True
        except Exception as exc:
            # Never include the DSN, dump command, or database contents in errors.
            logger.error("Backup failed at %s (%s, SQLSTATE %s)", stage, type(exc).__name__,
                         getattr(exc, "pgcode", None))
            if stage == "telegram":
                reason = "تم إنشاء النسخة وتعذّر إرسالها. تحقّق من وجهة النسخ وصلاحية البوت لنشر الملفات."
                if isinstance(exc, (TimeoutError, TelegramNetworkError)):
                    reason = "تم إنشاء النسخة وانقطع الاتصال بتيليغرام أثناء الإرسال. تحقق من وجهة النسخ قبل إعادة المحاولة."
                elif isinstance(exc, TelegramRetryAfter):
                    reason = f"تيليغرام طلب الانتظار {exc.retry_after} ثانية قبل إعادة الإرسال."
            elif isinstance(exc, OperationalError):
                reason = "تعذّر الاتصال بقاعدة البيانات أو انقطع الاتصال أثناء النسخ."
            elif isinstance(exc, OSError):
                reason = "تعذّر حفظ الملف المؤقت. تحقق من مساحة التخزين وصلاحية الكتابة."
            elif not (getattr(settings, "DATABASE_URL", None) or os.getenv("DATABASE_URL")):
                reason = "رابط قاعدة البيانات DATABASE_URL غير مضبوط."
            else:
                reason = "تعذّر تصدير الجداول. تحقق من صلاحيات القراءة وتوافق إصدار pg_dump مع PostgreSQL."
            await _progress(progress_message, "⚠️ <b>ما اكتمل النسخ الاحتياطي</b>\n\n" + reason)
            return False
        finally:
            if path:
                cleanup_backup_file(path)
