"""Closed 23:00 Damascus periods. Monetary values are whole new Syrian pounds."""
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from psycopg2.extras import Json, RealDictCursor
from database.connection import DatabaseManager as DB

TZ = timezone(timedelta(hours=3))
DEFAULT = dict(enabled=True, auto=True, daily=True, weekly=True, day=6,
               d_pct=5, d_min=50, d_max=0, w_pct=5, w_min=50, w_max=0)

cashback_schema = [
    """CREATE TABLE IF NOT EXISTS jude_cb_config (
        id int PRIMARY KEY, prefs jsonb NOT NULL DEFAULT '{}', installed timestamptz NOT NULL DEFAULT now())""",
    """INSERT INTO jude_cb_config(id,prefs)
       VALUES(1,jsonb_build_object('enabled',coalesce((select cashback_enabled from user_features_settings where id=1),true)))
       ON CONFLICT DO NOTHING""",
    """CREATE TABLE IF NOT EXISTS jude_cb_runs (
        day date PRIMARY KEY, prefs jsonb NOT NULL, finished boolean DEFAULT false,
        retry timestamptz NOT NULL DEFAULT now(), announced boolean DEFAULT false)""",
    """CREATE TABLE IF NOT EXISTS jude_cb_reads (
        day date NOT NULL, uid text NOT NULL, player text NOT NULL,
        balance numeric, taken timestamptz, PRIMARY KEY(day,uid))""",
    # Existing partial runs already emitted the old five-minute report.
    "ALTER TABLE jude_cb_runs ADD COLUMN IF NOT EXISTS retry_notified boolean NOT NULL DEFAULT true",
    "ALTER TABLE jude_cb_reads ADD COLUMN IF NOT EXISTS calculated boolean NOT NULL DEFAULT false",
    """CREATE TABLE IF NOT EXISTS jude_cb_awards (
        day date NOT NULL, uid text NOT NULL, program text NOT NULL, loss bigint NOT NULL,
        amount bigint NOT NULL, paid timestamptz, PRIMARY KEY(day,uid,program))""",
    """CREATE TABLE IF NOT EXISTS jude_cb_mail (
        id bigserial PRIMARY KEY, day date NOT NULL, uid text NOT NULL, kind text NOT NULL,
        body text NOT NULL, status text DEFAULT 'ready', retry timestamptz DEFAULT now(),
        tries int DEFAULT 0, UNIQUE(day,uid,kind))""",
    "CREATE INDEX IF NOT EXISTS jude_cb_queue ON jude_cb_mail(retry,id) WHERE status='ready'",
    "CREATE INDEX IF NOT EXISTS jude_cb_flow ON transactions(user_telegram_id, (coalesce(reviewed_at,created_at)))"
]


@contextmanager
def tx():
    conn = DB.get_connection()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as c:
            yield c
    finally:
        DB.put_connection(conn)


def cutoff(day):
    return datetime.combine(day, time(23), TZ)


def config(key=None, value=None):
    with tx() as c:
        if key is not None:
            if key not in DEFAULT:
                raise ValueError(key)
            c.execute("UPDATE jude_cb_config SET prefs=prefs || %s WHERE id=1", (Json({key:value}),))
        c.execute("SELECT prefs FROM jude_cb_config WHERE id=1")
        return DEFAULT | c.fetchone()['prefs']


def record_before(number, player, balance):
    if balance is None:
        return
    with tx() as c:
        c.execute("""UPDATE transactions SET cb_before=%s, cb_player=%s
                     WHERE id=%s AND status='pending' AND cb_before IS NULL""",
                  (balance, str(player), number))


def claim(now):
    """Freeze participants and settings once. A lease also covers overlapping deploys."""
    day = (now.astimezone(TZ) - timedelta(hours=23)).date()
    end = cutoff(day)
    with tx() as c:
        c.execute("SELECT * FROM jude_cb_config WHERE id=1 FOR UPDATE")
        row = c.fetchone()
        prefs = DEFAULT | row['prefs']
        if not prefs['enabled'] or row['installed'] > end:
            return
        c.execute("""INSERT INTO jude_cb_runs(day,prefs,retry,retry_notified) VALUES (%s,%s,%s,false)
                     ON CONFLICT DO NOTHING RETURNING day""", (day,Json(prefs),now))
        if c.fetchone():
            c.execute("""INSERT INTO jude_cb_reads(day,uid,player)
               SELECT %s,u.telegram_id,u.player_id FROM users u WHERE nullif(u.player_id,'') IS NOT NULL
               AND NOT coalesce(u.is_banned,false) AND (
                 coalesce(u.game_balance,0)>0 OR EXISTS (SELECT 1 FROM jude_cb_reads r
                   WHERE r.uid=u.telegram_id AND r.day=%s AND r.balance>0)
                 OR EXISTS (SELECT 1 FROM transactions t WHERE t.user_telegram_id=u.telegram_id
                    AND type IN ('deposit_bot','deposit_to_game','withdraw_from_game')
                    AND status IN ('completed','approved') AND coalesce(reviewed_at,created_at)>=%s
                    AND coalesce(reviewed_at,created_at)<%s))""",
                      (day,day-timedelta(days=1),end-timedelta(days=7),end))
        c.execute("""UPDATE jude_cb_runs SET retry=%s WHERE day=%s AND NOT finished AND retry<=%s
                     RETURNING prefs""",(now+timedelta(minutes=5),day,now))
        run = c.fetchone()
        if not run:
            return
        c.execute("SELECT uid,player FROM jude_cb_reads WHERE day=%s AND balance IS NULL ORDER BY uid",(day,))
        return day, run['prefs'], c.fetchall()


def save_read(day, uid, player, balance, taken):
    if not balance.is_finite() or balance < 0 or not cutoff(day) <= taken < cutoff(day)+timedelta(days=1):
        return
    with tx() as c:
        c.execute("""UPDATE jude_cb_reads SET balance=%s,taken=%s
            WHERE day=%s AND uid=%s AND player=%s AND balance IS NULL""",(balance,taken,day,uid,player))


def breakdown(c, day, uid, days):
    start = day - timedelta(days=days)
    c.execute("SELECT * FROM jude_cb_reads WHERE uid=%s AND day IN (%s,%s) AND balance IS NOT NULL",
              (uid,start,day))
    reads = {r['day']:r for r in c.fetchall()}
    a,b = reads.get(start),reads.get(day)
    if not b or (a and a['player'] != b['player']):
        return
    c.execute("""SELECT type,coalesce(reviewed_at,created_at) AS at,created_at,cb_before,cb_player,
                  coalesce(original_amount,amount) AS cash,coalesce(converted_amount_syp,amount) AS returned
              FROM transactions WHERE user_telegram_id=%s AND status IN ('approved','completed')
              AND type IN ('deposit_bot','deposit_to_game','withdraw_from_game')
              AND coalesce(reviewed_at,created_at)>=%s AND coalesce(reviewed_at,created_at)<%s
              ORDER BY coalesce(reviewed_at,created_at),id""",(uid,cutoff(start),b['taken']))
    flows = c.fetchall()
    if days==7 and not any(r['type']=='deposit_bot' and r['at']<cutoff(day) for r in flows):
        return
    moves = [r for r in flows if r['type']!='deposit_bot']
    if any(r['cb_player'] and r['cb_player']!=b['player'] for r in moves):
        return
    inside = [r for r in moves if r['at']<cutoff(day)]
    later = next((r for r in moves if r['at']>=cutoff(day)),None)
    close = later['cb_before'] if later else b['balance']
    charge = sum(r['cash'] or 0 for r in inside if r['type']=='deposit_to_game')
    withdrawn = sum(r['returned'] or 0 for r in inside if r['type']=='withdraw_from_game')
    if not a and not charge:
        return
    opening = a['balance'] if a else None
    if inside and (not a or inside[0]['created_at']<a['taken']):
        opening = inside[0]['cb_before']
    if opening is None or close is None:
        return
    return dict(opening=opening,charged=charge,withdrawn=withdrawn,closing=close,
                loss=max(0,int(opening+charge-withdrawn-close)))


def reward(loss, prefs, program):
    prefix = program[0]+'_'
    amount = int(Decimal(loss)*Decimal(str(prefs[prefix+'pct']))/100)
    amount = min(amount,prefs[prefix+'max'] or amount)
    return amount if amount>=prefs[prefix+'min'] else 0


def calculate(day, prefs, only=None, *, incremental=False):
    """Automatic retries process new reads. Manual recalculation still scans the period."""
    if incremental and only:
        raise ValueError("Incremental calculation must cover all programs")
    count=total=0
    with tx() as c:
        c.execute("SELECT pg_advisory_xact_lock(514273)")
        c.execute("""SELECT uid FROM jude_cb_reads WHERE day=%s AND balance IS NOT NULL
                     AND (NOT %s OR NOT calculated)""", (day,incremental))
        users = c.fetchall()
        for program, days in [('daily',1),('weekly',7)]:
            if (only and only!=program) or not prefs[program] or (days==7 and day.weekday()!=prefs['day']):
                continue
            for row in users:
                uid = row['uid']
                detail = breakdown(c,day,uid,days)
                if not detail:
                    continue
                amount = reward(detail['loss'],prefs,program)
                if not amount:
                    continue
                if days==7:
                    c.execute("""SELECT 1 FROM jude_cb_awards WHERE uid=%s AND program='weekly'
                               AND abs(day-%s)<7 UNION ALL SELECT 1 FROM cashback_payouts
                               WHERE telegram_id=%s AND week_end>=%s LIMIT 1""",
                              (uid,day,uid,day-timedelta(days=6)))
                    if c.fetchone():
                        continue
                c.execute("""INSERT INTO jude_cb_awards(day,uid,program,loss,amount)
                    VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",(day,uid,program,detail['loss'],amount))
                if c.rowcount:
                    count+=1
                    total+=amount
        if incremental and users:
            # Mark exactly this batch in the awards transaction, even for zero losses.
            c.execute("""UPDATE jude_cb_reads SET calculated=true
                         WHERE day=%s AND uid=ANY(%s)""",(day,[r['uid'] for r in users]))
    return count,total


def pay(program,day=None,expected=None,uid=None):
    count=total=0
    with tx() as c:
        c.execute("""SELECT * FROM jude_cb_awards WHERE program=%s AND paid IS NULL
                    AND (%s::date IS NULL OR day=%s) AND (%s::text IS NULL OR uid=%s) ORDER BY uid,day FOR UPDATE""",(program,day,day,uid,uid))
        rows=c.fetchall()
        if expected is not None and tuple(expected)!=(len(rows),sum(r['amount'] for r in rows)):
            return None
        for r in rows:
            c.execute("""UPDATE users SET bot_balance=coalesce(bot_balance,0)+%s
                         WHERE telegram_id=%s RETURNING bot_balance""",(r['amount'],r['uid']))
            user=c.fetchone()
            if not user:
                continue
            c.execute("UPDATE jude_cb_awards SET paid=now() WHERE day=%s AND uid=%s AND program=%s",
                      (r['day'],r['uid'],program))
            name='اليومي' if program=='daily' else 'الأسبوعي'
            body=(f"💎 أضفنا تعويضك {name} لدورة {r['day']} إلى رصيد البوت.\n"
                  f"صافي الخسارة: {r['loss']:,} ل.س\nالتعويض: {r['amount']:,} ل.س\n"
                  f"رصيدك الآن: {user['bot_balance']:,} ل.س")
            c.execute("INSERT INTO jude_cb_mail(day,uid,kind,body) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (r['day'],r['uid'],program,body))
            count+=1
            total+=r['amount']
    return count,total


def finish(day,prefs,now=None):
    now=now or datetime.now(TZ)
    with tx() as c:
        c.execute("SELECT * FROM jude_cb_runs WHERE day=%s FOR UPDATE",(day,))
        run = c.fetchone()
        if run['finished']:
            return
        c.execute("SELECT count(*) n,count(balance) ok,sum(balance) bal FROM jude_cb_reads WHERE day=%s",(day,))
        stats=c.fetchone()
        missing = stats['n'] - stats['ok']
        if missing:
            c.execute("""UPDATE jude_cb_runs SET retry=%s,retry_notified=true WHERE day=%s""",
                      (now+timedelta(minutes=5),day))
            if run['retry_notified']:
                return
            return (f"💎 تعويض {day} • قرأنا {stats['ok']} من {stats['n']}.\n"
                    f"رح نعيد قراءة {missing} حساب فقط كل 5 دقائق.")
        c.execute("""SELECT program,count(*) n,sum(amount) amount,count(paid) paid FROM jude_cb_awards
                     WHERE day=%s GROUP BY program""",(day,))
        awards=c.fetchall()
        report=[f"💎 دورة التعويض • {day} الساعة 23:00 بتوقيت دمشق",
                f"📸 قراءات iChancy: {stats['ok']} من {stats['n']} • المجموع {(stats['bal'] or 0):,} ل.س"]
        for r in awards:
            name='اليومي' if r['program']=='daily' else 'الأسبوعي'
            report.append(f"{name}: {r['n']} مستحق • {r['amount']:,} ل.س • تم الدفع لـ {r['paid']}")
        c.execute("UPDATE jude_cb_runs SET finished=true WHERE day=%s",(day,))
        if prefs['auto'] and prefs['daily']:
            body=(f"💎 اكتمل حساب التعويض اليومي لدورة {day} الساعة 11 مساءً بتوقيت دمشق.\n"
                  "أُضيفت المبالغ المستحقة إلى رصيد البوت. راجع التفاصيل من زر التعويض.")
            c.execute("""INSERT INTO jude_cb_mail(day,uid,kind,body)
                       SELECT %s,telegram_id,'all',%s FROM users WHERE NOT coalesce(is_banned,false)
                       AND telegram_id ~ '^[0-9]+$' ON CONFLICT DO NOTHING""",(day,body))
        return '\n'.join(report)


def next_run():
    """When idle let the Neon database sleep until the next boundary."""
    now=datetime.now(TZ)
    day=(now-timedelta(hours=23)).date()
    boundary=cutoff(day)
    with tx() as c:
        c.execute("SELECT finished,retry FROM jude_cb_runs WHERE day=%s",(day,))
        run=c.fetchone()
    if run and not run['finished']:
        return min(boundary+timedelta(days=1),max(now+timedelta(seconds=5),run['retry']))
    return boundary+timedelta(days=1)


def batch():
    with tx() as c:
        c.execute("""UPDATE jude_cb_mail SET retry=now()+interval '5 minutes',tries=tries+1
                  WHERE id IN (SELECT id FROM jude_cb_mail WHERE status='ready' AND retry<=now()
                  ORDER BY (kind='all'),id LIMIT 15 FOR UPDATE SKIP LOCKED) RETURNING *""")
        return c.fetchall()


def sent(number,status):
    with tx() as c:
        c.execute("UPDATE jude_cb_mail SET status=%s,retry=now()+interval '1 minute' WHERE id=%s",(status,number))


def delivery_report():
    with tx() as c:
        c.execute("""UPDATE jude_cb_runs r SET announced=true WHERE finished AND NOT announced
            AND EXISTS (SELECT 1 FROM jude_cb_mail m WHERE m.day=r.day AND kind='all')
            AND NOT EXISTS (SELECT 1 FROM jude_cb_mail m WHERE m.day=r.day AND status='ready')
            RETURNING day""")
        days=c.fetchall()
        lines=[]
        for d in days:
            c.execute("""SELECT status,count(*) n FROM jude_cb_mail WHERE day=%s AND kind='all'
                         GROUP BY status""",(d['day'],))
            counts={r['status']:r['n'] for r in c.fetchall()}
            lines.append(f"📣 إعلان التعويض {d['day']} • أُرسل {counts.get('sent',0)} • محظور {counts.get('blocked',0)} • تعذّر {counts.get('failed',0)}")
        return lines


def history(uid=None):
    with tx() as c:
        if uid is None:
            c.execute("""SELECT program,count(*) n,coalesce(sum(amount),0) total FROM jude_cb_awards
                         WHERE paid IS NULL GROUP BY program""")
            return {r['program']:(r['n'],r['total']) for r in c.fetchall()}
        c.execute("SELECT * FROM jude_cb_awards WHERE uid=%s ORDER BY day DESC LIMIT 10",(str(uid),))
        return c.fetchall()



def recalculate(program):
    prefs=config()
    if not prefs['enabled'] or not prefs[program]:
        return None
    with tx() as c:
        c.execute("SELECT max(day) d FROM jude_cb_runs WHERE finished")
        day=c.fetchone()['d']
    if not day:
        return None
    if program=='weekly':
        day-=timedelta(days=(day.weekday()-prefs['day'])%7)
    return calculate(day,prefs,program)


def archive(paid,offset):
    with tx() as c:
        if paid:
            c.execute("""SELECT a.*,u.ichancy_username FROM jude_cb_awards a LEFT JOIN users u ON a.uid=u.telegram_id
                        WHERE paid IS NOT NULL ORDER BY paid DESC,a.uid,program LIMIT 9 OFFSET %s""",(offset,))
        else:
            c.execute("""SELECT r.*,u.ichancy_username FROM jude_cb_reads r LEFT JOIN users u ON r.uid=u.telegram_id
                        ORDER BY day DESC,r.uid LIMIT 9 OFFSET %s""",(offset,))
        rows=c.fetchall()
        if paid:
            for r in rows[:8]:
                r['detail']=breakdown(c,r['day'],r['uid'],1 if r['program']=='daily' else 7)
        return rows


def weekly_card(uid):
    prefs=config()
    with tx() as c:
        c.execute("""SELECT max(day) AS day FROM jude_cb_runs WHERE finished
                     AND extract(isodow from day)=%s""",(prefs['day']+1,))
        day=c.fetchone()['day']
        detail=breakdown(c,day,str(uid),7) if day else None
        c.execute("SELECT * FROM jude_cb_awards WHERE uid=%s AND day=%s AND program='weekly'",(str(uid),day))
        award=c.fetchone() or {}
    return dict(enabled=prefs['enabled'] and prefs['weekly'], pct=prefs['w_pct'],minimum=prefs['w_min'],
                week_deposited=int((detail or {}).get('charged',0)),week_withdrawn=int((detail or {}).get('withdrawn',0)),
                week_net_loss=award.get('loss',(detail or {}).get('loss',0)),day=str(day) if day else '',
                expected_cashback=award.get('amount',0),already_paid=bool(award.get('paid')))
