"""Jude notification destinations. Only bot admins may bind a group."""
import asyncio

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from config import settings
from database.connection import DatabaseManager as DB
from integrations import oxapay

router = Router()
ROLES = {
    'setbackup': ('BACKUP_CHANNEL_ID', 'النسخ الاحتياطية اليدوية والمجدولة'),
    'setwheel': ('WHEEL_GROUP_ID', 'شراء اللفات ونتائج العجلة'),
    'setichlog': ('GAME_LOG_GROUP_ID', 'سجل iChancy'),
    'setreports': ('REPORTS_GROUP_ID', 'التقارير والتعويضات'),
    'setalerts': ('ALERTS_GROUP_ID', 'تنبيهات الوكيل والنظام'),
    'setlogs': ('MISC_LOG_GROUP_ID', 'الإشعارات العامة'),
    'setdeposit': ('DEPOSIT_GROUP_ID', 'مراجعة الإيداعات'),
    'setdepsham': ('SHAM_CASH_REVIEW_GROUP_ID', 'إيداع شام كاش'),
    'setdepsyriatel': ('SYRIATEL_REVIEW_GROUP_ID', 'إيداع سيرياتيل'),
    'setdepwish': ('WISH_MONEY_REVIEW_GROUP_ID', 'إيداع ويش موني'),
    'setdepcrypto': ('CRYPTO_GROUP_ID', 'إيداع العملات الرقمية'),
    'setsham': ('WITHDRAWAL_GROUP_ID', 'طلبات السحب العامة'),
    'setwdwish': ('WISH_WITHDRAW_GROUP_ID', 'سحب ويش موني'),
    'setwdsham': ('SHAM_WITHDRAW_GROUP_ID', 'سحب شام كاش'),
    'setwdsyriatel': ('SYRIATEL_WITHDRAW_GROUP_ID', 'سحب سيرياتيل'),
}
HELP = '\n'.join(f'/{cmd} — {label}' for cmd, (_,label) in ROLES.items())
HELP += '\n/testgroup — اختبار الربط\n/cleargroup — فك ربط هذه المجموعة'
_lock = asyncio.Lock()


def apply(role, chat):
    attr = ROLES[role][0]
    setattr(settings, attr, chat)
    setattr(settings, attr + "_BOUND", True)
    if role == 'setdepcrypto':
        oxapay.DEPOSIT_GROUP_ID = chat


def load():
    DB.execute_query("""CREATE TABLE IF NOT EXISTS jude_notification_groups (
        role TEXT PRIMARY KEY, chat_id BIGINT, updated_by BIGINT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    for role, chat in DB.execute_query("SELECT role,chat_id FROM jude_notification_groups", fetch="all"):
        if role in ROLES:
            apply(role, str(chat) if chat else None)


def save(roles, chat, user):
    saved = DB.execute_query("""INSERT INTO jude_notification_groups(role,chat_id,updated_by)
        SELECT unnest(%s::text[]),%s,%s ON CONFLICT(role) DO UPDATE SET
        chat_id=excluded.chat_id,updated_by=excluded.updated_by,updated_at=now() RETURNING role""",
        (roles,chat,user), fetch='all')
    if not saved:
        raise RuntimeError('Group setting not saved')
    for role in roles:
        apply(role, str(chat) if chat else None)


def withdrawal_group(gateway):
    if gateway in ('sham_syp','sham_usd','sham_cash','shamcash'):
        return getattr(settings,'SHAM_WITHDRAW_GROUP_ID',None) or settings.WITHDRAWAL_GROUP_ID
    if gateway == 'wish_usd':
        return getattr(settings,'WISH_WITHDRAW_GROUP_ID',None) or settings.WITHDRAWAL_GROUP_ID
    if gateway == 'syriatel':
        return getattr(settings,'SYRIATEL_WITHDRAW_GROUP_ID',None) or settings.WITHDRAWAL_GROUP_ID
    return settings.WITHDRAWAL_GROUP_ID


@router.message(Command(*ROLES, 'groups', 'testgroup', 'cleargroup'))
async def group_command(message: Message, command):
    from telegram_bot.handlers.admin import is_admin_user
    if not message.from_user or message.sender_chat or not is_admin_user(message.from_user.id):
        return
    if command.command == 'groups' or message.chat.type not in ('group','supergroup'):
        return await message.answer('اكتب الأمر داخل المجموعة المطلوبة.\n\n'+HELP, parse_mode=None)
    chat = message.chat.id
    async with _lock:
        if command.command in ROLES:
            await asyncio.to_thread(save,[command.command],chat,message.from_user.id)
            if command.command == 'setbackup':
                reply = '✅ النسخ اليدوية والمجدولة رح توصل لهون. خَلّي المجموعة خاصة لأن الملفات فيها بيانات المستخدمين.'
            else:
                reply = '✅ ربطنا المجموعة بإشعارات '+ROLES[command.command][1]
        else:
            roles = [k for k,(attr,_) in ROLES.items() if str(getattr(settings,attr,None))==str(chat)]
            if not roles:
                reply = 'ما في إشعارات مربوطة بهالمجموعة.'
            elif command.command == 'cleargroup':
                await asyncio.to_thread(save,roles,None,message.from_user.id)
                reply = '✅ فكّينا ربط المجموعة.'
            else:
                reply = '✅ اختبار الإشعارات\n'+'\n'.join(ROLES[k][1] for k in roles)
    await message.answer(reply, parse_mode=None)
