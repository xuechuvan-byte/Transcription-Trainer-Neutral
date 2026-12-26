"""Phase-02 staging catalog. No records are exported to a learning store."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from engine.ingest import AUDIO, AUDIO_MAX, KINDS, TEXT_MAX, ImportProblem, guess_language, parse_name, parse_text

AUTH = ("pending", "authorized", "not_authorized")
LANGUAGES = ("auto", "unknown", "zh", "en", "zh-en", "other")

SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_groups (
    id TEXT PRIMARY KEY, source_number TEXT UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY, group_id TEXT NOT NULL REFERENCES recording_groups(id),
    start_sec INTEGER, end_sec INTEGER, created_at TEXT NOT NULL,
    CHECK ((start_sec IS NULL AND end_sec IS NULL) OR
           (start_sec IS NOT NULL AND end_sec IS NOT NULL AND start_sec >= 0 AND end_sec > start_sec))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_task_per_range
    ON tasks(group_id, coalesce(start_sec,-1), coalesce(end_sec,-1));
CREATE TABLE IF NOT EXISTS blobs (
    sha256 TEXT PRIMARY KEY, local_path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL CHECK(size > 0)
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id), sha256 TEXT NOT NULL REFERENCES blobs(sha256),
    kind TEXT NOT NULL CHECK(kind IN ('audio','human_corrected','full_verbatim','ai_cleaned','unclassified')),
    ingest_kind TEXT NOT NULL, original_name TEXT NOT NULL, canonical_name TEXT NOT NULL,
    extension TEXT NOT NULL, source_hint TEXT, start_sec INTEGER, end_sec INTEGER, parse_issue TEXT NOT NULL,
    language TEXT NOT NULL, encoding TEXT, imported_at TEXT NOT NULL,
    authorization TEXT NOT NULL CHECK(authorization IN ('pending','authorized','not_authorized')),
    status TEXT NOT NULL CHECK(status IN ('pending','conflict','auto','manual')),
    reason TEXT NOT NULL, notes TEXT NOT NULL, held INTEGER NOT NULL DEFAULT 0 CHECK(held IN (0,1)),
    UNIQUE(sha256, canonical_name, ingest_kind),
    CHECK((task_id IS NULL AND status IN ('pending','conflict')) OR
          (task_id IS NOT NULL AND status IN ('auto','manual')))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_file_per_slot ON files(task_id,kind) WHERE task_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS import_events (
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id), supplied_name TEXT NOT NULL,
    source TEXT NOT NULL, result TEXT NOT NULL, happened_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS authorized_matched_files AS
    SELECT f.id, f.task_id, f.kind, f.sha256, f.language, b.local_path
    FROM files f JOIN blobs b ON b.sha256=f.sha256
    WHERE f.authorization='authorized' AND f.task_id IS NOT NULL AND f.status IN ('auto','manual');
PRAGMA user_version=1;
"""


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


class Library:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.db = self.root / "database" / "catalog.sqlite3"
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5):
                raise ImportProblem("数据库版本不兼容；没有修改现有数据库。")
            if version == 0:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
            else:
                from engine.schema_compat import upgrade_catalog_names
                upgrade_catalog_names(db)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.db, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
                if write and db.execute("PRAGMA user_version").fetchone()[0] in (2, 3, 4, 5):
                    from engine.analysis_store import invalidate
                    invalidate(db)
        finally:
            db.close()

    @staticmethod
    def _metadata(language, authorization):
        if language not in LANGUAGES or authorization not in AUTH:
            raise ImportProblem("未知的语言或授权选项。")

    def add(self, name, data, *, kind="auto", language="auto", encoding="auto",
            authorization="pending", notes="", source="picker", target=None):
        self._metadata(language, authorization)
        parsed = parse_name(name, kind)
        if not data or len(data) > (AUDIO_MAX if parsed.kind == "audio" else TEXT_MAX):
            raise ImportProblem("文件为空或超过该类型的大小限制。")
        body, detected = ("", None) if parsed.kind == "audio" else parse_text(data, parsed.extension, encoding)
        lang = guess_language(body) if language == "auto" else language
        digest = hashlib.sha256(data).hexdigest()
        with self.connect(write=True) as db:
            old = db.execute("SELECT * FROM files WHERE sha256=? AND canonical_name=? AND ingest_kind=?",
                             (digest, parsed.canonical, parsed.kind)).fetchone()
            if old:
                self._event(db, old["id"], parsed.filename, source, "duplicate")
                return {"id": old["id"], "result": "duplicate", "status": old["status"],
                        "reason": "相同内容和规范文件名已导入；未改动授权或匹配。"}
            blob = db.execute("SELECT * FROM blobs WHERE sha256=?", (digest,)).fetchone()
            if blob is None:
                area = parsed.kind if parsed.kind in KINDS else "inbox"
                relative = Path("data") / area / digest[:2] / (digest + parsed.extension)
                self._write_blob(relative, data, digest)
                db.execute("INSERT INTO blobs VALUES (?,?,?)", (digest, relative.as_posix(), len(data)))
            held = int(blob is not None)
            reason = "相同内容已由另一个名称或类型导入；未复制字节，需人工确认。" if held else ""
            file_id = db.execute(
                """INSERT INTO files(sha256,kind,ingest_kind,original_name,canonical_name,extension,source_hint,
                   start_sec,end_sec,parse_issue,language,encoding,imported_at,authorization,status,reason,notes,held)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (digest, parsed.kind, parsed.kind, parsed.filename, parsed.canonical, parsed.extension,
                 parsed.source_id, parsed.start, parsed.end, parsed.issue, lang, detected, now(), authorization,
                 "conflict" if held else "pending", reason, notes, held),
            ).lastrowid
            if target is not None:
                try:
                    # Supplement selection is explicit, but a shared-content conflict still requires review.
                    if not held and not parsed.issue:
                        self._assign(db, file_id, int(target), parsed.kind)
                except ImportProblem as error:
                    db.execute("UPDATE files SET held=1,status='conflict',reason=? WHERE id=?",
                               (str(error), file_id))
            self._reconcile(db)
            result = "shared_content" if held else "imported"
            self._event(db, file_id, parsed.filename, source, result)
            row = db.execute("SELECT status,reason FROM files WHERE id=?", (file_id,)).fetchone()
            return {"id": file_id, "result": result, **dict(row)}

    def _write_blob(self, relative, data, digest):
        target = self._blob_path(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                name = stream.name
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, target)  # atomic create without overwrite
            except FileExistsError:
                with target.open("rb") as original:
                    if hashlib.file_digest(original, "sha256").hexdigest() != digest:
                        raise ImportProblem("托管目录有同名但内容不同的文件；未覆盖。")
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)

    def _blob_path(self, relative):
        result = (self.root / relative).resolve()
        if not result.is_relative_to(self.root / "data"):
            raise ImportProblem("托管文件路径不在项目 data 目录内。")
        return result

    @staticmethod
    def _event(db, file_id, name, source, result):
        db.execute("INSERT INTO import_events(file_id,supplied_name,source,result,happened_at) VALUES (?,?,?,?,?)",
                   (file_id, name, source, result, now()))

    @staticmethod
    def _ensure_task(db, source_id, start, end):
        group = "SOURCE:" + source_id if source_id else "LOCAL:" + uuid.uuid4().hex
        db.execute("INSERT OR IGNORE INTO recording_groups VALUES (?,?,?)", (group, source_id, now()))
        db.execute("INSERT OR IGNORE INTO tasks(group_id,start_sec,end_sec,created_at) VALUES (?,?,?,?)",
                   (group, start, end, now()))
        return db.execute(
            "SELECT id FROM tasks WHERE group_id=? AND start_sec IS ? AND end_sec IS ?", (group, start, end)
        ).fetchone()["id"]

    @staticmethod
    def _task_row(db, task_id):
        task = db.execute("""SELECT t.*,g.source_number FROM tasks t JOIN recording_groups g ON t.group_id=g.id
                             WHERE t.id=?""", (task_id,)).fetchone()
        if not task:
            raise ImportProblem("任务不存在。")
        return task

    @staticmethod
    def _file_row(db, file_id):
        row = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not row:
            raise ImportProblem("文件记录不存在。")
        return row

    def _assign(self, db, file_id, task_id, kind):
        file, task = self._file_row(db, file_id), self._task_row(db, task_id)
        if kind not in KINDS or (file["extension"] in AUDIO) != (kind == "audio"):
            raise ImportProblem("请选择与文件格式兼容的类型。")
        if file["source_hint"] and file["source_hint"] != task["source_number"]:
            raise ImportProblem("文件名的 来源编号与该任务不同，禁止合并。")
        if file["start_sec"] is not None and (file["start_sec"], file["end_sec"]) != (task["start_sec"], task["end_sec"]):
            raise ImportProblem("文件名的切片范围与该任务不同，禁止合并。")
        if db.execute("SELECT 1 FROM files WHERE task_id=? AND kind=? AND id!=?",
                      (task_id, kind, file_id)).fetchone():
            raise ImportProblem("该任务同类型槽位已被占用；请先将现有文件解除匹配。")
        db.execute("UPDATE files SET task_id=?,kind=?,status='manual',held=0,reason='人工确认匹配。' WHERE id=?",
                   (task_id, kind, file_id))

    def assign(self, file_id, task_id, kind):
        with self.connect(write=True) as db:
            self._assign(db, file_id, task_id, kind)
            self._reconcile(db)

    def create_for(self, file_id, kind):
        with self.connect(write=True) as db:
            row = self._file_row(db, file_id)
            task_id = self._ensure_task(db, row["source_hint"], row["start_sec"], row["end_sec"])
            self._assign(db, file_id, task_id, kind)
            self._reconcile(db)
            return task_id

    def detach(self, file_id):
        with self.connect(write=True) as db:
            self._file_row(db, file_id)
            db.execute("""UPDATE files SET task_id=NULL,status='pending',held=1,
                           reason='已人工解除匹配；需要再次确认。' WHERE id=?""", (file_id,))
            self._reconcile(db)

    def update_metadata(self, file_id, language, authorization, notes):
        self._metadata(language, authorization)
        if language == "auto":
            raise ImportProblem("编辑时请选择实际语言或未知。")
        with self.connect(write=True) as db:
            previous=self._file_row(db, file_id)
            cache=self.root / "database" / "retrieval.sqlite3"
            if previous["authorization"]!=authorization and cache.is_file():
                if not cache.resolve().is_relative_to(self.root / "database"):
                    raise ImportProblem("外部授权索引路径不在数据库目录。")
                # Revoke the independent disclosure grant atomically with any ordinary auth change.
                db.execute("ATTACH DATABASE ? AS retrieval_rights",(str(cache),))
                ledger=db.execute("SELECT 1 FROM retrieval_rights.sqlite_master WHERE name='disclosure_scope'").fetchone()
                if ledger:
                    stamp=now()
                    grants=db.execute("SELECT sha256 FROM retrieval_rights.disclosure_scope WHERE file_id=? AND enabled=1",(file_id,)).fetchall()
                    db.execute("""UPDATE retrieval_rights.disclosure_scope SET enabled=0,reason=?,updated_at=?
                               WHERE file_id=? AND enabled=1""",("普通使用授权发生变化，外部范围须重新核准。",stamp,file_id))
                    db.executemany("""INSERT INTO retrieval_rights.disclosure_events(created_at,target_type,reference,enabled,reason)
                                    VALUES (?,?,?,?,?)""",
                                   [(stamp,"file",f"{file_id}:{g['sha256']}",0,"普通授权变更，旧外部许可撤销。") for g in grants])
            db.execute("UPDATE files SET language=?,authorization=?,notes=? WHERE id=?",
                       (language, authorization, notes, file_id))

    @staticmethod
    def _set(db, rows, status, reason, task_id=None):
        db.executemany("UPDATE files SET task_id=?,status=?,reason=? WHERE id=?",
                       [(task_id, status, reason, row["id"]) for row in rows])

    def _apply_slots(self, db, groups):
        for (task, kind), rows in groups.items():
            occupied = db.execute("SELECT 1 FROM files WHERE task_id=? AND kind=?", (task, kind)).fetchone()
            if occupied or len(rows) > 1:
                self._set(db, rows, "conflict", "同一任务的同类文件有竞争或已被人工占用；请选择保留项。")
            else:
                self._set(db, rows, "auto", "来源编号、切片范围和文件类型唯一对应。", task)

    def _reconcile(self, db):
        db.execute("UPDATE files SET task_id=NULL,status='pending' WHERE status='auto'")
        eligible = db.execute("SELECT * FROM files WHERE status!='manual' AND held=0 ORDER BY id").fetchall()
        slots, texts = defaultdict(list), []
        for row in eligible:
            if row["parse_issue"]:
                self._set(db, [row], "conflict", row["parse_issue"])
            elif not row["source_hint"]:
                self._set(db, [row], "pending", "没有可唯一识别的 来源编号，请人工匹配。")
            elif row["kind"] == "unclassified":
                self._set(db, [row], "pending", "文件名未明确文稿类型，请人工选择。")
            elif row["kind"] == "audio":
                task = self._ensure_task(db, row["source_hint"], row["start_sec"], row["end_sec"])
                slots[(task, "audio")].append(row)
            else:
                texts.append(row)
        self._apply_slots(db, slots)
        slots = defaultdict(list)
        indexed = defaultdict(list)
        for task in db.execute("""SELECT t.id,t.start_sec,t.end_sec,g.source_number,
                                  EXISTS(SELECT 1 FROM files f WHERE f.task_id=t.id AND f.kind='audio') AS has_audio
                                  FROM tasks t JOIN recording_groups g ON t.group_id=g.id"""):
            indexed[task["source_number"]].append(task)
        for row in texts:
            choices = indexed[row["source_hint"]]
            start, end = row["start_sec"], row["end_sec"]
            if start is None and any(t["start_sec"] is not None for t in choices):
                self._set(db, [row], "conflict", "该 来源任务有切片，稿件无范围；不会自动挂入切片或整段。")
                continue
            match = next((t for t in choices if (t["start_sec"], t["end_sec"]) == (start, end)), None)
            if not match or not match["has_audio"]:
                self._set(db, [row], "pending", "尚无已确定且范围一致的原始音频。")
                continue
            slots[(match["id"], row["kind"])].append(row)
        self._apply_slots(db, slots)

    def tasks(self):
        with self.connect() as db:
            tasks = [dict(row) for row in db.execute(
                """SELECT t.*,g.source_number FROM tasks t JOIN recording_groups g ON t.group_id=g.id
                   ORDER BY t.id DESC""")]
            files = defaultdict(list)
            for row in db.execute("SELECT * FROM files WHERE task_id IS NOT NULL ORDER BY id"):
                files[row["task_id"]].append(dict(row))
            for task in tasks:
                task["files"] = files[task["id"]]
            return tasks

    def files(self, task_id=None):
        with self.connect() as db:
            condition = "WHERE f.task_id=?" if task_id is not None else ""
            return [dict(row) for row in db.execute(
                """SELECT f.*,b.local_path,b.size FROM files f JOIN blobs b ON f.sha256=b.sha256 """
                + condition + " ORDER BY f.id DESC", (task_id,) if task_id is not None else ())]

    def preview(self, row, encoding=None):
        path = self._blob_path(row["local_path"])
        if not path.is_file():
            raise ImportProblem("托管文件已缺失；记录仍保留。")
        if row["kind"] == "audio":
            return path, AUDIO[row["extension"]]
        override = encoding or row["encoding"] or "auto"
        if override == "docx":
            override = "auto"
        with path.open("rb") as stream:
            return parse_text(stream.read(TEXT_MAX + 1), row["extension"], override)
