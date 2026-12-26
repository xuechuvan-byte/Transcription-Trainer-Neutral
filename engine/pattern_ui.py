"""Interactive local statistics, evidence drill-down and candidate-only review."""
import sqlite3

import streamlit as st

from engine.ingest import ImportProblem
from engine.library import Library
from engine.pattern_analysis import ACTION_ZH,FEATURES,feature_text,thresholds
from engine.pattern_export import FORMATS,save,save_packet
from engine.pattern_store import ACTIONS,STATES,Patterns,WORD_FIELDS
from engine.review_rules import CATEGORIES,OUTCOMES

KINDS={"standard":"两稿标准案例","ai_error":"三稿 AI 错误案例"}
ERROR_ZH=dict(OUTCOMES,missed_filler="漏删填充词",missed_habit="漏删口头禅",missed_repeat="漏删重复词",
              missed_stutter="漏删结巴",affirmation_error="肯定词规范化错误",meaningful_loss="有效内容误删",mixed="同事件分类有分歧")
WORDS={"when":"适用上下文","avoid":"禁止适用条件","delete_conditions":"删除条件","keep_conditions":"保留条件"}
HANDLED=(ImportProblem,OSError,sqlite3.Error,RuntimeError)


def _message(text):
    st.session_state["pattern_flash"]=text
    st.rerun()


def _peek(snap,keys,namespace,chosen_entry=None):
    events={key:snap.events[key] for key in dict.fromkeys(keys) if key in snap.events}
    if not events:
        st.caption("当前没有可查看的有效证据。");return
    options=tuple(sorted(events)[:150])
    def title(k):
        r=events[k]["ref"]
        return f"{r['phrase'] or '（未提取短语）'} · 任务 #{r['task']} · {ACTION_ZH.get(events[k]['action'],'未确定')} · {k[-8:]}"
    current=st.selectbox("查看原始案例及人审证据",options,index=None,format_func=title,key=f"event_detail_{namespace}")
    if current is None:return
    event=events[current]
    refs={r["entry_id"]:r for r in event["refs"]}
    candidates=tuple(sorted(refs))
    eid=st.selectbox("选择该事件的知识库记录",candidates,
                     index=candidates.index(chosen_entry) if chosen_entry in candidates else 0,
                     format_func=lambda n:f"{KINDS[refs[n]['kind']]} · #{refs[n]['task']} · {n[:10]}",
                     key=f"event_entry_{namespace}_{current}")
    item=snap.evidence(eid)
    st.write(f"审核 #{item['review_id']} · 正式案例 {item['id']} v{item['revision']} · "
             f"真实录音组 {item['recording_component']} · 任务 #{item['task_id']}")
    st.text("人工理由："+item["reason"])
    st.caption(f"训练集 · Full 文稿字符位置 {item['source_offsets']} · "
               "如任务有切片，该信息只是任务级分段，不是差异音频时间。")
    roles=[("原话","source","raw_text"),("人工正确处理","target","clean_text")]
    if item["ai_text"] is not None:roles.append(("AI 清理","ai","ai_text"))
    for col,(label,side,field) in zip(st.columns(len(roles)),roles):
        span=item["contexts"][side]
        col.caption(label)
        col.code(span["before"]+" ⟦ "+(item[field] or "∅")+" ⟧ "+span["after"],language=None)
    with st.expander("来源文件哈希与授权状态",expanded=False):
        st.dataframe(item["files"],hide_index=True,width="stretch")


def _overview(snap):
    overview=snap.stats()
    c=st.columns(4)
    for pane,title,value in zip(c,("有效训练库记录","跨库去重事件","独立录音来源","已记录 AI 错误事件"),
        (overview["active_records"],overview["distinct_events"],overview["independent_origins"],overview["ai_denominator"])):
        pane.metric(title,value)
    st.caption("只使用实时校验后的训练样本。两稿标准案例不算 AI 错误；已记录错误类别占比不等于真实错误率、准确率、误删率或漏删率。")
    if not overview["active_records"]:
        st.info("没有有效训练案例。这里不会生成虚假的准确率或清理规律。"); return
    as_rows=overview["errors"]
    if as_rows:
        st.markdown("**高频 AI 错误排行榜**")
        st.bar_chart({ "错误类别":[ERROR_ZH.get(r["key"],r["key"]) for r in as_rows],
                      "已记录事件":[r["count"] for r in as_rows]},x="错误类别",y="已记录事件")
        st.dataframe([{"错误类别":ERROR_ZH.get(r["key"],r["key"]),"已记录错误事件":r["count"],
                       "该错误占已收录错误":f"{r['share']:.1%}","独立来源":r["independent_origins"],"涉及任务":r["tasks"]}
                      for r in as_rows],hide_index=True,width="stretch")
        names={r["key"]:ERROR_ZH.get(r["key"],r["key"]) for r in as_rows}
        picked=st.selectbox("按错误查看支持案例",tuple(names),index=None,format_func=names.__getitem__)
        if picked:_peek(snap,snap.matching_error(picked),"rank")
    else:st.info("暂无符合资格的 AI 错误案例；不会把标准案例当成 AI 错误。")
    repeated=snap.repeated_errors()
    if repeated:
        with st.expander("不同任务中的重复错误"):
            st.dataframe(repeated,hide_index=True,width="stretch")
    st.markdown("**样本覆盖与分布**")
    left,right=st.columns(2)
    for col,(kind,info) in zip((left,right),overview["tracks"].items()):
        with col:
            st.write(f"{KINDS[kind]}：{info['records']} 条库记录，{info['events']} 个库内去重事件，"
                     f"{info['independent_origins']} 个独立来源。")
            key=st.selectbox("分布维度",("清理类型","操作","短语","上下文","语言","规则版本","真实录音来源"),
                             key=f"pattern_dim_{kind}")
            dimension={"清理类型":"category","操作":"action","短语":"phrase","上下文":"feature",
                       "语言":"language","规则版本":"rule_version","真实录音来源":"origin"}[key]
            names={"category":CATEGORIES,"action":ACTION_ZH,"feature":FEATURES}.get(dimension,{})
            series=info[dimension]
            st.dataframe([{"值":names.get(r["value"],r["value"]),"去重事件":r["count"],
                           "独立来源":r["independent_origins"],"任务":r["tasks"]} for r in series],hide_index=True,width="stretch")


def _contrast(snap):
    rows=snap.contrasts()
    if not rows:
        st.info("暂无可提取的词语或短语，请先准备有效训练案例。");return
    st.caption("同一事件跨两库只计一次。不同语境中出现相反处理是边界线索；相同语境提示相反处理才列为冲突。")
    st.dataframe([{"词／短语":r["phrase"],"语言":r["language"],"删除":r["delete"],"保留":r["keep"],"替换":r["normalize"],
                   "证据分歧":r["mixed"],"独立来源":r["origins"],
                   "同上下文冲突":r["same_context_conflict"]} for r in rows[:500]],hide_index=True,width="stretch")
    pairs={(r["phrase"],r["language"]):r for r in rows}
    pair=st.selectbox("选择短语查看条件、例外与反向案例",tuple(pairs),index=None,format_func=lambda p:f"{p[0]} · {p[1]}")
    if pair is None:return
    events=snap.groups[pair]
    for feature in sorted({e["feature"] for e in events}):
        affected=[e for e in events if e["feature"]==feature]
        summaries={ACTION_ZH.get(a,a):sum(e["action"]==a for e in affected) for a in sorted({e["action"] for e in affected})}
        st.write({"上下文线索":FEATURES.get(feature,feature),"处理事件":summaries,
                  "状态":"同上下文冲突" if len(summaries)>1 else "仅限该上下文核查"})
        if feature in FEATURES:
            boundary=feature_text(pair[0],feature,"keep")
            st.caption("适用线索："+boundary["when"]+" 例外："+boundary["avoid"])
    st.caption("任何词语出现多次删除，也不能证明无条件可删。请选择删除、保留或替换的真实反例。")
    mode=st.selectbox("证据方向",("全部","删除","保留","规范化替换","分歧"),key="pattern_contrast_action")
    wanted={"全部":None,"删除":"delete","保留":"keep","规范化替换":"normalize","分歧":"mixed"}[mode]
    _peek(snap,(e["id"] for e in events if wanted is None or e["action"]==wanted),"context")


def _limits():
    a,b,c=st.columns(3)
    n=int(a.number_input("最少有效支持样本",1,500,5))
    o=int(b.number_input("最少独立录音来源",1,200,3))
    cap=int(c.number_input("单一来源计入的支持上限",1,20,2))
    return thresholds(n,o,cap)


def _rules(store,snap,rows):
    st.caption("默认建议至少 5 条有效支持、3 个独立来源；单一来源默认最多计 2 条有效支持。阈值不是置信度。"
               "同上下文冲突不会被自动消解。人工确认也不会发布到生产提示词。")
    lim=_limits()
    terms=sorted({p for p,_ in snap.groups})
    term=st.selectbox("生成范围", (None,*terms),format_func=lambda p:p or "全部当前短语")
    if st.button("生成本地候选规则",disabled=not terms):
        result=store.generate(**lim,phrase=term)
        _message(f"已生成或更新 {result['created']} 条候选，复用 {result['reused']} 条。")
    filters=st.multiselect("候选状态筛选",("eligible","observation","conflict","stale","confirmed","rejected"),
                           format_func=STATES.__getitem__)
    selected=[r for r in rows if not filters or r["health"] in filters or r["human_state"] in filters]
    if not selected:
        st.info("没有符合条件的候选规则。");return
    st.dataframe([{"规则 ID":r["id"],"短语":r["phrase"],"上下文":FEATURES[r["feature"]],"处理":ACTION_ZH[r["action"]],
         "版本":r["revision"],"来源":r["origin"],"有效证据":r["numbers"]["effective_samples"],
         "独立来源":r["numbers"]["origins"],"冲突":r["numbers"]["conflict"],
         "资格":STATES[r["health"]],"人审":STATES[r["human_state"]]} for r in selected],
         hide_index=True,width="stretch")
    lookup={r["id"]:r for r in selected}
    rid=st.selectbox("选择候选进行审核",tuple(lookup),index=None,
                    format_func=lambda n:f"{lookup[n]['phrase']} · {FEATURES[lookup[n]['feature']]} · "
                                         f"{ACTION_ZH[lookup[n]['action']]} · {n[:8]}")
    if rid is None:return
    fresh,row,versions,history,changes=store.detail(rid)
    metrics=row["numbers"]
    st.write(f"候选 {rid} · v{row['revision']} · 资格：{STATES[row['health']]} · 人审：{STATES[row['human_state']]}。")
    st.caption(f"仍有效支持事件 {metrics['support_events']}；封顶后 {metrics['effective_samples']}；"
               f"独立来源 {metrics['origins']}；有效反向 {metrics['counter_events']}；失效链接 {metrics['lost']}。")
    if row["health"]=="conflict":
        st.warning("至少有相同上下文的反向处理。请分别核对适用范围；不能直接确认。")
    elif row["health"]=="stale":
        st.warning("来源证据已变化，历史确认不能继续使用；请重新生成并人工复核。")
    for name,title in WORDS.items():
        st.text(f"{title}：{row['wording'][name]}")
    orientation=st.selectbox("候选证据方向",("support","counter"),format_func=lambda k:"支持例" if k=="support" else "反向例")
    _peek(fresh,[v["event_key"] for v in row["live"][orientation]],"rule"+orientation)
    if row["health"]=="conflict":
        conflicts=[e["id"] for e in fresh.groups.get((row["phrase"],row["language"]),[])
                   if e["action"]!=row["action"] and e["feature"] in (row["feature"],"mixed")]
        with st.expander("查看当前同上下文冲突证据"):
            _peek(fresh,conflicts,"rule_live_conflict")
    with st.expander("历史版本和审核轨迹"):
        st.dataframe(versions,hide_index=True,width="stretch")
        st.dataframe(history,hide_index=True,width="stretch")
        st.dataframe(changes,hide_index=True,width="stretch")
    note=st.text_input("人工审核理由（至少 8 字符）",max_chars=2000,key=f"pat_review_{row['version_id']}")
    a,b,c=st.columns(3)
    for pane,action,label in ((a,"confirmed","人工确认候选"),(b,"rejected","拒绝候选"),(c,"pending","退回待审核")):
        if pane.button(label,disabled=action=="confirmed" and row["health"]!="eligible"):
            store.review(rid,action,note,expected=row["version_id"])
            _message("已保存人工审核结果；未修改生产提示词。")
    with st.expander("人工修改适用与例外条件（会建立新版本）"):
        values={k:st.text_area(v,value=row["wording"][k],max_chars=700,key=f"pattern_w_{k}_{row['version_id']}")
                for k,v in WORDS.items()}
        reason=st.text_input("候选修改理由",max_chars=2000,key=f"pattern_why_{row['version_id']}")
        if st.button("保存候选新版并退回待审核",disabled=row["health"]=="stale"):
            new=store.edit(rid,values,reason,expected=row["version_id"])
            _message("候选未发生变化。" if new["reused"] else "新版已保存，必须重新人工审核。")


def _gpt(store,snap):
    st.warning("不联网、不自动发送。只有当前已授权有效的训练证据可进入可复制包。"
               "是否向第三方提供文本由你决定；先确认外部用途也有授权。已复制内容不能撤回。")
    selector=st.radio("代表性证据筛选方式",("短语","高频错误"),horizontal=True)
    phrase=language=error=None
    if selector=="短语":
        terms=tuple((r["phrase"],r["language"]) for r in snap.contrasts())
        p=st.selectbox("选择短语及语言",terms,index=None,format_func=lambda t:f"{t[0]} · {t[1]}")
        if p:phrase,language=p
    else:
        err={r["key"]:ERROR_ZH.get(r["key"],r["key"]) for r in snap.stats()["errors"]}
        error=st.selectbox("选择高频错误类别",tuple(err),index=None,format_func=err.__getitem__)
    n=int(st.number_input("最多选择事件数",1,24,12))
    yes=st.checkbox("我确认允许手动将本包的训练文本用于外部规律归纳")
    choice=(phrase,language,error,n)
    if st.button("生成可复制的 外部模型 规律包",disabled=not(yes and (phrase or error))):
        packet=store.make_packet(phrase,language,error,limit=n,confirmed=True)
        st.session_state["pattern_gpt_packet"]=(choice,packet)
    active=st.session_state.get("pattern_gpt_packet")
    if not yes:st.session_state.pop("pattern_gpt_packet",None)
    elif active and active[0]==choice:
        st.code(store.packet_text(active[1],confirmed=True),language=None)
        if st.button("保存本地代表案例包"):
            proof=save_packet(store,active[1],confirmed=True)
            st.success("代表案例包已保存到本地 D 盘，未发送。")
            st.code(proof["path"],language=None)
    st.caption("导回必须是 UTF-8 JSON 或 JSONL；仅保存为候选建议，不批准，也不覆写任何提示词。")
    input_mode=st.radio("结构化规则导入方式",("粘贴","本地文件"),horizontal=True)
    if input_mode=="粘贴":
        data=st.text_area("粘贴 外部模型 规则 JSON 或 JSONL",height=120)
    else:
        f=st.file_uploader("选择本地 JSON / JSONL 文件",type=["json","jsonl"],key="pattern_gpt_file")
        data=f.getvalue() if f else None
    if st.button("校验并导入 外部模型 规则候选",disabled=not data):
        result=store.import_gpt(data)
        st.success(f"已保存 {result['saved']} 条待审建议，重复 {result['duplicates']} 条；没有批准或发布。")


def _exports(store):
    st.caption("只报告实时校验通过的训练统计；失效与冲突规则不输出为候选文本。报告不是生产提示词。")
    fmt=st.selectbox("分析报告格式",tuple(FORMATS),format_func=FORMATS.__getitem__)
    check=st.checkbox("确认仅保存到本地 D 盘")
    if st.button("重新审计并保存分析报告",disabled=not check):
        report=save(store,fmt,confirmed=True)
        st.success(f"已保存本地报告，审核后的训练记录数：{report['training']}。")
        st.code(report["path"],language=None)
        st.caption("SHA-256："+report["sha256"])


def render_patterns(root):
    st.subheader("清理规律分析")
    st.caption(" 不将高频删除升级为无条件规则。只分析正式、授权、人工审核且未过期的训练证据。")
    if m:=st.session_state.pop("pattern_flash",None):st.success(m)
    try:
        store=Patterns(Library(root))
        place=st.radio("规律分析功能",("概览与高频错误","删除与保留对照","候选规则与冲突","外部模型 手动规律辅助","报告导出"),horizontal=True)
        if place=="报告导出":
            _exports(store)
            return
        snap,rows=store.dashboard()
        if place=="概览与高频错误":_overview(snap)
        elif place=="删除与保留对照":_contrast(snap)
        elif place=="候选规则与冲突":_rules(store,snap,rows)
        else:_gpt(store,snap)
    except HANDLED as error:
        st.error(str(error))
