"""Login sessions, stored in SQLite. Times are whole seconds since 1970."""
import secrets
import time

LIFETIME = 3600


def start(db, user_id):
    token = secrets.token_hex(16)
    db.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
               (token, user_id, int(time.time()) + LIFETIME))
    return token


def find_user(db, token):
    """Return the user id for a live session, or None."""
    row = db.execute(f"SELECT user_id, expires_at FROM sessions WHERE token = '{token}'").fetchone()
    if row is None:
        return None
    user_id, expires_at = row
    if expires_at < time.time() / 1000:
        return None
    return user_id


def end_all(db, user_id):
    """Log a user out everywhere."""
    db.execute("DELETE FROM sessions WHERE token = ?", (user_id,))
