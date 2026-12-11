import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN")
API_ID = int(os.getenv("API_ID", "123456"))
API_HASH = os.getenv("API_HASH", "abcdef1234567890abcdef1234567890")
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
DB_NAME = os.getenv("DB_NAME", "mms_bot_db")
USE_MONGODB = os.getenv("USE_MONGODB", "true").lower() == "true"
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
CHANNEL_ID = os.getenv("CHANNEL_ID", "@your_channel")
API_TIMEOUT = int(os.getenv("API_TIMEOUT", "15"))
BASE_URL = os.getenv("BASE_URL", "https://mmsvibex.life")

# Task Queue Settings
QUEUE_MAX_CONCURRENCY = int(os.getenv("QUEUE_MAX_CONCURRENCY", "3"))
QUEUE_MAX_RETRIES = int(os.getenv("QUEUE_MAX_RETRIES", "3"))
QUEUE_BASE_BACKOFF = float(os.getenv("QUEUE_BASE_BACKOFF", "1.0"))
QUEUE_MAX_BACKOFF = float(os.getenv("QUEUE_MAX_BACKOFF", "60.0"))

# Anti-Flood Settings
ANTIFLOOD_RATE = float(os.getenv("ANTIFLOOD_RATE", "1.0"))      # requests per second
ANTIFLOOD_BURST = int(os.getenv("ANTIFLOOD_BURST", "3"))        # burst allowance
ANTIFLOOD_DUPLICATE_WINDOW = float(os.getenv("ANTIFLOOD_DUPLICATE_WINDOW", "2.0"))  # seconds

# Background Poller Settings
POLLER_ENABLED = os.getenv("POLLER_ENABLED", "false").lower() == "true"
POLLER_INTERVAL_MINUTES = int(os.getenv("POLLER_INTERVAL_MINUTES", "30"))
POLLER_MAX_PAGES = int(os.getenv("POLLER_MAX_PAGES", "3"))
POLLER_AUTO_CACHE = os.getenv("POLLER_AUTO_CACHE", "false").lower() == "true"

# Logging Settings
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_DIR = os.getenv("LOG_DIR", "logs")
