"""Phase 08: immutable imported baseline and re-audited, non-production candidate versions."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import uuid
from collections import Counter,defaultdict
from contextlib import contextmanager

from engine.environment import ROOT
from engine.ingest import ImportProblem
from engine.library import now
from engine.pattern_analysis import Analytics,identify
from engine.prompt_text import (ACTION_ZH,CLUES,MAX_BASE_BYTES,NAMES,SECTIONS,VERSION,baseline_core_conflicts,
                                block_conflict,compose,decode_baseline,encode,envelope,estimate,hash_json,heading,end,normalize,options,sha_bytes)
from engine.retrieval_store import Retrieval

SCHEMA=(
 """CREATE TABLE IF NOT EXISTS prompt_baselines(
 id TEXT PRIMARY KEY, label TEXT NOT NULL, original_name TEXT NOT NULL, file_name TEXT NOT NULL UNIQUE, codec TEXT NOT NULL,
 original BLOB NOT NULL, byte_sha256 TEXT NOT NULL UNIQUE, content_sha256 TEXT NOT NULL, source_kind TEXT NOT NULL
 CHECK(source_kind IN('user_confirmed_baseline','synthetic')), created_at TEXT NOT NULL, imported_at TEXT NOT NULL)""",
 """CREATE TABLE IF NOT EXISTS prompt_local_state(id INTEGER PRIMARY KEY CHECK(id=1),base_id TEXT NOT NULL REFERENCES prompt_baselines(id))""",
 """CREATE TABLE IF NOT EXISTS prompt_baseline_disclosure(
 baseline_id TEXT PRIMARY KEY REFERENCES prompt_baselines(id),enabled INTEGER NOT NULL CHECK(enabled IN(0,1)),reason TEXT NOT NULL,at TEXT NOT NULL)""",
 """CREATE TABLE IF NOT EXISTS prompt_versions(
 id TEXT PRIMARY KEY,base_id TEXT NOT NULL REFERENCES prompt_baselines(id),parent_id TEXT REFERENCES prompt_versions(id),
 mode TEXT NOT NULL CHECK(mode IN('global','dynamic')), history_id TEXT, input_digest TEXT, algorithm TEXT NOT NULL,
 plan_json TEXT NOT NULL, config_json TEXT NOT NULL, content_sha256 TEXT NOT NULL, chars INTEGER NOT NULL,
 token_estimate INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('candidate','reviewed','affected','disabled','rolled_back','blocked')),
 evaluation_status TEXT NOT NULL DEFAULT 'pending_stage09', evaluation_json TEXT, created_at TEXT NOT NULL)""",
 """CREATE TABLE IF NOT EXISTS prompt_events(
 id INTEGER PRIMARY KEY, version_id TEXT REFERENCES prompt_versions(id), base_id TEXT REFERENCES prompt_baselines(id),
 operation TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
 "CREATE INDEX IF NOT EXISTS prompt_events_version ON prompt_events(version_id,id)",
)
OPEN=("candidate","reviewed")
STATE_ZH={"candidate":"待审核候选","reviewed":"已人工审核（非生产）","affected":"引用已受影响","disabled":"已停用",
          "rolled_back":"已回滚至原版预览","blocked":"原版核心冲突待核对"}


def reason(text,min_len=8):
    if not isinstance(text,str) or not min_len<=len(text.strip())<=2000:
        raise ImportProblem(f"请输入 {min_len}–2000 字符的人工依据。")
    return text.strip()


def _atomic_bytes(target,data):
    name=None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as stream:
            name=stream.name;stream.write(data);stream.flush();os.fsync(stream.fileno())
        try:os.link(name,target)
        except FileExistsError:
            if target.read_bytes()!=data:raise ImportProblem("同名原件的内容不一致，拒绝覆盖。")
    finally:
        if name is not None:
            from pathlib import Path
            Path(name).unlink(missing_ok=True)
    if target.read_bytes()!=data:raise ImportProblem("原始提示词保存读回失败。")


def _rule_view(row):
    return dict(id=row["id"],version=row["revision"],version_id=row["version_id"],phrase=row["phrase"],
                language=row["language"],feature=row["feature"],action=row["action"],conditions=row["wording"],
                evidence_ids=sorted(x["entry_id"] for group in row["live"].values() for x in group),
                rule_version=row["engine_version"],support_origins=row["numbers"]["origins"])


class PromptStore:
    def __init__(self,lib):
        self.lib=lib
        self.ret=Retrieval(lib)
        self.kb=self.ret.kb
        self.patterns=self.ret.patterns
        self.path=(lib.root/"database"/"prompt_versions.sqlite3").resolve()
        self.folder=(lib.root/"prompts"/"baselines").resolve()
        if (self.path.drive.upper()!="D:" or not self.path.is_relative_to(lib.root/"database") or
                not self.folder.is_relative_to(lib.root/"prompts")):
            raise ImportProblem("提示词库和基线原件只能位于 D 盘项目目录。")
        from engine.schema_compat import upgrade_baseline_kind
        with self.connect() as db:
            upgrade_baseline_kind(db, SCHEMA[0])
        with self.connect(True) as db:
            for stmt in SCHEMA:db.execute(stmt)

    @contextmanager
    def connect(self,write=False):
        db=sqlite3.connect(self.path,timeout=15)
        try:
            db.row_factory=sqlite3.Row;db.execute("PRAGMA foreign_keys=ON")
            if write:db.execute("BEGIN IMMEDIATE")
            with db:yield db
        finally:db.close()

    @staticmethod
    def _event(db,operation,detail,vid=None,base=None):
        db.execute("INSERT INTO prompt_events(version_id,base_id,operation,details_json,created_at) VALUES(?,?,?,?,?)",
                   (vid,base,operation,encode(detail),now()))

    def import_baseline(self,raw,name,confirmed=False,codec="auto",synthetic=False,created=None):
        if confirmed is not True:raise ImportProblem("须由用户明确确认这是实际使用的完整 原始基线 原件；系统不会推定。")
        if synthetic and self.lib.root==ROOT:
            raise ImportProblem("正式项目不允许导入合成基线。")
        if not isinstance(name,str) or not name.strip():raise ImportProblem("请提供原始文件名。")
        name=name.rsplit("\\",1)[-1].rsplit("/",1)[-1]
        if not name or len(name)>240 or any(ord(c)<32 for c in name):raise ImportProblem("原始文件名无效。")
        text,codec=decode_baseline(raw,codec)
        digest=sha_bytes(raw); content=sha_bytes(text.encode("utf-8"))
        basename=f"baseline-{digest}.txt"
        with self.connect(True) as db:
            existing=db.execute("SELECT id,source_kind FROM prompt_baselines WHERE byte_sha256=?",(digest,)).fetchone()
            kind="synthetic" if synthetic else "user_confirmed_baseline"
            if existing:
                if existing["source_kind"]!=kind:raise ImportProblem("同一原件不能更改基线真实性标签。")
                self._base(db,existing["id"])
                return existing["id"]
            self.folder.mkdir(parents=True,exist_ok=True)
            _atomic_bytes(self.folder/basename,raw)
            bid=str(uuid.uuid4()); stamp=now()
            db.execute("INSERT INTO prompt_baselines VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (bid,"合成验收基线（非 原始基线）" if synthetic else "原始基线（用户确认原件）",
                        name,basename,codec,raw,digest,content,kind,created or stamp,stamp))
            db.execute("INSERT OR IGNORE INTO prompt_local_state VALUES(1,?)",(bid,))
            self._event(db,"import_baseline",dict(sha256=digest,encoding=codec,source_kind=kind),base=bid)
        return bid

    def _base(self,db,bid):
        row=db.execute("SELECT * FROM prompt_baselines WHERE id=?",(bid,)).fetchone()
        if row is None:raise ImportProblem("没有匹配的基线；请导入经确认的完整原版。")
        base=dict(row); path=(self.folder/base["file_name"]).resolve()
        if not path.is_relative_to(self.folder):raise ImportProblem("基线原件路径越界。")
        try:stored=path.read_bytes()
        except OSError as err:raise ImportProblem("基线原件缺失；只允许从备份修复，不从候选稿重建。") from err
        if stored!=base["original"] or sha_bytes(stored)!=base["byte_sha256"]:
            raise ImportProblem("基线原件字节校验失败。")
        base["text"]=decode_baseline(stored,base["codec"])[0]
        if sha_bytes(base["text"].encode("utf-8"))!=base["content_sha256"]:raise ImportProblem("基线文本哈希校验失败。")
        base["path"]=str(path)
        return base

    def baselines(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("""SELECT b.id,b.label,b.original_name,b.byte_sha256,b.content_sha256,
               b.source_kind,b.created_at,b.imported_at,b.codec,(s.base_id IS NOT NULL) AS local_reference,
               coalesce(d.enabled,0) AS external_allowed FROM prompt_baselines b
               LEFT JOIN prompt_local_state s ON s.base_id=b.id LEFT JOIN prompt_baseline_disclosure d ON d.baseline_id=b.id
               ORDER BY b.imported_at DESC,b.rowid DESC""")]

    def base(self,bid):
        with self.connect() as db:
            return self._base(db,bid)

    def _training(self,cat):
        # The phase-07 strict scope reads only metadata for held-out cases, never their drafts or answer blobs.
        allowed,_,_=self.ret._scope(cat,(),())
        return Analytics(self.kb,cat,audited=self.kb._audit(cat,retrieval_tasks=allowed))

    def _context(self,cat,idx,mode,history=None,manual=None,omit=()):
        if mode=="dynamic":
            if not history:raise ImportProblem("动态模式需要阶段 07 已执行的真实检索记录。")
            q,report=self.ret._reopen(cat,idx,history,manual,omit)
            ordered=[x["evidence"] for x in report["cases"]]
            rules={r["id"]:r for r in report["rules"]}
            return q,ordered,rules,report
        snap=self._training(cat)
        reviewed=self.patterns._refresh(cat,snap)
        rules={r["id"]:_rule_view(r) for r in reviewed if r["health"]=="eligible" and r["human_state"]=="confirmed"}
        # Both knowledge types may represent the same event. Pick a reviewed error example
        # when present; preserve the event identity and do not quote the duplicate.
        chosen=[min(e["refs"],key=lambda f:(f["kind"]!="ai_error",f["entry_id"])) for e in snap.events.values()
                if e["action"] in ACTION_ZH]
        # Count distinct audited error events for local prioritization, never a population error rate.
        # Do not echo corpus frequencies into an external prompt; each reminder pins a real example.
        frequent=Counter(r["outcome"] for r in chosen if r["kind"]=="ai_error" and r["outcome"] in CLUES)
        chosen.sort(key=lambda r:(r["kind"]!="ai_error",-frequent[r["outcome"]],r["origin"],r["phrase"] or "",r["entry_id"]))
        return None,[snap.evidence(x["entry_id"]) for x in chosen],rules,None

    @staticmethod
    def _case_pin(e):
        return hash_json([e["id"],e["revision"],e["review_id"],e["task_id"],e["recording_origin_id"],
                          e["action"],e.get("ai_error"),e["rule_version"],e["raw_text"],e["clean_text"],e["ai_text"],
                          e["contexts"],e["files"]])

    @staticmethod
    def _rule_pin(cat,r):
        row=cat.execute("""SELECT d.id,d.decision,i.review_id AS invalidated FROM pattern_reviews d
                           LEFT JOIN pattern_review_invalidations i ON i.review_id=d.id
                           WHERE version_id=? ORDER BY d.id DESC LIMIT 1""",(r["version_id"],)).fetchone()
        if not row or row["decision"]!="confirmed" or row["invalidated"]:
            raise ImportProblem("规律人工确认已改变或失效。")
        return hash_json([r["id"],r["version_id"],row["id"],r["conditions"],sorted(r["evidence_ids"])]),row["id"]

    @staticmethod
    def _phrase(e):
        src=e["contexts"]["source"]
        return identify(e["raw_text"],src["before"],src["after"],e["category"])[0] or ""

    @staticmethod
    def _pick(items,n):
        if not n:return []
        by=defaultdict(list); used=set(); picked=[]; origins=Counter()
        for row in items:by[row["action"]].append(row)
        def add(x):
            tag=x.get("event_key") or x["id"]
            if tag in used:return
            used.add(tag);picked.append(x);origins[x["recording_component"]]+=1
        # Reserve a keep and a delete example whenever budget and evidence allow, then normalize.
        for kind in ("keep","delete","normalize"):
            if by[kind] and len(picked)<n:add(by[kind][0])
        ranked=list(enumerate(items))
        while len(picked)<n:
            remaining=[(i,r) for i,r in ranked if (r.get("event_key") or r["id"]) not in used]
            if not remaining:break
            i,item=min(remaining,key=lambda pair:(origins[pair[1]["recording_component"]],pair[0]))
            add(item)
        return picked

    def _materials(self,b,case_map,rules,query,block):
        tag=block["type"]
        if tag=="raw":
            if query is None:raise ImportProblem("没有实时核验的待清理原文。")
            return dict(section="待清理原始文本",task_id=query["task_id"],range=query["selection"],quoted_text=query["text"])
        if tag=="task":
            return dict(section="任务清理说明",mode="dynamic" if query else "global",
                guidance="仅在给定逐字稿清理范围内工作；不重听、不补听、不替代原有交付规则。缺乏正反证据时优先保留。")
        if tag=="rule":
            r=rules[block["ref"]]
            return dict(section="人工确认规律（条件证据）",rule_id=r["id"],revision=r["version"],phrase=r["phrase"],
                        reviewed_action=ACTION_ZH.get(r["action"],r["action"]),conditions=r["conditions"],
                        support_ids=r["evidence_ids"])
        e=case_map[block["ref"]]
        if tag=="error":
            return dict(section="历史错误核对点（不代表错误率）",case_id=e["id"],revision=e["revision"],
                        historical_error=e["ai_error"],check=CLUES[e["ai_error"]])
        return dict(section=NAMES[block["module"]],case_id=e["id"],revision=e["revision"],historical_task_id=e["task_id"],
            reviewed_action=ACTION_ZH.get(e["action"],e["action"]),raw_fragment=e["raw_text"],confirmed_fragment=e["clean_text"],
            historical_ai_fragment=e["ai_text"],contexts=e["contexts"],review_reason=e["reason"],
            source_hashes=[x["sha256"] for x in e["files"]])

    def _construct(self,cat,b,items,rules,q,cfg):
        selected=self._pick(items,cfg["case_limit"])
        case_map={e["id"]:e for e in items}
        proposed=[]
        def add(module,tag,ref=None,pin=None,conflict=None):
            record=dict(id=f"{tag}:{ref}" if ref else tag,module=module,type=tag,ref=ref,pin=pin,include=True,
                        conflict=conflict[0] if conflict else None,reason=conflict[1] if conflict else None)
            if conflict and conflict[0]:record["include"]=False
            proposed.append(record)
        if "raw" in cfg["modules"] and q:add("raw","raw")
        if "task" in cfg["modules"] and q:add("task","task")
        if "rules" in cfg["modules"]:
            used=set()
            for r in sorted(rules.values(),key=lambda x:(-x["support_origins"],x["phrase"],x["id"]))[:30]:
                scope=normalize(r["phrase"])
                signature=(scope,r["language"],r["feature"],r["action"])
                if signature in used:continue
                used.add(signature)
                pin,_=self._rule_pin(cat,r)
                add("rules","rule",r["id"],pin,block_conflict(b["text"],scope,r["action"],r["conditions"],feature=r.get("feature")))
        if "positive" in cfg["modules"] or "negative" in cfg["modules"]:
            for e in selected:
                module="negative" if e["action"]=="keep" else "positive"
                if module in cfg["modules"]:
                    add(module,"case",e["id"],self._case_pin(e),block_conflict(b["text"],self._phrase(e),e["action"],category=e["category"]))
        if "errors" in cfg["modules"]:
            got=set()
            for e in selected:
                if e["ai_error"] not in CLUES or e["ai_error"] in got:continue
                got.add(e["ai_error"])
                add("errors","error",e["id"],self._case_pin(e),block_conflict(b["text"],self._phrase(e),e["action"],category=e["category"]))
        purposes={x["module"] for x in proposed if x["type"] in ("case","rule","error")}
        if q is None and not purposes and not baseline_core_conflicts(b["text"]):
            raise ImportProblem("没有可用学习证据或未启用证据模块；请仅预览原版，不虚构优化经验。")
        fit=cfg["max_chars"]-len(heading(b["text"]))-len(end())
        # Raw and task boundary are allocated first. Quotas reserve keep and deletion representatives.
        reserve=set()
        for action in ("keep","delete","normalize"):
            item=next((r for r in proposed if r["type"]=="case" and r["include"] and case_map[r["ref"]]["action"]==action),None)
            if item:reserve.add(item["id"])
        proposed.sort(key=lambda r:{"raw":0,"task":1,"rules":3,"negative":4,"positive":4,"errors":5}[r["module"]]
                      if r["id"] not in reserve else 2)
        for r in proposed:
            if not r["include"]:continue
            cost=len(envelope(self._materials(b,case_map,rules,q,r)))+1
            if cost>fit:
                if r["type"]=="raw":
                    raise ImportProblem("字符预算低于不可缩短的基线、安全边界与选中原文；可扩大预算或选用较短原文。")
                r["include"]=False
                r["reason"]="超出字符预算，未纳入；不截断基线和强制规则。"
            else:fit-=cost
        if fit<0:raise ImportProblem("字符预算低于不可缩短的基线与强制安全边界。")
        return sorted(proposed,key=lambda r:SECTIONS.index(r["module"]))

    def _active(self,cat,b,plan,case_map,rules,query):
        data=[]; emitted=[]; evidence={}; active_rules={}
        for r in plan:
            if not r["include"]:continue
            tag,ref=r["type"],r["ref"]
            if r["conflict"]=="hard":raise ImportProblem("硬冲突不可纳入候选。")
            if tag in ("case","error"):
                e=case_map.get(ref)
                if not e or self._case_pin(e)!=r["pin"]:
                    raise ImportProblem("至少一个引用案例已失效、撤权、改变版本或不再处于本轮允许范围。")
                evidence[ref]=e
            if tag=="rule":
                rule=rules.get(ref)
                if not rule or self._rule_pin(cat,rule)[0]!=r["pin"]:
                    raise ImportProblem("至少一条规律或其支持／反向证据已变化或失效。")
                active_rules[ref]=rule
            payload=self._materials(b,case_map,rules,query,r)
            data.append(payload)
            emitted.append((r,payload))
        text=compose(b["text"],data)
        return dict(text=text,chars=len(text),token_estimate=estimate(text),sha=sha_bytes(text.encode("utf-8")),
                    cases=list(evidence.values()),rules=list(active_rules.values()),blocks=emitted)

    def _insert(self,pdb,cat,b,mode,history,query,plan,cfg,items,rules,parent=None,event="generate",why=None):
        conflicts=baseline_core_conflicts(b["text"])
        if conflicts:
            active=dict(sha=sha_bytes(b["text"].encode()),chars=len(b["text"]),token_estimate=estimate(b["text"]))
        else:
            active=self._active(cat,b,plan,{e["id"]:e for e in items},rules,query)
            if active["chars"]>cfg["max_chars"]:raise ImportProblem("候选超出字符预算，基线不会被截断。")
        vid=str(uuid.uuid4())
        pdb.execute("""INSERT INTO prompt_versions(id,base_id,parent_id,mode,history_id,input_digest,algorithm,plan_json,
                    config_json,content_sha256,chars,token_estimate,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (vid,b["id"],parent,mode,history,query["digest"] if query else None,VERSION,encode(plan),encode(cfg),
                     active["sha"],active["chars"],active["token_estimate"],"blocked" if conflicts else "candidate",now()))
        self._event(pdb,event,dict(parent=parent,reason=why,conflicts=conflicts,chars_before=len(b["text"]),
                                  chars_after=active["chars"],modules=sorted({r["module"] for r in plan if r["include"]})),
                    vid,b["id"])
        return vid

    def generate(self,bid,mode,*,history=None,manual=None,task_id=None,selection=None,modules=None,case_limit=20,max_chars=28000):
        if mode not in ("global","dynamic"):raise ImportProblem("只支持全局或动态候选。")
        cfg=options(modules,case_limit,max_chars)
        if mode=="dynamic" and history is None:
            report=self.ret.search(manual,task=task_id,selection=selection,options={"max_results":max(1,case_limit)})
            history=report["history_id"]
        with self.lib.connect(write=True) as cat,self.ret.index.connect(write=True) as idx,self.connect(True) as pdb:
            b=self._base(pdb,bid)
            q,items,rules,report=self._context(cat,idx,mode,history,manual)
            # A base conflict is recorded as blocked, not as an effective combined prompt.
            plan=[] if baseline_core_conflicts(b["text"]) else self._construct(cat,b,items,rules,q,cfg)
            vid=self._insert(pdb,cat,b,mode,history,q,plan,cfg,items,rules)
            return vid

    @staticmethod
    def _row(pdb,vid):
        r=pdb.execute("SELECT * FROM prompt_versions WHERE id=?",(vid,)).fetchone()
        if r is None:raise ImportProblem("候选版本不存在。")
        row=dict(r);row["plan"]=json.loads(row.pop("plan_json"));row["settings"]=json.loads(row.pop("config_json"))
        return row

    def _mark(self,pdb,row,issue):
        if row["status"] in OPEN:
            pdb.execute("UPDATE prompt_versions SET status='affected' WHERE id=?",(row["id"],))
            row["status"]="affected"
            self._event(pdb,"affected",{"reason":issue},row["id"],row["base_id"])

    def _audit_unopened_manual(self,cat,row):
        # No query span is read. Only still-audited training evidence can keep the saved references current.
        snap=self._training(cat)
        rule_rows=self.patterns._refresh(cat,snap)
        rule_map={r["id"]:_rule_view(r) for r in rule_rows if r["health"]=="eligible" and r["human_state"]=="confirmed"}
        for block in row["plan"]:
            if not block["include"]:continue
            ref=block["ref"]
            if block["type"] in ("case","error"):
                current=snap.evidence(ref) if ref in snap.entries else None
                if not current or self._case_pin(current)!=block["pin"]:
                    raise ImportProblem("手输候选所引用的训练案例已失效或变化。")
            elif block["type"]=="rule":
                r=rule_map.get(ref)
                if not r or self._rule_pin(cat,r)[0]!=block["pin"]:
                    raise ImportProblem("手输候选所引用的规律或其支持证据已变化。")

    def _live(self,cat,idx,pdb,vid,manual=None):
        row=self._row(pdb,vid)
        out=dict(version=row,base=None,bundle=None,reason=None,context=None)
        try:b=self._base(pdb,row["base_id"])
        except ImportProblem as error:
            self._mark(pdb,row,str(error));out["reason"]=str(error);return out
        out["base"]=b
        if row["status"] not in OPEN:
            out["reason"]="；".join(baseline_core_conflicts(b["text"])) if row["status"]=="blocked" else "此历史版本不可作为有效候选输出。"
            return out
        if row["algorithm"]!=VERSION or baseline_core_conflicts(b["text"]):
            issue="构建器版本或基线保护条件已变化，请重新生成。"
            self._mark(pdb,row,issue);out["reason"]=issue;return out
        if row["mode"]=="dynamic":
            history=idx.execute("SELECT task_id,selection_json FROM search_history WHERE id=?",(row["history_id"],)).fetchone()
            if history is not None and history["task_id"] is None:
                # A missing or mistyped manual replay is not a data revocation or a reason to poison an otherwise intact version.
                if not isinstance(manual,str):
                    try:self._audit_unopened_manual(cat,row)
                    except ImportProblem as error:
                        self._mark(pdb,row,str(error));out["reason"]=str(error);return out
                    out["reason"]="历史不保存手输原文，请重新提供当初的完整输入。"
                    return out
                a,bound=json.loads(history["selection_json"])
                if sha_bytes(manual[a:bound].encode("utf-8"))!=row["input_digest"]:
                    out["reason"]="手输原文或当时选段指纹不一致；不显示或导出此候选。"
                    return out
        try:
            q,items,rules,report=self._context(cat,idx,row["mode"],row["history_id"],manual)
            if q and q["digest"]!=row["input_digest"]:
                raise ImportProblem("待清理原文指纹已改变。")
            active=self._active(cat,b,row["plan"],{e["id"]:e for e in items},rules,q)
            if active["sha"]!=row["content_sha256"]:
                raise ImportProblem("候选内容与所存版本哈希不一致；拒绝静默重新组装。")
        except ImportProblem as error:
            self._mark(pdb,row,str(error));out["reason"]=str(error);return out
        out.update(bundle=active,context=(q,items,rules))
        return out

    def view(self,vid,manual=None):
        with self.lib.connect(write=True) as cat,self.ret.index.connect(write=True) as idx,self.connect(True) as pdb:
            return self._live(cat,idx,pdb,vid,manual)

    def list_versions(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("""SELECT id,base_id,parent_id,mode,history_id,algorithm,chars,token_estimate,
                   status,content_sha256,evaluation_status,created_at FROM prompt_versions ORDER BY created_at DESC,rowid DESC""")]

    def events(self,vid=None,base=None):
        with self.connect() as db:
            sql="SELECT * FROM prompt_events WHERE version_id=?" if vid else "SELECT * FROM prompt_events WHERE base_id=?"
            return [dict(r) for r in db.execute(sql+" ORDER BY id DESC",(vid or base,))]

    def _change(self,vid,operation,why,manual=None,block_id=None,decision=None):
        why=reason(why)
        delayed=None
        answer=None
        with self.lib.connect(write=True) as cat,self.ret.index.connect(write=True) as idx,self.connect(True) as pdb:
            view=self._live(cat,idx,pdb,vid,manual)
            if view["bundle"] is None:
                delayed=view["reason"]
            else:
                row=view["version"]; baseline=view["base"]; q,items,rules=view["context"]
                if operation=="review":
                    pdb.execute("UPDATE prompt_versions SET status='reviewed' WHERE id=?",(vid,))
                    self._event(pdb,"local_review_only",{"reason":why,"stage09":"not_evaluated"},vid,baseline["id"])
                    answer=vid
                else:
                    if operation=="undo_adjustment":
                        parent=row["parent_id"]
                        if not parent:raise ImportProblem("没有此前调整可撤销。")
                        plan=self._row(pdb,parent)["plan"]
                    else:
                        plan=[dict(item) for item in row["plan"]]
                        block=next((item for item in plan if item["id"]==block_id),None)
                        if not block or block["type"] in ("raw","task") or decision not in ("include","exclude"):
                            raise ImportProblem("仅可逐条确认或拒绝附加规则、案例与历史错误提示。")
                        if decision=="include" and block["conflict"]=="hard":
                            raise ImportProblem("硬冲突不可通过人工按钮越过原版与保真边界；只能拒绝或核对真实基线。")
                        block.update(include=decision=="include",manual_decision=decision,manual_reason=why)
                    answer=self._insert(pdb,cat,baseline,row["mode"],row["history_id"],q,plan,row["settings"],
                                        items,rules,parent=vid,event=operation,why=why)
        if delayed:raise ImportProblem(delayed)
        return answer

    def review(self,vid,why,manual=None):
        return self._change(vid,"review",why,manual)

    def adjust(self,vid,block_id,decision,why,manual=None):
        return self._change(vid,"block_adjustment",why,manual,block_id,decision)

    def undo(self,vid,why,manual=None):
        return self._change(vid,"undo_adjustment",why,manual)

    def retire(self,vid,why,rollback=False):
        why=reason(why)
        with self.connect(True) as pdb:
            row=self._row(pdb,vid)
            if rollback:
                base=self._base(pdb,row["base_id"])
                pdb.execute("INSERT INTO prompt_local_state VALUES(1,?) ON CONFLICT(id) DO UPDATE SET base_id=excluded.base_id",
                            (base["id"],))
            pdb.execute("UPDATE prompt_versions SET status=? WHERE id=?",("rolled_back" if rollback else "disabled",vid))
            self._event(pdb,"rollback_local_preview" if rollback else "disable",{"reason":why},vid,row["base_id"])
            return row["base_id"]
