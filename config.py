from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

BOOKS_DIR = BASE_DIR / "books"
DATABASE_DIR = BASE_DIR / "database"

DB_PATH = DATABASE_DIR / "library.db"

# एका Run मध्ये किती नवीन पुस्तके डाउनलोड करायची
TARGET_DOWNLOADS = 5000

# एकाच वेळी किती PDF डाउनलोड करायचे
MAX_WORKERS = 10

# एका PDF ची कमाल मर्यादा
# MAX_FILE_SIZE = 100 * 1024 * 1024
MAX_FILE_SIZE = None

REQUEST_TIMEOUT = 300

for folder in [BOOKS_DIR, DATABASE_DIR]:
    folder.mkdir(parents=True, exist_ok=True)