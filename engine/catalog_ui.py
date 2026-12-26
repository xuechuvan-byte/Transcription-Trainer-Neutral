"""Local Streamlit screens for import, matching, task lists and details."""
import sqlite3
from pathlib import Path

import streamlit as st

from engine.ingest import AUDIO, ENCODINGS, KINDS, TEXT, ImportProblem, read_source, scan_folder
from engine.library import AUTH, LANGUAGES, Library

KINDS_ZH = dict(zip(("auto", *KINDS, "unclassified"),
                   ("按文件名识别", "原始音频", "人工校对稿", "AI Full Verbatim", "AI Clean Verbatim", "待分类")))
AUTH_ZH = dict(zip(AUTH, ("待确认（默认）", "已确认授权", "未授权")))
LANG_ZH = dict(zip(LANGUAGES, ("自动识别", "未知", "中文", "英文", "中英混合", "其他")))
STATUS_ZH = {"pending": "待匹配", "conflict": "冲突 / 需复核", "auto": "自动匹配", "manual": "人工匹配"}
UPLOAD_TYPES = [ext.lstrip(".") for ext in sorted(set(AUDIO) | TEXT)]
RESULT_ZH = {"duplicate": "完全重复（跳过）", "shared_content": "哈希相同 / 待人工复核", "imported": "已入库",
             "error": "未导入"}
HANDLED = (ImportProblem, OSError, sqlite3.Error)


def stamp(value):
    return f"{value // 3600:02}:{value // 60 % 60:02}:{value % 60:02}"


def scope(row):
    if row["start_sec"] is None:
        return "无切片范围"
    return f"{stamp(row['start_sec'])}–{stamp(row['end_sec'])}"


def task_label(row):
    return f"#{row['id']} · {row['source_number'] or '本地任务'} · {scope(row)}"


def _options(prefix, *, for_text=False):
    kinds = ("auto", *[k for k in KINDS if not for_text or k != "audio"])
    left, mid, right = st.columns(3)
    kind = left.selectbox("文件类型", kinds, format_func=KINDS_ZH.__getitem__, key=f"{prefix}_kind")
    language = mid.selectbox("语言", LANGUAGES, format_func=LANG_ZH.__getitem__, key=f"{prefix}_lang")
    authorization = right.selectbox("数据使用授权", AUTH, format_func=AUTH_ZH.__getitem__, key=f"{prefix}_auth")
    encoding = st.selectbox("TXT / Markdown 编码", ENCODINGS, key=f"{prefix}_encoding")
    notes = st.text_input("导入备注（可选）", max_chars=2000, key=f"{prefix}_notes")
    return dict(kind=kind, language=language, authorization=authorization, encoding=encoding, notes=notes)


def _execute(lib, sources, options, key, *, source, target=None):
    records = []
    for name, read in sources:
        try:
            records.append({"name": name, **lib.add(name, read(), source=source, target=target, **options)})
        except HANDLED as error:
            records.append({"name": name, "result": "error", "reason": str(error)})
    # Later files in this batch can change earlier automatic matches.
    ids = {row["id"] for row in records if "id" in row and row["result"] != "duplicate"}
    if ids:
        final = {item["id"]: item for item in lib.files() if item["id"] in ids}
        for record in records:
            if record.get("id") in final and record["result"] != "duplicate":
                item = final[record["id"]]
                record.update(status=item["status"], reason=item["reason"])
    st.session_state[key] = records


def _show_results(key):
    records = st.session_state.get(key)
    if records:
        st.dataframe([
            {"原始文件名": r["name"], "文件 ID": r.get("id"), "导入结果": RESULT_ZH[r["result"]],
             "匹配状态": STATUS_ZH.get(r.get("status"), "—"), "说明": r["reason"]}
            for r in records
        ], hide_index=True, width="stretch")


def _pick_files(lib, prefix, target=None):
    single = st.radio("导入数量", ["单个文件", "批量文件"], horizontal=True, key=f"{prefix}_count") == "单个文件"
    options = _options(prefix)
    picked = st.file_uploader("选择本机文件", type=UPLOAD_TYPES, accept_multiple_files=not single,
                              key=f"{prefix}_upload_{single}")
    selected = ([picked] if picked else []) if single else (picked or [])
    result_key = f"{prefix}_results"
    if st.button("导入所选文件", disabled=not selected, key=f"{prefix}_go"):
        if len(selected) > 200:
            st.error("每批最多 200 个文件。")
        else:
            _execute(lib, [(file.name, file.getvalue) for file in selected], options, result_key,
                     source="picker" if target is None else "supplement", target=target)
            if target is not None:
                st.rerun()
    _show_results(result_key)


def imports(lib):
    st.subheader("数据导入")
    st.caption("文件只进入本机暂存目录。原文件不会被修改，未确认授权的数据不能用于学习。")
    method = st.radio("导入方式", ["文件选择", "扫描本地文件夹", "粘贴文本"], horizontal=True, key="import_source")
    if method == "文件选择":
        _pick_files(lib, "main")
    elif method == "扫描本地文件夹":
        folder = st.text_input("本地文件夹绝对路径", placeholder=r"D:\待导入")
        recurse = st.checkbox("包含子文件夹")
        found_key, results_key = "scan_candidates", "scan_results"
        if st.button("预览扫描", disabled=not folder.strip()):
            st.session_state.pop(found_key, None)
            try:
                paths = scan_folder(folder, lib.root, recurse)
                st.session_state[found_key] = (folder, recurse, paths)
            except HANDLED as error:
                st.error(str(error))
        saved = st.session_state.get(found_key)
        if saved and saved[:2] == (folder, recurse):
            options = _options("scan")
            paths = st.multiselect("将导入以下文件（可移除）", saved[2], default=saved[2], format_func=str)
            if st.button("导入扫描选中的文件", disabled=not paths):
                _execute(lib, [(path.name, lambda path=path: read_source(path)) for path in paths], options,
                         results_key, source="scan")
        _show_results(results_key)
    else:
        options = _options("paste", for_text=True)
        name = st.text_input("文稿文件名", placeholder="T9001231_human_corrected.txt")
        text = st.text_area("粘贴文稿", height=240)
        if st.button("保存粘贴文本", disabled=not name.strip() or not text.strip()):
            path = Path(name.strip())
            if not path.suffix:
                name += ".txt"
                path = Path(name)
            if path.suffix.lower() not in {".txt", ".md", ".markdown"}:
                st.error("粘贴文本仅保存为 TXT 或 Markdown。")
            else:
                _execute(lib, [(name, lambda: text.encode("utf-8"))],
                         dict(options, encoding="utf-8"), "paste_results", source="paste")
        _show_results("paste_results")


def tasks_view(lib):
    st.subheader("任务列表")
    query = st.text_input("搜索 来源编号、内部 ID、分组、文件名或备注", key="list_search").strip().casefold()
    selector = st.selectbox("完整度", ["全部", "齐全（4/4）", "不完整（未到 4/4）"])
    auth = st.selectbox("授权筛选（至少一个已匹配文件符合）", ("全部", *AUTH),
                        format_func=lambda key: AUTH_ZH.get(key, key))
    rows = []
    for task in lib.tasks():
        docs = task["files"]
        tokens = [task_label(task), task["group_id"], *(f["original_name"] + " " + f["notes"] for f in docs)]
        if query and not any(query in token.casefold() for token in tokens):
            continue
        kinds = {f["kind"] for f in docs}
        if (selector == "齐全（4/4）" and len(kinds) != 4) or (selector == "不完整（未到 4/4）" and len(kinds) == 4):
            continue
        if auth != "全部" and not any(f["authorization"] == auth for f in docs):
            continue
        rows.append({"内部 ID": task["id"], "来源编号": task["source_number"] or "—",
                     "原始录音分组 ID": task["group_id"], "范围": scope(task), "完整度": f"{len(kinds)}/4",
                     **{KINDS_ZH[kind]: "已匹配" if kind in kinds else "缺失" for kind in KINDS}})
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.info("没有符合条件的任务。未匹配的文件可在「文件匹配」中查看。")


def _action(callback, message):
    try:
        callback()
    except HANDLED as error:
        st.error(str(error))
    else:
        st.session_state["catalog_feedback"] = message
        st.rerun()


def match_view(lib):
    st.subheader("文件匹配")
    st.caption("同一 来源编号下，整段和每个时间范围是不同任务；人工匹配也不能跨已识别编号或已识别时间范围。")
    statuses = st.multiselect("匹配状态", tuple(STATUS_ZH), default=["pending", "conflict"],
                              format_func=STATUS_ZH.__getitem__)
    query = st.text_input("搜索原文件名 / 来源编号", key="match_query").strip().casefold()
    files = [f for f in lib.files() if f["status"] in statuses
             and query in (f["original_name"] + " " + (f["source_hint"] or "")).casefold()]
    if not files:
        st.info("没有符合筛选条件的文件。")
        return
    st.dataframe([
        {"ID": f["id"], "原始文件名": f["original_name"], "来源线索": f["source_hint"], "范围": scope(f),
         "类型": KINDS_ZH[f["kind"]], "状态": STATUS_ZH[f["status"]], "说明": f["reason"]}
        for f in files
    ], hide_index=True, width="stretch")
    by_id = {f["id"]: f for f in files}
    file_id = st.selectbox("选择需要处理的文件", tuple(by_id), index=None,
                           format_func=lambda code: f"#{code} · {by_id[code]['original_name']}")
    if file_id is None:
        return
    row = by_id[file_id]
    with st.expander("查看待处理文件 / 预览"):
        _detail_file(lib, row, "match")
    allowed = ("audio",) if row["extension"] in AUDIO else KINDS[1:]
    kind = st.selectbox("人工确认文件类型", allowed,
                        index=allowed.index(row["kind"]) if row["kind"] in allowed else None,
                        format_func=KINDS_ZH.__getitem__, key=f"manual_kind_{file_id}")
    candidates = {t["id"]: t for t in lib.tasks()
                  if (not row["source_hint"] or row["source_hint"] == t["source_number"])
                  and (row["start_sec"] is None or (row["start_sec"], row["end_sec"]) == (t["start_sec"], t["end_sec"]))}
    task = st.selectbox("匹配到已有任务", tuple(candidates), index=None,
                        format_func=lambda code: task_label(candidates[code]), key=f"manual_target_{file_id}")
    st.caption("请核对原文件与录音内容。没有可靠编号的文件可建立独立本地任务；有编号时按文件名提示建立任务。")
    confirm = st.checkbox("我已核对文件确实属于所选录音及时间范围", key=f"manual_confirm_{file_id}")
    a, b, c = st.columns(3)
    if a.button("保存人工匹配", disabled=not confirm or task is None or kind is None):
        _action(lambda: lib.assign(file_id, task, kind), "已保存人工匹配。")
    if b.button("按文件提示建任务并匹配", disabled=not confirm or kind is None):
        _action(lambda: lib.create_for(file_id, kind), "已建任务并匹配（若范围已存在则复用）。")
    if c.button("解除当前匹配", disabled=not confirm or row["task_id"] is None):
        _action(lambda: lib.detach(file_id), "已解除；该文件不会自动重新匹配。")


def _detail_file(lib, row, prefix="detail"):
    st.write({"原始文件名": row["original_name"], "本地存储路径": str(lib.root / row["local_path"]),
              "SHA-256": row["sha256"], "字节数": row["size"], "文件名时间范围": scope(row),
              "匹配状态": STATUS_ZH[row["status"]], "匹配说明": row["reason"], "导入时间（UTC）": row["imported_at"]})
    with st.form(f"{prefix}_metadata_{row['id']}"):
        values = LANGUAGES[1:]
        lang = st.selectbox("语言", values, index=values.index(row["language"]), format_func=LANG_ZH.__getitem__)
        auth = st.selectbox("数据使用授权", AUTH, index=AUTH.index(row["authorization"]),
                            format_func=AUTH_ZH.__getitem__)
        notes = st.text_area("备注", value=row["notes"], max_chars=2000)
        if st.form_submit_button("保存该文件信息"):
            _action(lambda: lib.update_metadata(row["id"], lang, auth, notes), "已保存语言、授权和备注。")
    if st.checkbox("加载音频或文稿预览", key=f"{prefix}_preview_{row['id']}"):
        encoding = None
        if row["extension"] in TEXT - {".docx"}:
            encoding_choices = ("原导入编码", *ENCODINGS)
            selected = st.selectbox("预览编码（不改原文件）", encoding_choices, key=f"{prefix}_preview_enc_{row['id']}")
            encoding = None if selected == encoding_choices[0] else selected
        try:
            content, extra = lib.preview(row, encoding)
        except HANDLED as error:
            st.warning(str(error))
        else:
            if row["kind"] == "audio":
                st.audio(str(content), format=extra)
                st.caption("播放取决于浏览器支持的容器和实际编码；程序不转码。")
            else:
                st.caption(f"解析：{extra}；最多预览前 20,000 字符。")
                st.code(content[:20000], language=None)


def details(lib):
    st.subheader("任务详情")
    tasks = {task["id"]: task for task in lib.tasks()}
    task_id = st.selectbox("选择任务查看详情", tuple(tasks), index=None, format_func=lambda code: task_label(tasks[code]))
    if task_id is None:
        st.info("请选择一个任务。")
        return
    task = tasks[task_id]
    st.write(f"原始录音分组 ID：{task['group_id']} · 时间范围：{scope(task)}")
    choices = {row["id"]: row for row in lib.files(task_id)}
    if choices:
        current = st.selectbox("选择文件查看信息 / 预览", tuple(choices),
                               format_func=lambda code: KINDS_ZH[choices[code]["kind"]] + " · " + choices[code]["original_name"],
                               key=f"details_file_{task_id}")
        _detail_file(lib, choices[current])
    with st.expander("补充文件到此任务"):
        st.caption("明确选择的文件将尝试直接挂入本任务；已识别的 SOURCE、范围和同类槽位仍必须通过检查。")
        _pick_files(lib, f"supplement_{task_id}", task_id)


def render_catalog(root):
    try:
        lib = Library(root)
    except HANDLED as error:
        st.error(f"无法打开阶段 02 暂存目录：{error}")
        return
    feedback = st.session_state.pop("catalog_feedback", None)
    if feedback:
        st.success(feedback)
    panes = st.tabs(["数据导入", "任务列表", "文件匹配", "任务详情"])
    for pane, render in zip(panes, (imports, tasks_view, match_view, details)):
        with pane:
            try:
                render(lib)
            except HANDLED as error:
                st.error(str(error))
