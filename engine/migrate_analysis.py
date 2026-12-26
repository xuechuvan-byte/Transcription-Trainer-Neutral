"""Explicit, additive catalog schema v1 <-> v2 migration.

Run with the existing venv: python -m engine.migrate_analysis up|down|status DB [--archive DB].
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

UP = (
    """CREATE TABLE analysis_versions (
        id INTEGER PRIMARY KEY, engine_version TEXT NOT NULL UNIQUE, settings_json TEXT NOT NULL,
        registered_at TEXT NOT NULL)""",
    """CREATE TABLE analysis_runs (
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        version_id INTEGER NOT NULL REFERENCES analysis_versions(id),
        mode TEXT NOT NULL CHECK(mode IN ('full_human','ai_human','full_ai')),
        source_file_id INTEGER NOT NULL REFERENCES files(id), target_file_id INTEGER NOT NULL REFERENCES files(id),
        source_role TEXT NOT NULL, target_role TEXT NOT NULL,
        source_sha TEXT NOT NULL REFERENCES blobs(sha256), target_sha TEXT NOT NULL REFERENCES blobs(sha256),
        source_text TEXT NOT NULL, target_text TEXT NOT NULL, created_at TEXT NOT NULL,
        elapsed_ms REAL NOT NULL CHECK(elapsed_ms>=0), stale_at TEXT, stale_reason TEXT,
        CHECK(source_file_id!=target_file_id))""",
    """CREATE UNIQUE INDEX analysis_run_active_key ON analysis_runs(
       task_id,mode,source_file_id,target_file_id,source_sha,target_sha,version_id) WHERE stale_at IS NULL""",
    "CREATE INDEX analysis_runs_task ON analysis_runs(task_id,mode,id DESC)",
    """CREATE TABLE diff_items (
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, kind TEXT NOT NULL, operation TEXT NOT NULL, confidence TEXT NOT NULL,
        source_start INTEGER NOT NULL, source_end INTEGER NOT NULL, target_start INTEGER NOT NULL, target_end INTEGER NOT NULL,
        tags_json TEXT NOT NULL, details_json TEXT NOT NULL,
        review_status TEXT NOT NULL DEFAULT 'pending' CHECK(review_status IN ('pending','confirmed','dismissed')),
        review_notes TEXT NOT NULL DEFAULT '', reviewed_at TEXT, UNIQUE(run_id,ordinal),
        CHECK(source_start>=0 AND source_end>=source_start AND target_start>=0 AND target_end>=target_start))""",
    """CREATE TABLE recording_origins (
        id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE, label TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE task_recording_origins (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id), origin_id INTEGER NOT NULL REFERENCES recording_origins(id),
        evidence_note TEXT NOT NULL, confirmed_at TEXT NOT NULL)""",
)
DOWN = tuple("DROP TABLE " + name for name in
             ("task_recording_origins", "recording_origins", "diff_items", "analysis_runs", "analysis_versions"))
BASE_TABLES = ("recording_groups", "tasks", "blobs", "files", "import_events")


def open_existing(path, mode="rw"):
    path = Path(path).resolve(strict=True)
    conn = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=10)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def verify(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite 完整性检查失败。")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("SQLite 外键检查失败。")


def version(db):
    return db.execute("PRAGMA user_version").fetchone()[0]


def base_fingerprint(db):
    result = {}
    for table in BASE_TABLES:
        state = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            state.update(json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")).encode())
            state.update(b"\n")
            count += 1
        result[table] = {"count": count, "sha256": state.hexdigest()}
    return result


def dump_digest(db):
    digest = hashlib.sha256()
    for line in db.iterdump():
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def archive_verified(path, destination):
    path, destination = Path(path).resolve(strict=True), Path(destination).absolute()
    if destination.drive.upper() != "D:":
        raise RuntimeError("归档必须保存在 D 盘。")
    if not destination.parent.is_dir():
        raise RuntimeError("请先创建 D 盘归档目录。")
    with destination.open("xb"):
        pass
    with closing(open_existing(path, "ro")) as src, closing(open_existing(destination)) as copy:
        src.backup(copy)
        verify(copy)
        if version(copy) != version(src) or base_fingerprint(copy) != base_fingerprint(src):
            raise RuntimeError("归档校验失败，未继续迁移。")
        if dump_digest(copy) != dump_digest(src):
            raise RuntimeError("归档与数据库的完整逻辑内容不一致。")
    return str(destination.resolve())


def migrate(path, action, archive=None):
    path = Path(path).resolve(strict=True)
    if action not in ("up", "down", "status"):
        raise ValueError("未知迁移动作。")
    archived = None
    if action == "down":
        if archive is None:
            raise RuntimeError("降级需要 --archive 并先验证完整归档，避免丢失分析和来源确认。")
        archived = archive_verified(path, archive)
    with closing(open_existing(path, "ro" if action == "status" else "rw")) as db:
        if action != "status":
            db.execute("BEGIN IMMEDIATE")
        with db:
            verify(db)
            before, base = version(db), base_fingerprint(db)
            if before not in (1, 2):
                raise RuntimeError(f"不支持的 schema 版本 {before}。")
            if action == "down" and before == 2:
                # A writer could have changed the DB after the online archive. Never drop newer records.
                with closing(open_existing(archived, "ro")) as snapshot:
                    if version(snapshot) != before or dump_digest(snapshot) != dump_digest(db):
                        raise RuntimeError("归档后检测到并发写入；未降级，请停服后重试。")
                for stmt in DOWN:
                    db.execute(stmt)
                db.execute("PRAGMA user_version=1")
            elif action == "up" and before == 1:
                for stmt in UP:
                    db.execute(stmt)
                db.execute("PRAGMA user_version=2")
            verify(db)
            if base_fingerprint(db) != base:
                raise RuntimeError("原阶段 02 表发生变化；已回滚迁移。")
            after = version(db)
        return {"database": str(path), "action": action, "schema_before": before, "schema_after": after,
                "phase02_tables": base, "archive": archived, "integrity": "ok"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["up", "down", "status"])
    parser.add_argument("database", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    print(json.dumps(migrate(args.database, args.action, args.archive), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
