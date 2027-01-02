import psycopg2
from psycopg2 import pool
import logging
import time
import threading
from config import settings

logger = logging.getLogger(__name__)


class DatabaseManager:
    _pool = None
    _tables_checked = False
    _pool_lock = threading.Lock()
    _last_activity = time.time()
    _settings_cache = None
    _settings_cache_time = 0
    SETTINGS_CACHE_TTL = 60

    @classmethod
    def get_bot_settings_cached(cls):
        now = time.time()
        if cls._settings_cache and (now - cls._settings_cache_time) < cls.SETTINGS_CACHE_TTL:
            return cls._settings_cache
        result = cls.execute_query_dict("SELECT * FROM bot_settings WHERE id = 1", fetch='one')
        if result:
            cls._settings_cache = result
            cls._settings_cache_time = now
        return result

    @classmethod
    def invalidate_settings_cache(cls):
        cls._settings_cache = None
        cls._settings_cache_time = 0

    @classmethod
    def initialize_pool(cls):
        if not cls._pool:
            with cls._pool_lock:
                if not cls._pool:
                    try:
                        # ✅ تحسين لـ Neon Serverless الخطة المجانية:
                        # minconn=0 يتيح لقاعدة البيانات الدخول في وضع السكون (Sleep) عند الخمول
                        # Use a small but useful pool for concurrent webhook/API
                        # requests. It remains configurable through Render.
                        minconn = int(getattr(settings, 'DB_POOL_MINCONN', 0) or 0)
                        maxconn = max(2, int(getattr(settings, 'DB_POOL_MAXCONN', 5) or 5))
                        cls._pool = pool.ThreadedConnectionPool(
                            minconn=minconn,
                            maxconn=maxconn,
                            dsn=settings.DATABASE_URL
                        )
                        logger.info(f"Database connection pool initialized successfully (min={minconn}, max={maxconn}).")
                        if not cls._tables_checked:
                            cls.create_tables()
                            cls._tables_checked = True
                    except Exception as e:
                        logger.error(f"Error initializing database pool: {e}")
                        raise e

    @classmethod
    def get_connection(cls):
        if not cls._pool:
            cls.initialize_pool()
        acquire_retries = max(1, int(getattr(settings, 'DB_ACQUIRE_RETRIES', 6) or 6))
        acquire_delay = float(getattr(settings, 'DB_ACQUIRE_DELAY_SECONDS', 0.15) or 0.15)
        for attempt in range(acquire_retries):
            conn = None
            try:
                conn = cls._pool.getconn()
                if getattr(settings, 'DB_VALIDATE_CONNECTION', False):
                    cursor = conn.cursor()
                    try:
                        cursor.execute("SELECT 1")
                    finally:
                        cursor.close()
                return conn
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
                # A single dead connection must never tear down connections
                # currently used by other requests.
                cls.discard_connection(conn)
                logger.warning("Discarding dead database connection (attempt %s/%s): %s", attempt + 1, acquire_retries, exc)
            except pool.PoolError as exc:
                # ThreadedConnectionPool is non-blocking. Wait briefly instead
                # of failing immediately while another request returns a conn.
                if attempt + 1 >= acquire_retries:
                    raise
                logger.warning("Database pool is busy; waiting for a connection (attempt %s/%s): %s", attempt + 1, acquire_retries, exc)
            except Exception:
                cls.discard_connection(conn)
                raise
            time.sleep(acquire_delay)
        raise RuntimeError("Unable to acquire a database connection")

    @classmethod
    def put_connection(cls, conn):
        if cls._pool and conn:
            try:
                cls._pool.putconn(conn)
            except Exception:
                pass

    @classmethod
    def discard_connection(cls, conn):
        """Close only one broken connection and remove it from the pool."""
        if not conn or not cls._pool:
            return
        try:
            cls._pool.putconn(conn, close=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    @classmethod
    def recreate_pool(cls):
        with cls._pool_lock:
            if cls._pool:
                try:
                    cls._pool.closeall()
                except Exception:
                    pass
                cls._pool = None
        cls.initialize_pool()

    @classmethod
    def close_idle_pool_if_needed(cls, idle_seconds=180):
        """إغلاق المسبح إذا لم يكن هناك نشاط لأكثر من 3 دقائق للسماح لقاعدة بيانات Neon بالدخول في وضع السكون السريع."""
        with cls._pool_lock:
            if not cls._pool:
                return
            # Never close a pool while one of its connections is checked out.
            in_use = len(getattr(cls._pool, '_used', {}) or {})
            if in_use == 0 and time.time() - cls._last_activity > idle_seconds:
                try:
                    logger.info(f"💤 No DB activity for {idle_seconds}s, closing pool to let Neon sleep.")
                    cls._pool.closeall()
                    cls._pool = None
                except Exception as e:
                    logger.warning(f"Failed to close idle pool: {e}")

    @classmethod
    def execute_query(cls, query, params=None, fetch=None):
        conn = None
        cursor = None
        result = None
        retry_count = 0
        started_at = time.perf_counter()
        while retry_count < 3:
            conn = None
            cursor = None
            try:
                conn = cls.get_connection()
                cursor = conn.cursor()
                cursor.execute(query, params or ())

                if fetch == 'one':
                    result = cursor.fetchone()
                elif fetch == 'all':
                    result = cursor.fetchall()

                conn.commit()
                cls._last_activity = time.time()
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as conn_err:
                logger.warning(f"Database connection lost: {conn_err}. Discarding only the failed connection and retrying...")
                cls.discard_connection(conn)
                conn = None
                retry_count += 1
                time.sleep(0.5)
            except Exception as e:
                if conn:
                    conn.rollback()
                logger.error(f"Database query execution error: {e}\nQuery: {query}")
                raise e
            finally:
                if cursor:
                    cursor.close()
                if conn:
                    cls.put_connection(conn)
        cls._log_slow_query(query, started_at)
        return result

    @classmethod
    def execute_query_dict(cls, query, params=None, fetch=None):
        conn = None
        cursor = None
        result = None
        retry_count = 0
        started_at = time.perf_counter()
        while retry_count < 3:
            conn = None
            cursor = None
            try:
                conn = cls.get_connection()
                from psycopg2.extras import RealDictCursor
                cursor = conn.cursor(cursor_factory=RealDictCursor)
                cursor.execute(query, params or ())

                if fetch == 'one':
                    result = cursor.fetchone()
                elif fetch == 'all':
                    result = cursor.fetchall()

                conn.commit()
                cls._last_activity = time.time()
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as conn_err:
                logger.warning(f"Database connection lost: {conn_err}. Discarding only the failed connection and retrying...")
                cls.discard_connection(conn)
                conn = None
                retry_count += 1
                time.sleep(0.5)
            except Exception as e:
                if conn:
                    conn.rollback()
                logger.error(f"Database query execution error: {e}")
                raise e
            finally:
                if cursor:
                    cursor.close()
                if conn:
                    cls.put_connection(conn)
        cls._log_slow_query(query, started_at)
        return result

    @classmethod
    def _log_slow_query(cls, query, started_at):
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        threshold_ms = max(0, int(getattr(settings, 'SLOW_DB_QUERY_LOG_MS', 500) or 0))
        if elapsed_ms < threshold_ms:
            return
        # Log only the SQL shape, never parameter values that may contain PII.
        query_label = " ".join(str(query).strip().split()[:5])
        logger.warning("Slow database query: %.1f ms (%s)", elapsed_ms, query_label)

    @classmethod
    def create_tables(cls):
        logger.info("Checking and creating tables if not exist...")

        users_table = """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) UNIQUE NOT NULL,
            telegram_username VARCHAR(100),
            ichancy_username VARCHAR(100) UNIQUE,
            ichancy_password VARCHAR(100),
            ichancy_email VARCHAR(150),
            player_id VARCHAR(100),
            ichancy_created_at TIMESTAMP WITH TIME ZONE,
            phone_number VARCHAR(32),
            phone_verified_at TIMESTAMP WITH TIME ZONE,
            bot_balance BIGINT DEFAULT 0,
            game_balance BIGINT DEFAULT 0,
            referred_by VARCHAR(50),
            terms_accepted BOOLEAN DEFAULT FALSE,
            is_banned BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        referrals_table = """
        CREATE TABLE IF NOT EXISTS referrals (
            id SERIAL PRIMARY KEY,
            referrer_telegram_id VARCHAR(50) NOT NULL,
            referred_telegram_id VARCHAR(50) UNIQUE NOT NULL,
            is_active BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        transactions_table = """
        CREATE TABLE IF NOT EXISTS transactions (
            id SERIAL PRIMARY KEY,
            user_telegram_id VARCHAR(50) NOT NULL,
            type VARCHAR(50) NOT NULL,
            payment_method VARCHAR(50),
            amount NUMERIC(15, 2) NOT NULL,
            transfer_number VARCHAR(255),
            status VARCHAR(50) DEFAULT 'pending',
            rejection_reason TEXT,
            reviewed_by VARCHAR(50),
            reviewed_at TIMESTAMP WITH TIME ZONE,
            original_amount NUMERIC(15, 2),
            original_currency VARCHAR(20),
            converted_amount_syp NUMERIC(15, 2),
            external_ref VARCHAR(255),
            withdraw_recipient TEXT,
            withdraw_net_amount NUMERIC(15, 2),
            withdraw_currency VARCHAR(10),
            withdraw_idempotency_key UUID,
            withdraw_transfer_state VARCHAR(20) DEFAULT 'not_applicable',
            withdraw_transfer_message TEXT,
            withdraw_preliminary_notified_at TIMESTAMP WITH TIME ZONE,
            withdraw_transfer_attempts INTEGER DEFAULT 0,
            withdraw_transfer_updated_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        alter_transactions_columns = [
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS rejection_reason TEXT;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(50);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP WITH TIME ZONE;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS original_amount NUMERIC(15, 2);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS original_currency VARCHAR(20);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS converted_amount_syp NUMERIC(15, 2);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS external_ref VARCHAR(255);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_recipient TEXT;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_net_amount NUMERIC(15, 2);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_currency VARCHAR(10);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_idempotency_key UUID;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_transfer_state VARCHAR(20) DEFAULT 'not_applicable';",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_transfer_message TEXT;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_preliminary_notified_at TIMESTAMP WITH TIME ZONE;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_transfer_attempts INTEGER DEFAULT 0;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS withdraw_transfer_updated_at TIMESTAMP WITH TIME ZONE;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS cashback_amount_syp BIGINT DEFAULT 0;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS checkin_amount_syp BIGINT DEFAULT 0;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS bonus_base_added_syp BIGINT DEFAULT 0;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS cashier_profile_id INTEGER;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS cashier_profile_name VARCHAR(120);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_destination TEXT;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS oxapay_track_id VARCHAR(120);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS oxapay_order_id VARCHAR(160);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_network VARCHAR(80);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_address TEXT;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS expected_crypto_amount NUMERIC(30, 12);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_tx_hash VARCHAR(255);",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_callback JSONB;",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS promo_amount_syp BIGINT DEFAULT 0;",
        ]

        gifts_table = """
        CREATE TABLE IF NOT EXISTS gifts (
            id SERIAL PRIMARY KEY,
            sender_telegram_id VARCHAR(50) NOT NULL,
            receiver_telegram_id VARCHAR(50),
            code VARCHAR(100) UNIQUE NOT NULL,
            amount BIGINT NOT NULL,
            is_redeemed BOOLEAN DEFAULT FALSE,
            redeemed_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        gift_campaigns_table = """
        CREATE TABLE IF NOT EXISTS gift_campaigns (
            id SERIAL PRIMARY KEY,
            name VARCHAR(160) NOT NULL,
            reward_type VARCHAR(20) NOT NULL DEFAULT 'bonus',
            code_mode VARCHAR(20) NOT NULL DEFAULT 'unique',
            reward_amount BIGINT NOT NULL,
            max_redemptions INTEGER NOT NULL,
            requires_ichancy BOOLEAN DEFAULT TRUE,
            status VARCHAR(20) DEFAULT 'active',
            starts_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            ends_at TIMESTAMP WITH TIME ZONE NOT NULL,
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        gift_campaign_codes_table = """
        CREATE TABLE IF NOT EXISTS gift_campaign_codes (
            id BIGSERIAL PRIMARY KEY,
            campaign_id INTEGER NOT NULL REFERENCES gift_campaigns(id) ON DELETE CASCADE,
            code VARCHAR(120) UNIQUE NOT NULL,
            max_redemptions INTEGER NOT NULL DEFAULT 1,
            redemptions_count INTEGER NOT NULL DEFAULT 0,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        gift_campaign_redemptions_table = """
        CREATE TABLE IF NOT EXISTS gift_campaign_redemptions (
            id BIGSERIAL PRIMARY KEY,
            campaign_id INTEGER NOT NULL REFERENCES gift_campaigns(id) ON DELETE CASCADE,
            code_id BIGINT NOT NULL REFERENCES gift_campaign_codes(id) ON DELETE CASCADE,
            user_telegram_id VARCHAR(50) NOT NULL,
            reward_type VARCHAR(20) NOT NULL,
            reward_amount BIGINT NOT NULL,
            redeemed_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(campaign_id, user_telegram_id)
        );
        """
        gift_campaign_redemptions_user_time_index = "CREATE INDEX IF NOT EXISTS idx_gift_campaign_redemptions_user_time ON gift_campaign_redemptions (user_telegram_id, redeemed_at DESC);"

        bot_settings_table = """
        CREATE TABLE IF NOT EXISTS bot_settings (
            id SERIAL PRIMARY KEY,
            exchange_rate INTEGER DEFAULT 1,
            usd_buy_rate NUMERIC(15, 2) DEFAULT 14000,
            usd_sell_rate NUMERIC(15, 2) DEFAULT 15000,
            withdraw_commission NUMERIC(5, 2) DEFAULT 10,
            agent_balance BIGINT DEFAULT 0,
            game_min_deposit_syp BIGINT DEFAULT 20000,
            agent_revenue_percent NUMERIC(7, 2) DEFAULT 30,
            game_bonus_enabled BOOLEAN DEFAULT TRUE,
            game_bonus_apply_percent NUMERIC(7, 2) DEFAULT 10,
            bonus_rollover_multiplier NUMERIC(7, 2) DEFAULT 5,
            turnover_field_name VARCHAR(80) DEFAULT 'totalBet',
            syriatel_auto_mode VARCHAR(30) DEFAULT 'off',
            syriatel_auto_channel_id VARCHAR(80),
            shamcash_auto_mode VARCHAR(30) DEFAULT 'off',
            shamcash_auto_channel_id VARCHAR(80),
            wish_money_enabled BOOLEAN DEFAULT FALSE,
            usd_rate_auto_enabled BOOLEAN DEFAULT FALSE,
            usd_rate_auto_updated_at TIMESTAMP WITH TIME ZONE,
            usd_rate_auto_last_attempt_at TIMESTAMP WITH TIME ZONE,
            usd_rate_auto_source_updated_at TIMESTAMP WITH TIME ZONE,
            usd_rate_auto_last_error VARCHAR(300),
            shamcash_balance_alert_threshold NUMERIC(15, 2) DEFAULT 5000,
            syriatel_balance_alert_threshold NUMERIC(15, 2) DEFAULT 5000
        );
        """

        agent_runtime_config_table = """
        CREATE TABLE IF NOT EXISTS agent_runtime_config (
            id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            username TEXT,
            password TEXT,
            email TEXT,
            parent_id TEXT,
            agent_id TEXT,
            proxy_url TEXT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        integration_api_keys_table = """
        CREATE TABLE IF NOT EXISTS integration_api_keys (
            provider VARCHAR(50) PRIMARY KEY,
            api_key TEXT NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        referral_commissions_table = """
        CREATE TABLE IF NOT EXISTS referral_commissions (
            id SERIAL PRIMARY KEY,
            referrer_telegram_id VARCHAR(50) NOT NULL,
            referred_telegram_id VARCHAR(50) NOT NULL,
            transaction_id INTEGER UNIQUE NOT NULL,
            deposit_amount_syp NUMERIC(15, 2) NOT NULL,
            active_referrals_count INTEGER DEFAULT 0,
            commission_percent NUMERIC(7, 2) NOT NULL,
            commission_amount BIGINT NOT NULL,
            status VARCHAR(30) DEFAULT 'credited',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        bonus_rules_table = """
        CREATE TABLE IF NOT EXISTS bonus_rules (
            id SERIAL PRIMARY KEY,
            title VARCHAR(150) NOT NULL,
            percent NUMERIC(7, 2) NOT NULL,
            payment_method VARCHAR(50) DEFAULT 'all',
            min_amount_syp NUMERIC(15, 2) DEFAULT 0,
            max_bonus_syp NUMERIC(15, 2) DEFAULT 0,
            first_deposit_only BOOLEAN DEFAULT FALSE,
            is_active BOOLEAN DEFAULT TRUE,
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            disabled_at TIMESTAMP WITH TIME ZONE
        );
        """

        alter_bonus_rules_first_deposit = "ALTER TABLE bonus_rules ADD COLUMN IF NOT EXISTS first_deposit_only BOOLEAN DEFAULT FALSE;"

        # 🆕 إعدادات عناوين الإيداع القابلة للتعديل من لوحة الأدمن
        payment_settings_table = """
        CREATE TABLE IF NOT EXISTS payment_settings (
            payment_method VARCHAR(50) PRIMARY KEY,
            address TEXT,
            updated_by VARCHAR(50),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # ملفات المشرفين/الكاشير لعناوين الدفع المحلية.
        cashier_profiles_table = """
        CREATE TABLE IF NOT EXISTS cashier_profiles (
            id SERIAL PRIMARY KEY,
            name VARCHAR(120) NOT NULL,
            telegram_id VARCHAR(50),
            sham_syp_address TEXT NOT NULL,
            sham_usd_address TEXT NOT NULL,
            syriatel_address TEXT NOT NULL,
            mtn_address TEXT NOT NULL,
            is_enabled BOOLEAN DEFAULT TRUE,
            created_by VARCHAR(50),
            updated_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        payment_qr_settings_table = """
        CREATE TABLE IF NOT EXISTS payment_qr_settings (
            payment_method VARCHAR(50) PRIMARY KEY,
            qr_file_id VARCHAR(255) NOT NULL,
            updated_by VARCHAR(50),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        cashier_profile_payment_qr_table = """
        CREATE TABLE IF NOT EXISTS cashier_profile_payment_qr (
            profile_id INTEGER NOT NULL REFERENCES cashier_profiles(id) ON DELETE CASCADE,
            payment_method VARCHAR(50) NOT NULL,
            qr_file_id VARCHAR(255) NOT NULL,
            updated_by VARCHAR(50),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (profile_id, payment_method)
        );
        """

        cashier_switch_audit_table = """
        CREATE TABLE IF NOT EXISTS cashier_switch_audit (
            id BIGSERIAL PRIMARY KEY,
            previous_profile_id INTEGER REFERENCES cashier_profiles(id) ON DELETE SET NULL,
            new_profile_id INTEGER REFERENCES cashier_profiles(id) ON DELETE SET NULL,
            switched_by VARCHAR(50) NOT NULL,
            switched_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # 🆕 جدول الرفض المخصص المؤقت (يحل مشكلة FSM عبر القنوات)
        pending_rejections_table = """
        CREATE TABLE IF NOT EXISTS pending_rejections (
            admin_id VARCHAR(50) PRIMARY KEY,
            tx_id INTEGER NOT NULL,
            tx_type VARCHAR(50) NOT NULL,
            channel_chat_id BIGINT,
            channel_message_id BIGINT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        broadcasts_table = """
        CREATE TABLE IF NOT EXISTS broadcasts (
            id SERIAL PRIMARY KEY,
            title VARCHAR(200),
            message TEXT NOT NULL,
            audience VARCHAR(50) DEFAULT 'all',
            message_type VARCHAR(50) DEFAULT 'announcement',
            created_by VARCHAR(50),
            status VARCHAR(30) DEFAULT 'draft',
            total_targets INTEGER DEFAULT 0,
            sent_count INTEGER DEFAULT 0,
            failed_count INTEGER DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP WITH TIME ZONE,
            finished_at TIMESTAMP WITH TIME ZONE
        );
        """

        support_tickets_table = """
        CREATE TABLE IF NOT EXISTS support_tickets (
            id SERIAL PRIMARY KEY,
            user_telegram_id VARCHAR(50) NOT NULL,
            status VARCHAR(30) DEFAULT 'open',
            last_message TEXT,
            last_message_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP WITH TIME ZONE
        );
        """



        prediction_cards_table = """
        CREATE TABLE IF NOT EXISTS prediction_cards (
            id SERIAL PRIMARY KEY,
            title VARCHAR(200) NOT NULL,
            match_code VARCHAR(100),
            team_a VARCHAR(120) NOT NULL,
            team_b VARCHAR(120) NOT NULL,
            options_json TEXT NOT NULL,
            max_predictions INTEGER DEFAULT 0,
            reward_syp BIGINT DEFAULT 0,
            status VARCHAR(30) DEFAULT 'open',
            closes_at TIMESTAMP WITH TIME ZONE,
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP WITH TIME ZONE,
            settled_at TIMESTAMP WITH TIME ZONE,
            winning_option VARCHAR(120)
        );
        """

        prediction_entries_table = """
        CREATE TABLE IF NOT EXISTS prediction_entries (
            id SERIAL PRIMARY KEY,
            card_id INTEGER REFERENCES prediction_cards(id) ON DELETE CASCADE,
            user_telegram_id VARCHAR(50) NOT NULL,
            selected_option VARCHAR(120) NOT NULL,
            reward_amount BIGINT DEFAULT 0,
            is_winner BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(card_id, user_telegram_id)
        );
        """


        contests_table = """
        CREATE TABLE IF NOT EXISTS contests (
            id SERIAL PRIMARY KEY,
            title VARCHAR(200) NOT NULL,
            description TEXT,
            contest_type VARCHAR(50) DEFAULT 'first_approved',
            reward_type VARCHAR(30) DEFAULT 'gift_code',
            reward_amount BIGINT DEFAULT 0,
            winners_limit INTEGER DEFAULT 1,
            requires_proof BOOLEAN DEFAULT TRUE,
            status VARCHAR(30) DEFAULT 'open',
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP WITH TIME ZONE
        );
        """

        contest_entries_table = """
        CREATE TABLE IF NOT EXISTS contest_entries (
            id SERIAL PRIMARY KEY,
            contest_id INTEGER REFERENCES contests(id) ON DELETE CASCADE,
            user_telegram_id VARCHAR(50) NOT NULL,
            proof_text TEXT,
            proof_type VARCHAR(50) DEFAULT 'text',
            proof_file_id TEXT,
            status VARCHAR(30) DEFAULT 'pending',
            gift_code VARCHAR(120),
            reward_amount BIGINT DEFAULT 0,
            reviewed_by VARCHAR(50),
            reviewed_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(contest_id, user_telegram_id)
        );
        """
        support_messages_table = """
        CREATE TABLE IF NOT EXISTS support_messages (
            id SERIAL PRIMARY KEY,
            ticket_id INTEGER REFERENCES support_tickets(id) ON DELETE CASCADE,
            sender_type VARCHAR(30) NOT NULL,
            sender_id VARCHAR(50),
            message_text TEXT,
            content_type VARCHAR(50),
            telegram_message_id BIGINT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # 🆕 (Update 12) جدول الحضور اليومي (Daily Check-in Streak)
        daily_checkins_table = """
        CREATE TABLE IF NOT EXISTS daily_checkins (
            id SERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) UNIQUE NOT NULL,
            last_checkin_date DATE NOT NULL,
            current_streak INTEGER DEFAULT 0,
            total_checkins INTEGER DEFAULT 0,
            total_rewards BIGINT DEFAULT 0,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # 🆕 (Update 12) جدول فلاش البونص (Flash Bonus - محدود الوقت)
        flash_bonuses_table = """
        CREATE TABLE IF NOT EXISTS flash_bonuses (
            id SERIAL PRIMARY KEY,
            percent NUMERIC(7, 2) NOT NULL,
            payment_method VARCHAR(50) DEFAULT 'all',
            starts_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            ends_at TIMESTAMP WITH TIME ZONE NOT NULL,
            is_active BOOLEAN DEFAULT TRUE,
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # 🆕 (Update 13) جدول إعدادات ميزات المستخدم (قيم المكافآت، التفعيل)
        user_features_settings_table = """
        CREATE TABLE IF NOT EXISTS user_features_settings (
            id SERIAL PRIMARY KEY,
            checkin_enabled BOOLEAN DEFAULT TRUE,
            checkin_rewards_json TEXT DEFAULT '[0, 500, 1000, 1500, 2000, 2500, 3000, 10000]',
            checkin_min_deposit BIGINT DEFAULT 50000,
            leaderboard_enabled BOOLEAN DEFAULT TRUE,
            leaderboard_type VARCHAR(20) DEFAULT 'all_time',
            bonus_min_transfer BIGINT DEFAULT 20000,
            bonus_deposit_threshold BIGINT DEFAULT 100000,
            bonus_deposit_days INT DEFAULT 30,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        alter_settings_agent_balance = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS agent_balance BIGINT DEFAULT 0;"
        alter_settings_referrals_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS referrals_enabled BOOLEAN DEFAULT TRUE;"
        alter_settings_game_min_deposit = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS game_min_deposit_syp BIGINT DEFAULT 20000;"
        alter_settings_agent_revenue = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS agent_revenue_percent NUMERIC(7, 2) DEFAULT 30;"
        # 🎁 إعدادات إرفاق بونص اللعب عند شحن حساب iChancy (معزولة عن Flash Bonus)
        alter_settings_game_bonus_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS game_bonus_enabled BOOLEAN DEFAULT TRUE;"
        alter_settings_game_bonus_apply_percent = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS game_bonus_apply_percent NUMERIC(7, 2) DEFAULT 10;"
        # أعمدة قديمة للتوافق فقط — لم نعد نعتمد على التدوير في نظام البونص الجديد
        alter_settings_bonus_rollover = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS bonus_rollover_multiplier NUMERIC(7, 2) DEFAULT 5;"
        alter_settings_turnover_field = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS turnover_field_name VARCHAR(80) DEFAULT 'totalBet';"
        # إعدادات أتمتة إيداع Syriatel Cash من لوحة المشرف
        alter_settings_syriatel_auto_mode = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS syriatel_auto_mode VARCHAR(30) DEFAULT 'off';"
        alter_settings_syriatel_auto_channel = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS syriatel_auto_channel_id VARCHAR(80);"
        # إعدادات أتمتة إيداع ShamCash من لوحة المشرف
        alter_settings_shamcash_auto_mode = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS shamcash_auto_mode VARCHAR(30) DEFAULT 'off';"
        alter_settings_shamcash_auto_channel = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS shamcash_auto_channel_id VARCHAR(80);"
        alter_settings_wish_money_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS wish_money_enabled BOOLEAN DEFAULT FALSE;"
        # 🆕 حدود الإيداع والسحب الدنيا — يمكن للمشرف تعديلها من Dashboard
        alter_settings_min_deposit_syp = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS min_deposit_syp BIGINT DEFAULT 20000;"
        alter_settings_min_deposit_usd = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS min_deposit_usd INT DEFAULT 5;"
        alter_settings_min_withdraw_syp = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS min_withdraw_syp BIGINT DEFAULT 25000;"
        alter_settings_min_withdraw_usd = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS min_withdraw_usd INT DEFAULT 10;"
        # 🆕 نسخة الليرة السورية (old = قديمة, new = جديدة ÷100)
        alter_settings_syp_version = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS syp_version VARCHAR(10) DEFAULT 'new';"
        alter_settings_alert_threshold = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS agent_balance_alert_threshold BIGINT DEFAULT 100000;"
        alter_settings_shamcash_alert_threshold = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS shamcash_balance_alert_threshold NUMERIC(15, 2) DEFAULT 5000;"
        alter_settings_syriatel_alert_threshold = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS syriatel_balance_alert_threshold NUMERIC(15, 2) DEFAULT 5000;"
        alter_settings_active_cashier = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS active_cashier_profile_id INTEGER;"
        alter_settings_maintenance = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS maintenance_mode BOOLEAN DEFAULT FALSE;"
        alter_settings_deposits_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS deposits_enabled BOOLEAN DEFAULT TRUE;"
        alter_settings_withdrawals_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS withdrawals_enabled BOOLEAN DEFAULT TRUE;"
        alter_settings_game_transfers_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS game_transfers_enabled BOOLEAN DEFAULT TRUE;"
        # إعدادات النسخ الاحتياطي الدوري — محفوظة في قاعدة البيانات ليستمر الجدول بعد إعادة التشغيل.
        alter_settings_backup_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS backup_schedule_enabled BOOLEAN DEFAULT FALSE;"
        alter_settings_backup_interval = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS backup_schedule_interval_days INTEGER DEFAULT 1;"
        alter_settings_backup_next_run = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS backup_next_run_at TIMESTAMP WITH TIME ZONE;"
        alter_settings_backup_last_run = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS backup_last_run_at TIMESTAMP WITH TIME ZONE;"

        # 🆕 (Update 14) رصيد المكافآت للمستخدم (غير قابل للسحب)
        alter_users_banned = "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE;"
        alter_users_bonus_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS bonus_balance BIGINT DEFAULT 0;"
        # 🆕 مبلغ البونص المحوّل إلى اللعبة والذي يحتاج تدوير قبل السحب
        alter_users_game_bonus_amount = "ALTER TABLE users ADD COLUMN IF NOT EXISTS game_bonus_amount BIGINT DEFAULT 0;"
        # قاعدة الرصيد النقدي التي يرتبط بها رصيد البونص (لصرفه نسبياً عند شحن اللعبة)
        alter_users_bonus_base_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS bonus_base_balance BIGINT DEFAULT 0;"
        # رصيد أرباح الإحالات القابل للسحب (Revenue Share)
        alter_users_affiliate_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS affiliate_balance BIGINT DEFAULT 0;"
        # كاش باك مستحق ينتظر أول شحن لعبة ناجح ليُضاف إلى iChancy
        alter_users_cashback_pending_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS cashback_pending_balance BIGINT DEFAULT 0;"
        # مكافأة حضور مستحقة تنتظر أول شحن لعبة ناجح
        alter_users_checkin_pending_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS checkin_pending_balance BIGINT DEFAULT 0;"
        # قيمة الأكواد المقيّدة، لا تدخل في الرصيد النقدي القابل للسحب.
        alter_users_promo_pending_balance = "ALTER TABLE users ADD COLUMN IF NOT EXISTS promo_pending_balance BIGINT DEFAULT 0;"
        
        # 🆕 (Update 14 Fix) ALTER TABLE لإضافة أعمدة شروط المكافآت لجدول موجود
        alter_feat_bonus_min = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS bonus_min_transfer BIGINT DEFAULT 20000;"
        alter_feat_bonus_threshold = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS bonus_deposit_threshold BIGINT DEFAULT 100000;"
        alter_feat_bonus_days = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS bonus_deposit_days INT DEFAULT 30;"
        alter_feat_checkin_min_deposit = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS checkin_min_deposit BIGINT DEFAULT 50000;"
        alter_feat_checkin_cycle_days = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS checkin_cycle_days INT DEFAULT 30;"
        alter_feat_checkin_completion_reward = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS checkin_completion_reward BIGINT DEFAULT 20000;"

        # 🆕 (Update 18) لوحة المتصدرين الأسبوعية حسب حجم المراهنات (Turnover Leaderboard)
        # لقطات دورية من iChancy: baseline = الإجمالي عند بداية أسبوع القياس، last = آخر إجمالي مرصود.
        turnover_snapshots_table = """
        CREATE TABLE IF NOT EXISTS turnover_leaderboard_snapshots (
            player_id VARCHAR(100) PRIMARY KEY,
            telegram_id VARCHAR(50) NOT NULL,
            username VARCHAR(100),
            baseline_turnover BIGINT DEFAULT 0,
            last_turnover BIGINT DEFAULT 0,
            cycle_start DATE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        # أرشيف نتائج الأسابيع + دفع الجوائز (UNIQUE يمنع أرشفة/دفع نفس الأسبوع مرتين)
        turnover_results_table = """
        CREATE TABLE IF NOT EXISTS turnover_leaderboard_results (
            id SERIAL PRIMARY KEY,
            week_start DATE NOT NULL,
            rank INTEGER NOT NULL,
            player_id VARCHAR(100),
            telegram_id VARCHAR(50) NOT NULL,
            username VARCHAR(100),
            weekly_turnover BIGINT DEFAULT 0,
            prize_syp BIGINT DEFAULT 0,
            credited BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(week_start, telegram_id)
        );
        """

        alter_settings_lb_prize_1 = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_prize_1 BIGINT DEFAULT 0;"
        alter_settings_lb_prize_2 = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_prize_2 BIGINT DEFAULT 0;"
        alter_settings_lb_prize_3 = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_prize_3 BIGINT DEFAULT 0;"
        alter_settings_lb_min_weekly = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_min_weekly_turnover BIGINT DEFAULT 0;"
        alter_settings_lb_auto_credit = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_auto_credit BOOLEAN DEFAULT TRUE;"
        alter_settings_lb_last_settled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS lb_last_settled_week VARCHAR(20) DEFAULT ''"

        # 🆕 (Update 20 / Performance) مؤشرات الأداء — IF NOT EXISTS آمنة للتكرار عند كل إقلاع.
        # ملاحظة: لا نستخدم مؤشراً وظيفياً على created_at::date لأنه غير IMMUTABLE على timestamptz —
        # بدلاً منه مسند نطاقي (created_at >= day AND < day+1) يستفيد من هذا المؤشر B-tree القياسي.
        idx_tx_created_at = "CREATE INDEX IF NOT EXISTS idx_tx_created_at ON transactions(created_at);"
        idx_tx_type_status = "CREATE INDEX IF NOT EXISTS idx_tx_type_status ON transactions(type, status);"
        idx_tx_user = "CREATE INDEX IF NOT EXISTS idx_tx_user ON transactions(user_telegram_id);"
        idx_support_status = "CREATE INDEX IF NOT EXISTS idx_support_status ON support_tickets(status);"
        idx_tlb_snap_cycle = "CREATE INDEX IF NOT EXISTS idx_tlb_snap_cycle ON turnover_leaderboard_snapshots(cycle_start);"
        idx_tlb_results_week = "CREATE INDEX IF NOT EXISTS idx_tlb_results_week ON turnover_leaderboard_results(week_start);"

        # 🆕 (Update 15) عجلة الحظ - جدول تتبع الدورات
        wheel_spins_table = """
        CREATE TABLE IF NOT EXISTS wheel_spins (
            id SERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) NOT NULL,
            deposit_tx_id INTEGER,
            segment_index INT NOT NULL,
            reward_percent NUMERIC(7,2) DEFAULT 0,
            reward_amount BIGINT DEFAULT 0,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(deposit_tx_id)
        );
        """

        wheel_prizes_table = """
        CREATE TABLE IF NOT EXISTS wheel_prizes (
            id SERIAL PRIMARY KEY,
            prize_type VARCHAR(30) NOT NULL,
            prize_value NUMERIC(15, 2) DEFAULT 0,
            weight NUMERIC(12, 4) NOT NULL DEFAULT 1,
            label VARCHAR(180) NOT NULL,
            is_active BOOLEAN DEFAULT TRUE,
            created_by VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        wheel_wallets_table = """
        CREATE TABLE IF NOT EXISTS wheel_wallets (
            telegram_id VARCHAR(50) PRIMARY KEY,
            paid_spins INTEGER NOT NULL DEFAULT 0,
            free_spins INTEGER NOT NULL DEFAULT 0,
            luck_boost NUMERIC(7, 2) NOT NULL DEFAULT 0,
            total_spins INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        wheel_loss_rewards_table = """
        CREATE TABLE IF NOT EXISTS wheel_loss_rewards (
            id BIGSERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) NOT NULL,
            reward_date DATE NOT NULL,
            loss_amount BIGINT NOT NULL DEFAULT 0,
            spins_added INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(telegram_id, reward_date)
        );
        """

        wheel_deposit_rewards_table = """
        CREATE TABLE IF NOT EXISTS wheel_deposit_rewards (
            id BIGSERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) NOT NULL,
            reward_date DATE NOT NULL,
            deposit_tx_id BIGINT NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(telegram_id, reward_date),
            UNIQUE(deposit_tx_id)
        );
        """

        insert_default_wheel_prizes = """
        INSERT INTO wheel_prizes (prize_type, prize_value, weight, label, created_by)
        SELECT * FROM (VALUES
            ('cash', 250, 18, 'رصيد فوري 250 ل.س', 'system'),
            ('cash', 500, 10, 'رصيد فوري 500 ل.س', 'system'),
            ('bonus_percent', 10, 8, 'بونص شحن 10%', 'system'),
            ('free_spin', 1, 12, 'لفة مجانية جديدة', 'system'),
            ('retry', 1, 8, 'إعادة المحاولة', 'system'),
            ('luck', 25, 5, 'حظ أوفر +25%', 'system'),
            ('nothing', 0, 39, 'حظ أوفر بالمرة القادمة', 'system')
        ) AS defaults(prize_type, prize_value, weight, label, created_by)
        WHERE NOT EXISTS (SELECT 1 FROM wheel_prizes);
        """

        alter_users_wheel_bonus = "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_bonus_percent NUMERIC(7, 2) DEFAULT 0;"
        wheel_reward_claims_table = """
        CREATE TABLE IF NOT EXISTS wheel_reward_claims (
            telegram_id VARCHAR(50) NOT NULL,
            prize_type VARCHAR(40) NOT NULL,
            spin_id BIGINT,
            amount BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (telegram_id, prize_type)
        );
        """
        alter_wheel_prize_key = "ALTER TABLE wheel_prizes ADD COLUMN IF NOT EXISTS config_key VARCHAR(60);"
        wheel_prize_key_unique = "CREATE UNIQUE INDEX IF NOT EXISTS idx_wheel_prizes_config_key ON wheel_prizes(config_key) WHERE config_key IS NOT NULL;"
        alter_users_wheel_rewards = [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_cashback_pending_percent NUMERIC(7,2) NOT NULL DEFAULT 0;",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_cashback_pending_spin_id BIGINT;",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_first_withdraw_commission_percent NUMERIC(7,2) NOT NULL DEFAULT 0;",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_first_withdraw_commission_used BOOLEAN NOT NULL DEFAULT FALSE;",
        ]
        # Retire only the legacy built-in sectors once; preserve user-created prizes and edits.
        retire_legacy_wheel_defaults = "UPDATE wheel_prizes SET is_active = FALSE WHERE config_key IS NULL;"
        migrate_random_code_prize = "UPDATE wheel_prizes SET config_key='random_code_syp_500', prize_value=500, label='كود هدية نقدي بقيمة 500 ل.س جديدة' WHERE config_key='random_code_usd';"
        seed_requested_wheel_prizes = """
        INSERT INTO wheel_prizes (prize_type, prize_value, weight, label, created_by, config_key)
        VALUES
          ('loss_cashback', 7, 15, 'استرداد 7% من خسائر اللعبة (مرة واحدة)', 'system', 'loss_cashback_7'),
          ('code', 500, 1, 'كود هدية نقدي بقيمة 500 ل.س جديدة', 'system', 'random_code_syp_500'),
          ('loss_cashback', 5, 16, 'استرداد 5% من خسائر اللعبة (مرة واحدة)', 'system', 'loss_cashback_5'),
          ('bot_balance_percent', 5, 20, 'زيادة فورية 5% من رصيد البوت', 'system', 'bot_balance_5'),
          ('first_deposit_bonus', 5, 2, 'بونص 5% لأول شحن + عمولة سحب 5% لأول سحب', 'system', 'first_deposit_5'),
            ('cash', 200, 5, 'هدية فورية 200 ليرة سورية جديدة', 'system', 'cash_gift_200'),
          ('nothing', 0, 41, 'حظ أوفر بالمرة القادمة', 'system', 'nothing_41')
        ON CONFLICT (config_key) WHERE config_key IS NOT NULL DO NOTHING;
        """

        alter_wheel_spins_columns = [
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS spin_source VARCHAR(30) DEFAULT 'legacy_deposit';",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS prize_id INTEGER;",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS prize_type VARCHAR(30);",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS prize_value NUMERIC(15, 2) DEFAULT 0;",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS prize_label VARCHAR(180);",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS is_win BOOLEAN DEFAULT TRUE;",
            "ALTER TABLE wheel_spins ADD COLUMN IF NOT EXISTS reward_code VARCHAR(100);",
        ]

        # 🆕 (Update 15) إعدادات العجلة
        alter_feat_wheel_enabled = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS wheel_enabled BOOLEAN DEFAULT TRUE;"
        alter_feat_wheel_segments = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS wheel_segments_json TEXT DEFAULT '[[0,30],[2,20],[0,10],[5,15],[10,10],[0,5],[15,7],[25,3]]';"
        alter_feat_wheel_min_deposit = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS wheel_min_deposit BIGINT DEFAULT 50000;"
        alter_feat_wheel_max_reward = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS wheel_max_reward BIGINT DEFAULT 30000;"

        # 🆕 (Update 16) نظام VIP
        alter_feat_vip_enabled = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS vip_enabled BOOLEAN DEFAULT TRUE;"
        alter_feat_vip_tiers_json = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS vip_tiers_json TEXT DEFAULT '[[0,0,0],[500000,1,10000],[2000000,2,50000],[5000000,3,200000]]';"

        # 🆕 (Update 17) الكاش باك الأسبوعي
        alter_feat_cashback_enabled = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS cashback_enabled BOOLEAN DEFAULT TRUE;"
        alter_feat_cashback_pct = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS cashback_pct NUMERIC(7,2) DEFAULT 5;"
        alter_feat_cashback_min = "ALTER TABLE user_features_settings ADD COLUMN IF NOT EXISTS cashback_min_loss BIGINT DEFAULT 50000;"

        cashback_payouts_table = """
        CREATE TABLE IF NOT EXISTS cashback_payouts (
            id SERIAL PRIMARY KEY,
            telegram_id VARCHAR(50) NOT NULL,
            week_start DATE NOT NULL,
            week_end DATE NOT NULL,
            total_deposited BIGINT DEFAULT 0,
            total_withdrawn BIGINT DEFAULT 0,
            net_loss BIGINT DEFAULT 0,
            cashback_amount BIGINT DEFAULT 0,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(telegram_id, week_start)
        );
        """

        affiliate_weekly_commissions_table = """
        CREATE TABLE IF NOT EXISTS affiliate_weekly_commissions (
            id SERIAL PRIMARY KEY,
            referrer_telegram_id VARCHAR(50) NOT NULL,
            referred_telegram_id VARCHAR(50) NOT NULL,
            week_start DATE NOT NULL,
            week_end DATE NOT NULL,
            total_deposited BIGINT DEFAULT 0,
            total_withdrawn BIGINT DEFAULT 0,
            ending_game_balance BIGINT DEFAULT 0,
            net_loss BIGINT DEFAULT 0,
            commission_percent NUMERIC(7,2) DEFAULT 0,
            commission_amount BIGINT DEFAULT 0,
            status VARCHAR(30) DEFAULT 'paid',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(referrer_telegram_id, referred_telegram_id, week_start)
        );
        """
        alter_users_total_deposits = "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_deposits BIGINT DEFAULT 0;"
        alter_users_vip_tier = "ALTER TABLE users ADD COLUMN IF NOT EXISTS vip_tier INT DEFAULT 0;"
        alter_users_ichancy_created_at = "ALTER TABLE users ADD COLUMN IF NOT EXISTS ichancy_created_at TIMESTAMP WITH TIME ZONE;"
        alter_users_phone_number = "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_number VARCHAR(32);"
        alter_users_phone_verified_at = "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_verified_at TIMESTAMP WITH TIME ZONE;"
        alter_settings_usd_rate_auto_enabled = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS usd_rate_auto_enabled BOOLEAN DEFAULT FALSE;"
        alter_settings_usd_rate_auto_updated_at = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS usd_rate_auto_updated_at TIMESTAMP WITH TIME ZONE;"
        alter_settings_usd_rate_auto_last_attempt_at = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS usd_rate_auto_last_attempt_at TIMESTAMP WITH TIME ZONE;"
        alter_settings_usd_rate_auto_source_updated_at = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS usd_rate_auto_source_updated_at TIMESTAMP WITH TIME ZONE;"
        alter_settings_usd_rate_auto_last_error = "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS usd_rate_auto_last_error VARCHAR(300);"

        insert_default_settings = """
        INSERT INTO bot_settings (id, exchange_rate, usd_buy_rate, usd_sell_rate, withdraw_commission, agent_balance)
        VALUES (1, 1, 14000, 15000, 10, 0)
        ON CONFLICT (id) DO NOTHING;
        """

        button_editor_settings_table = """
        CREATE TABLE IF NOT EXISTS button_editor_settings (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            config_json TEXT NOT NULL DEFAULT '{}',
            updated_by VARCHAR(50),
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """

        update_game_bonus_defaults = """
        UPDATE bot_settings
        SET game_bonus_enabled = COALESCE(game_bonus_enabled, TRUE),
            game_bonus_apply_percent = COALESCE(game_bonus_apply_percent, 10)
        WHERE id = 1;
        """

        from database.jude_cashback import cashback_schema
        table_queries = [
            users_table,
            referrals_table,
            transactions_table,
            *alter_transactions_columns,
            gifts_table,
            gift_campaigns_table,
            gift_campaign_codes_table,
            gift_campaign_redemptions_table,
            gift_campaign_redemptions_user_time_index,
            bot_settings_table,
            agent_runtime_config_table,
            integration_api_keys_table,
            button_editor_settings_table,
            referral_commissions_table,
            bonus_rules_table,
            alter_bonus_rules_first_deposit,
            payment_settings_table,
            cashier_profiles_table,
            payment_qr_settings_table,
            cashier_profile_payment_qr_table,
            cashier_switch_audit_table,
            # يجب إنشاء جدول إعدادات الميزات قبل أي ALTER عليه
            user_features_settings_table,
            alter_settings_agent_balance,
            alter_settings_referrals_enabled,
            alter_settings_game_min_deposit,
            alter_settings_agent_revenue,
            alter_settings_game_bonus_enabled,
            alter_settings_game_bonus_apply_percent,
            alter_settings_bonus_rollover,
            alter_settings_turnover_field,
            alter_settings_syriatel_auto_mode,
            alter_settings_syriatel_auto_channel,
            alter_settings_shamcash_auto_mode,
            alter_settings_shamcash_auto_channel,
            alter_settings_wish_money_enabled,
            alter_settings_min_deposit_syp,
            alter_settings_min_deposit_usd,
            alter_settings_min_withdraw_syp,
            alter_settings_min_withdraw_usd,
            alter_settings_syp_version,
            alter_settings_alert_threshold,
            alter_settings_shamcash_alert_threshold,
            alter_settings_syriatel_alert_threshold,
            alter_settings_active_cashier,
            alter_settings_maintenance,
            alter_settings_deposits_enabled,
            alter_settings_withdrawals_enabled,
            alter_settings_game_transfers_enabled,
            alter_settings_backup_enabled,
            alter_settings_backup_interval,
            alter_settings_backup_next_run,
            alter_settings_backup_last_run,
            alter_users_banned,
            alter_users_bonus_balance,
            alter_users_game_bonus_amount,
            alter_users_bonus_base_balance,
            alter_users_affiliate_balance,
            alter_users_cashback_pending_balance,
            alter_users_checkin_pending_balance,
            alter_users_promo_pending_balance,
            alter_feat_bonus_min,
            alter_feat_bonus_threshold,
            alter_feat_bonus_days,
            alter_feat_checkin_min_deposit,
            alter_feat_checkin_cycle_days,
            alter_feat_checkin_completion_reward,
            # 🆕 (Update 18) لوحة المتصدرين الأسبوعية
            turnover_snapshots_table,
            turnover_results_table,
            alter_settings_lb_prize_1,
            alter_settings_lb_prize_2,
            alter_settings_lb_prize_3,
            alter_settings_lb_min_weekly,
            alter_settings_lb_auto_credit,
            alter_settings_lb_last_settled,
            wheel_spins_table,
            wheel_prizes_table,
            alter_wheel_prize_key,
            wheel_prize_key_unique,
            "ALTER TABLE wheel_prizes ADD COLUMN IF NOT EXISTS deleted BOOLEAN NOT NULL DEFAULT FALSE",
            "UPDATE wheel_prizes SET is_active=FALSE WHERE config_key IS NULL AND created_by='system'",
            "UPDATE wheel_prizes SET config_key='custom_'||id WHERE config_key IS NULL AND created_by IS DISTINCT FROM 'system'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wheel_charge_pct INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS wheel_charge_pct INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS cb_before NUMERIC, ADD COLUMN IF NOT EXISTS cb_player TEXT",
            migrate_random_code_prize,
            seed_requested_wheel_prizes,
            wheel_reward_claims_table,
            *alter_users_wheel_rewards,
            wheel_wallets_table,
            wheel_loss_rewards_table,
            wheel_deposit_rewards_table,
            insert_default_wheel_prizes,
            "CREATE TABLE IF NOT EXISTS wheel_photos (screen TEXT PRIMARY KEY, file_id TEXT NOT NULL)",
            """
            DO $$ BEGIN
                LOCK TABLE wheel_prizes IN SHARE ROW EXCLUSIVE MODE;
                IF NOT EXISTS (SELECT 1 FROM wheel_prizes WHERE config_key='jude10_deposit') THEN
                    UPDATE wheel_prizes SET deleted=TRUE, is_active=FALSE WHERE NOT deleted;
                    INSERT INTO wheel_prizes (prize_type,prize_value,weight,label,created_by,config_key) VALUES
                      ('bonus_percent',10,5,'10%','system','jude10_deposit'),
                      ('cash',250,0,'250','system','jude10_250'),
                      ('nothing',0,25,'اوفر','system','jude10_nothing'),
                      ('charge_percent',5,15,'5%','system','jude10_charge'),
                      ('retry',1,25,'تدوير','system','jude10_retry'),
                      ('cash',60,8,'60','system','jude10_60'),
                      ('cash',5000,0,'5000','system','jude10_5000'),
                      ('bot_balance_percent',3,22,'3%','system','jude10_instant'),
                      ('cash',100,0,'100','system','jude10_100'),
                      ('cash',200,0,'200','system','jude10_200');
                END IF;
            END $$;
            """,
            alter_users_wheel_bonus,
            *alter_wheel_spins_columns,
            alter_feat_wheel_enabled,
            alter_feat_wheel_segments,
            alter_feat_wheel_min_deposit,
            alter_feat_wheel_max_reward,
            alter_feat_vip_enabled,
            alter_feat_vip_tiers_json,
            alter_feat_cashback_enabled,
            alter_feat_cashback_pct,
            alter_feat_cashback_min,
            cashback_payouts_table,
            *cashback_schema,
            affiliate_weekly_commissions_table,
            alter_users_total_deposits,
            alter_users_vip_tier,
            alter_users_ichancy_created_at,
            alter_users_phone_number,
            alter_users_phone_verified_at,
            alter_settings_usd_rate_auto_enabled,
            alter_settings_usd_rate_auto_updated_at,
            alter_settings_usd_rate_auto_last_attempt_at,
            alter_settings_usd_rate_auto_source_updated_at,
            alter_settings_usd_rate_auto_last_error,
            insert_default_settings,
            update_game_bonus_defaults,
            pending_rejections_table,
            broadcasts_table,
            support_tickets_table,
            prediction_cards_table,
            prediction_entries_table,
            contests_table,
            contest_entries_table,
            support_messages_table,
            daily_checkins_table,
            flash_bonuses_table,
            # 🆕 (Update 20 / Performance) أول مؤشرات في قاعدة البيانات:
            # دونها كل مجاميع اليوم والرسم البياني و«المستخدمون الخاملون» فحص تسلسلي كامل.
            # المؤشر الوظيفي على created_at::date يحصر مجاميع «اليوم» في صفوف اليوم فقط.
            idx_tx_created_at,
            idx_tx_type_status,
            idx_tx_user,
            idx_support_status,
            idx_tlb_snap_cycle,
            idx_tlb_results_week,
            # Store only committed increases. No network I/O in a wallet transaction.
            """
            CREATE TABLE IF NOT EXISTS wallet_receipts (
                id BIGSERIAL PRIMARY KEY,
                uid TEXT NOT NULL,
                amount BIGINT NOT NULL,
                balance BIGINT NOT NULL,
                ready_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                attempts INT NOT NULL DEFAULT 0
            );
            ALTER TABLE wallet_receipts ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'credit';
            CREATE TABLE IF NOT EXISTS welcome_config (
                id INT PRIMARY KEY CHECK (id=1), enabled BOOLEAN NOT NULL DEFAULT FALSE,
                amount BIGINT NOT NULL DEFAULT 0 CHECK (amount >= 0 AND (NOT enabled OR amount>0))
            );
            INSERT INTO welcome_config(id) VALUES(1) ON CONFLICT DO NOTHING;
            CREATE TABLE IF NOT EXISTS first_game_links (
                uid TEXT PRIMARY KEY, amount BIGINT NOT NULL DEFAULT 0,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            -- Existing players must not become new players by disconnecting iChancy.
            INSERT INTO first_game_links(uid)
            SELECT telegram_id FROM users WHERE NULLIF(btrim(player_id),'') IS NOT NULL
            UNION SELECT user_telegram_id FROM transactions
                WHERE type IN ('deposit_to_game','withdraw_from_game') AND status IN ('completed','approved')
            ON CONFLICT DO NOTHING;
            ALTER TABLE welcome_config ADD COLUMN IF NOT EXISTS welcome_spin BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE welcome_config ADD COLUMN IF NOT EXISTS daily_since TIMESTAMPTZ;
            ALTER TABLE first_game_links ADD COLUMN IF NOT EXISTS last_free_at TIMESTAMPTZ;
            ALTER TABLE welcome_config ADD COLUMN IF NOT EXISTS blue_labels BOOLEAN NOT NULL DEFAULT FALSE;
            DO $$ BEGIN
                UPDATE welcome_config SET blue_labels=TRUE WHERE id=1 AND NOT blue_labels;
                IF FOUND THEN
                    UPDATE wheel_prizes p SET label=v.title FROM (VALUES
                        ('jude10_deposit','10%','بونص 10%'),
                        ('jude10_nothing','اوفر','حظ أوفر'),
                        ('jude10_charge','5%','بونص 5%'),
                        ('jude10_retry','تدوير','إعادة التدوير'),
                        ('jude10_instant','3%','بونص 3%'),
                        ('jude10_200','200','رصيد 200')
                    ) v(key,old_label,title)
                    WHERE p.config_key=v.key AND p.label=v.old_label AND NOT p.deleted;
                END IF;
            END $$;
            CREATE TABLE IF NOT EXISTS spin_gift_batches (
                token TEXT PRIMARY KEY, admin_id TEXT NOT NULL, target_uid TEXT,
                amount INT NOT NULL CHECK (amount BETWEEN 1 AND 1000),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE INDEX IF NOT EXISTS wallet_receipts_due ON wallet_receipts(ready_at,id);
            CREATE OR REPLACE FUNCTION queue_wallet_receipt() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE previous BIGINT := 0;
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    previous := coalesce(OLD.bot_balance,0);
                END IF;
                IF NEW.bot_balance > previous AND NEW.telegram_id ~ '^[1-9][0-9]*$'
                   AND current_setting('jude.deposit_receipt', true) IS DISTINCT FROM 'on' THEN
                    INSERT INTO wallet_receipts(uid,amount,balance,kind)
                    VALUES(NEW.telegram_id,NEW.bot_balance-previous,NEW.bot_balance,
                        CASE WHEN current_setting('jude.welcome',true)='on' THEN 'welcome' ELSE 'credit' END);
                END IF;
                RETURN NEW;
            END $$;
            CREATE OR REPLACE TRIGGER notify_wallet_credit AFTER INSERT OR UPDATE OF bot_balance ON users
                FOR EACH ROW EXECUTE FUNCTION queue_wallet_receipt();
            """,
        ]

        conn = None
        cursor = None
        try:
            conn = cls._pool.getconn()
            cursor = conn.cursor()
            for table_query in table_queries:
                try:
                    cursor.execute(table_query)
                except Exception as e:
                    conn.rollback()
                    logger.error(f"Error executing table creation query: {e}")
            conn.commit()
            logger.info("Tables checked/created successfully in a single batched connection.")
        except Exception as e:
            if conn:
                conn.rollback()
            logger.error(f"Error creating tables: {e}")
        finally:
            if cursor:
                cursor.close()
            if conn:
                cls._pool.putconn(conn)
