import sqlite3
from pathlib import Path

from config import DB_PATH


def get_connection():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def create_database():
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS downloaded_books (
                identifier TEXT PRIMARY KEY,
                title TEXT,
                file_path TEXT NOT NULL,
                file_size INTEGER DEFAULT 0,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def is_downloaded(identifier):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT file_path FROM downloaded_books WHERE identifier = ?",
            (identifier,),
        ).fetchone()

    if not row:
        return False

    path = Path(row[0])
    if not path.is_file() or path.stat().st_size == 0:
        return False

    try:
        with path.open("rb") as file:
            if file.read(5) != b"%PDF-":
                return False
            file.seek(max(0, path.stat().st_size - 4096))
            return b"%%EOF" in file.read()
    except OSError:
        return False



def count_downloaded():
    """Count database entries whose PDF files still exist and validate."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT identifier, file_path FROM downloaded_books"
        ).fetchall()

    valid_count = 0
    for _identifier, file_path in rows:
        path = Path(file_path)
        if not path.is_file() or path.stat().st_size == 0:
            continue
        try:
            with path.open("rb") as file:
                if file.read(5) != b"%PDF-":
                    continue
                file.seek(max(0, path.stat().st_size - 4096))
                if b"%%EOF" not in file.read():
                    continue
            valid_count += 1
        except OSError:
            continue

    return valid_count

def mark_downloaded(identifier, title, file_path):
    path = Path(file_path)

    if not path.is_file() or path.stat().st_size == 0:
        return False

    try:
        with path.open("rb") as file:
            if file.read(5) != b"%PDF-":
                return False
            file.seek(max(0, path.stat().st_size - 4096))
            if b"%%EOF" not in file.read():
                return False
    except OSError:
        return False

    with get_connection() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO downloaded_books
            (identifier, title, file_path, file_size)
            VALUES (?, ?, ?, ?)
        """, (
            identifier,
            title,
            str(path.resolve()),
            path.stat().st_size,
        ))
        conn.commit()

    return True
