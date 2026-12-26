import sqlite3

from engine.library import Library
from engine.prompt_store import SCHEMA
from engine.schema_compat import upgrade_baseline_kind


def test_old_catalog_upgrade_preserves_task_and_file(tmp_path):
    lib = Library(tmp_path)
    lib.add("T800001_full_verbatim.txt", b"Invented example.")
    before = lib.tasks()
    with lib.connect() as db:
        db.execute("ALTER TABLE recording_groups RENAME COLUMN source_number TO id_number")
        db.execute("ALTER TABLE files RENAME COLUMN source_hint TO id_hint")
        db.execute("PRAGMA user_version=5")
    for _ in range(2):
        lib = Library(tmp_path)
        assert lib.tasks() == before
        with lib.connect() as db:
            assert db.execute("SELECT source_hint FROM files").fetchone()[0] == "T800001"
            assert db.execute("PRAGMA user_version").fetchone()[0] == 5
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_old_prompt_upgrade_preserves_bytes_and_reference(tmp_path):
    db = sqlite3.connect(tmp_path / "synthetic.sqlite")
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(SCHEMA[0].replace("user_confirmed_baseline", "user_confirmed_a12"))
        db.execute(SCHEMA[1])
        db.execute("INSERT INTO prompt_baselines VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("a", "Example", "sample.txt", "sample.txt", "utf8", b"example", "1", "2",
                    "user_confirmed_a12", "today", "today"))
        db.execute("INSERT INTO prompt_local_state VALUES (1,'a')")
        db.commit()
        for _ in range(2):
            upgrade_baseline_kind(db, SCHEMA[0])
            assert db.execute("SELECT original, source_kind FROM prompt_baselines").fetchall() == [
                (b"example", "user_confirmed_baseline")]
            assert db.execute("SELECT base_id FROM prompt_local_state").fetchone() == ("a",)
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
    finally:
        db.close()
