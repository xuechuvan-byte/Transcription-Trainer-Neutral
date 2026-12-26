"""Additive catalog schema v3 ↔ v4; downgrade archives all v4 data before dropping it."""
from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path

from engine.migrate_analysis import archive_verified, dump_digest, open_existing, verify, version
from engine.migrate_review import V2_TABLES

V3_TABLES=V2_TABLES+(
    "review_taxonomy_versions","review_policy","clean_cases","case_sources","case_analysis_runs","case_diff_links",
    "review_actions","case_reviews","case_gpt_suggestions",
)
UP=(
    """CREATE TABLE kb_origin_aliases(
      first_id INTEGER NOT NULL REFERENCES recording_origins(id), second_id INTEGER NOT NULL REFERENCES recording_origins(id),
      reason TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(first_id,second_id), CHECK(first_id<second_id))""",
    """CREATE TABLE kb_allocations(
       origin_id INTEGER PRIMARY KEY REFERENCES recording_origins(id),
       dataset TEXT NOT NULL CHECK(dataset IN('train','validation','test')), updated_at TEXT NOT NULL)""",
    """CREATE TABLE kb_allocation_history(
       id INTEGER PRIMARY KEY, origin_id INTEGER NOT NULL REFERENCES recording_origins(id), previous_dataset TEXT,
       dataset TEXT NOT NULL CHECK(dataset IN('train','validation','test')), seed INTEGER, reason TEXT NOT NULL, at TEXT NOT NULL)""",
    """CREATE TABLE kb_case_edits(
       id INTEGER PRIMARY KEY, operation TEXT NOT NULL CHECK(operation IN('split','merge','adjust')),
       reason TEXT NOT NULL, requested_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE kb_edit_parents(
       case_id INTEGER PRIMARY KEY REFERENCES clean_cases(id), edit_id INTEGER NOT NULL REFERENCES kb_case_edits(id))""",
    """CREATE TABLE kb_edit_children(
       case_id INTEGER PRIMARY KEY REFERENCES clean_cases(id), edit_id INTEGER NOT NULL REFERENCES kb_case_edits(id))""",
    """CREATE TABLE kb_entries(
       id TEXT PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES clean_cases(id),
       kind TEXT NOT NULL CHECK(kind IN('standard','ai_error')), head_revision_id INTEGER,
       enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN(0,1)), status TEXT NOT NULL DEFAULT 'unchecked',
       issues_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(case_id,kind))""",
    """CREATE TABLE kb_revisions(
       id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL REFERENCES kb_entries(id), revision INTEGER NOT NULL,
       review_id INTEGER NOT NULL REFERENCES case_reviews(id), origin_id INTEGER NOT NULL REFERENCES recording_origins(id),
       dataset TEXT NOT NULL CHECK(dataset IN('train','validation','test')), rule_version TEXT NOT NULL,
       alignment_version TEXT NOT NULL, fingerprint TEXT NOT NULL, anchor_fingerprint TEXT NOT NULL,
       near_key TEXT NOT NULL, leak_key TEXT NOT NULL, sources_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(entry_id,revision))""",
    "CREATE INDEX kb_fingerprint ON kb_revisions(fingerprint)",
    "CREATE INDEX kb_anchor ON kb_revisions(anchor_fingerprint)",
    "CREATE INDEX kb_near ON kb_revisions(near_key)",
    "CREATE INDEX kb_leak ON kb_revisions(leak_key)",
    "CREATE INDEX kb_status ON kb_entries(status,kind)",
    "CREATE UNIQUE INDEX kb_heads_by_revision ON kb_entries(head_revision_id)",
    """CREATE TABLE kb_relations(
       id INTEGER PRIMARY KEY, first_id TEXT NOT NULL REFERENCES kb_entries(id), second_id TEXT NOT NULL REFERENCES kb_entries(id),
       first_revision INTEGER NOT NULL REFERENCES kb_revisions(id), second_revision INTEGER NOT NULL REFERENCES kb_revisions(id),
       kind TEXT NOT NULL CHECK(kind IN('exact','near','conflict')), same_origin INTEGER NOT NULL CHECK(same_origin IN(0,1)),
       score REAL, decision TEXT NOT NULL DEFAULT 'pending' CHECK(decision IN('pending','select_canonical','keep_separate')),
       winner_id TEXT REFERENCES kb_entries(id), reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT,
       CHECK(first_id<second_id), CHECK(winner_id IS NULL OR winner_id=first_id OR winner_id=second_id),
       UNIQUE(first_revision,second_revision,kind))""",
    "CREATE INDEX kb_relations_first ON kb_relations(first_id)",
    "CREATE INDEX kb_relations_second ON kb_relations(second_id)",
    """CREATE TABLE kb_events(
       id INTEGER PRIMARY KEY, entry_id TEXT REFERENCES kb_entries(id), operation TEXT NOT NULL,
       details_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
    "CREATE INDEX kb_events_entry ON kb_events(entry_id,id DESC)",
)
DOWN=tuple("DROP TABLE "+name for name in (
    "kb_events","kb_relations","kb_revisions","kb_entries","kb_edit_children","kb_edit_parents","kb_case_edits",
    "kb_allocation_history","kb_allocations","kb_origin_aliases",
))


def v3_fingerprint(db):
    stat={}
    for name in V3_TABLES:
        count=0
        digest=hashlib.sha256()
        for row in db.execute(f"SELECT * FROM {name} ORDER BY rowid"):
            digest.update(json.dumps(tuple(row),ensure_ascii=False,separators=(",",":")).encode())
            digest.update(b"\n")
            count+=1
        stat[name]=dict(rows=count,sha256=digest.hexdigest())
    return stat


def migrate(path,action,archive=None):
    path=Path(path).resolve(strict=True)
    if action not in {"up","down","status"}:
        raise ValueError("未知迁移动作。")
    saved=None
    if action=="down":
        if archive is None:
            raise RuntimeError("需要 --archive，归档必须是 D 盘上的全新文件。")
        saved=archive_verified(path,archive)
    with closing(open_existing(path,"ro" if action=="status" else "rw")) as db:
        if action!="status":
            db.execute("BEGIN IMMEDIATE")
        with db:
            verify(db)
            old=version(db)
            if old not in (3,4):
                raise RuntimeError(f"预期数据库版本 3 或 4，实际版本 {old}。")
            snapshot=v3_fingerprint(db)
            if action=="up" and old==3:
                for sql in UP: db.execute(sql)
                db.execute("PRAGMA user_version=4")
            elif action=="down" and old==4:
                with closing(open_existing(saved,"ro")) as recovery:
                    if version(recovery)!=old or dump_digest(recovery)!=dump_digest(db):
                        raise RuntimeError("归档后有并发写入；未降级，请停服重试。")
                for sql in DOWN: db.execute(sql)
                db.execute("PRAGMA user_version=3")
            verify(db)
            if v3_fingerprint(db)!=snapshot:
                raise RuntimeError("检测到既有阶段表被修改，已回滚迁移。")
            new=version(db)
    return dict(database=str(path),action=action,schema_before=old,schema_after=new,phase04_tables=snapshot,
                archive=saved,integrity="ok")


def _main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("up","down","status","backup","restore-copy"))
    parser.add_argument("database",type=Path)
    parser.add_argument("--archive",type=Path)
    args=parser.parse_args()
    if args.action in ("backup","restore-copy"):
        if args.archive is None:
            parser.error("此动作需要 --archive 并指向新的 D 盘目标文件。")
        dest=archive_verified(args.database,args.archive)
        with closing(open_existing(dest,"ro")) as checked:
            result=dict(action=args.action,verified_copy=dest,schema=version(checked),logical_hash=dump_digest(checked),integrity="ok")
    else:
        result=migrate(args.database,args.action,args.archive)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    _main()
