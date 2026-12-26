"""Streamlit surface for publication, provenance, local exports and range editing."""
import sqlite3

import streamlit as st

from engine.catalog_ui import task_label
from engine.ingest import ImportProblem
from engine.knowledge_edit import edit
from engine.knowledge_export import MODES, backup, export
from engine.knowledge_groups import SPLIT_ZH
from engine.knowledge_store import ISSUES, KINDS, Knowledge
from engine.library import Library
from engine.review_rules import CATEGORIES, ROLE_LABELS, ROLES, STATES, TREATMENTS, VERSION

HANDLED=(ImportProblem,OSError,sqlite3.Error,RuntimeError)
STATUS_ZH={"active":"有效","invalid":"失效","disabled":"停用"}


def _notice(message):
    st.session_state["phase05_feedback"]=message
    st.rerun()


def _blank(label,values,labels=None,**opts):
    return st.selectbox(label,(None,*values),format_func=lambda x:"全部" if x is None else (labels or {}).get(x,str(x)),**opts)


def _awaiting(kb):
    st.caption("标准案例独立检查 Full／人工稿，即使无 AI Clean 也可纳入；标准下游数据不填 AI 文本或错误类型。"
               "三稿 AI 错误案例必须通过阶段04原有三稿质量门槛。")
    kind=st.selectbox("知识案例类型",tuple(KINDS),format_func=KINDS.__getitem__)
    rows=kb.candidates(kind)
    if not rows:
        st.info("暂无审核案例。请先在「案例审核」中生成人工审核记录。")
        return
    st.dataframe([{"案例 ID":r["case_id"],"任务":r["task_id"],"录音来源":r["origin_id"],
         "数据集":SPLIT_ZH.get(r["dataset"],"未分配"),"人工审核":STATES[r["review_state"]],
         "类别":CATEGORIES.get(r["category"],"—"),"质量检查":"可纳入" if r["eligible"] else "；".join(ISSUES[i] for i in r["reasons"])}
         for r in rows],hide_index=True,width="stretch")
    ids={r["case_id"]:r for r in rows if r["eligible"]}
    selected=st.multiselect("选择已通过检查的案例",tuple(ids),format_func=lambda i:f"#{i} · 任务 {ids[i]['task_id']}")
    confirm=st.checkbox("明确确认纳入所选案例，不包含未复核或未授权文本")
    if st.button("批量纳入正式库",disabled=not(confirm and selected)):
        if len(selected)>100:raise ImportProblem("页面一次最多纳入 100 个案例。")
        result=kb.admit(selected,kind,confirmed=True)
        fresh=sum(not i["reused"] for i in result)
        _notice(f"已纳入或生成新版 {fresh} 条，复用 {len(result)-fresh} 条；重复或冲突需再审核。")


def _published(kb,view):
    mode={"正式有效":dict(status="active"),"正确删除":dict(status="active",treatment="delete"),
          "正确保留":dict(status="active",treatment="keep"),"规范化替换":dict(status="active",treatment="normalize"),
          "AI 错误案例":dict(status="active",kind="ai_error"),"过期和失效":dict(status="invalid"),
          "已停用":dict(status="disabled")}[view]
    a,b,c=st.columns(3)
    with a:
        query=st.text_input("搜索正文、任务号、来源标签或全局 ID")
        lang=_blank("语言",("zh","en","zh-en","unknown","other"))
    with b:
        cat=_blank("清理类别",tuple(CATEGORIES),CATEGORIES)
        split=_blank("数据集",tuple(SPLIT_ZH),SPLIT_ZH)
    with c:
        rv=_blank("规则版本",(VERSION,))
        rs=_blank("审核状态",tuple(STATES),STATES)
    groups={r["origin_id"]:r["label"] for r in kb.groups()}
    origin=_blank("录音来源",tuple(groups),groups)
    rows=kb.query(text=query,category=cat,dataset=split,language=lang,origin=origin,rule=rv,review_state=rs,**mode)
    if not rows:
        st.info("没有符合筛选条件的正式案例。")
        return
    st.caption("最多显示 200 条；待审核或失效文本不会作为正式案例正文返回。")
    st.dataframe([{"全局 ID":r["entry_id"],"版本":r["revision"],"审核案例":r["case_id"],
         "任务":r["task_id"],"类型":KINDS[r["kind"]],"归属":SPLIT_ZH.get(r["dataset"],r["dataset"]),
         "语言":r["language"],"状态":STATUS_ZH[r["status"]],"原因":"；".join(ISSUES[x] for x in r["issues"])}
         for r in rows],hide_index=True,width="stretch")
    by={r["entry_id"]:r for r in rows}
    selected=st.selectbox("选择正式记录预览",tuple(by),index=None,
                format_func=lambda i:f"{i[:10]} · 审核 #{by[i]['case_id']} · v{by[i]['revision']}")
    if selected is None:return
    detail=kb.detail(selected)
    info=detail["entry"]; data=detail["payload"]
    st.write(f"全局 ID：{selected} · 版本 {info['revision']} · 录音来源 {info['origin_label'] or '未确认'}")
    if data is None:
        st.warning("当前不能作为学习证据；仅显示可追溯元数据。")
    else:
        pane=st.columns(2 if data["ai_text"] is None else 3)
        for col,side,field in zip(pane,("source","target","ai"),("raw_text","clean_text","ai_text")):
            fragment=data["contexts"][side]
            col.caption({"source":"原文","target":"正确处理","ai":"AI 错误文本"}[side])
            col.code(fragment["before"]+" ⟦ "+(data[field] or "∅")+" ⟧ "+fragment["after"],language=None)
        st.write(f"人工理由：{data['reason']} · 审核记录 #{data['review_id']}")
        st.dataframe(data["files"],hide_index=True,width="stretch")
    with st.expander("版本和质量事件历史"):
        st.dataframe(detail["revisions"],hide_index=True,width="stretch")
        st.dataframe(detail["history"],hide_index=True,width="stretch")
    why=st.text_input("操作原因（至少 8 字符）")
    x,y,z=st.columns(3)
    if x.button("停用案例",disabled=not info["enabled"]):
        kb.set_enabled(selected,False,why); _notice("已停用，历史仍保留。")
    if x.button("恢复案例",disabled=bool(info["enabled"])):
        kb.set_enabled(selected,True,why); _notice("已恢复并重新审计。")
    if y.button("提交重新审核"):
        cid=kb.request_review(selected,why); _notice(f"已使旧版失效；请在案例审核中复核 #{cid}。")
    allow=st.checkbox("确认按当前人工审核和数据集重新纳入")
    if z.button("按当前证据发布新版",disabled=not allow):
        result=kb.admit([info["case_id"]],info["kind"],confirmed=True)
        _notice(f"正式记录为 v{result[0]['revision']}，质量检查不因重发而绕过。")


def _conflicts(kb):
    rows=kb.relations()
    if not rows:
        st.info("暂无重复、近似或冲突关联。")
        return
    st.dataframe(rows,hide_index=True,width="stretch")
    active={r["id"]:r for r in rows if r["current"]}
    pending=st.selectbox("选择当前关联",tuple(active),index=None,
        format_func=lambda i:f"#{i} · {active[i]['kind']} · "+("同源" if active[i]["same_origin"] else "跨来源"))
    if pending is None:return
    row=active[pending]
    st.caption("完全重复和同语境处理冲突会暂时阻断；近似仅供建议，不据此停用任何一条。")
    winner=None
    if row["kind"]!="near":
        winner=st.selectbox("选择保留的规范 ID",(row["first_id"],row["second_id"]),index=None)
    why=st.text_input("冲突审核依据（至少 8 字符）")
    if st.button("保存关系审核",disabled=row["kind"]!="near" and winner is None):
        kb.resolve(pending,winner,why)
        _notice("关系审核已保存，原案例没有删除。")


def _groups(kb):
    rows=kb.groups()
    if not rows:
        st.info("暂无人工确认的真实录音来源，请在阶段03确认。")
        return
    st.caption("只有已人工确认的来源才有分组。显式同源别名、同录音音频哈希及旧录音切片组是附加防泄漏约束。"
               "分配按连通组执行，不按 来源任务编号随机拆分。")
    st.dataframe(rows,hide_index=True,width="stretch")
    lookup={r["origin_id"]:r["label"] for r in rows}
    origins=tuple(lookup)
    a,b=st.columns(2)
    with a:
        chosen=st.selectbox("选择真实录音组",origins,format_func=lambda i:f"#{i} · {lookup[i]}")
        split=st.selectbox("手动分配到",tuple(SPLIT_ZH),format_func=SPLIT_ZH.__getitem__)
        why=st.text_input("手动分配原因")
        if st.button("保存全组分配"):
            n=kb.assign(chosen,split,why)
            _notice(f"真实录音连通组已更新 {n} 个来源的归属。已有发布需复核新版。")
    with b:
        one=st.selectbox("确认同源别名 A",origins,format_func=lookup.__getitem__)
        two=st.selectbox("确认同源别名 B",origins,format_func=lookup.__getitem__)
        note=st.text_input("同源核验依据")
        if st.button("绑定同源别名",disabled=one==two):
            kb.link_origins(one,two,note); _notice("同源关系已保存。如原分配冲突，将阻断学习导出。")
    seed=int(st.number_input("可复现分配种子",0,2147483647,42,step=1))
    if st.button("预览 80 / 10 / 10 分配"):
        plan=kb.allocation_plan(seed)
        st.session_state["kb_seed_preview"]=(seed,plan["token"])
    preview=st.session_state.get("kb_seed_preview")
    if preview and preview[0]==seed:
        plan=kb.allocation_plan(seed)
        if plan["small"]:
            st.info(f"仅 {plan['groups']} 个独立组，不强行按比例分配；可手动分配。")
        elif preview[1]!=plan["token"]:st.warning("分组变化，重新预览。")
        else:
            st.write({SPLIT_ZH[k]:n for k,n in plan["counts"].items()})
            why=st.text_input("随机分配记录原因")
            confirm=st.checkbox("确认按预览重新分配全部真实录音组")
            if st.button("保存种子分配",disabled=not confirm):
                n=kb.apply_seed(seed,plan["token"],why,confirmed=True)
                _notice(f"已变更 {n} 个录音来源归属。")
    with st.expander("分配历史与审计"):
        st.dataframe(kb.allocations(),hide_index=True,width="stretch")


def _editing(kb):
    st.caption("范围必须来自存档的真实字符坐标（从 0 开始，右端不含）。修改只生成新审核案例，旧证据和旧审核均保留。")
    stage=kb.candidates("standard",limit=500)
    ids={c["case_id"]:c for c in stage if "upstream_stale" not in c["reasons"] and "source_changed" not in c["reasons"]}
    if not ids:
        st.info("没有可编辑的有效案例。")
        return
    first=st.selectbox("选择待调整的审核案例",tuple(ids),index=None,format_func=lambda i:f"#{i} · 任务 {ids[i]['task_id']}")
    if first is None:return
    case=kb.review.case(first)
    style=st.radio("编辑动作",("调整范围","拆分","合并"),horizontal=True)
    label={"调整范围":"adjust","拆分":"split","合并":"merge"}[style]
    spans=case["spans"]
    bounds={}; cuts={}
    related=[]
    for role in ROLES:
        old=spans[role]
        if old is None:continue
        st.caption(f"{ROLE_LABELS[role]} · 原范围 [{old['start']}, {old['end']})")
        st.code(old["before"]+" ⟦ "+old["text"]+" ⟧ "+old["after"],language=None)
        if label=="adjust":
            a,b=st.columns(2)
            bounds[role]=(int(a.number_input("起始字符",min_value=0,value=old["start"],step=1,key=f"kb_ed_a_{first}_{role}")),
                          int(b.number_input("结束字符",min_value=0,value=old["end"],step=1,key=f"kb_ed_b_{first}_{role}")))
        elif label=="split":
            cuts[role]=int(st.number_input("拆分字符位置",min_value=old["start"],max_value=old["end"],
                   value=(old["start"]+old["end"])//2,step=1,key=f"kb_ed_split_{first}_{role}"))
    if label=="merge":
        related=st.multiselect("补选同一任务的相邻审核案例",
                   tuple(i for i in ids if i!=first and ids[i]["task_id"]==ids[first]["task_id"]))
    a,b=st.columns(2)
    before=int(a.number_input("重新选取前文字符数",0,400,84))
    after=int(b.number_input("重新选取后文字符数",0,400,84))
    why=st.text_input("编辑理由（至少 8 字符）")
    check=st.checkbox("确认将生成新的待审案例，旧案例不可继续纳入")
    if st.button("保存范围编辑",disabled=not check):
        changed=edit(kb,label,[first,*related],ranges=bounds,cuts=cuts,before=before,after=after,reason=why)
        _notice(f"已生成新的待审核案例 {', '.join('#'+str(i) for i in changed['children'])}；请回到案例审核。")


def _exports(kb):
    st.warning("学习 JSONL 和含正文的阅读版只导出仍有效的训练集；验证、测试和失效样本均不进入学习文本导出。"
               "清单和审计仅有元数据。授权变化无法撤回已经另存的文件。")
    mode=st.selectbox("导出类型",tuple(MODES),format_func=MODES.__getitem__)
    which=_blank("导出案例类型",tuple(KINDS),KINDS)
    confirmed=st.checkbox("我确认在 D 盘创建本地导出")
    if st.button("重新审计并保存",disabled=not confirmed):
        result=export(kb,mode,kind=which,confirmed=True)
        st.success(f"本地已保存 {result['rows']} 条。")
        st.code(result["path"],language=None)
        st.caption(f"SHA-256：{result['sha256']}")
    verify=st.checkbox("确认备份整个 SQLite（含本地原始证据）")
    if st.button("创建并验证 SQLite 备份",disabled=not verify):
        path=backup(kb)
        st.success("已完成备份完整性与逻辑内容验证。")
        st.code(path,language=None)
        st.caption("SQLite 备份不包含托管音频和文本字节文件；完整灾备需另行备份数据目录。")


def render_knowledge(root):
    st.subheader("Clean 知识库")
    st.caption("版本化存储、真实录音数据集、证据审计和本地导出。不做语义检索或自动提示词训练。")
    message=st.session_state.pop("phase05_feedback",None)
    if message:st.success(message)
    try:
        kb=Knowledge(Library(root))
        area=st.radio("知识库功能",("待纳入案例","正式案例","重复与冲突","数据集划分","范围编辑","本地导出及备份"),horizontal=True)
        if area=="待纳入案例":_awaiting(kb)
        elif area=="正式案例":
            v=st.selectbox("正式案例视图",("正式有效","正确删除","正确保留","规范化替换","AI 错误案例","过期和失效","已停用"))
            _published(kb,v)
        elif area=="重复与冲突":_conflicts(kb)
        elif area=="数据集划分":_groups(kb)
        elif area=="范围编辑":_editing(kb)
        else:_exports(kb)
    except HANDLED as err:
        st.error(str(err))
