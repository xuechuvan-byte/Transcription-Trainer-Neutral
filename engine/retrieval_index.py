"""A replaceable sidecar. Only token digests, IDs and explicit trust/history metadata."""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from engine.ingest import ImportProblem
from engine.library import now

VERSION="tt-search-index-1.0.0"
SCHEMA=(
    """CREATE TABLE IF NOT EXISTS search_meta(name TEXT PRIMARY KEY,value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS search_docs(
       id INTEGER PRIMARY KEY,entry TEXT NOT NULL UNIQUE, signature TEXT NOT NULL,
       action TEXT NOT NULL,language TEXT NOT NULL,terms INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS search_terms(
       term TEXT NOT NULL,doc_id INTEGER NOT NULL REFERENCES search_docs(id) ON DELETE CASCADE,
       weight REAL NOT NULL,PRIMARY KEY(term,doc_id))""",
    "CREATE INDEX IF NOT EXISTS search_terms_by_doc ON search_terms(doc_id)",
    """CREATE TABLE IF NOT EXISTS search_history(
       id TEXT PRIMARY KEY, created_at TEXT NOT NULL, task_id INTEGER, file_id INTEGER, file_sha TEXT,
       query_digest TEXT NOT NULL, selection_json TEXT NOT NULL, settings_json TEXT NOT NULL, excludes_json TEXT NOT NULL,
       result_json TEXT NOT NULL, rules_json TEXT NOT NULL, index_mode TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS disclosure_scope(
       file_id INTEGER NOT NULL, sha256 TEXT NOT NULL, scope TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)),
       reason TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(file_id,sha256,scope))""",
    """CREATE TABLE IF NOT EXISTS disclosure_manual(
       query_digest TEXT NOT NULL, scope TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)), reason TEXT NOT NULL,
       updated_at TEXT NOT NULL, PRIMARY KEY(query_digest,scope))""",
    """CREATE TABLE IF NOT EXISTS disclosure_events(
       id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, target_type TEXT NOT NULL, reference TEXT NOT NULL,
       enabled INTEGER NOT NULL, reason TEXT NOT NULL)""",
)
LANES=("delete","keep","normalize")


class SearchIndex:
    def __init__(self,path,allow_fts=True):
        self.path=Path(path).resolve()
        if self.path.drive.upper()!="D:":raise ImportProblem("索引仅能写入 D 盘。")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.has_fts=False
        with self.connect(write=True) as db:
            for stmt in SCHEMA:db.execute(stmt)
            if allow_fts:
                try:
                    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(phrase,context, tokenize='unicode61')")
                    db.execute("SELECT rowid FROM search_fts LIMIT 1").fetchall()
                    self.has_fts=True
                except sqlite3.OperationalError:
                    self.has_fts=False

    @contextmanager
    def connect(self,write=False):
        db=sqlite3.connect(self.path,timeout=15)
        try:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:db.execute("BEGIN IMMEDIATE")
            with db:yield db
        finally:
            db.close()

    @staticmethod
    def _mark(db,key,value):
        db.execute("INSERT INTO search_meta VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",(key,value))

    def sync(self,db,documents,rebuild=False):
        """Always prunes excluded membership before BM25, including current-task answers."""
        last=dict(db.execute("SELECT name,value FROM search_meta"))
        stored={r["entry"]:dict(r) for r in db.execute("SELECT * FROM search_docs")}
        has_table=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='search_fts'").fetchone())
        had_fts=last.get("mode")=="fts5"
        mode="fts5" if self.has_fts else "fallback"
        if had_fts and not self.has_fts and has_table:
            try:db.execute("DELETE FROM search_fts")
            except sqlite3.OperationalError:pass  # Extension absent; stale table is never queried, rebuilt when restored.
        rebuild=bool(rebuild or last.get("version")!=VERSION or last.get("mode")!=mode)
        if rebuild:
            if self.has_fts:db.execute("DELETE FROM search_fts")
            db.execute("DELETE FROM search_docs")
        current={} if rebuild else stored.copy()
        deleted=(len(stored) if rebuild else 0); added=changed=0
        for entry in set(current)-set(documents):
            row=current.pop(entry)
            if self.has_fts:db.execute("DELETE FROM search_fts WHERE rowid=?",(row["id"],))
            db.execute("DELETE FROM search_docs WHERE id=?",(row["id"],))
            deleted+=1
        for entry,doc in documents.items():
            old=current.get(entry)
            if old and old["signature"]==doc["signature"]:continue
            weight={}
            for i,body in enumerate((doc["context"],doc["phrase"]),1):
                for token in set(body.split()):
                    weight[token]=weight.get(token,0)+i
            if old:
                identifier=old["id"]; changed+=1
                if self.has_fts:db.execute("DELETE FROM search_fts WHERE rowid=?",(identifier,))
                db.execute("DELETE FROM search_terms WHERE doc_id=?",(identifier,))
                db.execute("UPDATE search_docs SET signature=?,action=?,language=?,terms=? WHERE id=?",
                           (doc["signature"],doc["action"],doc["language"],len(weight),identifier))
            else:
                identifier=db.execute("INSERT INTO search_docs(entry,signature,action,language,terms) VALUES(?,?,?,?,?)",
                          (entry,doc["signature"],doc["action"],doc["language"],len(weight))).lastrowid
                added+=1
            db.executemany("INSERT INTO search_terms VALUES(?,?,?)",[(key,identifier,value) for key,value in weight.items()])
            if self.has_fts:
                db.execute("INSERT INTO search_fts(rowid,phrase,context) VALUES(?,?,?)",(identifier,doc["phrase"],doc["context"]))
        result=dict(mode=mode,documents=len(documents),added=added,changed=changed,removed=deleted,rebuild=rebuild)
        self._mark(db,"version",VERSION);self._mark(db,"mode",mode)
        if rebuild or changed or added or deleted or "sync" not in last:
            self._mark(db,"sync",now());self._mark(db,"delta",json.dumps(result))
        return result

    def status(self):
        with self.connect() as db:
            state=dict(db.execute("SELECT name,value FROM search_meta"))
            return dict(fts5=self.has_fts,documents=db.execute("SELECT count(*) FROM search_docs").fetchone()[0],
                        history=db.execute("SELECT count(*) FROM search_history").fetchone()[0],
                        last_mode=state.get("mode"),last_sync=state.get("sync"),delta=json.loads(state.get("delta","{}")))

    def candidates(self,db,term_codes,lane,limit):
        if lane not in LANES:return []
        terms=tuple(dict.fromkeys(term_codes))[:42]
        if not terms:return []
        if self.has_fts:
            query=" OR ".join('"'+t+'"' for t in terms)
            try:
                rows=db.execute("""SELECT d.entry,bm25(search_fts, 4.0, 1.0) AS rank
                                   FROM search_fts JOIN search_docs d ON d.id=search_fts.rowid
                                   WHERE search_fts MATCH ? AND d.action=? ORDER BY rank,d.entry LIMIT ?""",
                                (query,lane,limit)).fetchall()
                return [(r["entry"],max(0.0,-r["rank"])) for r in rows]
            except sqlite3.OperationalError:
                # Availability can change mid-run. This branch still only sees the scoped postings.
                self.has_fts=False
        args=",".join("?" for _ in terms)
        df={r[0]:r[1] for r in db.execute(f"SELECT term,count(*) FROM search_terms WHERE term IN ({args}) GROUP BY term",terms)}
        n=db.execute("SELECT count(*) FROM search_docs").fetchone()[0]
        results={}
        for r in db.execute(f"""SELECT d.entry,t.term,t.weight,d.terms FROM search_terms t JOIN search_docs d ON d.id=t.doc_id
                            WHERE t.term IN ({args}) AND d.action=?""",(*terms,lane)):
            score=r["weight"]*math.log1p((n+1)/(1+df[r["term"]]))/(1+.015*r["terms"])
            results[r["entry"]]=results.get(r["entry"],0.0)+score
        return sorted(results.items(),key=lambda x:(-x[1],x[0]))[:limit]
