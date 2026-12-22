"""Login sessions, stored in SQLite. Times are whole seconds since 1970."""
import secrets
import time

LIFETIME = 3600


def start(db, user_id):
    token = secrets.token_hex(16)
    db.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
               (token, user_id, int(time.time()) + LIFETIME))
    return token
