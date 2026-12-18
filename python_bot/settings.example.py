API_KEY = 'YOUR_TELEGRAM_BOT_API_KEY'
# Use /id in a private chat, then enter the permitted numeric IDs here.
ALLOWED_CHAT_IDS = []  # Empty means no access to readings.
DB_PATH = '/home/pi/dbs/water_counter.db'
HEALTH_CHECK_TIME_SEC = 21600  # 6 hours
HEALTH_CHECK_DELAY_THRESHOLD = 7200  # 2 hours
SEND_UPDATE_DAYS_LIST = [20, 21, 22, 23]
SEND_UPDATE_HOUR = 0
