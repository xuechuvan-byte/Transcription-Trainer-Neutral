"""Immutable range editing using already verified Phase-03 transcript snapshots."""
from __future__ import annotations

from engine.ingest import ImportProblem
from engine.knowledge_groups import _require_reason
from engine.knowledge_store import dumps,fingerprint
from engine.library import now
from engine.review_rules import ROLES


def _text_snapshots(db,case):
    texts={}
    runs=[]
    for row in db.execute("""SELECT a.* FROM case_analysis_runs x JOIN analysis_runs a ON a.id=x.run_id
                          WHERE x.case_id=? ORDER BY a.id""",(case["id"],)):
        if row["stale_at"]:raise ImportProblem("对比结果已过期，不能编辑。")
        runs.append(row["id"])
        for side in ("source","target"):
            role=row[side+"_role"]
            source=case["sources"].get(role)
            if (not source or source["file_id"]!=row[side+"_file_id"] or source["sha256"]!=row[side+"_sha"]
                    or role in texts and texts[role]!=row[side+"_text"]):
                raise ImportProblem("快照来源不一致，无法编辑。")
            texts[role]=row[side+"_text"]
    if not runs or set(texts)!=set(case["sources"]):raise ImportProblem("稿件快照不完整。")
    return texts,runs


def _bounds(text,pair):
    if not isinstance(pair,(tuple,list)) or len(pair)!=2 or any(type(i) is not int for i in pair):
        raise ImportProblem("范围必须是两个整数坐标。")
    a,b=pair
    if not 0<=a<=b<=len(text):raise ImportProblem("范围超出实际稿件字符位置。")
    return a,b


def _made(texts,spans,before,after):
    material={}
    if set(spans)!=set(texts):
        raise ImportProblem("每个实有稿件都必须给出范围，缺失稿件不得补写。")
    for role in ROLES:
        if role not in texts:
            material[role]=None
            continue
        raw=texts[role]; a,b=_bounds(raw,spans[role])
        material[role]=dict(start=a,end=b,text=raw[a:b],before=raw[max(0,a-before):a],after=raw[b:b+after])
    if not any(m and m["start"]<m["end"] for m in material.values()):
        raise ImportProblem("所有稿件范围都为空，不能创建案例。")
    return material


def edit(kb,action,parents,*,ranges=None,cuts=None,before=84,after=84,reason):
    reason=_require_reason(reason)
    parents=list(dict.fromkeys(parents))
    if (action not in ("adjust","split","merge") or (action=="merge" and not 2<=len(parents)<=8)
            or (action!="merge" and len(parents)!=1)
            or any(type(x) is not int or not 0<=x<=400 for x in (before,after))):
        raise ImportProblem("请选择有效编辑方式，前后文限每侧 0–400 字符。")
    with kb.library.connect(write=True) as db:
        by=kb._current(db,parents)
        if len(parents)!=len(by):raise ImportProblem("缺少待编辑案例。")
        arr=sorted(by.values(),key=lambda r:(r["base_start"],r["base_end"],r["id"]))
        first=arr[0]
        cache={}
        for x in arr:
            if not x["fresh"] or x["superseded"]:
                raise ImportProblem("过期或已经替代的案例不能重复编辑。")
            if not all(kb._digest_ok(f,cache) for f in x["sources"].values()):
                raise ImportProblem("真实稿件缺失或哈希不符；未编辑。")
        texts,runs=_text_snapshots(db,first)
        axis=first["base_role"]
        original={r:(first["spans"][r]["start"],first["spans"][r]["end"]) for r in texts}
        if action=="adjust":
            if not isinstance(ranges,dict) or set(ranges)!=set(texts):
                raise ImportProblem("请为每个实有稿件填写范围。")
            for role,start_end in ranges.items():
                a,b=_bounds(texts[role],start_end)
                ox,oy=original[role]
                if a<max(0,ox-256) or b>oy+256 or a>oy or b<ox:
                    raise ImportProblem("调整应保留与原范围的关联，不能跳到不相关段落。")
            request=[ranges]
        elif action=="split":
            if not isinstance(cuts,dict) or set(cuts)!=set(texts):
                raise ImportProblem("请提供各稿件上对应的拆分点。")
            for role,n in cuts.items():
                if type(n) is not int or not original[role][0]<=n<=original[role][1]:
                    raise ImportProblem("拆分点必须位于原案例范围；空白对应侧可使用端点。")
            pos=cuts[axis]; lo,hi=original[axis]
            if not lo<pos<hi:raise ImportProblem("基准稿件的拆分点必须严格位于片段内部。")
            request=[{r:(original[r][0],cuts[r]) for r in texts},{r:(cuts[r],original[r][1]) for r in texts}]
        else:
            for i,x in enumerate(arr[1:],1):
                if x["task_id"]!=first["task_id"] or x["base_role"]!=axis or _text_snapshots(db,x)!=(texts,runs):
                    raise ImportProblem("仅能合并同一任务、同一原始稿件和同一组分析的相邻范围。")
                prev=arr[i-1]
                for r in texts:
                    v=x["spans"][r]["start"]-prev["spans"][r]["end"]
                    if not 0<=v<=96:raise ImportProblem("相邻范围不得重叠或跨越超过 96 个字符。")
                between=db.execute("""SELECT c.id FROM clean_cases c JOIN clean_case_quality q ON q.id=c.id
                     LEFT JOIN kb_edit_parents ep ON ep.case_id=c.id WHERE c.task_id=? AND c.base_role=? AND q.fresh
                     AND ep.case_id IS NULL AND c.base_start>=? AND c.base_start<?""",
                     (first["task_id"],axis,prev["base_end"],x["base_start"])).fetchall()
                if any(y[0] not in parents for y in between):
                    raise ImportProblem("所选范围之间还有独立案例，请按连续顺序选择。")
            request=[{r:(original[r][0],arr[-1]["spans"][r]["end"]) for r in texts}]
        payload=[_made(texts,request_i,before,after) for request_i in request]
        edit_id=db.execute("INSERT INTO kb_case_edits(operation,reason,requested_json,created_at) VALUES(?,?,?,?)",
                           (action,reason,dumps(dict(parents=parents,ranges=request,before=before,after=after)),now())).lastrowid
        db.executemany("INSERT INTO kb_edit_parents VALUES(?,?)",[(p,edit_id) for p in parents])
        diffs=set()
        for p in parents:
            diffs.update(row[0] for row in db.execute("SELECT diff_id FROM case_diff_links WHERE case_id=?",(p,)))
        children=[]
        for number,spans in enumerate(payload):
            point=spans[axis]
            case_key=fingerprint(["manual",action,[x["case_key"] for x in arr],request[number],before,after])
            new=db.execute("""INSERT INTO clean_cases(case_key,taxonomy_id,task_id,origin_at_generation,base_role,
                    base_start,base_end,evidence_json,suggested_category,suggested_treatment,suggested_outcome,
                    suggested_reason,high_ambiguity,speech_risk,retained,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (case_key,first["taxonomy_id"],first["task_id"],first["origin_id"],axis,point["start"],point["end"],
                     dumps(spans),"unknown","pending","unknown","人工范围编辑后的新案例，必须重新复核，不继承原审批。",
                     int(any(x["high_ambiguity"] for x in arr)),int(any(x["speech_risk"] for x in arr)),0,now())).lastrowid
            db.executemany("INSERT INTO case_sources VALUES(?,?,?,?)",
                           [(new,role,data["file_id"],data["sha256"]) for role,data in first["sources"].items()])
            db.executemany("INSERT INTO case_analysis_runs VALUES(?,?)",[(new,r) for r in runs])
            # Carry parent proof, not a fabricated claim that each whole diff exactly fits this child.
            db.executemany("INSERT INTO case_diff_links VALUES(?,?)",[(new,d) for d in sorted(diffs)])
            db.execute("INSERT INTO kb_edit_children VALUES(?,?)",(new,edit_id))
            children.append(new)
        kb.event(db,None,"case_edit",dict(edit_id=edit_id,operation=action,parents=parents,children=children))
    return dict(edit=edit_id,children=children)
