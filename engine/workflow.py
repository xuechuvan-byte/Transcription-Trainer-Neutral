"""Local workflow coordinator. Automated steps never review, grant rights, or recommend."""
import json,sqlite3,time,uuid
from collections import Counter
from contextlib import contextmanager
from rapidfuzz.distance import Levenshtein
from engine.eval_metrics import score,metrics
from engine.eval_store import Evaluation
from engine.ingest import ImportProblem
from engine.knowledge_groups import Grouping
from engine.knowledge_store import fingerprint
from engine.library import now

STATES=("已导入","待补充文稿","待匹配","待差异分析","待审核","审核完成","待纳入知识库","已纳入知识库","已参与规律分析","已参与提示词优化")
MODES={"A":("audio","human_corrected"),"B":("full_verbatim","human_corrected"),"C":("full_verbatim","ai_cleaned","human_corrected")}
SCHEMA="""
CREATE TABLE IF NOT EXISTS checkpoints(task INTEGER PRIMARY KEY,signature TEXT NOT NULL,step TEXT NOT NULL,detail TEXT NOT NULL,at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS iterations(id TEXT PRIMARY KEY,kind TEXT NOT NULL,details TEXT NOT NULL,at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS adjudications(id INTEGER PRIMARY KEY,run TEXT NOT NULL,event TEXT NOT NULL,decision TEXT NOT NULL,severity TEXT NOT NULL,reason TEXT NOT NULL,equivalent TEXT,at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recommendation(id INTEGER PRIMARY KEY CHECK(id=1),version TEXT NOT NULL,trial TEXT NOT NULL,arm TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retired_origins(origin INTEGER PRIMARY KEY,reason TEXT NOT NULL,at TEXT NOT NULL);
"""
def told(confirmed):
    if confirmed is not True:raise ImportProblem("此操作需要明确人工确认。")

class Flow:
 def __init__(self,lib):
    self.lib=lib; self.ev=Evaluation(lib); self.p=self.ev.prompts; self.kb=self.p.kb; self.review=self.kb.review; self.ret=self.p.ret
    self.path=(lib.root/"database"/"workflow.sqlite3").resolve()
    if self.path.drive.upper()!="D:" or not self.path.is_relative_to(lib.root/"database"):raise ImportProblem("流水线库路径越界。")
    with self.db() as db:db.executescript(SCHEMA)
 @contextmanager
 def db(self,write=False):
    db=sqlite3.connect(self.path,timeout=15);db.row_factory=sqlite3.Row
    try:
        if write:db.execute("BEGIN IMMEDIATE")
        with db:yield db
    finally:db.close()
 @staticmethod
 def event(db,kind,data):
    db.execute("INSERT INTO iterations VALUES(?,?,?,?)",(uuid.uuid4().hex,kind,json.dumps(data,ensure_ascii=False),now()))
 def timeline(self):
    with self.db() as db:return [dict(x) for x in db.execute("SELECT * FROM iterations ORDER BY rowid DESC LIMIT 100")]
 def ingest(self,mode,files,confirmed=False):
    told(confirmed)
    if mode not in MODES or set(files)!=set(MODES[mode]):raise ImportProblem("按模式提供完整的文件角色。")
    task=None; ids=[]
    for role in MODES[mode]:
        name,blob=files[role]
        r=self.lib.add(name,blob,kind=role,authorization="pending",source="workflow",target=task)
        ids.append(r["id"])
        with self.lib.connect() as db:f=self.lib._file_row(db,r["id"])
        if task is None and f["task_id"] is not None:task=f["task_id"]
        if task is None and f["status"]=="pending" and not f["parse_issue"]:
            task=self.lib.create_for(f["id"],role)
    with self.db(True) as db:self.event(db,"import",dict(mode=mode,task=task,files=ids))
    return task,ids
 def _inputs(self,task):
    records=self.lib.files(task)
    roles={r["kind"]:r for r in records}
    sig=fingerprint(sorted((r["id"],r["kind"],r["sha256"],r["status"],r["authorization"]) for r in records))
    return records,roles,sig
 def run(self,task,confirmed=False):
    told(confirmed)
    files,roles,sig=self._inputs(task)
    if not files:raise ImportProblem("任务无已匹配文件；请先补充或匹配。")
    if not {"full_verbatim","human_corrected"}<=roles.keys():raise ImportProblem("缺少 Full 或人工稿。")
    with self.lib.connect() as cat:
        g=Grouping(cat);origin=self.review._task_origin(cat,task) if hasattr(self.review,"_task_origin") else cat.execute("SELECT origin_id FROM task_recording_origins WHERE task_id=?",(task,)).fetchone()
        if origin and g.dataset(origin[0])!=("train",None) and g.splits[g.root(origin[0])]:
            raise ImportProblem("留出或跨集冲突来源不进入自动学习流水线。")
    def stamp(step,detail):
        with self.db(True) as db:
            db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?,?)",(task,sig,step,json.dumps(detail),now()))
    with self.db() as db:old=db.execute("SELECT * FROM checkpoints WHERE task=?",(task,)).fetchone()
    stamp("校验中",{})
    try:
        if not all(self.kb._digest_ok(r,{}) for r in files):raise ImportProblem("原件缺失或哈希变化。")
        stamp("已校验",{})
        # Phase04's idempotent builder reuses durable Phase03 analyses; replay is safe after a crash.
        built=self.review.build(task)
        stamp("待审核",built)
        if built["created"] or not old or old["signature"]!=sig:
            with self.db(True) as db:self.event(db,"analysis",dict(task=task,**built))
        return built
    except Exception as e:
        stamp("待恢复",{"error":str(e)[:300]});raise
 def eligibility(self,task,kind):
    ids=[r["id"] for r in self.review.queue(task)]
    return self.kb.candidates(kind,ids=ids)
 def admit(self,task,kind,ids,confirmed=False):
    told(confirmed); eligible={r["case_id"] for r in self.eligibility(task,kind) if r["eligible"] and r["dataset"]=="train"}
    if not ids or not set(ids)<=eligible:raise ImportProblem("仅允许所选任务当前合格的明确案例范围。")
    result=self.kb.admit(ids,kind,confirmed=True)
    fresh=sum(not r["reused"] for r in result)
    if fresh:
        with self.db(True) as db:self.event(db,"admit",dict(task=task,kind=kind,new=fresh,entries=[r["id"] for r in result]))
        try:self.update(confirmed=True)
        except (ImportProblem,OSError,sqlite3.Error,RuntimeError) as e:
            with self.db(True) as db:self.event(db,"refresh_pending",dict(task=task,reason=str(e)[:300]))
    return result
 def update(self,baseline=None,confirmed=False):
    told(confirmed)
    rules=self.p.patterns.generate()
    checked=[self.p.view(row["id"])["version"]["status"] for row in self.p.list_versions() if row["status"] in ("candidate","reviewed")]
    state=self.ret.rebuild()
    snap,live=self.p.patterns.dashboard()
    stats=snap.stats()
    vid=self.p.generate(baseline,"global") if baseline else None
    data=dict(index=state,stats=stats,patterns=rules,prompt_recheck=checked,version=vid,origins=stats["independent_origins"],confirmed=sum(r["health"]=="eligible" and r["human_state"]=="confirmed" for r in live),
              kb_fingerprint=fingerprint(sorted((i,x["revision_id"]) for i,x in snap.entries.items())))
    with self.db(True) as db:self.event(db,"refresh",data)
    return data
 def dashboard(self):
    tasks=self.lib.tasks(); q=self.review.queue()
    snap,rules=self.p.patterns.dashboard()
    active=self.kb.audit()
    with self.lib.connect() as cat:
        pending=cat.execute("SELECT count(*) FROM files WHERE task_id IS NULL").fetchone()[0]
        analyzed={x[0] for x in cat.execute("SELECT DISTINCT task_id FROM analysis_runs WHERE stale_at IS NULL AND mode='full_human'")}
        case_rows={r["id"]:r["task_id"] for r in cat.execute("SELECT id,task_id FROM clean_cases")}
        published={r["entry_id"]:r["task_id"] for r in active if r["status"]=="active"}
    stages={}
    by={}
    for r in q:by.setdefault(case_rows.get(r["id"]),[]).append(r)
    pattern_tasks={snap.entries[x["entry_id"]]["task"] for r in rules if r["health"]=="eligible" for v in r["live"].values() for x in v if x["entry_id"] in snap.entries}
    optimized=set()
    with self.p.connect() as pdb:
        pinned={p["ref"] for r in pdb.execute("SELECT plan_json FROM prompt_versions WHERE status IN('candidate','reviewed')")
                for p in json.loads(r[0]) if p["include"] and p["type"] in ("case","error")}
        optimized={r["task"] for i,r in snap.entries.items() if i in pinned}
    for t in tasks:
        tid=t["id"];k={x["kind"] for x in t["files"]}; rows=by.get(tid,[])
        if not k:state="已导入"
        elif not {"full_verbatim","human_corrected"}<=k:state="待补充文稿"
        elif tid not in analyzed:state="待差异分析"
        elif any(r["review_state"] in ("pending","skipped") and r["fresh"] for r in rows):state="待审核"
        elif tid in optimized:state="已参与提示词优化"
        elif tid in pattern_tasks:state="已参与规律分析"
        elif tid in published.values():state="已纳入知识库"
        elif any(r["review_state"]=="approved" and r["fresh"] for r in rows):state="待纳入知识库"
        else:state="审核完成"
        stages[tid]=state
    return dict(tasks=len(tasks),unmatched=pending,stages=stages,missing_full=sum(not any(f["kind"]=="full_verbatim" for f in t["files"]) for t in tasks),
                pending_review=sum(r["fresh"] and r["review_state"] in ("pending","skipped") for r in q),
                valid=len(published),confirmed=sum(r["health"]=="eligible" and r["human_state"]=="confirmed" for r in rules),
                versions=self.p.list_versions(),bases=self.p.baselines(),trials=self.ev.trials(),stats=snap.stats())
 def diffs(self,run):
    v=self.ev.blind(run);a,b=v["full"],v["output"]; ops=Levenshtein.opcodes(a,b)
    removed={a[o.src_start:o.src_end] for o in ops if o.tag=="delete" and o.src_end>o.src_start}
    rows=[]
    for i,o in enumerate(ops):
        x=a[o.src_start:o.src_end];y=b[o.dest_start:o.dest_end]
        kind="reorder" if o.tag=="insert" and y in removed else ("keep" if o.tag=="equal" else o.tag)
        rows.append(dict(id=str(i),action=kind,source=x,output=y,start=o.dest_start,end=o.dest_end))
    return rows
 def adjudicate(self,run,event,decision,severity,reason,equivalent=None):
    rows={r["id"]:r for r in self.diffs(run)}
    if event not in rows or decision not in ("correct","error","acceptable","hearing","uncertain") or severity not in ("none","minor","serious") or not reason.strip():
        raise ImportProblem("需有效差异、裁决、严重程度及依据。")
    if severity=="serious" and decision!="error":raise ImportProblem("严重等级仅适用于确认错误。")
    if decision=="acceptable" and (not isinstance(equivalent,str) or len(equivalent)>10000):
        raise ImportProblem("可接受替代需提供人工确认的等价计分片段。")
    with self.db(True) as db:
        db.execute("INSERT INTO adjudications(run,event,decision,severity,reason,equivalent,at) VALUES(?,?,?,?,?,?,?)",(run,event,decision,severity,reason,equivalent,now()))
 def adjudicated(self,run):
    view=self.ev.blind(run); rows=self.diffs(run)
    with self.db() as db:
        reviewed={r["event"]:dict(r) for r in db.execute("SELECT * FROM adjudications WHERE run=? ORDER BY id",(run,))}
    body=view["output"]
    for r in reversed(rows):
        fix=reviewed.get(r["id"])
        if fix and fix["decision"]=="acceptable":
            body=body[:r["start"]]+fix["equivalent"]+body[r["end"]:]
    with self.lib.connect() as cat,self.ev.connect() as db:
        r,_,f=self.ev._load(db,run);full,gold,marks=self.ev._validate(cat,r,f)
    ready=all(r["id"] in reviewed and reviewed[r["id"]]["decision"] not in ("hearing","uncertain") for r in rows)
    return dict(mechanical=view["score"],human={u:score(full,gold,body,marks,u) for u in ("word","char")} if ready else None,
                coverage=len(reviewed)/len(rows) if rows else None,reviewed=len(reviewed),total=len(rows),
                serious=sum(r["severity"]=="serious" for r in reviewed.values()),
                unresolved=sum(r["decision"] in ("hearing","uncertain") for r in reviewed.values()))
 def _valid_recommendation(self,version,trial,arm):
    result=self.ev.aggregate(trial)
    pair=result["comparisons"].get(arm)
    if not pair or pair["reasons"] or result["simulated"]:raise ImportProblem("未满足完整真实独立评估门槛。")
    with self.ev.connect() as db:
        x=db.execute("SELECT config FROM trials WHERE id=?",(trial,)).fetchone()
        cfg=json.loads(x[0])
    if cfg["arms"].get(arm)!=version:raise ImportProblem("此版本并非该组冻结候选。")
    live=self.p.view(version)
    if not live["bundle"] or live["base"]["source_kind"]!="user_confirmed_baseline" or live["version"]["status"]!="reviewed":
        raise ImportProblem("候选或真实基线未通过有效性或人工审核。")
    audit={"A":Counter(),arm:Counter()}
    for r in self.ev.rows(trial,blind=False):
        if r["arm"] in ("A",arm):
            x=self.adjudicated(r["id"])
            if x["human"] is None or x["serious"]:raise ImportProblem("逐差异复核不完整或存在严重错误。")
            audit[r["arm"]].update(x["human"]["word"]["counts"])
    first,second=metrics(audit["A"]),metrics(audit[arm]);th=cfg["thresholds"]
    if (any(v is None for v in (first["f1"],second["f1"],first["overdelete"],second["overdelete"])) or
        second["f1"]<first["f1"]-th["max_f1_drop"] or second["overdelete"]>first["overdelete"]+th["max_overdelete_increase"]):
        raise ImportProblem("人工裁决成绩未通过门槛。")
    return dict(version=version,trial=trial,arm=arm,proof=pair,human=[first,second])
 def recommend(self,version,trial,arm,confirmed=False,genuine=False,reason=""):
    told(confirmed);told(genuine)
    if not reason.strip():raise ImportProblem("需说明人审决定及真实 外部模型 输出依据。")
    proof=self._valid_recommendation(version,trial,arm)
    with self.db(True) as db:
        db.execute("INSERT OR REPLACE INTO recommendation VALUES(1,?,?,?)",(version,trial,arm))
        self.event(db,"recommend",dict(**proof,reason=reason))
 def current(self):
    with self.db() as db:r=db.execute("SELECT * FROM recommendation").fetchone()
    if not r:return None
    try:return self._valid_recommendation(r["version"],r["trial"],r["arm"])
    except ImportProblem:return None
 def rollback(self,confirmed=False):
    told(confirmed)
    with self.db() as db:past=[json.loads(r[0]) for r in db.execute("SELECT details FROM iterations WHERE kind='recommend' ORDER BY rowid DESC")]
    with self.db() as db:cur=db.execute("SELECT version FROM recommendation").fetchone()
    old=None
    for p in past:
        if cur and p["version"]==cur[0]:continue
        try:old=self._valid_recommendation(p["version"],p["trial"],p["arm"]);break
        except ImportProblem:continue
    with self.db(True) as db:
        db.execute("DELETE FROM recommendation")
        if old:db.execute("INSERT INTO recommendation VALUES(1,?,?,?)",(old["version"],old["trial"],old["arm"]))
        self.event(db,"rollback",dict(version=old["version"] if old else None))
    return old
 def retire_test(self,trial,why,confirmed=False):
    told(confirmed)
    if not why.strip():raise ImportProblem("必须记录退役依据。")
    with self.ev.connect() as ev:
        r=ev.execute("SELECT frozen FROM trials WHERE id=?",(trial,)).fetchone()
        if not r:raise ImportProblem("试验不存在。")
    self.ev.exposed(trial)
    origins={x["proof"]["origin"] for x in json.loads(r[0])["samples"].values()}
    with self.db(True) as db:
        db.executemany("INSERT OR REPLACE INTO retired_origins VALUES(?,?,?)",[(o,why,now()) for o in origins])
        self.event(db,"retire_test",dict(trial=trial,origins=sorted(origins),reason=why))