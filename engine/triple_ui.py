"""One task, three manuscripts. Analysis here never saves review decisions."""
import hashlib
import sqlite3
from collections import Counter
import streamlit as st
from engine.alignment import align, MODES, AlignmentProblem
from engine.analysis_store import AnalysisStore
from engine.ingest import ImportProblem,parse_text
from engine.library import Library
from engine.review_rules import ROLES, CATEGORIES, OUTCOMES, generate

LABELS=("AI 逐字稿 · Full","AI 清理稿 · Clean","人工最终稿 · 标准")
GOOD={"correct_keep","correct_delete","correct_replace"}
ERROR={"missed","overclean","wrong_replace","rewrite"}

def compare_three(texts):
    runs={}
    for mode,(left,right,_) in MODES.items():
        a,b=texts[left],texts[right]
        items=align(a,b,mode,phrase_anchors=True)
        for i,item in enumerate(items,1):item["id"]=i
        runs[mode]=dict(source_text=a,target_text=b,items=items)
    results=generate(runs,texts)
    for row in results:
        if row["speech_risk"]:group="听辨疑点"
        elif row["category"]=="format" or row["category"]=="mishearing":
            group="格式变化" if row["category"]=="format" else "听辨疑点"
        elif row["high_ambiguity"]:group="需看上下文"
        elif row["ai_outcome"] in GOOD:group="与人工稿一致"
        elif row["ai_outcome"] in ERROR:group="疑似清理错误"
        else:group="需看上下文"
        row["group"]=group
    return results

def go(dest):
    st.session_state["workspace_area"]=dest

def show_results(rows,task):
    groups=("疑似清理错误","与人工稿一致","需看上下文","听辨疑点","格式变化")
    totals=Counter(r["group"] for r in rows)
    if not rows:
        st.info("未提取到差异或典型保留片段。");return
    keys=[g for g in groups if totals[g]]
    st.caption("点击分类看原句。数字是片段数，不是准确率；无需逐条标注。")
    group=st.segmented_control("结果分类",keys,format_func=lambda g:f"{g}  {totals[g]}",default=keys[0],
                               label_visibility="collapsed",key=f"tri_filter_{task}") or keys[0]
    selected=[r for r in rows if r["group"]==group]
    category=Counter((r["ai_outcome"],r["category"]) for r in selected)
    a,b=st.columns(2)
    typ=a.selectbox("变化类型",[k for k,n in category.most_common()],format_func=lambda t:f"{OUTCOMES[t[0]]} · {CATEGORIES[t[1]]}（{category[t]} 处）",
                    key=f"tri_type_{task}_{group}")
    selected=[r for r in selected if (r["ai_outcome"],r["category"])==typ]
    sample=b.selectbox("查看例句",range(len(selected)),format_func=lambda i:f"例 {i+1} · "+(selected[i]["spans"]["full_verbatim"]["text"][:30] or "原文此处为空"),key=f"ex_{task}_{group}_{typ}")
    r=selected[sample]
    for col,label,role in zip(st.columns(3),LABELS,ROLES):
        v=r["spans"][role]
        with col.container(border=True):
            st.markdown("**"+label+"**")
            st.caption(v["before"][-65:] or "起始位置")
            st.text("【"+(v["text"] or "∅")+"】")
            st.caption(v["after"][:65] or "结束位置")
    st.caption("【】是本次对比的位置，∅ 表示该稿此处为空。")
    with st.expander("为什么这样分类？查看统计明细"):
        st.write(r["explanation"])
        st.dataframe([{"处理":OUTCOMES[a],"分类":CATEGORIES[b],"次数":n} for (a,b),n in category.most_common()],hide_index=True,width="stretch")
    st.caption("这里只看结果，不自动创建审核任务，也不写入知识库。")

def render_triple(root,compact=False,selected_task=None):
    lib=Library(root)
    cards={t["id"]:t for t in lib.tasks() if {"full_verbatim","human_corrected"}<={f["kind"] for f in t["files"]}}
    if not compact and selected_task is None:st.header("三稿清理分析")
    if not cards:
        st.info("先把逐字稿和人工最终稿匹配到同一个任务。")
        st.button("去匹配稿件",on_click=go,args=("数据管理",),key="tri_match")
        return
    if compact:st.subheader("用现有逐字稿测试 AI 清理")
    remembered=st.session_state.get("triple_task")
    task=selected_task or st.selectbox("选择任务",tuple(cards),index=list(cards).index(remembered) if remembered in cards else 0,
        format_func=lambda i:f"任务 {i} · "+next(f["original_name"] for f in cards[i]["files"] if f["kind"]=="human_corrected"))
    st.session_state["triple_task"]=task
    files={r["kind"]:r for r in lib.files(task)}
    for col,label,role in zip(st.columns(3) if selected_task is None else (),LABELS,ROLES):
        with col.container(border=True):
            st.markdown("**"+label+"**")
            if role in files:
                st.markdown(":green[✓ 已就绪]")
                st.caption(files[role]["original_name"])
            else:st.markdown(":orange[待补充]")
    if compact:
        ready="ai_cleaned" in files
        st.write("三份稿件已配齐，可直接查看 AI 的处理结果。" if ready else "只差 AI 清理稿。用这份 Full 独立清理一次，把结果粘贴回来即可。")
        st.button("查看三稿分析" if ready else "补充 AI 清理稿",type="primary",on_click=go,args=("三稿清理分析",))
        st.button("只看人工最终稿改了什么",on_click=go,args=("两稿差异摘要",))
        return
    if "ai_cleaned" not in files:
        st.subheader("补充 AI 清理稿")
        st.caption("让 AI 只看本任务的逐字稿，不要给它人工最终稿。外部使用须另有许可。这里不会发送文件。")
        with st.expander("查看当前 Full 原文（仅本机）"):
            st.text_area("原始逐字稿",value=lib.preview(files["full_verbatim"])[0],height=220,disabled=True,key=f"tri_raw_{task}")
        source=st.radio("你拿到的清理结果是什么？",("粘贴文字","上传文件"),horizontal=True)
        if source=="粘贴文字":
            text=st.text_area("粘贴 AI 清理后的完整正文",height=200,placeholder="只粘贴清理结果，不需要填写原因。",key=f"tri_text_{task}")
            data=text.encode("utf-8") if text.strip() else None
            name=f"task-{task}_ai_cleaned.txt"
        else:
            f=st.file_uploader("选择 AI 清理稿",type=["txt","docx","md","markdown"],key=f"tri_upload_{task}")
            data=f.getvalue() if f else None;name=f.name if f else ""
        ok=st.checkbox(f"确认这是任务 {task} 的 AI 清理稿，不是人工最终稿",key=f"tri_confirm_{task}")
        if st.button("保存到当前任务并对比",type="primary",disabled=not (data and ok)):
            if any(r["kind"]=="ai_cleaned" for r in lib.files(task)):raise ImportProblem("已有 AI 清理稿，请刷新。")
            if not parse_text(data,"."+name.rsplit(".",1)[1].lower())[0].strip():raise ImportProblem("清理稿为空。")
            res=lib.add(name,data,kind="ai_cleaned",target=task,source="three-text",authorization="pending")
            if res["id"] not in {r["id"] for r in lib.files(task) if r["kind"]=="ai_cleaned"}:
                st.warning("文件重复或与当前任务冲突，没有强制关联。请到任务与文件匹配核对。")
                st.button("检查文件匹配",on_click=go,args=("数据管理",))
            else:st.rerun()
        if selected_task is None:st.button("暂时只看两稿摘要",on_click=go,args=("两稿差异摘要",))
        return
    reader=AnalysisStore(lib)
    texts={role:reader._text(files[role]) for role in ROLES}
    key=("phrase-anchors-v1", *(files[role]["sha256"] for role in ROLES))
    cached=st.session_state.get("tri_compare")
    if not cached or cached[0]!=key:
        with st.spinner("正在对照三份稿件…"):cached=(key,compare_three(texts))
        st.session_state["tri_compare"]=cached
    show_results(cached[1],task)