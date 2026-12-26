"""Task-first UI. Discovery uses filenames only; no writes without confirmation."""
from collections import defaultdict
from pathlib import Path
import sqlite3
import streamlit as st
from engine.library import Library
from engine.ingest import ImportProblem,read_source
from engine.workflow import Flow

PAGES={
"日常工作":[("首页","我的工作台","home"),("项目文件","导入已有文件","folder_open"),("新建/批量导入","上传新文件","upload_file"),("数据管理","任务与文件匹配","link"),("外部模型 辅助","生成逐字稿提示词","description")],
"分析与审核":[("三稿清理分析","三稿清理分析","compare_arrows"),("两稿差异摘要","两稿差异摘要","difference"),("案例审核","逐条审核","fact_check"),("文本差异分析","对照两份稿件","difference"),("Clean 知识库","管理知识库","library_books")],
"研究与工具":[("持续学习工作台","统计概览"),("安全流水线","高级：批量生成候选"),("清理规律分析","清理规律"),("动态案例检索","案例检索"),("更新与生成","更新索引与规律"),("提示词优化","优化提示词"),("版本管理","提示词版本"),("效果评估","独立测试"),("逐差异评估","裁决测试差异"),("版本推荐与历史","版本推荐与历史"),("备份恢复","备份与恢复")]}
def go(page):
    st.session_state["workspace_area"]=page

def nav():
    if dest:=st.session_state.pop("workflow_jump",None):go(dest)
    area=st.session_state.setdefault("workspace_area","首页")
    top=(("首页","稿件对比","compare_arrows"),("新建/批量导入","添加任务","add_circle"),("数据管理","我的文件","folder_open"))
    with st.sidebar:
        st.markdown("### 转录训练")
        st.caption("本地工作台　/　V1.0")
        for page,title,icon in top:
            st.button(title,key="route_"+page,type="primary" if page==area else "tertiary",width="stretch",
                      icon=f":material/{icon}:",on_click=go,args=(page,))
        with st.expander("更多工具"):
            for group,links in PAGES.items():
                choices=[item for item in links if item[0] not in {x[0] for x in top} and item[0] not in ("三稿清理分析","两稿差异摘要")]
                st.caption(group)
                for item in choices:
                    st.button(item[1],key="route_"+item[0],type="primary" if area==item[0] else "tertiary",
                              width="stretch",on_click=go,args=(item[0],))
    return area

def simple_home(root):
    from engine.triple_ui import render_triple
    from engine.summary_ui import render_summary
    lib=Library(root)
    tasks=sorted(lib.tasks(),key=lambda t:t["id"])
    if not tasks:
        st.header("添加第一份稿件")
        shortcut("选择项目里的文件","项目文件",True)
        shortcut("上传新文件","新建/批量导入")
        return
    by={t["id"]:{r["kind"]:r for r in t["files"]} for t in tasks}
    def name(i):
        f=by[i]
        ref=next((f[k]["original_name"] for k in ("audio","human_corrected","full_verbatim") if k in f),"")
        return f"任务 {i}　·　{ref[:8]}"+("　待补稿" if not {"full_verbatim","human_corrected"}<=f.keys() else "")
    st.header("稿件对比")
    a,b=st.columns([2,3],vertical_alignment="bottom")
    last=st.session_state.get("last_comparison_task")
    tid=a.selectbox("选择任务",tuple(by),index=list(by).index(last) if last in by else 0,format_func=name,key="compare_task")
    st.session_state["last_comparison_task"]=tid
    files=by[tid]
    mode=b.segmented_control("想看什么？",["AI 清理得怎么样","人工稿改了什么"],default="AI 清理得怎么样",selection_mode="single",key="compare_mode")
    with st.expander("查看文件名和配对状态"):
        for k,label in (("audio","录音"),("full_verbatim","AI 逐字稿"),("ai_cleaned","AI 清理稿"),("human_corrected","人工最终稿")):
            st.text(f"{label}：{files.get(k,{}).get('original_name','未提供')}")
        shortcut("管理匹配","数据管理")
    if not {"full_verbatim","human_corrected"}<=files.keys():
        st.info("请先补齐原始逐字稿和人工最终稿。")
        shortcut("去补稿或匹配","数据管理",True)
        shortcut("查看逐字稿提示词","外部模型 辅助")
    elif mode=="人工稿改了什么":render_summary(root,tid)
    else:render_triple(root,selected_task=tid)

def shortcut(label,page,primary=False):
    st.button(label,on_click=go,args=(page,),type="primary" if primary else "secondary")

def discover(root,files):
    docs=defaultdict(list)
    registered={x["original_name"].casefold() for x in files}
    for path in (root/"data"/"human_corrected").iterdir():
        if path.is_file() and path.suffix.lower() in (".docx",".txt",".md",".markdown"):
            name=Path(path.stem)
            docs[(name.stem if name.suffix.lower()==".mp3" else path.stem).casefold()].append(path)
    pairs={}
    for path in sorted((root/"data"/"audio").glob("*.mp3")):
        group=docs[path.stem.casefold()]
        if len(group)==1 and not any(p.name.casefold() in registered or p.is_symlink() for p in (path,group[0])):
            pairs[path.name]=(path,group[0])
    return pairs

def _label(t):
    f=next((f["original_name"] for f in t["files"] if f["kind"]=="audio"),None)
    return f"任务 {t['id']}  ·  {f or t['source_number'] or '文本任务'}"

def home(root,folder=False):
    try:
        lib=Library(root);files=lib.files();tasks=lib.tasks()
        pairs=discover(root,files)
        if folder:
            st.header("导入已有文件")
            st.write("已按文件名配对项目里的 MP3 和最终稿，不需要再上传。已登记的文件不会重复列出。")
            if not pairs:
                st.info("没有新的同名文件对。")
                shortcut("上传新文件","新建/批量导入")
                return
            st.dataframe([{"录音":k,"最终稿":p[1].name,"大小（MB）":round(p[0].stat().st_size/1e6,1)} for k,p in pairs.items()],
                         hide_index=True,width="stretch")
            selected=st.multiselect("要导入哪些录音？",list(pairs),placeholder="可选一条或多条")
            confirm=st.checkbox("我确认选中的每份最终稿都对应同名整段录音。导入不代表学习授权。")
            if st.button(f"导入选中的 {len(selected)} 对",type="primary",disabled=not(selected and confirm)):
                flow=Flow(lib)
                for name in selected:
                    a,d=pairs[name]
                    try:
                        task,ids=flow.ingest("A",{"audio":(a.name,read_source(a)),"human_corrected":(d.name,read_source(d))},True)
                        linked={r["id"] for r in lib.files(task)} if task else set()
                        if set(ids)<=linked:st.success(f"{name} 已登记为任务 {task}。")
                        else:st.warning(f"{name} 仍需在文件匹配中核对。")
                    except (ImportProblem,OSError,sqlite3.Error) as err:st.error(str(err))
            shortcut("返回工作台","首页")
            return
        pending=[f for f in files if f["task_id"] is None and f["kind"]=="full_verbatim"]
        missing=[t for t in tasks if "full_verbatim" not in {f["kind"] for f in t["files"]}]
        st.header("我的工作台")
        st.caption("先把录音、最终稿和逐字稿放到同一任务，再比对差异。")
        for col,title,value in zip(st.columns(3),("已登记任务","待导入的文件对","待匹配的逐字稿"),(len(tasks),len(pairs),len(pending))):
            col.metric(title,value,border=True)
        if msg:=st.session_state.pop("home_message",None):st.success(msg)
        with st.container(border=True):
            st.caption("下一步")
            if any({"full_verbatim","human_corrected"}<={r["kind"] for r in t["files"]} for t in tasks):
                from engine.triple_ui import render_triple
                render_triple(root,compact=True)
            elif missing and pending:
                st.subheader("把逐字稿配到对应录音")
                st.write("这份逐字稿已上传，不用再传一次。请核对内容后再关联。")
                pool={x["id"]:x for x in pending}
                options={t["id"]:t for t in missing}
                src=st.selectbox("待匹配逐字稿",tuple(pool),format_func=lambda x:pool[x]["original_name"])
                dst=st.selectbox("对应任务",tuple(options),format_func=lambda x:_label(options[x]))
                folder_rows=lib.files(dst)
                human=next((x for x in folder_rows if x["kind"]=="human_corrected"),None)
                audio=next((x for x in folder_rows if x["kind"]=="audio"),None)
                if human:st.caption("最终稿："+human["original_name"])
                if st.checkbox("展开两份稿件的开头，核对是否同一段",key=f"peek_{src}_{dst}"):
                    for col,title,f in zip(st.columns(2),("原始逐字稿","最终校对稿"),(pool[src],human)):
                        col.markdown("**"+title+"**")
                        col.text(lib.preview(f)[0][:500] if f else "尚未添加")
                    if audio:
                        path,mime=lib.preview(audio);st.audio(str(path),format=mime)
                ok=st.checkbox("确认逐字稿和所选录音是同一段",key=f"link_{src}_{dst}")
                if st.button("确认匹配",type="primary",disabled=not ok):
                    lib.assign(src,dst,"full_verbatim")
                    st.session_state["home_message"]=f"已关联任务 {dst}。现在可以查看两稿差异摘要。";st.rerun()
            elif not tasks:
                st.subheader("先选一对录音和最终稿")
                shortcut("选择项目里的文件" if pairs else "上传第一份录音和稿件","项目文件" if pairs else "新建/批量导入",True)
            elif missing:
                st.subheader("补充一份原始逐字稿")
                st.write("逐字稿要保留停顿词、重复和口误。已有逐字稿时，在「任务详情」选任务并补充文件。")
                shortcut("去任务详情补稿","数据管理",True)
                shortcut("还没有逐字稿？查看转录提示词","外部模型 辅助")
            else:
                st.subheader("检查稿件差异")
                st.write("先按人工最终稿看差异摘要。只有你想提炼为规则的片段才需要人工复核。")
                shortcut("查看两稿差异摘要","两稿差异摘要",True)
                shortcut("继续审核已有案例","案例审核")
        if pairs:
            st.subheader("项目文件夹")
            st.write(f"另有 {len(pairs)} 对同名录音和最终稿尚未登记。")
            shortcut("查看并选择要导入的文件","项目文件")
        if tasks:
            st.subheader("已登记的任务")
            st.dataframe([{"任务":_label(t),**{name:"已添加" if role in {r["kind"] for r in t["files"]} else "待补充"
                    for role,name in (("audio","录音"),("human_corrected","最终稿"),("full_verbatim","逐字稿"),("ai_cleaned","AI 清理稿"))}} for t in tasks],hide_index=True,width="stretch")
        with st.expander("逐字稿、最终稿和 AI 清理稿，有什么区别？"):
            st.markdown("**逐字稿（Full）**：照录原话，保留重复和口误。\n\n**最终稿（Clean）**：人工校对完成的成稿。\n\n**AI 清理稿**：用来分析 AI 的错误，入门时不需要。")
    except (ImportProblem,OSError,sqlite3.Error) as e:st.error(str(e))