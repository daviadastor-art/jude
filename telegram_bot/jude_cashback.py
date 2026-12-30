import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from config import settings
from database import jude_cashback as db

log = logging.getLogger(__name__)
mail_ready = asyncio.Event()
DAYS = ['الاثنين','الثلاثاء','الأربعاء','الخميس','الجمعة','السبت','الأحد']
LABELS = {'enabled':'التعويض','daily':'اليومي','weekly':'الأسبوعي','auto':'صرف اليومي تلقائياً',
          'day':'يوم الأسبوعي','d_pct':'نسبة اليومي %','w_pct':'نسبة الأسبوعي %',
          'd_min':'أقل تعويض يومي','w_min':'أقل تعويض أسبوعي','d_max':'سقف اليومي','w_max':'سقف الأسبوعي'}


async def report(bot, body):
    for target in dict.fromkeys([getattr(settings,'REPORTS_GROUP_ID',getattr(settings,'GAME_LOG_GROUP_ID',None)),settings.ADMIN_ID]):
        if target:
            try:
                await bot.send_message(target,body,parse_mode='HTML')
                return
            except Exception:
                log.warning("Could not deliver cashback report to configured destination")


async def balance(player):
    from ichancy_api.client import ichancy_api_client
    try:
        raw = await asyncio.wait_for(ichancy_api_client.get_player_balance(player),timeout=25)
        value = Decimal(str(raw))
        if value.is_finite() and value>=0:
            return value
    except Exception:
        log.warning("iChancy balance unavailable during cashback read")
    return None


async def preview():
    with_db = db.DB.execute_query
    rows = await asyncio.to_thread(with_db,
        "SELECT player_id FROM users WHERE nullif(player_id,'') IS NOT NULL AND NOT coalesce(is_banned,false)",None,'all')
    count, total = 0, Decimal(0)
    for (player,) in rows:
        now = datetime.now(db.TZ)
        if now.hour==23 or (now.hour==22 and now.minute>=58):
            break
        value = await balance(player)
        if value is not None:
            count+=1
            total+=value
        await asyncio.sleep(.6)
    return f"📸 معاينة فقط • قُرئ {count} من {len(rows)}\nالمجموع {total:,} ل.س\nلم تتغير لقطات التعويض."


async def close(bot):
    job = await asyncio.to_thread(db.claim, datetime.now(db.TZ))
    if not job:
        return
    day,prefs,rows=job

    async def read(r):
        taken=datetime.now(db.TZ)
        amount=await balance(r['player'])
        if amount is not None:
            await asyncio.to_thread(db.save_read,day,r['uid'],r['player'],amount,taken)

    for i in range(0,len(rows),3):
        if datetime.now(db.TZ)>=db.cutoff(day)+timedelta(days=1):
            break
        await asyncio.gather(*(read(r) for r in rows[i:i+3]))
        await asyncio.sleep(1.5)
    await asyncio.to_thread(db.calculate,day,prefs,incremental=True)
    if prefs['auto'] and prefs['daily']:
        await asyncio.to_thread(db.pay,'daily',day)
    text=await asyncio.to_thread(db.finish,day,prefs)
    if rows or text:
        mail_ready.set()
    if text:
        await report(bot,text)


async def schedule(bot):
    warned_day = None
    while True:
        try:
            await close(bot)
            next_end=await asyncio.to_thread(db.next_run)
        except Exception:
            log.exception("Cashback settlement failed")
            day = (datetime.now(db.TZ)-timedelta(hours=23)).date()
            if day != warned_day:
                warned_day = day
                await report(bot,'⚠️ تعذّر إكمال دورة التعويض. ستُعاد المحاولة تلقائياً.')
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(max(0,(next_end-datetime.now(db.TZ)).total_seconds()))


async def deliver(bot):
    while True:
        try:
            rows=await asyncio.to_thread(db.batch)
            if not rows:
                for text in await asyncio.to_thread(db.delivery_report):
                    await report(bot,text)
                try:
                    pending=await asyncio.to_thread(db.DB.execute_query,
                        "SELECT 1 FROM jude_cb_mail WHERE status='ready' LIMIT 1",None,'one')
                    await asyncio.wait_for(mail_ready.wait(),timeout=60 if pending else 3600)
                except asyncio.TimeoutError:
                    pass
                mail_ready.clear()
                continue
            for row in rows:
                status='sent'
                try:
                    await bot.send_message(int(row['uid']),row['body'])
                except TelegramForbiddenError:
                    status='blocked'
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after+1)
                    status='ready' if row['tries']<4 else 'failed'
                except Exception:
                    status='ready' if row['tries']<4 else 'failed'
                await asyncio.to_thread(db.sent,row['id'],status)
                await asyncio.sleep(.065)
        except Exception:
            log.exception("Cashback notifications failed")
            await asyncio.sleep(30)


async def player_text(uid):
    prefs=await asyncio.to_thread(db.config)
    lines=['💎 <b>التعويض</b>','من 11 مساءً إلى 11 مساءً بتوقيت دمشق.','صافي الخسارة = رصيد البداية + الشحن النقدي − السحب − رصيد النهاية.']
    if not prefs['enabled']:
        lines.append('التعويض متوقف حالياً.')
    for program,name in [('daily','اليومي'),('weekly',f"الأسبوعي • {DAYS[prefs['day']]}")]:
        if not prefs[program]:
            continue
        k=program[0]
        limit=prefs[k+'_max']
        lines.append(f"{name} • {prefs[k+'_pct']}% • أقل تعويض {prefs[k+'_min']:,} ل.س" +
                     (f" • السقف {limit:,} ل.س" if limit else ''))
    lines.append("الأسبوعي يتطلب إيداعاً مؤكداً خلال الدورة وموافقة الإدارة.")
    lines.append("\n<b>آخر استحقاقاتك</b>")
    awards=await asyncio.to_thread(db.history,uid)
    for r in awards:
        name='يومي' if r['program']=='daily' else 'أسبوعي'
        status='تم الدفع' if r['paid'] else 'بانتظار التوزيع'
        lines.append(f"{r['day']} • {name} • خسارة {r['loss']:,} • تعويض {r['amount']:,} ل.س • {status}")
    if not awards:
        lines.append("لا توجد استحقاقات مسجّلة بعد.")
    return '\n'.join(lines)
