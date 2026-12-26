import json,sqlite3
from pathlib import Path
import streamlit as st
from engine.alignment import AlignmentProblem
from engine.ingest import ImportProblem
from engine.library import Library
from engine.workflow import Flow,MODES
from engine.workflow_backup import create,check,restore,inventory
from engine.analysis_ui import prompt_panel

def jump(page):
    st.session_state["workflow_jump"]=page
    st.rerun()

def render_workflow(root,pane="概览"):
    st.header({"概览":"统计概览","新建/批量导入":"上传新文件","安全流水线":"生成待审案例"}.get(pane,pane))
    st.caption("Transcription Trainer V1.0 · 本机运行，审核、纳入、外部授权和推荐均须人工确认。")
    try:
        work=Flow(Library(root))

        if pane=="概览":
            d=work.dashboard()
            for col,key,label in zip(st.columns(4),("tasks","missing_full","pending_review","valid"),("已导入任务","待补 Full","待审核","有效知识库")):
                col.metric(label,d[key])
            base=next((r for r in d["bases"] if r["local_reference"]),None)
            st.write("本机参考基线："+(base["label"] if base else "未导入经确认的 原始基线"))
            rec=work.current();st.write("当前推荐："+(rec["version"] if rec else "未配置有效推荐；生产提示词未切换"))
            st.write(f"已确认规律：{d['confirmed']}；待评估或未证实的候选：{sum(v['status'] in ('candidate','reviewed') for v in d['versions'])}")
            if d["trials"]:
                r=work.ev.aggregate(d["trials"][0]["id"])
                st.write(f"最近冻结评估：{'模拟' if r['simulated'] else '实际标记'}，三组配对 {r['complete_ABC']}/{r['expected_samples']}；不自动推荐。")
            else:st.info("暂无独立评估；不显示虚构效果。")
            if not d["tasks"]:st.info("正式项目暂无学习任务。")
            st.write(f"待匹配文件 {d['unmatched']}；待差异分析任务 {list(d['stages'].values()).count('待差异分析')}。")
            for c,(label,dest) in zip(st.columns(5),(("补稿／匹配","数据管理"),("连续审核","案例审核"),("拆分／合并","Clean 知识库"),("独立评估","效果评估"),("提示词版本","版本管理"))):
                if c.button(label):jump(dest)
        elif pane=="新建/批量导入":
            mode=st.radio("你手头有哪些文件？",tuple(MODES),format_func=lambda m:{"A":"录音和最终稿","B":"逐字稿和最终稿","C":"逐字稿、AI 清理稿和最终稿"}[m])
            n=int(st.number_input("同批任务数（每组明确选择文件）",1,10,1))
            staged=[]
            for i in range(n):
                with st.expander(f"任务组 {i+1}",expanded=i==0):
                    staged.append({r:st.file_uploader({"audio":"原始录音","human_corrected":"人工最终稿","full_verbatim":"原始逐字稿","ai_cleaned":"AI 清理稿"}[r],key=f"flow_upload_{mode}_{i}_{r}") for r in MODES[mode]})
            allow=st.checkbox("明确确认导入所选文件，授权均保持待确认")
            if st.button("提交导入批次",disabled=not allow or any(not all(x.values()) for x in staged)):
                for group in staged:
                    task,ids=work.ingest(mode,{k:(v.name,v.getvalue()) for k,v in group.items()},True)
                    st.success(f"任务 {task or '待匹配'}；文件 {ids}。")
            if st.button("去补充 Full 或人工匹配"):jump("数据管理")
            with st.expander("独立 Full Verbatim 提示词"):prompt_panel(root)
        elif pane=="安全流水线":
            tasks={t["id"]:t for t in work.lib.tasks()}
            if not tasks:st.info("暂无可运行任务。");return
            tid=st.selectbox("选择要比对的任务",tuple(tasks),format_func=lambda i:f"任务 {i} · "+next((x["original_name"] for x in tasks[i]["files"] if x["kind"]=="audio"),"文本任务"))
            with work.db() as db:
                row=db.execute("SELECT * FROM checkpoints WHERE task=?",(tid,)).fetchone()
                if row:st.caption("上次进度："+row["step"])
            yes=st.checkbox("确认执行或恢复本地安全步骤，不代替人工审核")
            if st.button("开始比对并生成案例",type="primary",disabled=not yes):
                r=work.run(tid,True);st.success(f"已准备审核：新增 {r['created']}，复用 {r['reused']}。")
            if st.button("打开连续审核"):jump("案例审核")
            kind=st.selectbox("人工审核后，选择案例类型",("standard","ai_error"),format_func=lambda x:"标准清理案例" if x=="standard" else "AI 错误案例")
            rows=work.eligibility(tid,kind)
            if not rows: st.caption("还没有候选案例，先执行上方比对。")
            ids=st.multiselect("选择明确纳入范围",tuple(r["case_id"] for r in rows if r["eligible"] and r["dataset"]=="train"))
            confirm=st.checkbox("确认仅纳入所选有效案例")
            if st.button("纳入所选案例",disabled=not(confirm and ids)):
                st.success(f"纳入操作完成 {len(work.admit(tid,kind,ids,True))} 条；请更新学习产物。")
        elif pane=="更新与生成":
            d=work.dashboard()
            prior=next((json.loads(r["details"]) for r in work.timeline() if r["kind"]=="refresh"),{})
            c0=int(st.number_input("新增有效案例提醒阈值",1,100000,50))
            c1=int(st.number_input("新增确认规律提醒阈值",1,100000,10))
            c2=int(st.number_input("重复错误提醒阈值",1,100000,5))
            previous=prior.get("stats",{}).get("active_records",0)
            if d["stats"]["active_records"]-previous>=c0 or d["confirmed"]-prior.get("confirmed",0)>=c1 or any(x["count"]>=c2 for x in d["stats"]["errors"]):
                st.info("达到一项提醒门槛；仅提示，不批准或发布。")
            bases={x["id"]:x for x in d["bases"]}
            baseline=st.selectbox("生成下一版所用基线（可不生成）",(None,*bases),format_func=lambda x:bases[x]["label"] if x else "仅更新索引、规律及统计")
            if st.button("确认更新／生成下一版本"):
                r=work.update(baseline,True);st.success(f"已更新 {r['index']['documents']} 个索引文档；候选 {r['version'] or '未生成'}。")
        elif pane=="逐差异评估":
            trials=work.ev.trials()
            if not trials:st.info("暂无独立评估输出。");return
            t=st.selectbox("试验",tuple(x["id"] for x in trials))
            runs=[r for r in work.ev.rows(t) if r["done"]]
            if not runs:st.info("先导入输出。");return
            r=st.selectbox("盲编号",tuple(x["id"] for x in runs))
            events={x["id"]:x for x in work.diffs(r)}
            item=st.selectbox("差异编号",tuple(events))
            if item is not None:
                st.text(str(events[item]))
                decision=st.selectbox("裁决",("correct","error","acceptable","hearing","uncertain"))
                severe=st.selectbox("严重程度",("none","minor","serious"))
                why=st.text_input("裁决依据")
                replacement=st.text_area("仅可接受替代：人工确认的等价计分文本") if decision=="acceptable" else None
                if st.button("保存单条裁决"):work.adjudicate(r,item,decision,severe,why,replacement);st.success("已保存裁决。")
            st.write(work.adjudicated(r))
        elif pane=="版本推荐与历史":
            st.write(work.timeline())
            tid=st.text_input("已冻结试验 ID")
            version=st.text_input("精确候选版本 ID")
            arm=st.text_input("冻结组",value="B")
            why=st.text_input("最终决定及证据")
            genuine=st.checkbox("我核实真实模型输出、实际条件和独立测试，非模拟")
            confirm=st.checkbox("明确确认本地推荐或退役（不会修改生产）")
            if st.button("审批本机推荐",disabled=not(confirm and genuine)):
                work.recommend(version,tid,arm,True,True,why);st.success("已记录本机推荐。")
            if st.button("回滚至上一仍有效推荐",disabled=not confirm):
                v=work.rollback(True);st.success(v["version"] if v else "已清除推荐；没有激活失效历史。")
            if st.button("退役已使用的测试来源",disabled=not(confirm and tid and why)):
                work.retire_test(tid,why,True);st.success("已退役。用途变更仍需保留未见测试组。")
        else:
            listing=inventory(root)
            st.write(f"备份预览：{len(listing)} 个文件。");st.write(listing[:30])
            if st.button("确认创建并验证完整备份"):
                path=create(root,confirmed=True);st.success(str(path))
            source=st.text_input("已存在的 D 盘备份目录")
            target=st.text_input("尚不存在的 D 盘恢复目录")
            if st.button("校验备份",disabled=not source):st.success(f"验证 {len(check(source))} 个文件。")
            yes=st.checkbox("确认只恢复到新独立目标，不覆盖正式项目")
            if st.button("恢复演练",disabled=not(yes and source and target)):
                st.success(str(restore(source,target,True)))
    except (ImportProblem,AlignmentProblem,sqlite3.Error,OSError,ValueError,RuntimeError,KeyError) as e:st.error(str(e))