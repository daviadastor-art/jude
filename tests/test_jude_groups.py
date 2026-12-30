import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from telegram_bot import group_setup as groups, game_logs
from telegram_bot.handlers import admin


class JudeAdminTests(unittest.IsolatedAsyncioTestCase):
    def test_prize_values(self):
        for label, kind, value in [('آيفون 17','item',0),('١٬٠٠٠ ليرة','cash',1000),
                                   ('بونص 5%','charge_percent',5),('3 لفات','free_spin',3),
                                   ('5.5%','bonus_percent',None),('10% مع 5%','bonus_percent',None),
                                   ('آيفون 17','cash',None),('هدية','cash',None)]:
            self.assertEqual(admin.label_value(label,kind),value)
        self.assertEqual(admin.win_percent('٢٫٥٪'),Decimal('2.5'))
        self.assertEqual(admin.win_percent('0%'),0)
        for invalid in ['101','-1','1e5','NaN']:
            with self.assertRaises(ValueError):
                admin.win_percent(invalid)

    def test_remaining(self):
        prizes=[dict(id=i,weight=w,is_active=i!=4) for i,w in enumerate([55,25,15,0,70])]
        self.assertIn('باقي 5%',admin.wheel_summary(prizes))
        self.assertIn('باقي 30%',admin.wheel_summary(prizes,1))
        prizes[3]['weight']=5
        self.assertIn('اكتملت',admin.wheel_summary(prizes))

    async def test_authorization(self):
        msg=SimpleNamespace(from_user=SimpleNamespace(id=123),sender_chat=None,
                            chat=SimpleNamespace(type='supergroup',id=-1001),answer=AsyncMock())
        cmd=SimpleNamespace(command='setwheel')
        with patch.object(groups,'save') as save, patch.object(admin,'is_admin_user',return_value=False) as allowed:
            await groups.group_command(msg,cmd)
            save.assert_not_called()
            allowed.return_value=True
            msg.chat.type='private'
            await groups.group_command(msg,cmd)
            save.assert_not_called()
            msg.chat.type='group'
            await groups.group_command(msg,cmd)
            save.assert_called_once_with(['setwheel'],-1001,123)

    async def test_wheel_routing(self):
        bot=SimpleNamespace(send_message=AsyncMock())
        with patch.object(groups.settings,'WHEEL_GROUP_ID','-123',create=True), patch('database.repository.get_user',return_value={}):
            for r in [dict(price=100,new_balance=200),dict(spin_id=1,label='phone',prize_type='item',source='free')]:
                self.assertTrue(await game_logs.wheel_event(bot,123,dict(r,current_spins=1)))
                self.assertEqual(bot.send_message.await_args.kwargs['chat_id'],'-123')

    @unittest.skipUnless(os.getenv('JUDE_TEST_DSN'),'isolated database only')
    def test_persist_and_clear(self):
        from psycopg2.extensions import parse_dsn
        self.assertIn(parse_dsn(os.environ['JUDE_TEST_DSN'])['host'],('localhost','127.0.0.1'))
        self.assertEqual(os.environ['JUDE_TEST_DSN'],groups.settings.DATABASE_URL)
        with patch.object(groups.settings,'WHEEL_GROUP_ID',None,create=True):
            groups.load()
            groups.save(['setwheel'],-121,42)
            groups.settings.WHEEL_GROUP_ID=None
            groups.load()
            self.assertEqual(groups.settings.WHEEL_GROUP_ID,'-121')
            groups.save(['setwheel'],None,42)
            groups.load()
            self.assertIsNone(groups.settings.WHEEL_GROUP_ID)
