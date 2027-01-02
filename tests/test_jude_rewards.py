"""Set JUDE_TEST_DSN to an isolated local PostgreSQL DB. No live platform calls."""
import os
import unittest
from datetime import timedelta, date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from database import jude_cashback as cb
from database import repository as repo


class WheelPhotoTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_game_charge_offers_current_balance(self):
        from telegram_bot.handlers import menu
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        for left in (0,750):
            state=AsyncMock()
            state.get_data.return_value={'game_deposit_syp':500}
            callback=SimpleNamespace(from_user=SimpleNamespace(id=723),message=AsyncMock(),
                                     answer=AsyncMock(),bot=AsyncMock())
            result=dict(success=True, cash_amount=500, total_to_game=525, bonus_amount=25,
                        bot_balance=left, game_balance=800)
            with patch.object(repo,'service_gate_status',return_value=(True,'')), \
                 patch.object(menu,'deposit_to_player_game',new=AsyncMock(return_value=result)):
                await menu.confirm_game_deposit_callback(callback,state)
            notice=callback.message.edit_text.await_args
            self.assertIn('525',notice.args[0])
            self.assertIn(f'{left} ل.س',notice.args[0])
            self.assertEqual(notice.kwargs['reply_markup'].inline_keyboard[0][0].callback_data,
                             "deposit_full_balance")

    async def test_screen_photo_is_optional(self):
        from telegram_bot.handlers import menu
        from unittest.mock import AsyncMock
        msg = AsyncMock()
        msg.photo = None
        with patch.object(repo, 'wheel_photo', side_effect=[None, 'image', None]):
            await menu._edit_wheel_message(msg,'wheel',None)
            msg.edit_text.assert_awaited_once()
            msg.edit_media.assert_not_awaited()
            await menu._edit_wheel_message(msg,'buy',None,'buy')
            self.assertEqual(msg.edit_media.await_args.kwargs['media'].caption,'buy')
            msg.photo = ['image']
            await menu._edit_wheel_message(msg,'terms',None,'terms')
            msg.answer.assert_awaited_once_with('terms',reply_markup=None,parse_mode='HTML')
            msg.delete.assert_awaited_once()


class BoundaryTests(unittest.TestCase):
    def test_payout_bounds(self):
        self.assertEqual(cb.reward(999,cb.DEFAULT,'daily'),0)
        self.assertEqual(cb.reward(1000,cb.DEFAULT,'weekly'),50)
        self.assertEqual(cb.reward(10000,dict(cb.DEFAULT,d_max=100),'daily'),100)


@unittest.skipUnless(os.getenv('JUDE_TEST_DSN'), 'requires an isolated PostgreSQL database')
class RewardsTests(unittest.TestCase):
    def setUp(self):
        from psycopg2.pool import ThreadedConnectionPool
        from psycopg2.extensions import parse_dsn
        dsn=os.environ['JUDE_TEST_DSN']
        self.assertIn(parse_dsn(dsn)['host'],('127.0.0.1','localhost'))
        schema='test_'+uuid4().hex
        pool=ThreadedConnectionPool(1,5,dsn,options='-c search_path='+schema)
        self.addCleanup(pool.closeall)
        p=patch.object(cb.DB,'_pool',pool)
        p.start()
        self.addCleanup(p.stop)
        with cb.tx() as c:
            c.execute('CREATE SCHEMA '+schema)
        def cleanup():
            with cb.tx() as c:
                c.execute('DROP SCHEMA '+schema+' CASCADE')
        self.addCleanup(cleanup)
        cb.DB.create_tables()
        with cb.tx() as c:
            c.execute("INSERT INTO users(telegram_id,player_id,bot_balance) VALUES('723','75',10000)")
            if self._testMethodName != 'test_new_defaults':
                c.execute("UPDATE wheel_prizes SET weight=0")
            c.execute("UPDATE jude_cb_config SET installed='2026-01-01'")

    def test_welcome_first_confirmation(self):
        import asyncio
        from unittest.mock import AsyncMock
        from concurrent.futures import ThreadPoolExecutor
        from telegram_bot.deposit_notice import claim_receipts, deliver_receipt
        self.assertFalse(repo.welcome_settings()['enabled'])
        self.assertFalse(repo.welcome_settings(enabled=True))
        repo.welcome_settings(amount=500)
        repo.create_user("724")
        repo.update_user_ichancy_details("724","disabled","p","e","123")
        self.assertTrue(repo.welcome_settings(enabled=True)['enabled'])
        repo.create_user("725")
        repo.update_user_ichancy_details("725","pending","p","e",None)
        self.assertEqual(repo.get_user("725")["bot_balance"],0)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _:repo.update_user_ichancy_details("725","pending","p","e","987"),range(2)))
        repo.welcome_settings(amount=900)
        repo.clear_ichancy_account_user_ids(["724","725"])
        for uid in ("724","725"):
            repo.update_user_ichancy_details(uid,"new"+uid,"p","e",uid)
        self.assertEqual(repo.get_user("724")["bot_balance"],0)
        self.assertEqual(repo.get_user("725")["bot_balance"],500)
        repo.create_user("726")
        repo.update_user_ichancy_details("726","first","p","e","1234")
        self.assertEqual(repo.get_user("726")["bot_balance"],900)
        rows=[row for row in claim_receipts() if row[-1]=="welcome"]
        self.assertEqual(len(rows),2)
        bot=AsyncMock()
        asyncio.run(deliver_receipt(bot,rows[0]))
        msg=bot.send_message.await_args.kwargs
        self.assertIn("الترحيبية",msg["text"])
        self.assertEqual(msg["reply_markup"].inline_keyboard[0][0].callback_data,"deposit_full_balance")

    def test_admin_gifts_without_any_deposit(self):
        repo.create_user("724")
        repo.create_wheel_prize("cash",60,100,"60","1")
        for token, target, count in [("single","724",1),("everyone",None,2)]:
            self.assertEqual(repo.award_spin_gift(token,"1",target,1,count),count)
            state = repo.get_wheel_user_state("724")
            self.assertEqual(state["total_deposits"],0)
            self.assertFalse(state["eligible"])
            self.assertEqual(state["current_spins"],1)
            self.assertEqual(repo.buy_wheel_spin_atomic("724")["reason"],"deposit_required")
            result = repo.spin_wheel_wallet_atomic("724")
            self.assertTrue(result["ok"])
            self.assertEqual(result["source"],"free")
            self.assertEqual(result["current_spins"],0)
            self.assertEqual(repo.spin_wheel_wallet_atomic("724")["reason"],"no_spins")
        self.assertEqual(repo.get_user("724")["bot_balance"],120)

    def test_automatic_wheel(self):
        self.assertFalse(repo.automatic_spin_settings()['welcome_spin'])
        self.assertIsNone(repo.automatic_spin_settings()['daily_since'])
        repo.automatic_spin_settings("welcome", True)
        repo.create_user("724")
        repo.update_user_ichancy_details("724","unconfirmed","p","e",None)
        self.assertEqual(repo.get_wheel_user_state("724")["free_spins"],0)
        for pid in ("123","123","456"):
            repo.update_user_ichancy_details("724","confirmed","p","e",pid)
            repo.clear_ichancy_account_user_ids(["724"])
        repo.update_user_ichancy_details("724","confirmed","p","e","789")
        self.assertEqual(repo.get_wheel_user_state("724")["free_spins"],1)
        self.assertEqual(repo.get_user("724")["bot_balance"],0)
        repo.automatic_spin_settings("welcome", False)
        repo.automatic_spin_settings("daily", True)
        self.assertEqual(repo.grant_daily_spins(),0)
        with cb.tx() as c:
            c.execute("UPDATE welcome_config SET daily_since=now()-interval '25 hours'")
            c.execute("UPDATE first_game_links SET recorded_at=now()-interval '24 hours'")
        self.assertEqual(repo.grant_daily_spins(),1)
        self.assertEqual(repo.grant_daily_spins(),0)
        self.assertEqual(repo.get_wheel_user_state("724")["free_spins"],2)
        repo.automatic_spin_settings("daily",False)
        with cb.tx() as c:
            c.execute("UPDATE first_game_links SET last_free_at=now()-interval '25 hours'")
        self.assertEqual(repo.grant_daily_spins(),0)

    def test_admin_spin_gift(self):
        import asyncio
        from unittest.mock import AsyncMock
        from telegram_bot.deposit_notice import claim_receipts, deliver_receipt
        with cb.tx() as c:
            c.execute("INSERT INTO users(telegram_id,is_banned) VALUES ('724',false),('725',true)")
        self.assertEqual(repo.spin_gift_count(),2)
        self.assertEqual(repo.award_spin_gift("one","1","723",2,1),1)
        self.assertEqual(repo.award_spin_gift("bad","1",None,1,3),0)
        self.assertEqual(repo.award_spin_gift("all","1",None,1,2),2)
        self.assertEqual(repo.award_spin_gift("all","1",None,1,2),0)
        for uid,n in [('723',3),('724',1),('725',0)]:
            self.assertEqual(repo.get_wheel_user_state(uid)['free_spins'],n)
        notices=[r for r in claim_receipts() if r[-1]=='spins']
        self.assertEqual(len(notices),3)
        bot=AsyncMock()
        asyncio.run(deliver_receipt(bot,notices[0]))
        self.assertEqual(bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data,'wheel_menu')

    def test_receipt_on_committed_credits_only(self):
        import asyncio
        from unittest.mock import AsyncMock
        from telegram_bot.deposit_notice import claim_receipts, deliver_receipt
        with cb.tx() as c:
            c.execute("DELETE FROM wallet_receipts")
            c.execute("UPDATE users SET bot_balance=bot_balance-10 WHERE telegram_id='723'")
            c.execute("""INSERT INTO transactions(user_telegram_id,type,amount,status)
                         VALUES('723','deposit_bot',500,'pending') RETURNING id""")
            tid = c.fetchone()['id']
        self.assertTrue(repo.approve_deposit_atomic('723',500,50,tid,'manual')['ok'])
        with self.assertRaises(ValueError), cb.tx() as c:
            c.execute("UPDATE users SET bot_balance=bot_balance+300 WHERE telegram_id='723'")
            raise ValueError()
        self.assertFalse(claim_receipts())
        repo.adjust_user_bot_balance('723',100)
        rows = claim_receipts()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][1:4],('723',100,10640))
        self.assertFalse(claim_receipts())
        bot=AsyncMock()
        asyncio.run(deliver_receipt(bot,rows[0]))
        notice=bot.send_message.await_args.kwargs
        self.assertEqual(notice['chat_id'],723)
        self.assertIn("10,640",notice['text'])
        self.assertEqual(notice['reply_markup'].inline_keyboard[0][0].callback_data,"deposit_full_balance")
        with cb.tx() as c:
            c.execute("SELECT count(*) AS n FROM wallet_receipts")
            self.assertEqual(c.fetchone()['n'],0)

    def test_self_unlink_keeps_wallet_and_history(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from telegram_bot.handlers import start
        repo.update_user_ichancy_details('723','example','test','example@example.org','75')
        self.assertTrue(repo.create_gift('723',500,'KEEP')[0])
        before = repo.get_user('723')
        callback = SimpleNamespace(from_user=SimpleNamespace(id=723,username='example'),
                                   bot=AsyncMock(),message=AsyncMock(),answer=AsyncMock())
        with patch.object(start,'send_game_log_message',new=AsyncMock()) as log:
            asyncio.run(start.delete_confirm_callback(callback,AsyncMock()))
            asyncio.run(start.delete_confirm_callback(callback,AsyncMock()))
            log.assert_awaited_once()
        for key in ('ichancy_username','ichancy_password','ichancy_email','ichancy_created_at','player_id'):
            before[key] = None
        self.assertEqual(repo.get_user('723'),before)
        self.assertTrue(repo.get_gift_by_code('KEEP'))
        callback.message.edit_text.assert_awaited_once()

    def test_new_defaults(self):
        rows=repo.list_wheel_prizes()
        self.assertEqual([(r['label'],r['weight']) for r in rows],
                         list(zip(['بونص 10%','250','حظ أوفر','بونص 5%','إعادة التدوير','60','5000','بونص 3%','100','رصيد 200'],[5,0,25,15,25,8,0,22,0,0])))
        self.assertEqual(len(repo.get_wheel_user_state('723')['prizes']),10)
        self.assertTrue(repo.set_wheel_bonus(rows[3]['id'],'bonus_percent'))
        repo.delete_wheel_prize(rows[0]['id'])
        repo.update_wheel_prize(rows[1]['id'],weight=7)
        self.assertTrue(repo.set_wheel_photo('buy','a'))
        cb.DB.create_tables()
        self.assertEqual(repo.wheel_photo('buy'),'a')
        self.assertIsNone(repo.wheel_photo('menu'))
        self.assertTrue(repo.set_wheel_photo('buy',None))
        rows=repo.list_wheel_prizes()
        self.assertEqual((len(rows),rows[0]['weight'],rows[2]['prize_type']),(9,7,'bonus_percent'))

    def test_shared_gift_limit(self):
        from concurrent.futures import ThreadPoolExecutor
        with cb.tx() as c:
            c.execute("INSERT INTO users(telegram_id,bot_balance) VALUES('724',10000),('725',10000),('726',10000)")
        for uid,code in [('723','A'),('724','B'),('724','C'),('725','D')]:
            self.assertTrue(repo.create_gift(uid,500,code)[0])
        self.assertFalse(repo.create_gift('724',500,'X')[0])
        self.assertFalse(repo.redeem_gift('A','724')[0])
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda x: repo.redeem_gift(x,'723')[0],['B','C']))
        self.assertEqual(sum(results),1)
        self.assertFalse(repo.create_gift('723',500,'Y')[0])
        for code in ['A','D']:
            self.assertTrue(repo.redeem_gift(code,'726')[0])
        self.assertFalse(repo.create_gift('726',500,'Z')[0])
        left='C' if results[0] else 'B'
        self.assertFalse(repo.redeem_gift(left,'726')[0])
        with cb.tx() as c:
            c.execute("UPDATE gifts SET redeemed_at=now()-interval '1 day' WHERE receiver_telegram_id='726'")
        self.assertTrue(repo.redeem_gift(left,'726')[0])

    def test_wheel(self):
        small=repo.create_wheel_prize('item',0,0,'phone','1')
        big=repo.create_wheel_prize('cash',1000,100,'1000','1')
        self.assertTrue(small and big)
        repo.gift_wheel_spins_atomic('723',5,'1')
        rows=repo.get_wheel_user_state('723')['prizes']
        self.assertIn(small,[r['id'] for r in rows])
        self.assertEqual(repo.spin_wheel_wallet_atomic('723')['reward_amount'],1000)
        self.assertEqual(repo.get_user('723')['bot_balance'],11000)
        repo.update_wheel_prize(big,weight=0)
        repo.update_wheel_prize(small,weight=100)
        self.assertEqual(repo.spin_wheel_wallet_atomic('723')['prize_type'],'item')
        self.assertEqual(repo.get_user('723')['bot_balance'],11000)
        self.assertTrue(repo.delete_wheel_prize(small))
        default=rows[0]['id']
        repo.delete_wheel_prize(default)
        cb.DB.create_tables()
        self.assertFalse({small,default} & {r['id'] for r in repo.list_wheel_prizes()})
        self.assertFalse(repo.spin_wheel_wallet_atomic('723')['ok'])
        self.assertEqual(repo.get_wheel_user_state('723')['current_spins'],3)
        repo.create_wheel_prize('charge_percent',10,100,'10%','1')
        self.assertTrue(repo.spin_wheel_wallet_atomic('723')['ok'])
        with patch.object(repo,'calculate_game_bonus_for_deposit',return_value=0):
            row=repo.reserve_game_deposit_atomic('723',1000,'75')
            self.assertEqual(row['total_to_game'],1100)
            repo.revert_game_transaction(row['tx_id'])
            self.assertEqual(repo.get_user('723')['wheel_charge_pct'],10)
            row=repo.reserve_game_deposit_atomic('723',1000,'75')
            repo.confirm_reserved_game_deposit(row['tx_id'],1100)
            self.assertEqual(repo.get_user('723')['wheel_charge_pct'],0)

    def test_close(self):
        day=date(2026,12,27)
        end=cb.cutoff(day)
        with cb.tx() as c:
            for kind,amt,minutes,before in [('deposit_bot',5000,-2,None),('deposit_to_game',5000,-1,100),('withdraw_from_game',1000,-.5,1100),('deposit_to_game',9000,0,100)]:
                c.execute("""INSERT INTO transactions(user_telegram_id,type,amount,status,created_at,cb_before,cb_player)
                             VALUES ('723',%s,%s,'completed',%s,%s,'75')""",(kind,amt,end+timedelta(minutes=minutes),before))
        _,prefs,rows=cb.claim(end)
        self.assertEqual(len(rows),1)
        self.assertIsNone(cb.claim(end))
        cb.save_read(day,'723','75',Decimal(9100),end+timedelta(seconds=30))
        for _ in range(2):
            cb.calculate(day,prefs)
            cb.pay('daily',day)
        self.assertEqual(repo.get_user('723')['bot_balance'],10200)
        self.assertEqual(cb.history()['weekly'],(1,200))
        self.assertEqual(cb.pay('weekly',expected=(1,200)),(1,200))
        self.assertEqual(cb.pay('weekly'),(0,0))
        self.assertTrue(cb.finish(day,prefs))
        self.assertIsNone(cb.finish(day,prefs))
        self.assertEqual(len(cb.batch()),3)
        self.assertEqual(cb.batch(),[])
        self.assertEqual(repo.get_user('723')['bot_balance'],10400)


        self.assertEqual(len(cb.archive(True,0)),2)
        self.assertEqual(cb.weekly_card('723')['expected_cashback'],200)
        self.assertEqual(cb.recalculate('daily'),(0,0))
        self.assertEqual(repo.get_cashback_stats()['total_paid'],200)

    def test_retry_only_missing_and_notify_once(self):
        day = date(2026,12,30)
        end = cb.cutoff(day)
        with cb.tx() as c:
            c.execute("""INSERT INTO users(telegram_id,player_id,game_balance)
                         SELECT i::text,(i+1000)::text,1000 FROM generate_series(1,74) i""")
        _, prefs, rows = cb.claim(end)
        self.assertEqual(len(rows),74)
        with cb.tx() as c:
            c.execute("""UPDATE jude_cb_reads SET balance=0,taken=%s
                         WHERE day=%s AND uid::int<=61""",(end,day))
            c.execute("""INSERT INTO jude_cb_reads(day,uid,player,balance,taken)
                         SELECT %s,uid,player,1000,%s FROM jude_cb_reads WHERE day=%s""",
                      (day-timedelta(days=1),end-timedelta(days=1),day))
        self.assertEqual(cb.calculate(day,prefs,incremental=True),(61,3050))
        self.assertEqual(cb.pay('daily',day),(61,3050))
        self.assertIn('13',cb.finish(day,prefs,end))
        cb.DB.create_tables()
        later=end+timedelta(minutes=5)
        _,_,retry=cb.claim(later)
        self.assertEqual({r['uid'] for r in retry},{str(i) for i in range(62,75)})
        with patch.object(cb,'breakdown',side_effect=AssertionError('reprocessed')):
            self.assertEqual(cb.calculate(day,prefs,incremental=True),(0,0))
        self.assertIsNone(cb.finish(day,prefs,later))
        later+=timedelta(minutes=5)
        _,_,retry=cb.claim(later)
        cb.save_read(day,'62','1062',Decimal(0),later)
        self.assertEqual(cb.calculate(day,prefs,incremental=True),(1,50))
        self.assertIsNone(cb.finish(day,prefs,later))
        later+=timedelta(minutes=5)
        _,_,retry=cb.claim(later)
        self.assertEqual(len(retry),12)
        for r in retry:
            cb.save_read(day,r['uid'],r['player'],Decimal(0),later)
        self.assertEqual(cb.calculate(day,prefs,incremental=True),(12,600))
        self.assertEqual(cb.pay('daily',day),(13,650))
        self.assertEqual(cb.pay('daily',day),(0,0))
        self.assertIn('74 من 74',cb.finish(day,prefs,later))
        self.assertIsNone(cb.finish(day,prefs,later))
        self.assertIsNone(cb.claim(later+timedelta(minutes=5)))

    def test_incomplete_resume_and_manual(self):
        day=date(2026,12,28)
        end=cb.cutoff(day)
        cb.config('auto',False)
        with cb.tx() as c:
            c.execute("UPDATE users SET game_balance=10000 WHERE telegram_id='723'")
            c.execute("INSERT INTO jude_cb_reads VALUES (%s,'723','75',10000,%s)",(day-timedelta(days=1),end-timedelta(days=1)))
        _,prefs,rows=cb.claim(end)
        self.assertFalse(prefs['auto'])
        self.assertIn('5',cb.finish(day,prefs,now=end))
        _,_,rows=cb.claim(end+timedelta(minutes=6))
        self.assertEqual(len(rows),1)
        cb.save_read(day,'723','75',Decimal(5000),end+timedelta(minutes=6))
        self.assertEqual(cb.calculate(day,prefs),(1,250))
        self.assertEqual(repo.get_user('723')['bot_balance'],10000)
        self.assertIsNone(cb.pay('daily',expected=(2,500)))
        self.assertEqual(cb.pay('daily',expected=(1,250)),(1,250))
        self.assertEqual(repo.get_user('723')['bot_balance'],10250)
        self.assertTrue(cb.finish(day,prefs))

    def test_deposit_instant_and_item(self):
        repo.gift_wheel_spins_atomic('723',2,'1')
        pid=repo.create_wheel_prize('bonus_percent',7,100,'bonus','1')
        self.assertTrue(repo.spin_wheel_wallet_atomic('723')['ok'])
        self.assertEqual(repo.get_user('723')['wheel_bonus_percent'],7)
        repo.update_wheel_prize(pid,label='')
        repo.create_wheel_prize('bot_balance_percent',10,100,'instant','1')
        self.assertEqual(repo.spin_wheel_wallet_atomic('723')['reward_amount'],1000)
        self.assertEqual(repo.get_user('723')['bot_balance'],11000)


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_card(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from telegram_bot.handlers import start
        from ichancy_api.client import ichancy_api_client
        user=dict(telegram_id='723',player_id='75',ichancy_username='u&u',ichancy_password='a<b',bot_balance=900)
        message=SimpleNamespace(chat=SimpleNamespace(type='group',id=-100),answer=AsyncMock())
        with patch.object(start.repo,'get_user',return_value=user),patch.object(start,'get_user_menu_keyboard',return_value=None),patch.object(ichancy_api_client,'get_player_balance',new=AsyncMock(return_value=111)):
            await start.show_main_menu(message,723)
            message.answer.assert_not_awaited()
            message.chat.type='private'
            message.chat.id=723
            await start.show_main_menu(message,723)
            text=message.answer.await_args.args[0]
            self.assertIn('a&lt;b',text)
            self.assertIn('u&amp;u',text)
            self.assertIn('111',text)
            self.assertIn('900',text)
            self.assertEqual(len(text.splitlines())-text.splitlines().count(''),5)

    async def test_wizard(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.context import FSMContext
        from telegram_bot.handlers import admin
        state=FSMContext(MemoryStorage(),StorageKey(bot_id=10,chat_id=1,user_id=1))
        who=SimpleNamespace(id=1)
        m=SimpleNamespace(from_user=who,text='Phone',answer=AsyncMock(),edit_text=AsyncMock())
        c=SimpleNamespace(from_user=who,message=m,answer=AsyncMock(),data='adm_wheel_type_item')
        with patch.object(admin,'is_admin_user',return_value=True),patch.object(admin.repo,'create_wheel_prize',return_value=123) as create:
            await admin.adm_wheel_add_callback(c,state)
            await admin.process_wheel_prize_label(m,state)
            await admin.adm_wheel_type_callback(c,state)
            m.text='0'
            await admin.process_wheel_prize_weight(m,state)
            create.assert_called_once_with('item',0,0.0,'Phone',1)
