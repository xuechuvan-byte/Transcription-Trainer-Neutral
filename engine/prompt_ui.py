"""Prompt optimization and review UI. No production switch and no automatic external send."""
import base64
import sqlite3
import uuid

import streamlit as st

from engine.alignment import AlignmentProblem
from engine.ingest import ImportProblem
from engine.library import Library
from engine.prompt_export import declare,diff_view,external,save,save_baseline,scope
from engine.prompt_store import PromptStore,STATE_ZH
from engine.prompt_text import DEFAULT_CHARS,NAMES,SECTIONS

HANDLED=(ImportProblem,AlignmentProblem,OSError,sqlite3.Error,RuntimeError)


def _notice(text):
    st.session_state["phase08_message"]=text
    st.rerun()


def _base_label(by,key):
    return by[key]["label"]+" · "+by[key]["byte_sha256"][:12]+(" · 本机参考基线" if by[key]["local_reference"] else "")


def _baselines(store,synthetic_allowed):
    st.markdown("**基础提示词：只接受用户实际使用的完整原件**")
    with st.expander("导入 原始基线 完整原始文件"):
        upload=st.file_uploader("选择完整基线文本（TXT、MD）",type=["txt","md","text"],key="p8_base_upload")
        codec=st.selectbox("原件编码",("auto","utf-8","utf-16","gb18030"),format_func=lambda v:{"auto":"自动识别 UTF-8／UTF-16 BOM"}.get(v,v))
        synthetic=st.checkbox("这是明确标注的合成验收基线（非真实 原始基线）") if synthetic_allowed else False
        confirm=st.checkbox("我确认这是完整基线文件" + ("（合成，仅验收）" if synthetic else "，是我实际使用的 原始基线 完整原件"))
        if st.button("导入为不可覆盖的基线",disabled=not(upload and confirm)):
            bid=store.import_baseline(upload.getvalue(),upload.name,confirmed=confirm,codec=codec,synthetic=synthetic)
            st.session_state["p8_default_baseline"]=bid
            _notice("基线已导入，保留原始字节及文本哈希；不会切换生产提示词。")
    active={r["id"]:r for r in store.baselines()}
    if not active:
        st.info("没有用户确认的完整 原始基线 基线。请导入实际文件；此项目不会从聊天摘要拼凑或冒充原版。")
        return None
    opts=tuple(active)
    suggested=st.session_state.get("p8_default_baseline")
    key=st.selectbox("选择本机参考基线",opts,index=(opts.index(suggested) if suggested in active else 0),
                     format_func=lambda k:_base_label(active,k),key="p8_base")
    if st.checkbox("预览原始基线（本机）",key=f"p8_orig_{key}"):
        base=store.base(key)
        st.caption(f"原件字节 SHA-256：{base['byte_sha256']} · 解码内容 SHA-256：{base['content_sha256']} · {len(base['text'])} 字符")
        st.text(base["text"])
        confirm=st.checkbox("确认仅在 D 盘另存原版字节副本",key=f"p8_base_export_{key}")
        if st.button("另存原始 TXT（字节不变）",disabled=not confirm):
            artifact=save_baseline(store,key,confirmed=True)
            st.success("原版副本已通过字节读回校验。")
            st.text(artifact["path"])
    return key


def _settings(mode):
    with st.expander("模块和字符预算"):
        options=tuple(NAMES)
        enabled=st.multiselect("启用的附加模块",options,default=list(options if mode=="dynamic" else options[:4]),
                               format_func=NAMES.__getitem__,key="p8_modules_"+mode)
        st.caption("原始 原始基线 和保真边界始终保留；超限时不会截断。动态模式取消原文模块时为仅参考版本。")
        n=int(st.number_input("代表案例上限",0,60,20))
        chars=int(st.number_input("实际字符预算",800,500000,DEFAULT_CHARS,step=500))
    return dict(modules=enabled,case_limit=n,max_chars=chars)


def _evidence(view):
    r=view["version"]; bundle=view["bundle"]
    st.write(f"版本 {r['id']} · {STATE_ZH[r['status']]} · {'全局' if r['mode']=='global' else '动态'}")
    st.caption(f"记录长度 {r['chars']} 字符；约 {r['token_estimate']} tokens（规则估算，不是 tokenizer）。"
               "阶段09独立评估尚未执行，无优于原版的结论。")
    if view["reason"]:st.warning(view["reason"])
    if bundle:
        st.caption(f"本次实时校验：{len(bundle['cases'])} 个代表案例、{len(bundle['rules'])} 条现行确认规则。")
        st.dataframe([
            {"案例 ID":c["id"],"知识库版本":c["revision"],"来源任务":c["task_id"],"人工审核 ID":c["review_id"],
             "规则版本":c["rule_version"],"数据集":c["dataset"]} for c in bundle["cases"]
        ],hide_index=True,width="stretch")
        if bundle["rules"]:
            st.dataframe([
                {"规则 ID":r["id"],"规则候选版本":r["version"],"规则版本 ID":r["version_id"],
                 "真实来源组数":r["support_origins"],"支持／反向案例 ID":r["evidence_ids"]}
                for r in bundle["rules"]
            ],hide_index=True,width="stretch")
    if r["plan"]:
        st.dataframe([{"模块":NAMES[b["module"]],"引用":b["ref"],"纳入":bool(b["include"]),
                       "冲突":b["conflict"] or "—","说明":b.get("manual_reason") or b["reason"]} for b in r["plan"]],
                     hide_index=True,width="stretch")


def _generate(store,baseline):
    mode=st.radio("优化模式",("global","dynamic"),format_func=lambda k:"全局优化" if k=="global" else "任务专属动态优化",
                  horizontal=True,key="p8_generate_mode")
    opts=_settings(mode)
    manual=task=history=None
    ready=True
    if mode=="global":
        st.caption("全局只从实时通过资格的训练案例和人工确认规律提取。无学习证据时仅可预览原版。")
    else:
        method=st.radio("动态原文来源",("粘贴手输 Full","选择现有 Full 任务","复用阶段07已有检索"),
                        horizontal=True,key="p8_dynamic_source")
        if method=="粘贴手输 Full":
            manual=st.text_area("待清理的 Full Verbatim 原文",height=190,key="p8_initial_manual")
            ready=bool(manual and manual.strip())
        elif method=="选择现有 Full 任务":
            rows={r["id"]:r for r in store.ret.list_tasks()}
            task=st.selectbox("待清理任务（只读 Full）",tuple(rows),index=None,
                              format_func=lambda n:f"#{n} · {rows[n]['source_number']} · {rows[n]['original_name']}")
            ready=task is not None
        else:
            all_={r["id"]:r for r in store.ret.history()}
            history=st.selectbox("已存动态案例检索记录",tuple(all_),index=None,
                                 format_func=lambda n:f"{n[:9]} · 任务 {all_[n]['task_id'] or '手输'}")
            ready=history is not None
            if ready and all_[history]["requires_original_input"]:
                manual=st.text_area("重新提供该检索的完整手输 Full",height=150)
                ready=bool(manual and manual.strip())
        st.caption("动态模式复用阶段07检索、同源排除和引用重审，只读原始 Full，不读当前任务人工答案或重新听辨。")
    if st.button("生成并保存候选版本",disabled=not ready):
        vid=store.generate(baseline,mode,history=history,manual=manual,task_id=task,**opts)
        st.session_state["p8_latest"]=(vid,manual)
        st.session_state["p8_version_pick"]=vid
        _notice(f"已保存候选 {vid[:12]}；未进入生产。")
    latest=st.session_state.get("p8_latest")
    if latest:
        view=store.view(latest[0],latest[1]);_evidence(view)
        if view["bundle"] and st.checkbox("预览完整候选（本机）"):
            st.text(view["bundle"]["text"])


def _disclosure(store,vid,manual):
    with st.expander("外部 外部模型 范围／人工复制（默认关闭）"):
        enabled=st.checkbox("实时核验明确的 外部模型 外部使用许可",key=f"p8_check_ext_{vid}")
        if not enabled:return
        gate=scope(store,vid,manual)
        if gate.get("blocked"):
            st.warning(gate.get("reason"));return
        if not gate["ready"]:
            st.warning("未获完整外部披露许可，不能显示一键复制框。普通本地授权和脱敏均不替代外部授权。")
        st.caption("可明确登记的范围：不可覆盖基线、当前待清理原文，以及引用案例与规律的支持／反向证据。程序不会发送。")
        files=st.multiselect("选择实际引用文件 ID",gate["files"],
                            format_func=lambda x:f"#{x}"+(" · 缺外部许可" if x in gate["missing_files"] else " · 已核准"))
        baseline=st.checkbox("同时登记本次基线原文的外部披露范围")
        hand=st.checkbox("同时登记本次手输选段的外部披露范围",disabled=not gate.get("manual_required"))
        why=st.text_input("记录可核对的外部使用依据（至少 12 字符）")
        rights=st.checkbox("我明确核实并批准（或撤销）这些具体内容的 外部模型 使用权")
        a,b=st.columns(2)
        for col,yes,label in ((a,True,"登记明确的 外部模型 许可"),(b,False,"撤销所选 外部模型 许可")):
            if col.button(label,disabled=not(rights and (baseline or files or hand))):
                declare(store,vid,manual,baseline=baseline,manual_scope=hand,files=files,enabled=yes,confirmed=True,why=why)
                _notice("外部许可记录已更新；未向任何服务发送。")
        copy=st.checkbox("确认仅准备授权内容，由我手动复制")
        if st.button("重新核验并复制授权候选",disabled=not(gate["ready"] and copy)):
            # Server executes the live audit on the copy action; no persistent client-side code copy widget.
            value=external(store,vid,manual,confirmed=True)
            encoded=base64.b64encode(value.encode("utf-8")).decode("ascii")
            marker="p8-copy-"+uuid.uuid4().hex
            js=(
                f'<span id="{marker}" role="status">正在请求浏览器剪贴板…</span><script>'
                f'(()=>{{const marker=document.getElementById("{marker}");'
                f'const txt=new TextDecoder().decode(Uint8Array.from(atob("{encoded}"),c=>c.charCodeAt(0)));'
                'if(!navigator.clipboard){marker.textContent="浏览器禁止访问剪贴板；未复制。";return;}'
                'navigator.clipboard.writeText(txt).then(()=>{marker.textContent="已复制经过实时核验的候选，应用未发送。";},'
                '()=>{marker.textContent="浏览器拒绝复制；请聚焦页面、检查剪贴板权限后再试。";});})();</script>'
            )
            # Only Base64 and a generated hex identifier are interpolated into executable markup.
            st.html(js,unsafe_allow_javascript=True)


def _version(store):
    st.caption("候选的人工审核不代表效果优于原版；没有生产发布或激活路径。")
    rows={r["id"]:r for r in store.list_versions()}
    if not rows:
        st.info("没有候选版本。");return
    st.dataframe([{"版本 ID":i,"模式":r["mode"],"状态（上次核验）":STATE_ZH[r["status"]],"字符":r["chars"],
                   "估算 tokens":r["token_estimate"],"生成":r["created_at"],"效果评估":"待阶段09"}
                   for i,r in rows.items()],hide_index=True,width="stretch")
    vid=st.selectbox("打开候选版本并实时校验",tuple(rows),index=None,format_func=lambda x:f"{x[:12]} · {rows[x]['mode']} · {STATE_ZH[rows[x]['status']]}",
                     key="p8_version_pick")
    if vid is None:return
    latest=st.session_state.get("p8_latest")
    manual=latest[1] if latest and latest[0]==vid else None
    if rows[vid]["mode"]=="dynamic":
        previous={m["id"]:m for m in store.ret.history()}.get(rows[vid]["history_id"])
        if previous and previous["requires_original_input"]:
            manual=st.text_area("重新提供该版本的完整手输 Full（历史不保存正文）",value=manual or "",key=f"p8_manual_{vid}") or None
    view=store.view(vid,manual)
    _evidence(view)
    with st.expander("版本事件与修改来源"):
        st.dataframe(store.events(vid=vid),hide_index=True,width="stretch")
    with st.expander("左右差异：不可覆盖基线与当前候选",expanded=True):
        left,right=st.columns(2)
        if view["base"]:left.text(view["base"]["text"])
        if view["bundle"]:
            comparison=diff_view(view)
            right.text(view["bundle"]["text"])
            st.caption(f"原版强制前缀未改：{'是' if comparison['unchanged'] else '否'}；字符变化 {comparison['delta']:+d}。"
                       "基线删除／替换均为 0；逐条附加项可确认或拒绝。")
            if st.checkbox("显示统一差异摘要"):
                st.text(comparison["diff"])
        else:right.info("当前版本不能作为有效候选预览。")
    if view["bundle"]:
        additions={r["id"]:r for r in view["version"]["plan"] if r["type"] in ("case","rule","error")}
        item=st.selectbox("逐条选择调整项",tuple(additions),index=None,
                          format_func=lambda x:f"{NAMES[additions[x]['module']]} · {additions[x]['ref'][:12]}"+(" · 待核对" if additions[x]["conflict"] else ""))
        vwhy=st.text_input("人工审核、调整、撤销或回滚依据（至少 8 字符）",max_chars=2000)
        a,b,c=st.columns(3)
        if a.button("确认该附加项",disabled=item is None or additions[item]["conflict"]=="hard"):
            new=store.adjust(vid,item,"include",vwhy,manual);st.session_state["p8_latest"]=(new,manual)
            _notice(f"逐条调整已保存为新候选 {new[:12]}。")
        if b.button("拒绝该附加项",disabled=item is None):
            new=store.adjust(vid,item,"exclude",vwhy,manual);st.session_state["p8_latest"]=(new,manual)
            _notice(f"拒绝后的新候选 {new[:12]} 已保存，历史保留。")
        if c.button("撤销上次逐条调整",disabled=not view["version"]["parent_id"]):
            new=store.undo(vid,vwhy,manual);st.session_state["p8_latest"]=(new,manual)
            _notice(f"已还原选择并保存为待审版本 {new[:12]}。")
        if st.button("标记已人工审核（仍非生产）"):
            store.review(vid,vwhy,manual);_notice("已记录人工审核；未评估效果，也未替换生产提示词。")
        with st.expander("本地导出当前有效候选"):
            fmt=st.selectbox("本地输出格式",("txt","md"),format_func=str.upper)
            check=st.checkbox("确认重新校验后仅在 D 盘保存")
            if st.button("保存本地提示词候选",disabled=not check):
                out=save(store,vid,fmt,manual,confirmed=True)
                st.success("候选已本地写入并读回校验。");st.text(out["path"])
        _disclosure(store,vid,manual)
    else:
        vwhy=st.text_input("停用或回滚依据（至少 8 字符）",max_chars=2000)
    a,b=st.columns(2)
    if a.button("停用该候选",disabled=rows[vid]["status"] in ("disabled","rolled_back")):
        store.retire(vid,vwhy);_notice("已停用；原版和历史没有删除。")
    if b.button("回滚至原版（仅本机参考）"):
        base=store.retire(vid,vwhy,rollback=True);st.session_state["p8_default_baseline"]=base
        _notice("已记录本机回滚，正式生产提示词未改动。")


def render_prompt(root,view="optimization",synthetic_allowed=False):
    st.subheader("提示词优化" if view=="optimization" else "版本管理")
    st.caption("仅创建候选；不连接 外部模型、不自动发布。本地预览与外部 外部模型 披露授权分开。")
    msg=st.session_state.pop("phase08_message",None)
    if msg:st.success(msg)
    try:
        store=PromptStore(Library(root))
        if view=="optimization":
            baseline=_baselines(store,synthetic_allowed)
            if baseline:_generate(store,baseline)
        else:_version(store)
    except HANDLED as error:
        st.error(str(error))
