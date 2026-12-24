from __future__ import annotations

import sqlite3

from ingest import db


def test_database_initialization_is_idempotent():
    conn = sqlite3.connect(":memory:")

    db.init_db(conn)
    db.upsert_institution(conn, 1, "TEST", "Test University", 0, 0)
    conn.commit()
    db.init_db(conn)

    assert conn.execute("SELECT code, name FROM institutions").fetchall() == [
        ("TEST", "Test University")
    ]
    conn.close()
