"""Persist deterministic analysis snapshots and review annotations in catalog v2."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import time
from collections import Counter

from engine.alignment import CONTEXT, MAX_CHARS, MODES, VERSION, AlignmentProblem, align
from engine.ingest import TEXT_MAX, ImportProblem, parse_text
from engine.library import Library, now

REVIEW = {"pending": "待复核", "confirmed": "已人工确认", "dismissed": "已人工排除"}
SETTINGS = {"alignment": "unique ordered line anchors + RapidFuzz LCS lexical windows", "context": CONTEXT,
            "max_chars": MAX_CHARS, "offsets": "Unicode code points, zero-based, half-open"}


def invalidate(db):
    """At transaction end only: temporary rematching must not expire identical runs."""
    db.execute(
        """UPDATE analysis_runs SET stale_at=?,stale_reason=?
           WHERE stale_at IS NULL AND (
             NOT EXISTS(SELECT 1 FROM files f WHERE f.id=source_file_id AND f.task_id=analysis_runs.task_id
                        AND f.kind=source_role AND f.sha256=source_sha) OR
             NOT EXISTS(SELECT 1 FROM files f WHERE f.id=target_file_id AND f.task_id=analysis_runs.task_id
                        AND f.kind=target_role AND f.sha256=target_sha)
           )""", (now(), "匹配的源文件、目标文件或其角色已改变。"),
    )


class AnalysisStore:
    def __init__(self, library: Library):
        self.library = library
        with library.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (2, 3, 4, 5):
                raise ImportProblem("尚未执行阶段 03 数据库迁移，请按 README 先备份并迁移。")

    def _pair(self, db, task, mode):
        if mode not in MODES:
            raise ImportProblem("请选择有效对比模式。")
        left, right, _ = MODES[mode]
        rows = db.execute(
            """SELECT f.*,b.local_path FROM files f JOIN blobs b ON b.sha256=f.sha256
               WHERE task_id=? AND status IN ('auto','manual') AND kind IN (?,?)""", (task, left, right)
        ).fetchall()
        by_role = {row["kind"]: dict(row) for row in rows}
        if not {left, right}.issubset(by_role):
            raise ImportProblem("该任务缺少此模式所需的已匹配文稿。")
        return by_role[left], by_role[right]

    def _text(self, file):
        path = self.library._blob_path(file["local_path"])
        try:
            with path.open("rb") as handle:
                raw = handle.read(TEXT_MAX + 1)
        except OSError as err:
            self._expire_file(file["id"])
            raise ImportProblem("托管文稿已缺失或无法读取。") from err
        if hashlib.sha256(raw).hexdigest() != file["sha256"]:
            self._expire_file(file["id"])
            raise ImportProblem("托管文稿的 SHA-256 已变化，旧结果已标为过期；请从可靠来源重新导入。")
        return parse_text(raw, file["extension"], file["encoding"] if file["encoding"] != "docx" else "auto")[0]

    def _expire_file(self, file_id):
        with self.library.connect(write=True) as db:
            db.execute("""UPDATE analysis_runs SET stale_at=?,stale_reason=?
                          WHERE stale_at IS NULL AND (source_file_id=? OR target_file_id=?)""",
                       (now(), "托管文稿无法读取或实际哈希与登记值不符。", file_id, file_id))

    @staticmethod
    def _find(db, task_id, mode, a, b):
        return db.execute(
            """SELECT r.id FROM analysis_runs r JOIN analysis_versions v ON v.id=r.version_id
               WHERE r.task_id=? AND r.mode=? AND r.source_file_id=? AND r.target_file_id=? AND
                     r.source_sha=? AND r.target_sha=? AND v.engine_version=? AND r.stale_at IS NULL""",
            (task_id, mode, a["id"], b["id"], a["sha256"], b["sha256"], VERSION)
        ).fetchone()

    def analyze(self, task_id, mode):
        with self.library.connect() as db:
            a, b = self._pair(db, task_id, mode)
        first, second = self._text(a), self._text(b)
        with self.library.connect() as db:
            existing = self._find(db, task_id, mode, a, b)
            if existing:
                return {"run_id": existing["id"], "reused": True}
        started = time.perf_counter()
        items = align(first, second, mode)
        elapsed = (time.perf_counter() - started) * 1000
        with self.library.connect(write=True) as db:
            live = self._pair(db, task_id, mode)
            if tuple((x["id"], x["sha256"]) for x in live) != ((a["id"], a["sha256"]), (b["id"], b["sha256"])):
                raise ImportProblem("分析期间匹配文件已变化；未保存结果，请重新分析。")
            existing = self._find(db, task_id, mode, a, b)
            if existing:
                return {"run_id": existing["id"], "reused": True}
            db.execute("INSERT OR IGNORE INTO analysis_versions(engine_version,settings_json,registered_at) VALUES (?,?,?)",
                       (VERSION, json.dumps(SETTINGS, ensure_ascii=False), now()))
            v_id = db.execute("SELECT id FROM analysis_versions WHERE engine_version=?", (VERSION,)).fetchone()["id"]
            run_id = db.execute(
                """INSERT INTO analysis_runs(task_id,version_id,mode,source_file_id,target_file_id,source_role,target_role,
                                                source_sha,target_sha,source_text,target_text,created_at,elapsed_ms)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, v_id, mode, a["id"], b["id"], a["kind"], b["kind"], a["sha256"], b["sha256"],
                 first, second, now(), elapsed),
            ).lastrowid
            keys = ("kind", "operation", "confidence", "source_start", "source_end", "target_start", "target_end")
            spared = set(keys) | {"tags"}
            db.executemany(
                """INSERT INTO diff_items(run_id,ordinal,kind,operation,confidence,source_start,source_end,target_start,
                                            target_end,tags_json,details_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                [(run_id, n, *(item[k] for k in keys), json.dumps(item["tags"], ensure_ascii=False),
                  json.dumps({k: val for k, val in item.items() if k not in spared}, ensure_ascii=False))
                 for n, item in enumerate(items, 1)],
            )
        return {"run_id": run_id, "reused": False}

    def eligible_tasks(self, mode):
        left, right, _ = MODES[mode]
        return [t["id"] for t in self.library.tasks() if {left, right} <= {f["kind"] for f in t["files"]}]

    def batch(self, task_ids, mode):
        outcomes = []
        for t_id in dict.fromkeys(task_ids):
            try:
                outcomes.append({"task_id": t_id, **self.analyze(t_id, mode)})
            except (ImportProblem, AlignmentProblem) as err:
                outcomes.append({"task_id": t_id, "error": str(err)})
        return outcomes

    def runs(self, task_id):
        with self.library.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT r.id,r.task_id,r.mode,r.created_at,r.elapsed_ms,r.stale_at,r.stale_reason,r.source_sha,
                          r.target_sha,v.engine_version
                   FROM analysis_runs r JOIN analysis_versions v ON v.id=r.version_id
                   WHERE task_id=? ORDER BY r.id DESC""", (task_id,)
            )]

    def run(self, run_id):
        with self.library.connect() as db:
            record = db.execute(
                """SELECT r.*,v.engine_version FROM analysis_runs r JOIN analysis_versions v ON v.id=r.version_id
                   WHERE r.id=?""", (run_id,),
            ).fetchone()
            if record is None:
                raise ImportProblem("没有该分析记录。")
            record = dict(record)
            record["items"] = []
            for row in db.execute("SELECT * FROM diff_items WHERE run_id=? ORDER BY ordinal", (run_id,)):
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                item.update(json.loads(item.pop("details_json")))
                record["items"].append(item)
        return record

    def review(self, item_id, state, notes):
        if state not in REVIEW:
            raise ImportProblem("无效的审核状态。")
        with self.library.connect(write=True) as db:
            ok = db.execute(
                """UPDATE diff_items SET review_status=?,review_notes=?,reviewed_at=? WHERE id=? AND
                   EXISTS(SELECT 1 FROM analysis_runs r WHERE r.id=run_id AND r.stale_at IS NULL)""",
                (state, notes, now() if state != "pending" or notes.strip() else None, item_id),
            ).rowcount
            if ok != 1:
                raise ImportProblem("仅可审核当前、未过期的分析结果。")

    def origin(self, task_id):
        with self.library.connect() as db:
            result = db.execute("""SELECT x.*,o.label FROM task_recording_origins x
                                   JOIN recording_origins o ON x.origin_id=o.id WHERE x.task_id=?""", (task_id,)).fetchone()
            return dict(result) if result else None

    def set_origin(self, task_id, label, evidence):
        label = " ".join(label.split())
        evidence = evidence.strip()
        if not label or not evidence:
            raise ImportProblem("请提供真实录音来源的本地分组名与核对依据。")
        if len(label) > 120 or len(evidence) > 2000:
            raise ImportProblem("来源标签或核对依据太长。")
        with self.library.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO recording_origins(identity_key,label,created_at) VALUES (?,?,?)",
                       (label.casefold(), label, now()))
            origin = db.execute("SELECT id FROM recording_origins WHERE identity_key=?", (label.casefold(),)).fetchone()["id"]
            db.execute("""INSERT INTO task_recording_origins VALUES (?,?,?,?)
                          ON CONFLICT(task_id) DO UPDATE SET origin_id=excluded.origin_id,
                            evidence_note=excluded.evidence_note,confirmed_at=excluded.confirmed_at""",
                       (task_id, origin, evidence, now()))
        return origin

    def clear_origin(self, task_id):
        with self.library.connect(write=True) as db:
            db.execute("DELETE FROM task_recording_origins WHERE task_id=?", (task_id,))


def counts(run):
    return Counter(item["kind"] for item in run["items"] if item["operation"] != "retain"), sum(
        item["confidence"] == "ambiguous" for item in run["items"]
    )


def export(run, fmt):
    metadata = {k: run[k] for k in ("task_id", "mode", "source_file_id", "target_file_id", "source_sha", "target_sha",
                                    "engine_version", "created_at", "stale_at", "stale_reason")}

    def item_record(item):
        return metadata | item

    if fmt == "jsonl":
        # Empty analyses also have a header record with provenance.
        return "\n".join([json.dumps({"record": "run", "run_id": run["id"], **metadata}, ensure_ascii=False)]
                         + [json.dumps({"record": "diff", **item_record(i)}, ensure_ascii=False) for i in run["items"]]) + "\n"
    if fmt != "csv":
        raise ValueError("未知导出格式")
    columns = list(metadata) + [
        "id", "run_id", "ordinal", "kind", "operation", "confidence", "source_start", "source_end", "target_start",
        "target_end", "tags", "source_text", "target_text", "source_before", "source_after", "target_before",
        "target_after", "source_speaker", "target_speaker", "review_status", "review_notes", "reviewed_at",
    ]
    stream = io.StringIO(newline="")
    csvfile = csv.DictWriter(stream, fieldnames=columns)
    csvfile.writeheader()
    for item in run["items"]:
        flat = item_record(item)
        # Excel-safe text cells; use JSONL for exact machine round-trip.
        for key, val in flat.items():
            if isinstance(val, (list, dict)):
                flat[key] = json.dumps(val, ensure_ascii=False)
            elif isinstance(val, str) and val.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
                flat[key] = "'" + val
        csvfile.writerow(flat)
    return "\ufeff" + stream.getvalue()
