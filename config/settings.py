import os
from dotenv import load_dotenv
from decimal import Decimal

# Load .env file
load_dotenv()

# Telegram Configuration
BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
ADMIN_ID = os.getenv('ADMIN_TELEGRAM_ID')
ADMIN_IDS = os.getenv('ADMIN_IDS', ADMIN_ID or '')
BUTTON_EDITOR_PASSWORD = os.getenv('BUTTON_EDITOR_PASSWORD', '')
BUTTON_EDITOR_SESSION_SECRET = os.getenv('BUTTON_EDITOR_SESSION_SECRET', '')

# Telegram destinations accept either groups or channels (Telegram chat IDs).
# All new withdrawal requests, regardless of payout method, go to this moderator group.
DEPOSIT_GROUP_ID = os.getenv('DEPOSIT_GROUP_ID') or os.getenv('DEPOSIT_CHANNEL_ID')
DEPOSIT_CHANNEL_ID = DEPOSIT_GROUP_ID
WITHDRAWAL_GROUP_ID = '-1005771542441'
WITHDRAWAL_CHANNEL_ID = WITHDRAWAL_GROUP_ID

# 🆕 وجهة السجلات؛ يمكن أن تكون مجموعة أو قناة.
LOG_GROUP_ID = os.getenv('LOG_GROUP_ID') or os.getenv('LOG_CHANNEL_ID')
LOG_CHANNEL_ID = LOG_GROUP_ID

# سجلات اللعبة فقط. عند غياب المتغير الجديد، تُستخدم وجهة السجلات القديمة
# كتوافق خلفي؛ يجب أن تكون هذه المجموعة مخصصة لأحداث iChancy/اللعبة فقط.
GAME_LOG_GROUP_ID = os.getenv('GAME_LOG_GROUP_ID') or LOG_GROUP_ID
# السجلات العامة القديمة اختيارية ولا تُرسل إلى مجموعة اللعبة.
MISC_LOG_GROUP_ID = os.getenv('MISC_LOG_GROUP_ID')

# قناة النسخ الاحتياطي الكاملة لقاعدة البيانات.
BACKUP_CHANNEL_ID = os.getenv('BACKUP_CHANNEL_ID', '-1004487457598')

# 🆕 قناة المسابقات والتوقعات
CONTEST_CHANNEL_ID = os.getenv('CONTEST_CHANNEL_ID')

# الاشتراك الإجباري بالقناة. القناة العامة يمكن فحصها عبر اسم المستخدم مباشرة.
FORCE_SUBSCRIPTION_CHAT_ID = os.getenv(
    'FORCE_SUBSCRIPTION_CHAT_ID', '@Jude_1Jude'
).strip() or '@Jude_1Jude'
FORCE_SUBSCRIPTION_INVITE_URL = os.getenv(
    'FORCE_SUBSCRIPTION_INVITE_URL',
    'https://t.me/Jude_1Jude'
).strip()

# إعدادات التقرير اليومي
# التقرير يرسل عند 00:00 Asia/Damascus، ويُضبط الجدول داخل telegram_bot.daily_reports.
DAILY_REPORT_ENABLED = os.getenv('DAILY_REPORT_ENABLED', 'true').lower() == 'true'

# 🆕 حد التنبيه لرصيد الكاشيرة (ل.س جديدة)
AGENT_BALANCE_ALERT_THRESHOLD = int(os.getenv('AGENT_BALANCE_ALERT_THRESHOLD', '100000'))

# Support Handles
SUPPORT_USERNAME = os.getenv('SUPPORT_USERNAME', '@juderobert').strip() or '@juderobert'
if SUPPORT_USERNAME.lstrip('@').lower() == 'jooooood':
    SUPPORT_USERNAME = '@juderobert'
SUPPORT_LINK = os.getenv('SUPPORT_LINK', '').strip()
if not SUPPORT_LINK or SUPPORT_LINK.rstrip('/').lower() == 'https://t.me/jooooood':
    SUPPORT_LINK = 'https://t.me/' + SUPPORT_USERNAME.lstrip('@')

# Public iChancy Links
WEBSITE_URL = os.getenv('WEBSITE_URL', 'https://www.ichancy100.com')
APP_DOWNLOAD_URL = os.getenv('APP_DOWNLOAD_URL', 'https://www.ichancy100.com')
BETTING_URL = os.getenv('BETTING_URL', 'https://facebook.com/your-bot-page')
GAMES_URL = os.getenv('GAMES_URL', 'https://ichancy100.com/games')
ROBERT_VIP_URL = os.getenv('ROBERT_VIP_URL', 'https://robert.vip/dashboard/games')
ROBERT_VIP_REGISTER_URL = os.getenv('ROBERT_VIP_REGISTER_URL', 'https://robert.vip/register')
ROBERT_VIP_LOGIN_URL = os.getenv('ROBERT_VIP_LOGIN_URL', 'https://robert.vip/login?redirect=%2Fdashboard%2Fgames')
ROBERT_VIP_BET_URL = os.getenv('ROBERT_VIP_BET_URL', 'https://robert.vip/dashboard/bet-with-robert')
ROBERT_VIP_PREDICTIONS_URL = os.getenv('ROBERT_VIP_PREDICTIONS_URL', 'https://robert.vip/dashboard/prediction-packages')

RENDER_EXTERNAL_URL = os.getenv('RENDER_EXTERNAL_URL', 'https://ichancy100.onrender.com')
_railway_domain = os.getenv('RAILWAY_PUBLIC_DOMAIN', '').strip().rstrip('/')
if _railway_domain and not _railway_domain.startswith(('http://', 'https://')):
    _railway_domain = f'https://{_railway_domain}'
PUBLIC_APP_URL = (
    os.getenv('PUBLIC_APP_URL', '').strip().rstrip('/')
    or _railway_domain
    or RENDER_EXTERNAL_URL.rstrip('/')
)

# Database Configuration
DATABASE_URL = os.getenv('DATABASE_URL')

# iChancy Configuration
PARENT_ID = os.getenv('PARENT_ID')
AGENT_ID = os.getenv('AGENT_ID', PARENT_ID or '')
ICHANCY_AGENT_BASE_URL = os.getenv('ICHANCY_AGENT_BASE_URL', 'https://agents.ichancy100.com')
ICHANCY_PROXY_URL = os.getenv('ICHANCY_PROXY_URL', '').strip()
USER_AGENT = os.getenv('USER_AGENT', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# iChancy Agent credentials (used only to obtain/refresh official API tokens)
AGENT_USERNAME = os.getenv('AGENT_USERNAME')
AGENT_PASSWORD = os.getenv('AGENT_PASSWORD')

# 🆕 جديد - أسعار الصرف
try:
    EXCHANGE_RATE_BUY = Decimal(os.getenv('EXCHANGE_RATE_BUY', '87.5'))
    EXCHANGE_RATE_SELL = Decimal(os.getenv('EXCHANGE_RATE_SELL', '92.5'))
except:
    EXCHANGE_RATE_BUY = Decimal('87.5')
    EXCHANGE_RATE_SELL = Decimal('92.5')

# 🆕 حدود الإيداع والسحب الدنيا — قيم افتراضية احتياطية (المصدر الأساسي: لوحة Dashboard)
# يمكن ضبطها من Render Environment إذا أردت قيماً افتراضية مختلفة، لكن الإدارة الفعلية من Dashboard
MIN_DEPOSIT_SYP_DEFAULT = int(os.getenv('MIN_DEPOSIT_SYP_DEFAULT', '20000'))
MIN_DEPOSIT_USD_DEFAULT = int(os.getenv('MIN_DEPOSIT_USD_DEFAULT', '5'))
MIN_WITHDRAW_SYP_DEFAULT = int(os.getenv('MIN_WITHDRAW_SYP_DEFAULT', '25000'))
MIN_WITHDRAW_USD_DEFAULT = int(os.getenv('MIN_WITHDRAW_USD_DEFAULT', '10'))
SYP_VERSION = 'new'  # Canonical bot balances are always new SYP

# Configurable Payment Addresses (Environment Variables with fallbacks)
SYRIATEL_CASH_NUMBERS = os.getenv('SYRIATEL_CASH_NUMBERS', '83935571\n00229271')
SHAM_CASH_SYP_ADDRESS = os.getenv('SHAM_CASH_SYP_ADDRESS', 'SHAM-SYP-1092')
SHAM_CASH_USD_ADDRESS = os.getenv('SHAM_CASH_USD_ADDRESS', 'SHAM-USD-5093')
WISH_MONEY_USD_ADDRESS = os.getenv('WISH_MONEY_USD_ADDRESS', '').strip()
USDT_TRC20_ADDRESS = os.getenv('USDT_TRC20_ADDRESS', 'TYxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx')
USDT_BEP20_ADDRESS = os.getenv('USDT_BEP20_ADDRESS', '0xuxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx')

def validate_config():
    if not BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is not set in environment variables")
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL is not set in environment variables")
    if not ADMIN_ID:
        raise ValueError("ADMIN_TELEGRAM_ID is not set in environment variables")
    if not AGENT_USERNAME or not AGENT_PASSWORD:
        raise ValueError("AGENT_USERNAME or AGENT_PASSWORD is not set for official iChancy API authentication")
    
    # 🆕 تحذير وجهة السجلات (اختيارية)
    if not GAME_LOG_GROUP_ID:
        print("⚠️ WARNING: GAME_LOG_GROUP_ID/LOG_GROUP_ID not set - game logging disabled")

    if not FORCE_SUBSCRIPTION_CHAT_ID:
        print("⚠️ WARNING: FORCE_SUBSCRIPTION_CHAT_ID not set - force subscription disabled")
    
    # 🆕 جديد - تحذير لأسعار الصرف
    if not EXCHANGE_RATE_BUY or not EXCHANGE_RATE_SELL:
        print("⚠️ WARNING: Exchange rates not properly configured")


# Syriatel Cash API auto verification; review destination can be a group or channel.
SYRIATEL_API_BASE_URL = os.getenv('SYRIATEL_API_BASE_URL', 'https://apisyria.com/api/v1').rstrip('?')
SYRIATEL_API_TOKEN = os.getenv('SYRIATEL_API_TOKEN')
SYRIATEL_API_QUERY = os.getenv('SYRIATEL_API_QUERY')  # phone number or secret code subscribed in API
SYRIATEL_AUTO_VERIFY_ENABLED = os.getenv('SYRIATEL_AUTO_VERIFY_ENABLED', 'false').lower() == 'true'
SYRIATEL_AUTO_APPROVE_ENABLED = os.getenv('SYRIATEL_AUTO_APPROVE_ENABLED', 'true').lower() == 'true'

# Optional defaults for Syriatel Cash automation; DB/Mini App settings override these.
SYRIATEL_AUTO_MODE = os.getenv('SYRIATEL_AUTO_MODE', 'off')  # off | verify_only | auto_approve
SYRIATEL_REVIEW_GROUP_ID = os.getenv('SYRIATEL_REVIEW_GROUP_ID') or os.getenv('SYRIATEL_AUTO_CHANNEL_ID')
SYRIATEL_AUTO_CHANNEL_ID = SYRIATEL_REVIEW_GROUP_ID

# ShamCash automatic verification uses the same API Syria key. The account
# address is normally taken from the active payment route/profile.
SHAM_CASH_API_QUERY = os.getenv('SHAM_CASH_API_QUERY', '')
SHAM_CASH_AUTO_MODE = os.getenv('SHAM_CASH_AUTO_MODE', 'off')  # off | verify_only | auto_approve
SHAM_CASH_REVIEW_GROUP_ID = os.getenv('SHAM_CASH_REVIEW_GROUP_ID') or os.getenv('SHAM_CASH_AUTO_CHANNEL_ID')
SHAM_CASH_AUTO_CHANNEL_ID = SHAM_CASH_REVIEW_GROUP_ID
# This method is always reviewed manually in its dedicated private group.
WISH_MONEY_REVIEW_GROUP_ID = os.getenv('WISH_MONEY_REVIEW_GROUP_ID', '').strip() or None
SHAM_CASH_TRANSFER_SOURCE_ACCOUNT_ADDRESS = os.getenv(
    'SHAM_CASH_TRANSFER_SOURCE_ACCOUNT_ADDRESS', ''
).strip()
SHAM_CASH_TRANSFER_CONFIRM_CODE = os.getenv('SHAM_CASH_TRANSFER_CONFIRM_CODE', '').strip()


# Free-tier / Neon optimization
WATCHDOG_ENABLED = os.getenv('WATCHDOG_ENABLED', 'true').lower() == 'true'
WATCHDOG_INTERVAL_SECONDS = int(os.getenv('WATCHDOG_INTERVAL_SECONDS', '1800'))  # 30 minutes default instead of 5
WATCHDOG_AGENT_BALANCE_DB_UPDATE_SECONDS = int(os.getenv('WATCHDOG_AGENT_BALANCE_DB_UPDATE_SECONDS', '3600'))
DB_POOL_MINCONN = int(os.getenv('DB_POOL_MINCONN', '1'))
DB_POOL_MAXCONN = int(os.getenv('DB_POOL_MAXCONN', '5'))
DB_VALIDATE_CONNECTION = os.getenv('DB_VALIDATE_CONNECTION', 'false').lower() == 'true'
SLOW_DB_QUERY_LOG_MS = int(os.getenv('SLOW_DB_QUERY_LOG_MS', '500'))
FORCE_SUBSCRIPTION_CACHE_TTL_SECONDS = int(os.getenv('FORCE_SUBSCRIPTION_CACHE_TTL_SECONDS', '300'))
FORCE_SUBSCRIPTION_NEGATIVE_CACHE_TTL_SECONDS = int(os.getenv('FORCE_SUBSCRIPTION_NEGATIVE_CACHE_TTL_SECONDS', '8'))

# iChancy safety: verify player balance after transfer/withdraw before telling user it succeeded
VERIFY_ICHANCY_TRANSFER = os.getenv('VERIFY_ICHANCY_TRANSFER', 'true').lower() == 'true'
ICHANCY_TRANSFER_VERIFY_ATTEMPTS = int(os.getenv('ICHANCY_TRANSFER_VERIFY_ATTEMPTS', '2'))
ICHANCY_TRANSFER_VERIFY_DELAY_SECONDS = float(os.getenv('ICHANCY_TRANSFER_VERIFY_DELAY_SECONDS', '0.25'))

# 🤖 المساعد الذكي — Groq AI
GROQ_API_KEY = os.getenv('GROQ_API_KEY', '').strip()
GROQ_MODEL = os.getenv('GROQ_MODEL', 'openai/gpt-oss-120b')
GROQ_API_URL = os.getenv('GROQ_API_URL', 'https://api.groq.com/openai/v1/chat/completions')
