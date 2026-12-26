"""Streamlit comparison, history, review and offline prompt workflow."""
import html
import sqlite3

import streamlit as st

from engine.alignment import CANDIDATES, KINDS, MODES, AlignmentProblem
from engine.analysis_store import REVIEW, AnalysisStore, counts, export
from engine.catalog_ui import task_label
from engine.ingest import ImportProblem
from engine.library import Library

PROBLEMS = (ImportProblem, AlignmentProblem, OSError, sqlite3.Error)
COLORS = {
    "delete": ("#f9c7ca", "#411014"),
    "insert": ("#c2efd0", "#123520"),
    "replace": ("#ffd9a5", "#3b2600"),
}
CONFIDENCE = {"candidate": "候选对齐", "ambiguous": "有歧义 · 待复核", "normalized": "规范化辅助",
              "structural": "结构差异", "exact": "原文相同"}


def prompt_panel(root):
    st.subheader("外部模型 辅助 · 独立 Full Verbatim 转录")
    st.info("这里只提供提示词，不调用 API，也不会读取、填入或发送本地标准稿。"
            "请仅处理明确获准使用的音频；若使用外部 外部模型，是否提供音频以及如何使用均由你决定。"
            "将 外部模型 的输出手动导入为 AI Full Verbatim。")
    template = (root / "prompts" / "full-verbatim-transcription.txt").read_text(encoding="utf-8")
    st.caption("点击下方代码框右上角的复制图标，一键复制提示词。")
    st.code(template, language=None)


def _colored(items, field, allowed):
    output = []
    for item in items:
        escaped = html.escape(item[field])
        color = COLORS.get(item["operation"])
        if escaped and color and item["id"] in allowed:
            output.append(f'<mark style="background:{color[0]};color:{color[1]};border-radius:2px;">{escaped}</mark>')
        else:
            output.append(escaped)
    return ("<div style='white-space:pre-wrap;overflow-wrap:anywhere;scrollbar-gutter:stable;"
            "max-height:34rem;overflow-y:auto;border:1px solid #888;border-radius:5px;padding:.8rem'>"
            + "".join(output) + "</div>")


def _origin(store, chosen):
    with st.expander("人工确认真实录音来源（跨任务防泄漏准备）"):
        current = store.origin(chosen)
        if current:
            st.write(f"实际录音来源：{current['label']}（来源 ID {current['origin_id']}）")
        else:
            st.caption("未核实实际录音；现有 SOURCE 分组仅为线索，不可直接用作训练/测试隔离依据。")
        st.caption("用同一个本地分组名关联已确认同源的任务，即使 来源编号不同。"
                   "同一 SOURCE 下也可按实际来源拆开。不需要填写姓名、链接或其他个人资料。")
        with st.form(f"recording_origin_{chosen}"):
            name = st.text_input("真实录音分组名", value=current["label"] if current else "", max_chars=120)
            reason = st.text_area("核对依据（必填）", value=current["evidence_note"] if current else "", max_chars=2000)
            confirm = st.checkbox("我已核对实际录音来源")
            saved = st.form_submit_button("保存真实录音分组")
        if saved:
            if not confirm:
                st.warning("请先确认已核对实际录音来源。")
            else:
                store.set_origin(chosen, name, reason)
                st.rerun()
        if current and st.button("撤销来源确认", key=f"origin_unset_{chosen}"):
            store.clear_origin(chosen)
            st.rerun()


def _audio(store, task_id, run):
    if not st.checkbox("试听本任务的现有原始音频", key=f"analysis_audio_{run['id']}"):
        return
    audio = next((f for f in store.library.files(task_id) if f["kind"] == "audio"), None)
    if audio is not None:
        path, mime = store.library.preview(audio)
        st.audio(str(path), format=mime)
    else:
        st.info("该任务没有关联原始音频，不影响已存在文稿的对比。")
    st.caption("只播放任务音频，不会按差异寻址；没有执行音频强制对齐。")


def _history(store, chosen):
    history = store.runs(chosen)
    if not history:
        st.info("该任务暂无历史分析。")
        return
    lookup = {row["id"]: row for row in history}
    run_id = st.selectbox("历史分析结果", tuple(lookup),
                          format_func=lambda key: f"#{key} · {MODES[lookup[key]['mode']][2]} · "
                          f"{lookup[key]['created_at']} · {'已过期' if lookup[key]['stale_at'] else '当前'}",
                          key=f"analysis_history_{chosen}")
    run = store.run(run_id)
    if run["stale_at"]:
        st.warning(f"已过期（{run['stale_at']}）：{run['stale_reason']}只显示旧快照，"
                   "不与新文件混用，不可继续审核。")
    st.caption(f"引擎 {run['engine_version']} · 文本对齐耗时 {run['elapsed_ms']:.1f} ms")
    with st.expander("分析来源和文件哈希"):
        st.code(f"任务 {chosen}\n源：文件 #{run['source_file_id']} · {run['source_sha']}\n"
                f"目标：文件 #{run['target_file_id']} · {run['target_sha']}", language=None)
    stats, ambiguous = counts(run)
    c1, c2, c3 = st.columns(3)
    c1.metric("变化条目", sum(stats.values()))
    c2.metric("歧义条目", ambiguous)
    c3.metric("已人工审核", sum(item["review_status"] != "pending" for item in run["items"]))
    st.caption(" · ".join(f"{KINDS[type_]} {n}" for type_, n in stats.items()) or "没有文字变化。")
    types = st.multiselect("按差异类型筛选", tuple(KINDS), format_func=KINDS.__getitem__, key=f"diff_types_{run_id}")
    tags = st.multiselect("按候选类别筛选", tuple(CANDIDATES), format_func=CANDIDATES.__getitem__,
                          key=f"diff_tags_{run_id}")
    include_retained = st.checkbox("列表包含原文相同片段", key=f"diff_retained_{run_id}")
    selections = [
        i for i in run["items"] if (include_retained or "retain" in types or i["operation"] != "retain" or i["tags"])
        and (not types or i["kind"] in types) and (not tags or set(tags).intersection(i["tags"]))
    ]
    st.caption("标色：删除＝红，插入＝绿，替换＝橙。只给符合筛选的变化上色，纯文本仍完整保留。"
               "时间戳只可能来自稿件本身；差异位置不是音频时间。")
    left, right = st.columns(2)
    source, target, _ = MODES[run["mode"]]
    left.markdown(f"**原文 · {source}**")
    right.markdown(f"**目标 · {target}**")
    chosen_ids = {i["id"] for i in selections}
    left.markdown(_colored(run["items"], "source_text", chosen_ids), unsafe_allow_html=True)
    right.markdown(_colored(run["items"], "target_text", chosen_ids), unsafe_allow_html=True)
    if selections:
        by_id = {row["id"]: row for row in selections}
        item_id = st.selectbox("查看差异上下文", tuple(by_id), index=None,
                               format_func=lambda i: f"#{i} · {KINDS[by_id[i]['kind']]} · "
                               f"{by_id[i]['source_text'][:30] or '∅'} → {by_id[i]['target_text'][:30] or '∅'}",
                               key=f"diff_pick_{run_id}")
        if item_id is not None:
            item = by_id[item_id]
            st.write(CONFIDENCE[item["confidence"]] + " · " + REVIEW[item["review_status"]])
            st.caption("候选标签：" + ("、".join(CANDIDATES[tag] for tag in item["tags"]) or "无"))
            for pane, side, title in zip(st.columns(2), ("source", "target"), ("原文上下文", "目标上下文")):
                speaker = item[side + "_speaker"] or {}
                pane.caption(f"{title} · 字符 [{item[side + '_start']}, {item[side + '_end']}) · "
                             f"{speaker.get('start') or '说话人未识别'} → {speaker.get('end') or '说话人未识别'}")
                pane.code(item[side + "_before"] + " ⟦ " + item[side + "_text"] + " ⟧ " + item[side + "_after"], language=None)
            if not run["stale_at"]:
                with st.form(f"diff_review_{item_id}"):
                    status = st.selectbox("审核状态", tuple(REVIEW), index=tuple(REVIEW).index(item["review_status"]),
                                          format_func=REVIEW.__getitem__)
                    notes = st.text_input("审核备注", value=item["review_notes"], max_chars=2000)
                    saved = st.form_submit_button("保存审核")
                if saved:
                    store.review(item_id, status, notes)
                    st.rerun()
    else:
        st.caption("没有符合筛选的差异条目。")
    historical = "stale-" if run["stale_at"] else ""
    if st.checkbox("准备这个分析快照的导出文件", key=f"export_prepare_{run_id}"):
        a, b = st.columns(2)
        a.download_button("导出 CSV（完整快照）", data=export(run, "csv"), mime="text/csv",
                          file_name=f"transcript-diff-{historical}{run_id}.csv")
        b.download_button("导出 JSONL（完整快照）", data=export(run, "jsonl"), mime="application/x-ndjson",
                          file_name=f"transcript-diff-{historical}{run_id}.jsonl")
    if not run["stale_at"]:
        _audio(store, chosen, run)


def render_analysis(root):
    st.subheader("文本差异分析")
    st.caption("只生成待人工复核的本地候选，不等同于 Clean Verbatim 清理决定；不会写入正式学习知识库。")
    try:
        library = Library(root)
        store = AnalysisStore(library)
        tasks = {t["id"]: t for t in library.tasks()}
        if not tasks:
            st.info("暂无任务。请先在数据管理中导入并匹配所需的两份文稿。")
            return
        mode = st.selectbox("对比模式", tuple(MODES), format_func=lambda value: MODES[value][2], key="analysis_mode")
        eligible = set(store.eligible_tasks(mode))
        chosen = st.selectbox("分析 / 历史任务", tuple(tasks), index=None, format_func=lambda i: task_label(tasks[i]),
                              key="analysis_task")
        a, b = st.columns(2)
        if a.button("运行单任务分析", disabled=chosen not in eligible):
            result = store.analyze(chosen, mode)
            st.session_state[f"analysis_history_{chosen}"] = result["run_id"]
            if result["reused"]:
                st.success(f"已复用分析 #{result['run_id']}。")
            else:
                st.success(f"已生成分析 #{result['run_id']}。")
        if chosen is not None and chosen not in eligible:
            b.caption("此模式缺少其中一份已匹配文稿；仍可选择其他模式或查看历史。")
        batch = st.multiselect("批量选择（本模式有有效文稿对）", tuple(i for i in tasks if i in eligible),
                               format_func=lambda i: task_label(tasks[i]), key="analysis_batch")
        if st.button("批量分析所选任务", disabled=not batch):
            if len(batch) > 30:
                st.warning("每批最多分析 30 个任务。")
            else:
                st.session_state["analysis_batch_result"] = store.batch(batch, mode)
        if results := st.session_state.get("analysis_batch_result"):
            st.dataframe([{"任务 ID": row["task_id"], "分析 ID": row.get("run_id"),
                           "结果": row.get("error") or ("复用" if row["reused"] else "已完成")} for row in results],
                         hide_index=True, width="stretch")
        if chosen is not None:
            _origin(store, chosen)
            _history(store, chosen)
    except PROBLEMS as error:
        st.error(str(error))
