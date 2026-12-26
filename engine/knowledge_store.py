"""Versioned Clean knowledge, fail-closed quality checks and explicit publication."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from collections import defaultdict

from rapidfuzz import fuzz

from engine.alignment import VERSION as ENGINE_VERSION
from engine.ingest import ImportProblem
from engine.knowledge_groups import Grouping, SPLITS, _require_reason, record_assignments, seeded_plan
from engine.library import now
from engine.review_rules import APPROVABLE, VERSION as RULE_VERSION, key
from engine.review_store import ReviewStore

KINDS={"standard":"标准清理案例","ai_error":"AI 清理错误案例"}
STANDARD_ROLES=("full_verbatim","human_corrected")
ERROR_ROLES=("full_verbatim","human_corrected","ai_cleaned")
ERROR_OUTCOMES={"missed","overclean","wrong_replace","rewrite"}
ISSUES={
    "upstream_stale":"文本配对、分析或分类版本已过期","superseded":"范围已编辑，旧案例已被替代",
    "missing_roles":"缺少准入要求的实有稿件","no_standard_run":"未找到有效的 Full / 人工稿对比",
    "not_approved":"没有有效的人工作出的确认","no_reason":"人工处理原因缺失",
    "incompatible":"类别与人工处理方式不相容","unresolved_ambiguity":"对齐歧义未人工解除",
    "hearing_risk":"听辨风险未排除","ai_gate":"未通过阶段 04 原有三稿候选池",
    "ai_not_error":"人工判定不是 AI 清理错误","unauthorized":"现有稿件或采用的音频证据未获授权",
    "source_changed":"源文件缺失、已改变或哈希不符","no_origin":"真实录音来源未确认",
    "no_dataset":"录音来源尚未明确归属数据集","origin_split_conflict":"同源、别名或切片出现跨集合冲突",
    "review_changed":"最后的人工作出决定已更换或撤销","origin_changed":"真实录音来源已变更",
    "dataset_changed":"数据集归属变化，需再次纳入并记录新版","version_changed":"发布的规则/分析版本已失效",
    "provenance_changed":"发布时的文件证据与当前证明不一致","disabled":"人工停用",
    "relation_pending":"存在待处理的完全重复或处理冲突","canonical_other":"重复或冲突审核选取了另外一条",
    "exact_cross_split":"相同上下文证据出现在不同数据集，禁止误入下游",
}
BASE_SQL="""SELECT c.*, q.fresh,q.all_authorized,q.source_complete,q.origin_id,q.review_state,q.event_id,
     q.category AS human_category,q.treatment AS human_treatment,q.ai_outcome AS human_outcome,
     q.reason AS human_reason,q.notes AS human_notes,q.risk_checked,q.audio_file_id,q.audio_ok,q.reviewed_at,
     tv.version AS taxonomy_version, o.label AS origin_label,
     EXISTS(SELECT 1 FROM clean_learning_candidates p WHERE p.id=c.id) AS stage4_pass,
     EXISTS(SELECT 1 FROM kb_edit_parents x WHERE x.case_id=c.id) AS superseded,
     EXISTS(SELECT 1 FROM case_analysis_runs x JOIN analysis_runs a ON a.id=x.run_id
            JOIN analysis_versions v ON v.id=a.version_id WHERE x.case_id=c.id AND a.mode='full_human'
            AND a.stale_at IS NULL AND v.engine_version=rp.engine_version) AS standard_run
     FROM clean_cases c JOIN clean_case_quality q ON q.id=c.id
     JOIN review_taxonomy_versions tv ON tv.id=c.taxonomy_id CROSS JOIN review_policy rp
     LEFT JOIN recording_origins o ON o.id=q.origin_id """
HEAD_SQL="""SELECT e.id AS entry_id,e.case_id,e.kind,e.enabled,e.status,e.issues_json,e.created_at AS entry_created,
     e.updated_at,r.id AS revision_id,r.revision,r.review_id,r.origin_id AS saved_origin,r.dataset AS saved_dataset,
     r.rule_version,r.alignment_version,r.fingerprint,r.anchor_fingerprint,r.near_key,r.leak_key,r.sources_json
     FROM kb_entries e JOIN kb_revisions r ON r.id=e.head_revision_id AND r.entry_id=e.id """


def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def _norm(text):
    return " ".join(unicodedata.normalize("NFKC",text).casefold().split())


def _role_span(raw,role):
    return raw.get(role) or {"text":"","before":"","after":""}


def _prints(case,kind):
    spans=case["spans"]
    full,human=(_role_span(spans,r) for r in STANDARD_ROLES)
    source=[full[k] for k in ("before","text","after")]
    correct=[human[k] for k in ("before","text","after")]
    ai=[_role_span(spans,"ai_cleaned")[k] for k in ("before","text","after")] if kind=="ai_error" else None
    # Exact duplicate includes context and verified treatment, not just the apparent keyword.
    exact=fingerprint([kind,source,correct,ai,case["human_category"],case["human_treatment"],
                       case["human_outcome"] if kind=="ai_error" else None])
    anchor=fingerprint([_norm(x) for x in source])
    leakage=fingerprint([[_norm(s) for s in source],[_norm(s) for s in correct]])
    tokens=key(full["text"]) or key(human["text"])
    # The context is compared after blocking; this bounded near search never suppresses a candidate.
    near=" ".join(tokens[:2]) if tokens else _norm(full["text"])[:16]
    return exact,anchor,leakage,near


def _rows(db,sql,ids=None,key_="c.id"):
    if ids is None:
        return db.execute(sql).fetchall()
    rows=[]
    seq=list(dict.fromkeys(ids))
    for offset in range(0,len(seq),400):
        subset=seq[offset:offset+400]
        rows.extend(db.execute(sql+f" WHERE {key_} IN ("+",".join("?" for _ in subset)+")",subset).fetchall())
    return rows


class Knowledge:
    def __init__(self,library):
        self.library=library
        with library.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (4,5):
                raise ImportProblem("Clean 知识库需要经过验证的 schema v4 迁移。")
        # Refuse to admit or export when the active analysis/taxonomy policy is incompatible.
        self.review=ReviewStore(library)

    @staticmethod
    def event(db,entry,action,detail):
        db.execute("INSERT INTO kb_events(entry_id,operation,details_json,created_at) VALUES(?,?,?,?)",
                   (entry,action,dumps(detail),now()))

    def groups(self):
        with self.library.connect() as db:return Grouping(db).rows()

    def aliases(self):
        with self.library.connect() as db:return [dict(r) for r in db.execute("SELECT * FROM kb_origin_aliases")]

    def link_origins(self,a,b,reason):
        a,b=sorted((int(a),int(b)))
        reason=_require_reason(reason)
        with self.library.connect(write=True) as db:
            current=Grouping(db)
            if a==b or a not in current.origins or b not in current.origins:
                raise ImportProblem("请选择两个不同且已人工确认的录音分组。")
            cur=db.execute("INSERT OR IGNORE INTO kb_origin_aliases VALUES(?,?,?,?)",(a,b,reason,now()))
            if cur.rowcount:
                self.event(db,None,"origin_alias",{"first":a,"second":b,"reason":reason})
            return Grouping(db).rows()

    def assign(self,origin,split,reason):
        with self.library.connect(write=True) as db:
            groups=Grouping(db)
            root=groups.root(origin)
            if root is None:raise ImportProblem("录音来源未确认。")
            return record_assignments(db,{n:split for n in groups.components[root]},reason)

    def allocations(self):
        with self.library.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM kb_allocation_history ORDER BY id DESC")]

    def allocation_plan(self,seed):
        with self.library.connect() as db:
            g=Grouping(db); result=seeded_plan(g,seed)
            result["token"]=fingerprint([result["groups"],result["targets"],g.rows(),seed])
            return result

    def apply_seed(self,seed,token,reason,confirmed=False):
        if confirmed is not True:raise ImportProblem("必须先明确确认录音分组的分配计划。")
        with self.library.connect(write=True) as db:
            g=Grouping(db); result=seeded_plan(g,seed)
            expected=fingerprint([result["groups"],result["targets"],g.rows(),seed])
            if expected!=token:raise ImportProblem("录音来源或分配已变化，请重新预览。")
            if result["small"]:raise ImportProblem("独立录音分组不足十组，暂不按比例分配；可手动分配。")
            return record_assignments(db,result["targets"],reason,seed)

    def _current(self,db,case_ids,metadata_only=False):
        sql=BASE_SQL
        if metadata_only:
            sql=sql.replace("SELECT c.*,","SELECT c.id,c.task_id,c.taxonomy_id,c.high_ambiguity,c.speech_risk,")
            sql=sql.replace("q.category AS human_category,q.treatment AS human_treatment,q.ai_outcome AS human_outcome,",
                            "NULL AS human_category,NULL AS human_treatment,NULL AS human_outcome,")
            sql=sql.replace("q.reason AS human_reason,q.notes AS human_notes,",
                            "NULL AS human_reason,NULL AS human_notes,")
            sql=sql.replace("EXISTS(SELECT 1 FROM clean_learning_candidates p WHERE p.id=c.id) AS stage4_pass,",
                            "0 AS stage4_pass,")
        base={r["id"]:dict(r) for r in _rows(db,sql,case_ids)}
        if not base:return base
        sql="""SELECT s.case_id,s.role,s.file_id,s.sha256,f.authorization,f.language,b.local_path
             FROM case_sources s JOIN files f ON f.id=s.file_id JOIN blobs b ON b.sha256=s.sha256"""
        sources=defaultdict(dict)
        for row in _rows(db,sql,base,key_="s.case_id"):
            sources[row["case_id"]][row["role"]]=dict(row)
        audio_ids={r["audio_file_id"] for r in base.values() if r["audio_file_id"] is not None}
        sql="""SELECT f.id AS file_id,f.sha256,f.authorization,f.language,b.local_path FROM files f
               JOIN blobs b ON b.sha256=f.sha256"""
        audio={r["file_id"]:dict(r) for r in _rows(db,sql,audio_ids,key_="f.id")} if audio_ids else {}
        for cid,row in base.items():
            row["spans"]=json.loads(row.pop("evidence_json")) if not metadata_only else {role:{} for role in sources.get(cid,{})}
            row["sources"]=sources.get(cid,{})
            row["audio"]=audio.get(row["audio_file_id"])
        return base

    def _digest_ok(self,row,cache):
        path_key=(row["sha256"],row["local_path"])
        if path_key not in cache:
            try:
                path=self.library._blob_path(row["local_path"])
                before=path.stat()
                with path.open("rb") as source:
                    got=hashlib.file_digest(source,"sha256").hexdigest()
                after=path.stat()
                cache[path_key]=got==row["sha256"] and ((before.st_size,before.st_mtime_ns,before.st_ino,before.st_ctime_ns)
                    ==(after.st_size,after.st_mtime_ns,after.st_ino,after.st_ctime_ns))
            except (OSError,ImportProblem):
                cache[path_key]=False
        return cache[path_key]

    def _gate(self,case,kind,groups,cache,check_files=True):
        required=STANDARD_ROLES if kind=="standard" else ERROR_ROLES
        checks=[]
        if not case["fresh"]:checks.append("upstream_stale")
        if case["superseded"]:checks.append("superseded")
        if any(r not in case["sources"] or case["spans"].get(r) is None for r in required):
            checks.append("missing_roles")
        if kind=="standard" and not case["standard_run"]:checks.append("no_standard_run")
        if case["review_state"]!="approved" or not case["event_id"]:checks.append("not_approved")
        if not (case["human_reason"] or "").strip():checks.append("no_reason")
        if case["human_treatment"] not in APPROVABLE.get(case["human_category"],set()):checks.append("incompatible")
        if case["high_ambiguity"] and not case["risk_checked"]:checks.append("unresolved_ambiguity")
        if (case["human_outcome"]=="suspected_mishearing" or case["human_category"]=="mishearing" or
            (case["speech_risk"] and not (case["risk_checked"] and case["audio_file_id"] is not None))):
            checks.append("hearing_risk")
        if kind=="ai_error":
            if not case["stage4_pass"]:checks.append("ai_gate")
            if case["human_outcome"] not in ERROR_OUTCOMES:checks.append("ai_not_error")
        # All evidence consumed by this immutable upstream review must be authorized,
        # even if the standard export intentionally omits an available third transcript.
        if not case["all_authorized"] or not case["audio_ok"]:checks.append("unauthorized")
        evidence=list(case["sources"].values())+([case["audio"]] if case["audio"] else [])
        if check_files and not all(self._digest_ok(row,cache) for row in evidence):checks.append("source_changed")
        if case["origin_id"] is None:checks.append("no_origin")
        split,why=groups.dataset(case["origin_id"])
        if why:checks.append(why)
        return checks,split

    @staticmethod
    def _published_sources(case,kind):
        visible=STANDARD_ROLES if kind=="standard" else ERROR_ROLES
        return [{"role":role,"file_id":case["sources"][role]["file_id"],"sha256":case["sources"][role]["sha256"],
                 "authorization":"authorized"} for role in visible]+(
                 [{"role":"review_audio","file_id":case["audio"]["file_id"],"sha256":case["audio"]["sha256"],
                 "authorization":"authorized"}] if case["audio"] else [])

    def candidates(self,kind,ids=None,limit=500):
        if kind not in KINDS:raise ImportProblem("未知知识库案例类型。")
        with self.library.connect() as db:
            db.execute("BEGIN")
            if ids is None:
                ids=[r[0] for r in db.execute("""SELECT c.id FROM clean_cases c JOIN clean_case_quality q ON q.id=c.id
                    LEFT JOIN kb_edit_parents ep ON ep.case_id=c.id WHERE ep.case_id IS NULL
                    ORDER BY (q.review_state='approved') DESC,q.high_ambiguity DESC,c.id DESC LIMIT ?""",(limit,))]
            corpus=self._current(db,ids); groups=Grouping(db); cache={}
            output=[]
            for cid in ids:
                if cid not in corpus:continue
                c=corpus[cid]; why,split=self._gate(c,kind,groups,cache,check_files=True)
                output.append(dict(case_id=cid,task_id=c["task_id"],origin_id=c["origin_id"],dataset=split,
                                   category=c["human_category"],review_state=c["review_state"],reasons=why,
                                   eligible=not why))
            return output

    def _connect_relation(self,db,entry,rid,other,kind,same,score=None):
        a,b=sorted((entry,other["entry_id"]))
        r1,r2=(rid,other["revision_id"]) if a==entry else (other["revision_id"],rid)
        db.execute("""INSERT OR IGNORE INTO kb_relations(first_id,second_id,first_revision,second_revision,kind,
                    same_origin,score,created_at) VALUES (?,?,?,?,?,?,?,?)""",(a,b,r1,r2,kind,same,score,now()))

    def _detect(self,db,entry,rid,case,prints,groups,kind):
        exact,anchor,_,near=prints
        terms=("r.fingerprint=? OR (r.anchor_fingerprint=? AND e.kind=?)", (exact,anchor,kind))
        same_window=db.execute(HEAD_SQL+" WHERE e.id!=? AND ("+terms[0]+")",(entry,*terms[1])).fetchall()
        used=set()
        for other in same_window:
            if other["fingerprint"]!=exact:
                unlike=db.execute("""SELECT a.category,a.treatment,a.ai_outcome FROM case_reviews a WHERE a.id=?""",
                                  (other["review_id"],)).fetchone()
                if (unlike["treatment"]==case["human_treatment"] and unlike["category"]==case["human_category"]
                    and (kind=="standard" or unlike["ai_outcome"]==case["human_outcome"])):
                    ev=db.execute("SELECT evidence_json FROM clean_cases WHERE id=?",(other["case_id"],)).fetchone()[0]
                    if _norm(_role_span(json.loads(ev),"human_corrected")["text"])==_norm(_role_span(case["spans"],"human_corrected")["text"]):
                        continue
            used.add(other["entry_id"])
            self._connect_relation(db,entry,rid,other,"exact" if other["fingerprint"]==exact else "conflict",
                                   groups.root(case["origin_id"])==groups.root(other["saved_origin"]))
        if not near:return
        full=_role_span(case["spans"],"full_verbatim")
        context=_norm(full["before"]+" "+full["after"])
        if len(context)<12:return
        for other in db.execute(HEAD_SQL+" WHERE e.id!=? AND e.kind=? AND r.near_key=? ORDER BY r.id DESC LIMIT 28",(entry,kind,near)):
            if other["entry_id"] in used:continue
            row=db.execute("SELECT evidence_json FROM clean_cases WHERE id=?",(other["case_id"],)).fetchone()
            other_span=_role_span(json.loads(row[0]),"full_verbatim")
            similarity=fuzz.ratio(context,_norm(other_span["before"]+" "+other_span["after"]))
            raw_match=fuzz.ratio(_norm(full["text"]),_norm(other_span["text"]))
            if similarity>=85 and raw_match>=83:
                self._connect_relation(db,entry,rid,other,"near",groups.root(case["origin_id"])==groups.root(other["saved_origin"]),
                                       round((similarity+raw_match)/2,1))

    def admit(self,ids,kind,confirmed=False):
        ids=list(dict.fromkeys(ids))
        if kind not in KINDS or not (1<=len(ids)<=1000) or confirmed is not True:
            raise ImportProblem("请选择 1–1000 个同类型案例，并明确确认纳入。")
        result=[]
        with self.library.connect(write=True) as db:
            g=Grouping(db); cache={}; corpus=self._current(db,ids)
            staged=[]
            for cid in ids:
                if cid not in corpus:raise ImportProblem("审核案例不存在。")
                case=corpus[cid]; issues,split=self._gate(case,kind,g,cache)
                if issues:
                    raise ImportProblem(f"案例 #{cid} 不可纳入："+ "；".join(ISSUES[i] for i in issues))
                staged.append((case,split,_prints(case,kind)))
            for case,split,prints in staged:
                cid=case["id"]
                existing=db.execute(HEAD_SQL+" WHERE e.case_id=? AND e.kind=?",(cid,kind)).fetchone()
                if existing and (existing["review_id"],existing["saved_origin"],existing["saved_dataset"],existing["fingerprint"])==(
                        case["event_id"],case["origin_id"],split,prints[0]):
                    result.append(dict(id=existing["entry_id"],revision=existing["revision"],reused=True))
                    continue
                entry=existing["entry_id"] if existing else str(uuid.uuid4())
                rev=existing["revision"]+1 if existing else 1
                stamp=now()
                if not existing:
                    db.execute("INSERT INTO kb_entries(id,case_id,kind,created_at,updated_at) VALUES(?,?,?,?,?)",
                               (entry,cid,kind,stamp,stamp))
                rid=db.execute("""INSERT INTO kb_revisions(entry_id,revision,review_id,origin_id,dataset,rule_version,
                    alignment_version,fingerprint,anchor_fingerprint,near_key,leak_key,sources_json,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entry,rev,case["event_id"],case["origin_id"],split,case["taxonomy_version"],ENGINE_VERSION,
                     prints[0],prints[1],prints[3],prints[2],dumps(self._published_sources(case,kind)),stamp)).lastrowid
                db.execute("UPDATE kb_entries SET head_revision_id=?,updated_at=? WHERE id=?",(rid,stamp,entry))
                self._detect(db,entry,rid,case,prints,g,kind)
                self.event(db,entry,"admit",dict(revision=rev,review_id=case["event_id"],dataset=split,origin=case["origin_id"]))
                result.append(dict(id=entry,revision=rev,reused=False))
        return result

    def _audit(self,db,record=True,retrieval_tasks=None):
        groups=Grouping(db)
        heads=[dict(row) for row in db.execute(HEAD_SQL)]
        ids={row["case_id"] for row in heads}
        scoped=retrieval_tasks is not None
        omitted=set()
        if scoped:
            # Read only metadata first. Never deserialize held-out/omitted answers or open their blobs.
            corpus=self._current(db,ids,metadata_only=True)
            allowed={r["case_id"] for r in heads if r["saved_dataset"]=="train"
                     and corpus[r["case_id"]]["task_id"] in retrieval_tasks
                     and groups.dataset(corpus[r["case_id"]]["origin_id"])==("train",None)}
            omitted=ids-allowed
            corpus.update(self._current(db,allowed))
        else:
            corpus=self._current(db,ids)
        snapshot={h["entry_id"]:h for h in heads}
        cache={}
        leakage=defaultdict(set)
        now_issues={}
        for row in heads:
            c=corpus[row["case_id"]]
            omitted_row=scoped and (row["case_id"] in omitted or row["saved_dataset"]!="train")
            issue,split=self._gate(c,row["kind"],groups,cache,check_files=not omitted_row)
            if omitted_row:issue.append("retrieval_scope_excluded")
            if c["event_id"]!=row["review_id"]:issue.append("review_changed")
            if c["origin_id"]!=row["saved_origin"]:issue.append("origin_changed")
            if split is not None and split!=row["saved_dataset"]:issue.append("dataset_changed")
            if (c["taxonomy_version"],row["rule_version"],row["alignment_version"])!=(RULE_VERSION,RULE_VERSION,ENGINE_VERSION):
                issue.append("version_changed")
            if not any(i in issue for i in ("missing_roles","no_origin")) and (
                    self._published_sources(c,row["kind"])!=json.loads(row["sources_json"])):
                issue.append("provenance_changed")
            if not row["enabled"]:issue.append("disabled")
            # An unresolved or disabled held-out copy is not silently erased from the fence.
            leakage[row["leak_key"]].add(split or row["saved_dataset"])
            now_issues[row["entry_id"]]=issue
        for r in db.execute("SELECT * FROM kb_relations WHERE kind IN ('exact','conflict')"):
            one,two=snapshot.get(r["first_id"]),snapshot.get(r["second_id"])
            if not one or not two or (one["revision_id"],two["revision_id"])!=(r["first_revision"],r["second_revision"]):continue
            if r["decision"]=="pending":
                for row in (one,two):now_issues[row["entry_id"]].append("relation_pending")
            elif r["winner_id"]:
                now_issues[two["entry_id"] if r["winner_id"]==one["entry_id"] else one["entry_id"]].append("canonical_other")
        for r in heads:
            c=corpus[r["case_id"]]; issues=now_issues[r["entry_id"]]
            if len(leakage[r["leak_key"]])>1:issues.append("exact_cross_split")
            issues=sorted(set(issues))
            status="active" if not issues else "disabled" if "disabled" in issues else "invalid"
            if record and "retrieval_scope_excluded" not in issues and (status!=r["status"] or dumps(issues)!=r["issues_json"]):
                db.execute("UPDATE kb_entries SET status=?,issues_json=?,updated_at=? WHERE id=?",(status,dumps(issues),now(),r["entry_id"]))
                self.event(db,r["entry_id"],"quality",dict(before=r["status"],after=status,issues=issues,revision=r["revision"]))
            r.update(status=status,issues=issues,dataset=r["saved_dataset"],origin_id=c["origin_id"],origin_label=c["origin_label"],
                     language=c["sources"].get("full_verbatim",{}).get("language","unknown"),task_id=c["task_id"],
                     category=c["human_category"],treatment=c["human_treatment"],
                     ai_outcome=c["human_outcome"] if r["kind"]=="ai_error" else None,review_state=c["review_state"])
        return heads,corpus,groups

    def audit(self):
        with self.library.connect(write=True) as db:
            rows,_,_=self._audit(db)
            return rows

    def query(self,*,text="",dataset=None,category=None,language=None,origin=None,rule=None,review_state=None,
              kind=None,status="active",treatment=None,limit=200):
        text=_norm(text)
        with self.library.connect(write=True) as db:
            rows,cases,_=self._audit(db)
            requested=dict(dataset=dataset,category=category,language=language,origin_id=origin,rule_version=rule,
                           review_state=review_state,kind=kind,status=status,treatment=treatment)
            output=[]
            for row in sorted(rows,key=lambda r:r["revision_id"],reverse=True):
                if any(v is not None and row.get(k)!=v for k,v in requested.items()):continue
                c=cases[row["case_id"]]
                if text:
                    ordinary=[row["entry_id"],str(row["task_id"]),c["origin_label"] or ""]
                    if row["status"]=="active":
                        ordinary.extend(_role_span(c["spans"],role)["text"] for role in (STANDARD_ROLES if row["kind"]=="standard" else ERROR_ROLES))
                    if text not in _norm(" ".join(ordinary)):continue
                output.append(row)
                if len(output)>=limit:break
            return output

    @staticmethod
    def training_rows(rows,groups,kind=None):
        # Learning callers cannot request a held-out, disabled or invalid record.
        return [r for r in rows if r["status"]=="active" and r["dataset"]=="train"
                and groups.dataset(r["origin_id"])==("train",None) and (kind is None or r["kind"]==kind)]

    def query_training(self,kind=None,limit=200):
        """Exact/structured learning feed; never a management or held-out query."""
        if kind not in (None,*KINDS) or type(limit) is not int or not 1<=limit<=10000:
            raise ImportProblem("训练查询只允许已知案例类型，数量须为 1–10000。")
        with self.library.connect(write=True) as db:
            rows,corpus,groups=self._audit(db)
            return [self.payload(row,corpus[row["case_id"]]) for row in self.training_rows(rows,groups,kind)[:limit]]

    def detail(self,entry):
        with self.library.connect(write=True) as db:
            rows,cases,_=self._audit(db)
            chosen=next((x for x in rows if x["entry_id"]==entry),None)
            if not chosen:raise ImportProblem("知识库案例不存在。")
            case=cases[chosen["case_id"]]
            return dict(entry=chosen, payload=self.payload(chosen,case) if chosen["status"]=="active" else None,
                revisions=[dict(r) for r in db.execute("SELECT * FROM kb_revisions WHERE entry_id=? ORDER BY revision DESC",(entry,))],
                history=[dict(r) for r in db.execute("SELECT * FROM kb_events WHERE entry_id=? ORDER BY id DESC",(entry,))])

    @staticmethod
    def payload(row,case):
        source=_role_span(case["spans"],"full_verbatim")
        truth=_role_span(case["spans"],"human_corrected")
        ai=(_role_span(case["spans"],"ai_cleaned") if row["kind"]=="ai_error" else None)
        return dict(id=row["entry_id"],revision=row["revision"],kind=row["kind"],dataset=row["dataset"],task_id=case["task_id"],
            recording_origin_id=row["origin_id"],language=row["language"],review_case_id=case["id"],review_id=row["review_id"],
            review_status=case["review_state"],reviewed_at=case["reviewed_at"],category=case["human_category"],
            action=case["human_treatment"],reason=case["human_reason"],raw_text=source["text"],clean_text=truth["text"],
            ai_text=ai["text"] if ai else None,ai_error=case["human_outcome"] if ai else None,
            contexts={"source":{"before":source["before"],"after":source["after"]},
                      "target":{"before":truth["before"],"after":truth["after"]},
                      "ai":{"before":ai["before"],"after":ai["after"]} if ai else None},
            files=json.loads(row["sources_json"]),rule_version=row["rule_version"],alignment_version=row["alignment_version"],
            fingerprint=row["fingerprint"])

    def set_enabled(self,entry,enabled,reason):
        reason=_require_reason(reason)
        with self.library.connect(write=True) as db:
            old=db.execute("SELECT enabled FROM kb_entries WHERE id=?",(entry,)).fetchone()
            if not old:raise ImportProblem("知识库案例不存在。")
            if old[0]==bool(enabled):return
            db.execute("UPDATE kb_entries SET enabled=?,updated_at=? WHERE id=?",(int(enabled),now(),entry))
            heads,_,_=self._audit(db)
            if enabled and next(r for r in heads if r["entry_id"]==entry)["status"]!="active":
                raise ImportProblem("仍未通过质量审计；请先处理失效原因，再恢复。")
            self.event(db,entry,"restore" if enabled else "disable",{"reason":reason})

    def relations(self):
        with self.library.connect() as db:
            return [dict(row) for row in db.execute("""SELECT k.*,
                CASE WHEN a.head_revision_id=k.first_revision AND b.head_revision_id=k.second_revision THEN 1 ELSE 0 END AS current
                FROM kb_relations k JOIN kb_entries a ON a.id=k.first_id JOIN kb_entries b ON b.id=k.second_id
                ORDER BY current DESC,k.id DESC""")]

    def resolve(self,relation,winner,reason):
        reason=_require_reason(reason)
        with self.library.connect(write=True) as db:
            r=db.execute("""SELECT k.*,a.head_revision_id a_current,b.head_revision_id b_current
               FROM kb_relations k JOIN kb_entries a ON a.id=k.first_id JOIN kb_entries b ON b.id=k.second_id WHERE k.id=?""",
               (relation,)).fetchone()
            if not r or (r["a_current"],r["b_current"])!=(r["first_revision"],r["second_revision"]):
                raise ImportProblem("该关联不存在或已属于旧版本。")
            if r["kind"]=="near":
                if winner is not None:raise ImportProblem("近似提示不能据此停用或删除另一条。")
            elif winner not in (r["first_id"],r["second_id"]):
                raise ImportProblem("重复或冲突需明确人工选定规范案例。")
            decision="select_canonical" if winner else "keep_separate"
            db.execute("UPDATE kb_relations SET decision=?,winner_id=?,reason=?,decided_at=? WHERE id=?",
                       (decision,winner,reason,now(),relation))
            for e in (r["first_id"],r["second_id"]):
                self.event(db,e,"relation_review",{"relation":relation,"before":r["decision"],"decision":decision,
                                                    "winner_before":r["winner_id"],"winner":winner,"reason":reason})
            self._audit(db)


    def request_review(self,entry,reason):
        reason=_require_reason(reason)
        with self.library.connect(write=True) as db:
            pointer=db.execute("SELECT case_id FROM kb_entries WHERE id=?",(entry,)).fetchone()
            if not pointer:raise ImportProblem("知识库案例不存在。")
            case=self.review._case(db,pointer["case_id"])
            if not case["fresh"] or db.execute("SELECT 1 FROM kb_edit_parents WHERE case_id=?",(case["id"],)).fetchone():
                raise ImportProblem("旧稿件或范围已失效，请先在案例审核中生成新候选。")
            values=dict(state="pending",category=case["category"] or "unknown",treatment="pending",
                        ai_outcome="unknown",reason=reason,notes="知识库发起重新审核。",risk_checked=False)
            fields=self.review._validate(db,case,values)
            action=db.execute("INSERT INTO review_actions(reviewer,kind,acted_at) VALUES('knowledge-local','single',?)",
                              (now(),)).lastrowid
            self.review._record(db,case["id"],action,case["event_id"],fields)
            self.event(db,entry,"request_review",{"case_id":case["id"],"reason":reason})
            self._audit(db)
            return case["id"]
