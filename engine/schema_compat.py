"""Compatibility upgrades for existing local databases."""
import re


def _columns(db, table):
    return [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def upgrade_catalog_names(db):
    db.execute("BEGIN IMMEDIATE")
    for table, name in (("recording_groups", "source_number"), ("files", "source_hint")):
        columns = _columns(db, table)
        if name in columns:
            continue
        suffix = name.removeprefix("source")
        old, = [column for column in columns if re.fullmatch(r"[a-z]{2}" + suffix, column)]
        db.execute(f'ALTER TABLE "{table}" RENAME COLUMN {_quoted(old)} TO "{name}"')


def upgrade_baseline_kind(db, new_schema):
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT sql FROM sqlite_schema WHERE name='prompt_baselines'").fetchone()
        if row and "'user_confirmed_baseline'" not in row[0]:
            match = re.search(r"'(user_confirmed_[a-z][0-9]{2})'", row[0])
            if not match:
                raise ValueError("Unknown baseline schema; migration cancelled")
            if db.execute("SELECT 1 FROM sqlite_schema WHERE tbl_name='prompt_baselines' "
                          "AND type IN ('index','trigger') AND sql IS NOT NULL").fetchone():
                raise ValueError("Custom baseline index or trigger; migration cancelled")
            temporary = "prompt_baselines_upgrade"
            db.execute(new_schema.replace("IF NOT EXISTS prompt_baselines", temporary, 1))
            columns = _columns(db, "prompt_baselines")
            if columns != _columns(db, temporary):
                raise ValueError("Unexpected baseline layout; migration cancelled")
            names = ", ".join(map(_quoted, columns))
            values = ", ".join("CASE WHEN source_kind = ? THEN 'user_confirmed_baseline' ELSE source_kind END"
                               if column == "source_kind" else _quoted(column) for column in columns)
            db.execute(f"INSERT INTO {temporary} ({names}) SELECT {values} FROM prompt_baselines", (match[1],))
            db.execute("DROP TABLE prompt_baselines")
            db.execute(f"ALTER TABLE {temporary} RENAME TO prompt_baselines")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Foreign-key verification failed; migration cancelled")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.execute("PRAGMA foreign_keys=ON")
