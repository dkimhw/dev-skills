import sqlite3
import unittest
import sessions


class SessionsTest(unittest.TestCase):
    def test_find_user(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE sessions (token TEXT, user_id INTEGER, expires_at INTEGER)")
        self.assertEqual(sessions.find_user(db, sessions.start(db, 7)), 7)
        self.assertIsNone(sessions.find_user(db, "missing"))
