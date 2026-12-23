# Look up and end sessions

1. `find_user(db, token)` returns the user id for a session that has not expired, and `None` otherwise.
2. `end_all(db, user_id)` ends every session that user has.
