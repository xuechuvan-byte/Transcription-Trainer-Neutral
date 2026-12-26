"""Transactional catalog schema v2 <-> v3. No existing schema objects are rebuilt."""
from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path

from engine.alignment import VERSION as ALIGNMENT_VERSION
from engine.library import now
from engine.migrate_analysis import archive_verified, dump_digest, open_existing, verify, version
from engine.review_rules import CATEGORIES, OUTCOMES, TREATMENTS, VERSION

V2_TABLES = ("recording_groups", "tasks", "blobs", "files", "import_events", "analysis_versions", "analysis_runs",
             "diff_items", "recording_origins", "task_recording_origins")
UP = (
    """CREATE TABLE review_taxonomy_versions(
       id INTEGER PRIMARY KEY, version TEXT NOT NULL UNIQUE, definition_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE review_policy(id INTEGER PRIMARY KEY CHECK(id=1),
       taxonomy_id INTEGER NOT NULL REFERENCES review_taxonomy_versions(id), engine_version TEXT NOT NULL)""",
    """CREATE TABLE clean_cases(
       id INTEGER PRIMARY KEY, case_key TEXT NOT NULL UNIQUE, taxonomy_id INTEGER NOT NULL REFERENCES review_taxonomy_versions(id),
       task_id INTEGER NOT NULL REFERENCES tasks(id), origin_at_generation INTEGER REFERENCES recording_origins(id),
       base_role TEXT NOT NULL, base_start INTEGER NOT NULL, base_end INTEGER NOT NULL,
       evidence_json TEXT NOT NULL, suggested_category TEXT NOT NULL, suggested_treatment TEXT NOT NULL,
       suggested_outcome TEXT NOT NULL, suggested_reason TEXT NOT NULL, high_ambiguity INTEGER NOT NULL CHECK(high_ambiguity IN(0,1)),
       speech_risk INTEGER NOT NULL CHECK(speech_risk IN(0,1)), retained INTEGER NOT NULL CHECK(retained IN(0,1)),
       created_at TEXT NOT NULL, CHECK(base_start>=0 AND base_end>=base_start))""",
    "CREATE INDEX clean_cases_task ON clean_cases(task_id,id DESC)",
    """CREATE TABLE case_sources(
       case_id INTEGER NOT NULL REFERENCES clean_cases(id), role TEXT NOT NULL CHECK(role IN ('full_verbatim','ai_cleaned','human_corrected')),
       file_id INTEGER NOT NULL REFERENCES files(id), sha256 TEXT NOT NULL REFERENCES blobs(sha256), PRIMARY KEY(case_id,role))""",
    """CREATE TABLE case_analysis_runs(
       case_id INTEGER NOT NULL REFERENCES clean_cases(id), run_id INTEGER NOT NULL REFERENCES analysis_runs(id),
       PRIMARY KEY(case_id,run_id))""",
    """CREATE TABLE case_diff_links(
       case_id INTEGER NOT NULL REFERENCES clean_cases(id), diff_id INTEGER NOT NULL REFERENCES diff_items(id),
       PRIMARY KEY(case_id,diff_id))""",
    """CREATE TABLE review_actions(
       id INTEGER PRIMARY KEY, reviewer TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN('single','batch','undo')),
       seconds REAL CHECK(seconds>=0), acted_at TEXT NOT NULL, reverts_action_id INTEGER UNIQUE REFERENCES review_actions(id))""",
    "CREATE INDEX review_actions_reviewer ON review_actions(reviewer,id DESC)",
    """CREATE TABLE case_reviews(
       id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES clean_cases(id),
       action_id INTEGER NOT NULL REFERENCES review_actions(id), previous_event_id INTEGER REFERENCES case_reviews(id),
       state TEXT NOT NULL CHECK(state IN ('pending','approved','excluded','skipped')), category TEXT NOT NULL, treatment TEXT NOT NULL,
       ai_outcome TEXT NOT NULL, reason TEXT NOT NULL, notes TEXT NOT NULL,
       risk_checked INTEGER NOT NULL CHECK(risk_checked IN(0,1)), audio_file_id INTEGER REFERENCES files(id),
       reviewed_at TEXT NOT NULL, UNIQUE(case_id,action_id))""",
    "CREATE INDEX case_reviews_latest ON case_reviews(case_id,id DESC)",
    """CREATE TABLE case_gpt_suggestions(
       id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES clean_cases(id), fingerprint TEXT NOT NULL,
       category TEXT NOT NULL, treatment TEXT NOT NULL, ai_outcome TEXT NOT NULL, reason TEXT NOT NULL,
       imported_at TEXT NOT NULL, UNIQUE(case_id,fingerprint))""",
    """CREATE VIEW clean_case_quality AS
       SELECT c.id,c.task_id,c.high_ambiguity,c.speech_risk,c.retained,
         coalesce(r.state,'pending') AS review_state, r.id AS event_id, r.category,r.treatment,r.ai_outcome,
         r.reason,r.notes,r.risk_checked,r.audio_file_id,r.reviewed_at,o.origin_id,
         ((SELECT count(*) FROM case_sources s WHERE s.case_id=c.id)=3) AS source_complete,
         NOT EXISTS(SELECT 1 FROM case_sources s JOIN files f ON f.id=s.file_id
            WHERE s.case_id=c.id AND f.authorization!='authorized') AS all_authorized,
         (c.taxonomy_id=p.taxonomy_id
          AND EXISTS(SELECT 1 FROM case_analysis_runs x WHERE x.case_id=c.id)
          AND NOT EXISTS(SELECT 1 FROM case_analysis_runs x JOIN analysis_runs a ON a.id=x.run_id
             JOIN analysis_versions v ON v.id=a.version_id WHERE x.case_id=c.id AND
             (a.stale_at IS NOT NULL OR v.engine_version!=p.engine_version))
          AND NOT EXISTS(SELECT 1 FROM case_sources s JOIN files f ON f.id=s.file_id
             WHERE s.case_id=c.id AND (f.task_id IS NOT c.task_id OR f.kind!=s.role OR f.sha256!=s.sha256 OR f.status NOT IN('auto','manual')))
          AND (SELECT count(*) FROM case_sources s WHERE s.case_id=c.id)=
              (SELECT count(*) FROM files f WHERE f.task_id=c.task_id AND f.kind IN ('full_verbatim','ai_cleaned','human_corrected'))
         ) AS fresh,
         (r.audio_file_id IS NULL OR EXISTS(SELECT 1 FROM files f WHERE f.id=r.audio_file_id AND f.kind='audio'
          AND f.task_id=c.task_id AND f.authorization='authorized')) AS audio_ok
       FROM clean_cases c CROSS JOIN review_policy p LEFT JOIN task_recording_origins o ON o.task_id=c.task_id
       LEFT JOIN case_reviews r ON r.id=(SELECT id FROM case_reviews WHERE case_id=c.id ORDER BY id DESC LIMIT 1)""",
    """CREATE VIEW clean_learning_candidates AS
       SELECT q.* FROM clean_case_quality q WHERE q.fresh AND q.source_complete AND q.all_authorized AND q.audio_ok
       AND q.review_state='approved' AND q.origin_id IS NOT NULL AND length(trim(q.reason))>0
       AND (NOT q.high_ambiguity OR q.risk_checked) AND (NOT q.speech_risk OR (q.risk_checked AND q.audio_file_id IS NOT NULL))
       AND ((q.category IN ('filler','habit','repeat','false_start') AND q.treatment='delete')
            OR (q.category IN ('stutter','self_repair') AND q.treatment IN('delete','normalize'))
            OR (q.category IN ('emphasis','meaningful_habit','meaningful_content') AND q.treatment='keep')
            OR (q.category='affirmation' AND q.treatment='normalize'))
       AND q.ai_outcome NOT IN('unknown','suspected_mishearing')""",
)
DOWN = tuple("DROP VIEW " + n for n in ("clean_learning_candidates", "clean_case_quality")) + tuple(
    "DROP TABLE " + n for n in ("case_gpt_suggestions","case_reviews","review_actions","case_diff_links","case_analysis_runs",
                               "case_sources","clean_cases","review_policy","review_taxonomy_versions")
)


def v2_fingerprint(db):
    output = {}
    for table in V2_TABLES:
        digest = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            digest.update(json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            digest.update(b"\n")
            count += 1
        output[table] = {"rows": count, "sha256": digest.hexdigest()}
    return output


def migrate(path, action, archive=None):
    path = Path(path).resolve(strict=True)
    if action not in ("up","down","status"):
        raise ValueError("未知迁移动作。")
    saved = None
    if action == "down":
        if archive is None:
            raise RuntimeError("降级需要 --archive 指向新的 D 盘文件；不能无归档删除历史。")
        saved = archive_verified(path, archive)
    with closing(open_existing(path, "ro" if action == "status" else "rw")) as db:
        if action != "status":
            db.execute("BEGIN IMMEDIATE")
        with db:
            verify(db)
            before=version(db)
            if before not in (2,3):
                raise RuntimeError(f"预期阶段 03 schema v2 或阶段 04 schema v3，实际版本为 {before}。")
            fingerprint = v2_fingerprint(db)
            if action == "up" and before == 2:
                for sql in UP:
                    db.execute(sql)
                definition = json.dumps(dict(categories=CATEGORIES,treatments=TREATMENTS,outcomes=OUTCOMES),ensure_ascii=False)
                t_id = db.execute("INSERT INTO review_taxonomy_versions(version,definition_json,created_at) VALUES(?,?,?)",
                                  (VERSION, definition, now())).lastrowid
                db.execute("INSERT INTO review_policy VALUES(1,?,?)",(t_id, ALIGNMENT_VERSION))
                db.execute("PRAGMA user_version=3")
            elif action == "down" and before == 3:
                with closing(open_existing(saved, "ro")) as snapshot:
                    if version(snapshot) != before or dump_digest(snapshot) != dump_digest(db):
                        raise RuntimeError("归档后发生并发写入，未降级；请停服后重试。")
                for sql in DOWN:
                    db.execute(sql)
                db.execute("PRAGMA user_version=2")
            verify(db)
            if v2_fingerprint(db) != fingerprint:
                raise RuntimeError("检测到阶段 03 或更早表被修改，迁移已回滚。")
            after=version(db)
    return dict(database=str(path),action=action,schema_before=before,schema_after=after,
                phase03_tables=fingerprint,archive=saved,integrity="ok")


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["up","down","status"])
    parser.add_argument("database",type=Path)
    parser.add_argument("--archive",type=Path)
    args=parser.parse_args()
    print(json.dumps(migrate(args.database,args.action,args.archive),ensure_ascii=False,indent=2))
