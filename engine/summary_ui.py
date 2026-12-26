"""Read-only two-manuscript comparison; review drafts are opt-in."""
import re
import json
import csv
import io
import sqlite3
from bisect import bisect_left
from collections import Counter
from difflib import SequenceMatcher
import streamlit as st

from engine.alignment import AlignmentProblem, LEX, align, tokenize
from engine.analysis_store import AnalysisStore
from engine.ingest import ImportProblem
from engine.knowledge_store import fingerprint
from engine.library import Library,now
from engine.review_store import ReviewStore

LABEL=re.compile(r"^\s*(?:\*{1,2})?(?P<label>(?i:(?:speaker|interviewer|interviewee|participant|narrator)(?:[ _-]*\d+)?|说话人\s*\d+|采访者\s*\d*|受访者\s*\d*|主持人\s*\d*|记者\s*\d*)|(?:[A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’-]+(?: +[A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’-]+){1,3}))(?:\*{1,2})?\s*[:：](?:\*{1,2})?")
# Avoid common headings being treated as a person. Unknown label shapes stay in the text.
HEADINGS={"note","summary","meeting notes","action items","sample text","注意","备注","摘要","时间","日期","地点","结论","说明"}
FORMAT={"punctuation":"标点","space":"空格","paragraph":"换行／段落","markdown":"Markdown","timestamp":"时间标记","case":"大小写"}

def prepare(text):
    masked=[]; turns=[]; hidden=[]; pos=0
    for line in text.splitlines(keepends=True):
        m=LABEL.match(line)
        if m and m["label"].casefold() not in HEADINGS:
            turns.append((m["label"]," ".join(re.findall(r"\w+",line[m.end():].casefold())[:8]),pos))
            hidden.append((pos,pos+m.end()))
            masked.append(" "*m.end()+line[m.end():])
        else:masked.append(line)
        pos+=len(line)
    masked="".join(masked)
    tokens,_=tokenize(masked)
    starts=[x[0] for x in hidden]
    def visible(t):
        i=bisect_left(starts,t.end)-1
        return i<0 or not(t.start>=hidden[i][0] and t.end<=hidden[i][1])
    return masked,turns,[t for t in tokens if visible(t)]

def summary(full,clean):
    a,turn_a,tok_a=prepare(full)
    b,turn_b,tok_b=prepare(clean)
    result={"正文":[],"说话人":[],"标点与格式":[]}
    for op,i,j,k,l in SequenceMatcher(None,[t[1] for t in turn_a],[t[1] for t in turn_b],autojunk=False).get_opcodes():
        left,right=turn_a[i:j],turn_b[k:l]
        if len(left)!=len(right):
            result["说话人"].append(dict(type="标签位置或数量不同",before=" / ".join(x[0] for x in left),after=" / ".join(x[0] for x in right)))
            continue
        for x,y in zip(left,right):
            if x[0]!=y[0]:
                result["说话人"].append(dict(type="标签变化",before=x[0],after=y[0]))
    idx_a=[t.start for t in tok_a];idx_b=[t.start for t in tok_b]
    def subset(tokens,idx,s,e):return tokens[bisect_left(idx,s):bisect_left(idx,e)]
    for d in align(a,b,"full_human",phrase_anchors=True):
        if d["operation"]=="retain":continue
        s,e,x,y=(d[k] for k in ("source_start","source_end","target_start","target_end"))
        l=subset(tok_a,idx_a,s,e);r=subset(tok_b,idx_b,x,y)
        wl=[t for t in l if t.kind in LEX];wr=[t for t in r if t.kind in LEX]
        if [t.norm for t in wl]!=[t.norm for t in wr]:
            sb=(wl[0].start,wl[-1].end) if wl else (s,s)
            tb=(wr[0].start,wr[-1].end) if wr else (x,x)
            # Do not offer multi-turn ranges as a reusable single rule.
            mixed=any(t.kind=="paragraph" for t in l+r)
            result["正文"].append(dict(type="替换" if wl and wr else "人工稿新增" if wr else "人工稿删去",
                before="".join(t.raw for t in l if wl and sb[0]<=t.start<sb[1]).strip(),
                after="".join(t.raw for t in r if wr and tb[0]<=t.start<tb[1]).strip(),
                source=sb,target=tb,single=not mixed))
        elif [t.raw for t in wl]!=[t.raw for t in wr]:
            result["标点与格式"].append(dict(type="大小写",before=" ".join(t.raw for t in wl),after=" ".join(t.raw for t in wr)))
        fl=[t for t in l if t.kind in FORMAT];fr=[t for t in r if t.kind in FORMAT]
        for op,i,j,k,n in SequenceMatcher(None,[(t.kind,t.raw) for t in fl],[(t.kind,t.raw) for t in fr],autojunk=False).get_opcodes():
            if op!="equal":
                result["标点与格式"].append(dict(type="／".join(sorted({FORMAT[t.kind] for t in fl[i:j]+fr[k:n]})),
                    before="".join(t.raw for t in fl[i:j]),after="".join(t.raw for t in fr[k:n])))
    return result

def body_csv(rows):
    output=io.StringIO(newline="")
    writer=csv.writer(output)
    writer.writerow(["序号","操作","AI Full 对应文本","人工稿对应文本","AI Full 字符起点","AI Full 字符终点","人工稿字符起点","人工稿字符终点"])
    def cell(s):
        return "'"+s if s.lstrip().startswith(("=","+","-","@")) else s
    for i,r in enumerate(rows,1):
        writer.writerow([i,r["type"],cell(r["before"]),cell(r["after"]),*r["source"],*r["target"]])
    return output.getvalue().encode("utf-8-sig")

def fetch(lib,task):
    service=AnalysisStore(lib)
    with lib.connect() as db:refs=service._pair(db,task,"full_human")
    return refs,tuple(service._text(row) for row in refs)

def draft(lib,task,refs,texts,row):
    if not row["single"]:raise ImportProblem("跨段的组合变化不适合直接作为一条规则。")
    review=ReviewStore(lib);svc=AnalysisStore(lib)
    run=svc.analyze(task,"full_human")["run_id"]
    expected=[(r["id"],r["sha256"]) for r in refs]
    with lib.connect(write=True) as db:
        current=svc._pair(db,task,"full_human")
        if [(r["id"],r["sha256"]) for r in current]!=expected:raise ImportProblem("稿件已更换，请刷新摘要。")
        if len(review._matched(db,task))!=2:raise ImportProblem("三稿任务请使用原有案例审核工具。")
        live=db.execute("SELECT * FROM analysis_runs WHERE id=? AND stale_at IS NULL",(run,)).fetchone()
        if live is None or [(live["source_file_id"],live["source_sha"]),(live["target_file_id"],live["target_sha"])]!=expected:
            raise ImportProblem("对比版本已更换，请刷新摘要。")
        if (live["source_text"],live["target_text"])!=texts:raise ImportProblem("对比原文已变化。")
        s,e=row["source"];x,y=row["target"]
        key=fingerprint(["summary-selection-v1",task,run,s,e,x,y])
        old=db.execute("SELECT id FROM clean_cases WHERE case_key=?",(key,)).fetchone()
        if old:return old[0]
        origin=db.execute("SELECT origin_id FROM task_recording_origins WHERE task_id=?",(task,)).fetchone()
        spans={"ai_cleaned":None}
        for role,text,(a,b) in zip(("full_verbatim","human_corrected"),texts,(row["source"],row["target"])):
            spans[role]=dict(start=a,end=b,text=text[a:b],before=text[max(a-72,0):a],after=text[b:b+72])
        cid=db.execute("""INSERT INTO clean_cases(case_key,taxonomy_id,task_id,origin_at_generation,base_role,
          base_start,base_end,evidence_json,suggested_category,suggested_treatment,suggested_outcome,suggested_reason,
          high_ambiguity,speech_risk,retained,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          (key,review.taxonomy,task,origin[0] if origin else None,"full_verbatim",s,e,json.dumps(spans,ensure_ascii=False),
           "unknown","pending","unknown","从两稿对照手动选入；须核实是否属于清理，人工稿仅作为目标。",1,1,0,now())).lastrowid
        db.executemany("INSERT INTO case_sources VALUES(?,?,?,?)",[(cid,r["kind"],r["id"],r["sha256"]) for r in refs])
        db.execute("INSERT INTO case_analysis_runs VALUES(?,?)",(cid,run))
        return cid

def render_summary(root,selected_task=None):
    if selected_task is None:st.header("两稿差异摘要")
    st.caption("人工最终稿是这次对照的目标。自动展示变化，不要求填原因，不把差异自动当成可学习的规则。")
    try:
        lib=Library(root); tasks={t["id"]:t for t in lib.tasks()}
        ready=[i for i,t in tasks.items() if {"full_verbatim","human_corrected"}<={f["kind"] for f in t["files"]}]
        if not ready:st.info("先给同一任务匹配 AI 逐字稿和人工最终稿。");return
        title=lambda i:f"任务 {i} · "+next(f["original_name"] for f in tasks[i]["files"] if f["kind"]=="human_corrected")
        task=selected_task or st.selectbox("选择任务",ready,format_func=title)
        refs,texts=fetch(lib,task)
        from engine.clean_report import compare,grouped,SECTIONS,markdown,table
        report=compare(*texts)
        st.caption("按人工最终稿对照。保留只统计重点表达；听辨疑点尚未核对音频。")
        counts=Counter(r["section"] for r in report)
        section=st.segmented_control("处理类别",SECTIONS,format_func=lambda name:f"{name}  {counts[name]}",default=SECTIONS[0],label_visibility="collapsed") or SECTIONS[0]
        with st.popover("下载报告"):
            st.download_button("分类报告（含例句）",markdown(report,task).encode(),file_name=f"任务{task}-Clean规律.md")
            st.download_button("全部上下文（CSV）",table(report),file_name=f"任务{task}-Clean明细.csv")
        selected=[r for r in report if r["section"]==section]
        if section=="疑似听辨差异":
            st.warning("这是未被指南规范化规则解释的替换。可能是识别、措辞或对齐差异，不能据此建立替换规则。")
        if not selected:st.info("本类没有检测到实例。")
        for n,(label,count) in enumerate(Counter(x["label"] for x in selected).most_common()):
            items=[x for x in selected if x["label"]==label]
            groups=grouped(items)
            with st.expander(f"{label} · {count} 处",expanded=n==0):
                st.dataframe([{"AI Full":g[0]["before"] or "∅","人工最终稿":g[0]["after"] or "∅","出现次数":len(g)} for g in groups],hide_index=True,width="stretch")
                examples=[g[0] for g in groups[:3]]
                if len(examples)<3:examples.extend(groups[0][1:4-len(examples)])
                for item in examples:
                    left,right=st.columns(2)
                    left.caption("AI Full");left.text(item["full"])
                    right.caption("人工最终稿");right.text(item["clean"])
        st.caption("依据：中文指南「智能转录」与英文指南第 3–6、9–11 页。只按实际两稿统计；未覆盖的语境不强推规则。")
        if not st.checkbox("高级：看原始逐片段对齐、说话人和标点，或单选一例送审"):return
        out=summary(*texts)
        st.caption("以下为旧版逐片段统计，分段和标记口径不同，不与上方合计。")
        for col,(label,rows) in zip(st.columns(3),out.items()):col.metric(label,len(rows))
        st.caption("计数是对齐片段，不是错误数量。标签按可识别段首及附近正文配对；正文有差异不代表能断定原因。")
        breakdown=Counter(r["type"] for r in out["正文"])
        for col,label,kind in zip(st.columns(3),("最终稿删去","最终稿改写或替换","最终稿新增"),("人工稿删去","替换","人工稿新增")):
            col.metric(label,breakdown[kind])
        st.download_button("导出正文对照表（CSV）",body_csv(out["正文"]),file_name=f"任务{task}-正文对照.csv",mime="text/csv")
        for panel,(label,rows) in zip(st.tabs(tuple(out)),out.items()):
            with panel:
                if not rows:st.info("无变化");continue
                if label=="正文":
                    st.write("仅在确实值得总结为规则时，才在下方选择一个独立片段送审。")
                st.write(" · ".join(f"{kind} {n}" for kind,n in Counter(r["type"] for r in rows).most_common()))
                if label=="正文":
                    common=Counter((r["type"],r["before"],r["after"]) for r in rows)
                    st.dataframe([{"变化":k,"AI Full":p or "∅","人工最终稿":q or "∅","出现次数":n}
                        for (k,p,q),n in common.most_common(8)],hide_index=True,width="stretch")
                if label=="正文":
                    kind=st.selectbox("按操作查看明细",("全部","人工稿删去","替换","人工稿新增"))
                else:kind="全部"
                with st.expander("查看完整明细",expanded=False):
                    st.dataframe([{"序号":i+1,"变化":r["type"],"AI Full":r["before"] or "∅","人工最终稿":r["after"] or "∅"}
                        for i,r in enumerate(rows) if kind=="全部" or r["type"]==kind],hide_index=True,width="stretch")
                if label=="正文":
                    available=[i for i,r in enumerate(rows) if r["single"] and (r["before"] or r["after"])]
                    i=st.selectbox("仅选择值得学的变化（可留空）",available,index=None,
                       format_func=lambda n:f"{n+1} · {rows[n]['before'][:45] or '∅'} → {rows[n]['after'][:45] or '∅'}")
                    if i is not None:
                        for col,text,span,caption in zip(st.columns(2),texts,(rows[i]["source"],rows[i]["target"]),("AI Full","人工最终稿")):
                            col.caption(caption)
                            a,b=span
                            col.text(text[max(0,a-60):a]+"【"+(text[a:b] or "∅")+"】"+text[b:b+60])
                    if st.button("送这一个片段去人工复核",disabled=i is None):
                        cid=draft(lib,task,refs,texts,rows[i])
                        st.session_state["phase04_jump"]=cid
                        st.session_state["workflow_jump"]="案例审核"
                        st.rerun()
    except (AlignmentProblem,ImportProblem,OSError,sqlite3.Error) as exc:st.error(str(exc))