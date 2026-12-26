"""Streamlit interface for isolated phase-07 searches and reference packages."""
import sqlite3

import streamlit as st

from engine.ingest import ImportProblem
from engine.library import Library
from engine.pattern_analysis import ACTION_ZH,FEATURES
from engine.retrieval_export import FORMATS,declare,external,save,scope_status
from engine.retrieval_store import LANG,WEIGHTS,WEIGHT_ZH,Retrieval,settings
from engine.retrieval_text import CUE_ZH

HANDLED=(ImportProblem,OSError,sqlite3.Error,RuntimeError)
SELECT_JS=r"""
<button type="button" id="tt-ret-section">使用上方原文选区</button>
<span id="tt-ret-section-info" role="status"></span>
<script>
(() => {
  const trigger=document.getElementById('tt-ret-section');
  if (!trigger || trigger.dataset.bound) return;
  trigger.dataset.bound='true';
  trigger.addEventListener('mousedown',e=>e.preventDefault());
  trigger.addEventListener('click',()=>{
    const source=document.querySelector('.st-key-r_manual textarea,[class*="st-key-r_preview_"] textarea');
    const target=document.querySelector('.st-key-r_selected textarea');
    const info=document.getElementById('tt-ret-section-info');
    if(!source||!target||source.selectionStart===source.selectionEnd){
      if(info) info.textContent='请先在上方原文中选中文本，或手填精确字符范围。';
      return;
    }
    const picked=source.value.slice(source.selectionStart,source.selectionEnd);
    const setValue=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;
    target.focus();setValue.call(target,picked);
    target.dispatchEvent(new Event('input',{bubbles:true}));target.blur();
    if(info) info.textContent='已填入选区；请核对后点击开始检索。';
  });
})();
</script>
"""


def _notice(value):
    st.session_state["r_flash"]=value
    st.rerun()


def _options():
    with st.expander("检索限制、来源多样性及排序权重"):
        a,b,c=st.columns(3)
        k=int(a.number_input("最多案例数",1,60,20,key="r_top"))
        per=int(b.number_input("每短语最多案例",1,20,6,key="r_per"))
        source=int(c.number_input("单录音来源最多案例",1,12,2,key="r_sources"))
        a,b,c=st.columns(3)
        max_chars=int(a.number_input("最大查询字符数",20,50000,18000,step=100,key="r_chars"))
        minimum=float(b.number_input("最低相关性",0.0,1.0,.23,step=.02,key="r_min"))
        lang=c.selectbox("语言筛选",LANG,format_func=lambda k:"全部语言" if k=="any" else k,key="r_lang")
        balance=st.checkbox("联合检索删除、保留和替换",value=True,key="r_balance")
        dedup=st.radio("去重策略",("event","source_phrase"),format_func=lambda x:
                       "同一原始事件去重" if x=="event" else "同一事件及同源同短语同动作去重",horizontal=True,key="r_dedup")
        columns=st.columns(4); weights={}
        for i,(name,default) in enumerate(WEIGHTS.items()):
            weights[name]=columns[i%4].number_input(WEIGHT_ZH[name]+"权重",0.,10.,default,step=.01,key=f"r_w_{name}")
    return settings(k,per,source,max_chars,minimum,balance,lang,dedup,weights)


def _task_label(row):
    cut=("" if row["start_sec"] is None else f" · 切片 {row['start_sec']}–{row['end_sec']} 秒")
    return f"任务 #{row['id']} · {row['source_number'] or '无 来源编号'}{cut} · {row['original_name']}"


def _input(tool):
    mode=st.radio("检索输入",("输入短语或粘贴 Full Verbatim","选择已导入 Full Verbatim","批量 Full Verbatim"),horizontal=True,key="r_input")
    opts=_options()
    origins={r["origin_id"]:r["label"] for r in tool.kb.groups()}
    excluded=st.multiselect("额外排除真实录音来源组",tuple(origins),format_func=lambda i:f"#{i} · {origins[i]}")
    lookup={r["id"]:r for r in tool.list_tasks()}
    if mode=="批量 Full Verbatim":
        batch=st.multiselect("批量选择原始 Full 任务",tuple(lookup),format_func=lambda i:_task_label(lookup[i]))
        st.caption("每批最多 20 个任务；仅加载各任务匹配的 Full，排除所有本批来源，不读取本批任务人工标准答案。")
        if st.button("批量检索任务",disabled=not batch):
            result=tool.batch(batch,options=opts,exclude_origins=excluded)
            st.session_state["r_last"]=[r["history_id"] for r in result]
            st.session_state["r_selected_run"]=result[0]["history_id"]
            st.session_state.pop("r_manual_snapshot",None)
            _notice(f"已完成 {len(result)} 个任务的检索。")
        return None
    task=None; plain=None
    if mode=="选择已导入 Full Verbatim":
        task=st.selectbox("选择原始 Full Verbatim 任务",tuple(lookup),index=None,format_func=lambda i:_task_label(lookup[i]))
        if task is not None:
            st.text_area("已匹配的 Full Verbatim（只读预览）",value=tool.full_query(task),height=180,disabled=True,key=f"r_preview_{task}")
    else:
        plain=st.text_area("待清理原文 / 短语",height=200,key="r_manual",placeholder="You know, I think it’s fine.")
    selection=st.radio("检索范围",("全文","选中片段","字符起止坐标"),horizontal=True,key="r_selection_mode")
    bounds=None
    if selection=="选中片段":
        st.caption("在上方原文框选择后可同步，或从原文逐字粘贴。出现重复片段时请用字符坐标。")
        bounds=st.text_area("选中的原文片段",height=100,key="r_selected")
        st.html(SELECT_JS,unsafe_allow_javascript=True)
    elif selection=="字符起止坐标":
        a,b=st.columns(2)
        start=int(a.number_input("起点（零起点）",0,1000000,0))
        end=int(b.number_input("终点（不含）",0,1000000,1))
        bounds=(start,end)
    usable=(task is not None or bool(plain and plain.strip())) and (selection!="选中片段" or bool(bounds))
    if st.button("开始本地检索",disabled=not usable):
        run=tool.search(plain,task=task,selection=bounds,options=opts,exclude_origins=excluded)
        st.session_state["r_last"]=[run["history_id"]]
        st.session_state["r_selected_run"]=run["history_id"]
        if task is None:st.session_state["r_manual_snapshot"]=(run["history_id"],plain)
        else:st.session_state.pop("r_manual_snapshot",None)
        _notice(f"本次实时检索返回 {len(run['cases'])} 条候选案例。")
    return plain


def _details(result):
    st.caption(f"{result['ranking_notice']} 检索索引：{result['index']['mode']}；本轮排除任务 {result['excluded_tasks']} 个。")
    if result["objects"]:
        st.dataframe([{"原文位置":f"[{q['start']}, {q['end']})","片段":q["text"],"候选表达":q["term"],
                       "线索":CUE_ZH[q["cue"]],"语境":FEATURES.get(q["feature"],q["feature"])} for q in result["objects"]],
                        hide_index=True,width="stretch")
    for warning in result["notices"]:
        st.info(warning)
    if result["rules"]:
        with st.expander("现行人工确认规律与例外",expanded=True):
            for rule in result["rules"]:
                st.write(f"{rule['phrase']} · v{rule['version']} · {ACTION_ZH[rule['action']]} · 真实支持来源 {rule['support_origins']}")
                st.text("适用："+rule["conditions"]["when"])
                st.text("禁止："+rule["conditions"]["avoid"])
    for action in ("delete","keep","normalize"):
        records=[r for r in result["cases"] if r["action"]==action]
        st.markdown(f"**{ACTION_ZH[action]}参考 · {len(records)} 条**")
        if not records:continue
        for r in records:
            e=r["evidence"]
            label=f"{r['term']} · {r['score']:.3f} · 任务 #{e['task_id']} · {e['id'][:12]}"
            with st.expander(label):
                st.caption(f"{e['kind']} · 正式版本 v{e['revision']} · 来源组 {r['origin']} · 正式证据 {e['id']} · 人审 #{e['review_id']}")
                st.text("人工依据："+e["reason"])
                cols=st.columns(3 if e["ai_text"] is not None else 2)
                for col,key,field,title in zip(cols,("source","target","ai"),("raw_text","clean_text","ai_text"),("原始上下文","人工处理","AI 错误证据")):
                    ctx=e["contexts"][key]
                    col.caption(title)
                    col.code(ctx["before"]+" ⟦ "+(e[field] or "∅")+" ⟧ "+ctx["after"],language=None)
                st.dataframe([{"排序因素":WEIGHT_ZH[k],"匹配":v,"贡献":r["contributions"][k]} for k,v in r["factors"].items()],
                             hide_index=True,width="stretch")
                st.caption(f"规则版本 {e['rule_version']}；索引排名及语言/语境等共同决定相关性，不代表正确概率。")
                st.dataframe(e["files"],hide_index=True,width="stretch")


def _packages(tool,result,manual,omit):
    ident=result["history_id"]
    with st.expander("参考资料包：本地保存／外部范围单独核准"):
        fmt=st.selectbox("本地保存格式",FORMATS,format_func=str.upper)
        consent=st.checkbox("确认再次校验并仅在 D 盘保存参考资料")
        if st.button("重新校验并保存本地参考包",disabled=not consent):
            output=save(tool,ident,fmt,manual,omit,confirmed=True)
            st.success(f"本地参考包已保存，有效案例 {output['cases']} 条，人工规律 {output['rules']} 条。")
            st.code(output["path"],language=None)
            st.caption("SHA-256："+output["sha256"])
        gate=st.checkbox("检查 外部模型 外部披露许可（默认禁用外部包）")
        if not gate:return
        scope=scope_status(tool,ident,manual,omit)
        if not scope["ready"]:
            st.warning("缺少明确外部用途授权：不能生成供 外部模型 复制的包。旧库的普通使用授权不等于外部披露。")
        st.caption("只有实际具有外部披露权并能说明授权依据的人才可登记；按文件 SHA-256 和用途归档。应用不能替你取得授权。")
        files=st.multiselect("选择要登记或撤回的实际文件 ID",scope["files"],
                            format_func=lambda n:f"文件 #{n}"+(" · 缺外部许可" if n in scope["missing_files"] else " · 已登记"))
        raw=st.checkbox("同时明确登记本次手输选段的外部披露范围",disabled=result["query_file_id"] is not None)
        reason=st.text_input("外部用途授权依据（至少 12 字符，不填个人秘密）")
        rights=st.checkbox("我已核对具有相应外部用途权利，明确对所选内容登记或撤回")
        a,b=st.columns(2)
        if a.button("登记明确的 外部模型 外部范围许可",disabled=not(rights and (files or raw))):
            declare(tool,ident,manual,omit,file_ids=files,manual_query=raw,confirmed=True,reason=reason)
            _notice("已登记单独的外部用途范围；未发送。")
        if b.button("撤回所选外部范围许可",disabled=not(rights and (files or raw))):
            declare(tool,ident,manual,omit,file_ids=files,manual_query=raw,confirmed=True,grant=False,reason=reason)
            _notice("外部范围许可已撤回。")
        copy=st.checkbox("确认为本次授权参考内容准备手动复制（不会自动发送）")
        if copy and scope["ready"]:
            st.code(external(tool,ident,manual,omit,confirmed=True),language=None)


@st.fragment(run_every="15s")
def _history(tool,typed):
    history=tool.history()
    if not history:
        st.info("尚无检索历史。只保存定位、评分和查询指纹，不储存原始查询或答案正文。")
        return
    st.subheader("检索结果与历史")
    st.caption("打开或执行操作时即时复核；页面停留期间约每 15 秒再复核。不使用历史文本缓存。")
    lookup={row["id"]:row for row in history}
    ident=st.selectbox("打开历史（实时重校验）",tuple(lookup),format_func=lambda i:
                      f"{lookup[i]['created_at']} · 任务 {lookup[i]['task_id'] or '手输'} · 曾匹配 {lookup[i]['originally_matched']} 条 · {i[:8]}",
                      key="r_selected_run")
    row=lookup[ident]
    manual=None
    if row["requires_original_input"]:
        saved=st.session_state.get("r_manual_snapshot")
        manual=saved[1] if saved and saved[0]==ident else typed
        if manual is None or not manual.strip():
            manual=st.text_area("请重新提供此历史的精确原文（历史不保存正文）",key=f"r_reopen_{ident}")
        if not manual.strip():return
    result=tool.reopen(ident,manual)
    valid={x["entry_id"]:x for x in result["cases"]}
    omit=st.multiselect("手动排除不相关的案例",tuple(valid),format_func=lambda k:
                        f"{valid[k]['term']} · {ACTION_ZH[valid[k]['action']]} · {k[:12]}",key=f"r_skip_{ident}")
    if omit:result=tool.reopen(ident,manual,omit)
    _details(result)
    _packages(tool,result,manual,omit)


def render_retrieval(root):
    st.subheader("动态案例检索")
    st.caption("仅原始待清理文本和实时有效训练库参与检索。不会读取当前任务的人工作答用于排序，"
               "未知的跨编号同源不能声称已识别。")
    msg=st.session_state.pop("r_flash",None)
    if msg:st.success(msg)
    try:
        tool=Retrieval(Library(root))
        mode=st.radio("检索页面功能",("检索与历史","索引管理"),horizontal=True)
        if mode=="索引管理":
            status=tool.index.status()
            st.write(status)
            st.caption("索引保存不可直接展示的词元指纹和记录 ID；不是授权凭证。重建不改正式库或案例。")
            if st.button("完整重建有效训练索引"):
                after=tool.rebuild();st.success(f"已重建 {after['documents']} 个检索文档：{after['mode']}。")
            return
        plain=_input(tool)
        _history(tool,plain)
    except HANDLED as error:
        st.error(str(error))
