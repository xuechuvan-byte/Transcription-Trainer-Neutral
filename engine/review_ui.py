"""Human review screen: queue, explicit batch approval, provenance and offline 外部模型 import."""
from __future__ import annotations

import secrets
import sqlite3
import time

import streamlit as st

from engine.alignment import AlignmentProblem
from engine.catalog_ui import task_label
from engine.ingest import ImportProblem
from engine.library import Library
from engine.review_rules import CATEGORIES, OUTCOMES, ROLE_LABELS, ROLES, STATES, TREATMENTS
from engine.review_store import ReviewStore

HANDLED = (ImportProblem, AlignmentProblem, OSError, sqlite3.Error)
ACTIONS = {
    "delete":"确认删除", "keep":"确认保留", "normalize":"确认规范化替换",
    "hearing":"标记听辨错误", "format":"标记格式问题", "exclude":"排除案例", "skip":"暂时跳过",
    "draft":"保存分类和原因（待确认）", "undo":"撤销上一次审核",
}
HOTKEY_JS = r"""
<script>
(() => {
  if (window.gtReviewKeysV1) return;
  window.gtReviewKeysV1 = true;
  const actions={KeyD:'delete',KeyK:'keep',KeyN:'normalize',KeyH:'hearing',KeyF:'format',
                 KeyX:'exclude',KeyS:'skip',KeyU:'undo'};
  document.addEventListener('keydown',(event)=>{
    if (event.repeat || event.defaultPrevented || !event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey) return;
    if (event.composedPath().some(n=>n.matches?.('input, textarea, select, [contenteditable=true]'))) return;
    const marker=document.querySelector('[data-tt-review-case]');
    const id=marker?.getAttribute('data-tt-review-case');
    const action=actions[event.code];
    if (!id || !/^\d+$/.test(id) || !action) return;
    const button=document.querySelector('.st-key-case_act_'+action+'_'+id+' button');
    if (!button || button.disabled) return;
    event.preventDefault();
    button.click();
  });
})();
</script>
"""


def _shortcut(cid):
    enabled=st.checkbox("启用审核快捷键",value=True,key="review_hotkeys_enabled")
    if enabled:
        st.caption("Alt+Shift + D 删除 / K 保留 / N 规范化 / H 听辨 / F 格式 / X 排除 / S 跳过 / U 撤销。"
                   "输入框聚焦时不触发；快捷键通过同一审核按钮和服务端校验。")
        # Static, local-only script; the sole interpolated value is an integer database ID.
        st.html(f'<span hidden data-tt-review-case="{int(cid)}"></span>'+HOTKEY_JS,unsafe_allow_javascript=True)


def _actor():
    if "phase04_actor" not in st.session_state:
        st.session_state["phase04_actor"]="local-"+secrets.token_hex(12)
    return st.session_state["phase04_actor"]


def _feedback(text):
    st.session_state["phase04_feedback"]=text
    st.rerun()


def _metric(store, task):
    stats=store.stats(task)
    for col,label,value in zip(st.columns(5),("待审核 / 跳过","已审核","确认删除 / 保留","听辨错误排除","学习候选池"),
        (f"{stats['pending']} / {stats['skipped']}",stats["reviewed"],f"{stats['delete']} / {stats['keep']}",
         stats["hearing_excluded"],stats["eligible"])):
        col.metric(label,value)
    rate="—" if stats["approval_rate"] is None else f"{stats['approval_rate']:.1%}"
    st.caption(f"通过率（人工确认 ÷ 已作确认或排除）{rate} · 过期 {stats['stale']} · "
               f"已确认但未通过质量门槛 {stats['unqualified']} · 已记录审核动作耗时 {stats['review_seconds']:.1f} 秒 "
               f"（{stats['timed_actions']} 次，含浏览证据时间）")
    with st.expander("清理类型和 AI 错误分布"):
        a,b=st.columns(2)
        a.write({CATEGORIES[k]:v for k,v in stats["categories"].items()})
        b.write({OUTCOMES[k]:v for k,v in stats["outcomes"].items()})


def _evidence(store,case):
    st.markdown(f"**案例 #{case['id']} · 任务 #{case['task_id']} · {case['rule_version']}**")
    st.caption(f"基准：{ROLE_LABELS[case['base_role']]} [{case['base_start']}, {case['base_end']})；"
               f"实际录音：{case['origin_label'] or '未人工确认'}"
               + (f"（来源 ID {case['origin_id']}）" if case["origin_id"] else ""))
    if not case["fresh"]:
        st.warning("已过期：源稿、配对、分析或分类版本已变化。仅供查看旧证据。")
    elif case["high_ambiguity"]:
        st.warning("高歧义：保留所有可见对齐证据，优先人工复核。")
    if case["speech_risk"]:
        st.warning("不能排除听辨错误；在核对实际音频前，不得确认成 Clean 规则。")
    if not case["source_complete"]:
        st.info("本案例仅有两稿。缺失稿件不会补写，AI 实际结果只能为无法判断。")
    if not case["all_authorized"]:
        st.caption("至少一份稿件未明确授权：可在本机复核，但不能进入学习候选池或复制到外部分类包。")
    st.write(f"系统建议：{CATEGORIES[case['suggested_category']]} · {TREATMENTS[case['suggested_treatment']]} · "
             f"{OUTCOMES[case['suggested_outcome']]}")
    st.caption(case["suggested_reason"])
    for pane,role in zip(st.columns(3),ROLES):
        pane.markdown(f"**{ROLE_LABELS[role]}**")
        span=case["spans"][role]
        if span is None:
            pane.info("未提供")
        else:
            pane.caption(f"字符 [{span['start']}, {span['end']})；⟦ ⟧ 标出审核片段")
            pane.code(span["before"]+" ⟦ "+ (span["text"] or "∅") +" ⟧ "+span["after"],language=None)
    with st.expander("文件哈希、对比分析与差异关联"):
        st.write(case["sources"])
        if case["runs"]:
            st.dataframe(case["runs"],hide_index=True,width="stretch")
        if case["links"]:
            st.dataframe(case["links"],hide_index=True,width="stretch")
    if st.checkbox("播放任务原始音频",key=f"case_audio_{case['id']}"):
        audio=next((row for row in store.lib.files(case["task_id"]) if row["kind"]=="audio"),None)
        if audio and case["fresh"]:
            path, mime=store.lib.preview(audio)
            st.audio(str(path),format=mime)
            st.caption("按任务播放，不声称已定位本差异的音频时间。")
        else:
            st.info("没有可用的当前原始音频。")
    with st.expander("审核记录与历史"):
        if case["history"]:
            st.dataframe(case["history"],hide_index=True,width="stretch")
        else:
            st.caption("尚无人工审核。")
    if case["gpt"]:
        with st.expander("外部模型 分类建议（不是人工结论）"):
            for item in case["gpt"]:
                st.write(f"{CATEGORIES[item['category']]} · {TREATMENTS[item['treatment']]} · {OUTCOMES[item['ai_outcome']]}")
                st.text(item["reason"])


def _values(action, case, category, outcome, treatment, reason, notes, risk, audio):
    fields=dict(state="pending",category=category,ai_outcome=outcome,treatment=treatment,
                reason=reason,notes=notes,risk_checked=risk,audio_checked=audio)
    if action in ("delete","keep","normalize"):
        fields.update(state="approved",treatment=action)
    elif action in ("hearing","format","exclude"):
        fields.update(state="excluded",treatment="exclude")
        if action=="hearing":
            fields.update(category="mishearing",ai_outcome="suspected_mishearing" if case["source_complete"] else "unknown")
        elif action=="format":
            fields.update(category="format",ai_outcome="unknown")
    elif action=="skip":
        fields.update(state="skipped",treatment="pending")
    return fields


def _single(store, rows, scope):
    states=st.multiselect("审核状态",tuple(STATES),default=["pending","skipped"],format_func=STATES.__getitem__)
    include=st.checkbox("同时查看已过期案例",value=True)
    filtered=[r for r in rows if (not states or r["review_state"] in states) and (include or r["fresh"])]
    if not filtered:
        st.info("没有符合筛选的案例。")
        if st.button(ACTIONS["undo"],key="undo_empty"):
            n=store.undo(_actor())
            _feedback(f"已撤销 {n} 条审核。")
        return
    lookup={r["id"]:r for r in filtered}
    widget=f"review_pick_{scope}"
    jump=st.session_state.pop("phase04_jump",None)
    if jump in lookup:
        st.session_state[widget]=jump
    cid=st.selectbox("选择审核案例（高歧义优先）",tuple(lookup),
        format_func=lambda i:f"#{i} · 任务 {lookup[i]['task_id']} · "
        f"{CATEGORIES[lookup[i]['suggested_category']]} · {STATES[lookup[i]['review_state']]}"
        + (" · 过期" if not lookup[i]["fresh"] else ""),key=widget)
    item=store.case(cid)
    if st.session_state.get("phase04_clock_case")!=cid:
        st.session_state["phase04_clock_case"]=cid
        st.session_state["phase04_clock"]=time.monotonic()
    _evidence(store,item)
    next_on=st.checkbox("连续审核：保存后切换到下一个待办",value=True,key="review_auto_next")
    if not item["fresh"]:
        if st.button(ACTIONS["undo"],key="undo_stale"):
            n=store.undo(_actor())
            _feedback(f"已撤销 {n} 条审核。")
        return
    stamp=f"{cid}_{item['event_id'] or 0}"
    cats=tuple(CATEGORIES)
    suggest=item["category"] or item["suggested_category"]
    cat=st.selectbox("人工清理分类",cats,index=cats.index(suggest),format_func=CATEGORIES.__getitem__,key="r_cat_"+stamp)
    choices=tuple(OUTCOMES) if item["source_complete"] else ("unknown",)
    found=item["ai_outcome"] or item["suggested_outcome"]
    grade=st.selectbox("AI 执行结果",choices,index=choices.index(found) if found in choices else 0,
                       format_func=OUTCOMES.__getitem__,key="r_grade_"+stamp)
    targets=tuple(TREATMENTS)
    method=st.selectbox("正确处理方式（快速按钮可覆盖）",targets,index=targets.index(item["treatment"] or item["suggested_treatment"]),
                        format_func=TREATMENTS.__getitem__,key="r_treat_"+stamp)
    reason=st.text_input("人工审核原因（确认 / 排除必填）",value=item["reason"] or "",max_chars=2000,key="r_reason_"+stamp)
    notes=st.text_area("补充审核备注",value=item["notes"] or "",max_chars=2000,key="r_notes_"+stamp)
    risk=st.checkbox("我已排除歧义／听辨风险，依据写入原因",value=bool(item["risk_checked"]),key="r_risk_"+stamp)
    audio=st.checkbox("已人工核对关联原始音频",value=item["audio_file_id"] is not None,key="r_heard_"+stamp)
    _shortcut(cid)
    action=None
    for i,(key_,label) in enumerate(ACTIONS.items()):
        if i%3==0:
            columns=st.columns(3)
        if columns[i%3].button(label,key=f"case_act_{key_}_{cid}"):
            action=key_
    if action=="undo":
        n=store.undo(_actor())
        st.session_state["phase04_clock"]=time.monotonic()
        _feedback(f"已撤销 {n} 条审核；原记录仍在历史中。")
    if action:
        fields=_values(action,item,cat,grade,method,reason,notes,risk,audio)
        elapsed=max(0,time.monotonic()-st.session_state["phase04_clock"])
        store.review(cid,fields,actor=_actor(),expected=item["event_id"] or 0,seconds=min(elapsed,86400))
        st.session_state["phase04_clock"]=time.monotonic()
        if next_on and action!="draft":
            pos=list(lookup).index(cid)
            keys=list(lookup)[pos+1:]+list(lookup)[:pos]
            nxt=next((i for i in keys if lookup[i]["fresh"] and lookup[i]["review_state"] in ("pending","skipped")),None)
            if nxt is not None:
                st.session_state["phase04_jump"]=nxt
        _feedback(f"案例 #{cid} 已保存人工审核。")


def _batch(store,rows):
    if st.button(ACTIONS["undo"],key="undo_batch"):
        n=store.undo(_actor())
        _feedback(f"已撤销 {n} 条审核；原记录仍保留。")
    lookup={r["id"]:r for r in rows if r["fresh"] and r["review_state"] in ("pending","skipped")}
    choices=st.multiselect("勾选待做批量确认的案例",tuple(lookup),
                            format_func=lambda i:f"#{i} · 任务 {lookup[i]['task_id']} · {CATEGORIES[lookup[i]['suggested_category']]}")
    st.caption("适用条件：三稿完整且授权，已有真实录音来源，分析有效、无高歧义／听辨风险，"
               "建议分类、正确处理和 AI 执行结果相同。禁止静默批准。")
    if st.button("预览批量确认",disabled=not choices):
        plan=store.preview_batch(choices)
        st.session_state["phase04_batch"]=(list(choices),plan["token"],time.monotonic())
    preview=st.session_state.get("phase04_batch")
    if not choices or not preview or list(choices)!=preview[0]:
        return
    plan=store.preview_batch(choices)
    if plan["token"]!=preview[1]:
        st.warning("审批计划变化，请重新预览。")
        return
    st.dataframe([{"案例":r["id"],"分类":CATEGORIES[r["category"]],"处理":TREATMENTS[r["treatment"]],
                   "AI 结果":OUTCOMES[r["ai_outcome"]],"不适用原因":"；".join(r["blocked"])} for r in plan["rows"]],
                  hide_index=True,width="stretch")
    for r in plan["rows"]:
        with st.expander(f"逐条核对批量候选 #{r['id']} · 任务 {r['task']}"):
            for role,content in r["spans"].items():
                st.caption(ROLE_LABELS[role])
                st.code(("∅" if not content else content) if content is not None else "未提供",language=None)
    if plan["mixed"]:
        st.warning("选择中的建议分类、处理或 AI 结果不一致，请分批审核。")
    entered=st.text_input("统一批量确认依据",max_chars=2000)
    confirm=st.checkbox("已逐条查看，并明确接受此批适用条件",key=f"batch_confirm_{preview[1]}")
    if st.button("提交批量人工确认",disabled=not(plan["allowed"] and confirm and entered.strip())):
        n=store.commit_batch(choices,preview[1],actor=_actor(),reason=entered,confirmed=confirm,
                             seconds=min(time.monotonic()-preview[2],86400))
        st.session_state.pop("phase04_batch",None)
        _feedback(f"已人工确认 {n} 条案例。")



def _external(store,rows):
    st.warning("不联网、不自动发送。只允许明确授权且仍有效的文本进入可复制包。"
               "复制以后，本应用无法撤回剪贴板或第三方数据；请自行确认外部服务也在授权范围。")
    valid={r["id"]:r for r in rows if r["fresh"] and r["all_authorized"]}
    ids=st.multiselect("选择本批可用于外部建议的案例（最多 20）",tuple(valid),
                       format_func=lambda i:f"#{i} · 任务 {valid[i]['task_id']}")
    consent=st.checkbox("我确认有权将本批已授权文本用于外部分类，且应用不会代我发送")
    if st.button("生成可复制的分类提示词包",disabled=not(ids and consent)):
        st.session_state["phase04_external_ids"]=list(ids)
    if consent and ids and list(ids)==st.session_state.get("phase04_external_ids"):
        st.code(store.external_package(ids,confirmed=True),language=None)
    elif not consent:
        st.session_state.pop("phase04_external_ids",None)
    st.markdown("**导入 外部模型 JSON / JSONL（仅建议，不批准）**")
    method=st.radio("导入来源",("粘贴结果","选择本地文件"),horizontal=True)
    if method=="粘贴结果":
        data=st.text_area("粘贴 外部模型 建议 JSON / JSONL",height=120)
    else:
        f=st.file_uploader("选择 UTF-8 结果文件",type=["json","jsonl"],key="case_gpt_upload")
        data=f.getvalue() if f else None
    if st.button("校验并保存为 外部模型 建议",disabled=not data):
        result=store.import_gpt(data)
        st.success(f"保存建议 {result['saved']} 条，重复 {result['duplicates']} 条；人工审核状态未改变。")


def render_review(root):
    st.subheader("案例审核")
    st.caption("忠实原话优先于删除无意义内容，删除无意义内容优先于流畅。"
               "不润色、不改写、不纠正口误；候选和 外部模型 建议都不是正确处理结论。")
    msg=st.session_state.pop("phase04_feedback",None)
    if msg:
        st.success(msg)
    try:
        store=ReviewStore(Library(root))
        tasks={t["id"]:t for t in store.lib.tasks()}
        if not tasks:
            st.info("正式暂存库暂无任务。请先导入并匹配至少两份文本。")
            return
        task=st.selectbox("按任务查看审核", (0,*tasks),format_func=lambda i:task_label(tasks[i]) if i else "全部任务")
        if task and st.button("生成并关联案例候选"):
            out=store.build(task)
            st.success(f"已新增 {out['created']} 个候选，复用 {out['reused']} 个，关联 {out['mode_count']} 组对比。")
        elif not task:
            st.caption("如需生成，请先选择一个任务。")
        rows=store.queue(task or None)
        _metric(store,task or None)
        page=st.radio("审核工具",("连续人工审核","批量确认","外部模型 手动建议"),horizontal=True)
        if page=="连续人工审核":
            _single(store,rows,task or 0)
        elif page=="批量确认":
            _batch(store,rows)
        else:
            _external(store,rows)
    except HANDLED as error:
        st.error(str(error))
