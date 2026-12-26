"""Additive, reversible v4 ↔ v5 migration for pattern evidence and human review."""
from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path

from engine.migrate_analysis import archive_verified,dump_digest,open_existing,verify,version
from engine.migrate_knowledge import V3_TABLES

V4_TABLES=V3_TABLES+("kb_origin_aliases","kb_allocations","kb_allocation_history","kb_case_edits","kb_edit_parents",
                   "kb_edit_children","kb_entries","kb_revisions","kb_relations","kb_events")
UP=(
    """CREATE TABLE pattern_rules(
        id TEXT PRIMARY KEY, logical_key TEXT NOT NULL UNIQUE, head_id INTEGER, created_at TEXT NOT NULL,
        health TEXT NOT NULL DEFAULT 'unchecked', health_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL)""",
    """CREATE TABLE pattern_versions(
        id INTEGER PRIMARY KEY, rule_id TEXT NOT NULL REFERENCES pattern_rules(id), revision INTEGER NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('local','gpt','human')), engine_version TEXT NOT NULL,
        phrase TEXT NOT NULL, language TEXT NOT NULL, feature TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('delete','keep','normalize')),
        wording_json TEXT NOT NULL, thresholds_json TEXT NOT NULL, signature TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(rule_id,revision))""",
    """CREATE TABLE pattern_evidence(
        version_id INTEGER NOT NULL REFERENCES pattern_versions(id), entry_id TEXT NOT NULL REFERENCES kb_entries(id),
        revision_id INTEGER NOT NULL REFERENCES kb_revisions(id), event_key TEXT NOT NULL, recording_component INTEGER NOT NULL,
        side TEXT NOT NULL CHECK(side IN ('support','counter')), PRIMARY KEY(version_id,event_key,side))""",
    "CREATE INDEX pattern_evidence_v ON pattern_evidence(version_id)",
    """CREATE TABLE pattern_reviews(
        id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL REFERENCES pattern_versions(id),
        decision TEXT NOT NULL CHECK(decision IN ('confirmed','rejected','pending')), reason TEXT NOT NULL,
        live_signature TEXT NOT NULL, reviewed_at TEXT NOT NULL)""",
    "CREATE INDEX pattern_reviews_v ON pattern_reviews(version_id,id)",
    """CREATE TABLE pattern_review_invalidations(
        review_id INTEGER PRIMARY KEY REFERENCES pattern_reviews(id), reason TEXT NOT NULL, at TEXT NOT NULL)""",
    """CREATE TABLE pattern_events(
        id INTEGER PRIMARY KEY, rule_id TEXT REFERENCES pattern_rules(id), operation TEXT NOT NULL,
        details_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE pattern_packets(
        id TEXT PRIMARY KEY, scope_json TEXT NOT NULL, thresholds_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE pattern_packet_items(
        packet_id TEXT NOT NULL REFERENCES pattern_packets(id), entry_id TEXT NOT NULL REFERENCES kb_entries(id),
        revision_id INTEGER NOT NULL REFERENCES kb_revisions(id), event_key TEXT NOT NULL, PRIMARY KEY(packet_id,entry_id))""",
)
DOWN=tuple("DROP TABLE "+x for x in ("pattern_packet_items","pattern_packets","pattern_events","pattern_review_invalidations",
     "pattern_reviews","pattern_evidence","pattern_versions","pattern_rules"))


def v4_fingerprint(db):
    result={}
    for table in V4_TABLES:
        n=0; h=hashlib.sha256()
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            h.update(json.dumps(tuple(row),ensure_ascii=False,separators=(",",":")).encode());h.update(b"\n")
            n+=1
        result[table]=dict(rows=n,sha256=h.hexdigest())
    return result


def migrate(path,action,archive=None):
    path=Path(path).resolve(strict=True)
    if action not in ("up","down","status"):raise ValueError("迁移动作无效。")
    saved=None
    if action=="down":
        if archive is None:raise RuntimeError("降级必须提供 --archive 的全新 D 盘路径。")
        saved=archive_verified(path,archive)
    with closing(open_existing(path,"ro" if action=="status" else "rw")) as db:
        if action!="status":db.execute("BEGIN IMMEDIATE")
        with db:
            verify(db); old=version(db)
            if old not in (4,5):raise RuntimeError(f"预期 schema 4 或 5，实际为 {old}。")
            snapshot=v4_fingerprint(db)
            if action=="up" and old==4:
                for sql in UP:db.execute(sql)
                db.execute("PRAGMA user_version=5")
            elif action=="down" and old==5:
                with closing(open_existing(saved,"ro")) as check:
                    if version(check)!=old or dump_digest(check)!=dump_digest(db):
                        raise RuntimeError("归档后检测到写入，未降级。")
                for sql in DOWN:db.execute(sql)
                db.execute("PRAGMA user_version=4")
            verify(db)
            if v4_fingerprint(db)!=snapshot:raise RuntimeError("原业务表变化，迁移回滚。")
            new=version(db)
    return dict(database=str(path),action=action,schema_before=old,schema_after=new,
                phase05_tables=snapshot,archive=saved,integrity="ok")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["up","down","status"])
    p.add_argument("database",type=Path)
    p.add_argument("--archive",type=Path)
    a=p.parse_args()
    print(json.dumps(migrate(a.database,a.action,a.archive),ensure_ascii=False,indent=2))
