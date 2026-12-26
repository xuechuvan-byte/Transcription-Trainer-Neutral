import base64,json,sqlite3

import streamlit as st

from engine.eval_store import Evaluation,DEFAULT,DECISIONS
from engine.ingest import ImportProblem
from engine.library import Library

def _select(rows,label):
    ids={r["id"]:r for r in rows}
    return st.selectbox(label,tuple(ids),format_func=lambda key:
                        f"编号 {ids[key]['position']} · 任务 {ids[key]['task']} · 第 {ids[key]['repeat_no']} 次")
def _copy(text):
    code=base64.b64encode(text.encode()).decode()
    st.html('<span id="tt-eval-copy"></span><script>(()=>{const a=document.getElementById("tt-eval-copy");'
            f'const text=new TextDecoder().decode(Uint8Array.from(atob("{code}"),c=>c.charCodeAt(0)));'
            'navigator.clipboard.writeText(text).then(()=>a.textContent="已复制；应用未发送。",'
            '()=>a.textContent="浏览器拒绝剪贴板，请检查浏览器权限。");})();</script>',unsafe_allow_javascript=True)

def render_eval(root,synthetic_allowed=False):
    st.subheader("效果评估")
    st.caption("独立纯文本、固定模型/条件、每次新对话，不联网。合成只验收功能，不代表 外部模型 实际效果。")
    try:
        app=Evaluation(Library(root))
        page=st.radio("评估步骤",("人审样本标注","冻结试验","执行和导入","盲审与计时","配对结果","独立音频记录"),horizontal=True)
        if page=="人审样本标注":
            tasks={r["id"]:r for r in app.ret.list_tasks()}
            t=st.selectbox("测试任务（必须已分配 test）",tuple(tasks),index=None,format_func=lambda i:f"#{i} · {tasks[i]['source_number']}")
            if t is None:return
            with app.lib.connect() as db:
                p=app._proof(db,t)
                for x in p["files"].values():st.text(app._text(x))
            st.caption('按 Full 的 Unicode 字符坐标有序填写。未标为删除／替换／排除的范围默认为人审保留。示例 [{"start":0,"end":3,"action":"delete","reason":"无语义停顿"}]。')
            raw=st.text_area("评分标注 JSON",value="[]")
            ok=st.checkbox("确认整份稿件已人工复核，且排除范围全部标记")
            if st.button("保存人工标注",disabled=not ok):
                app.setup(t,json.loads(raw),True);st.success("人工标注已保存。")
        elif page=="冻结试验":
            bases={x["id"]:x for x in app.prompts.baselines()}
            if not bases:st.info("未导入经确认的完整 原始基线；不能开展真实评估。");return
            versions={x["id"]:x for x in app.prompts.list_versions() if x["mode"]=="global"}
            if not versions:st.info("请先生成同基线全局候选。");return
            base=st.selectbox("基线",tuple(bases),format_func=lambda k:bases[k]["label"])
            other=st.selectbox("B 全局版本",tuple(versions))
            custom=st.text_input("自定义组映射 JSON（可选）",value="{}")
            tasks=st.multiselect("人审测试任务",tuple(r["task"] for r in app.samples()))
            model=st.text_input("模型名称及版本（无法确认写未知）")
            conditions=st.text_area("一致的推理设置和运行条件（无法确认写未知）")
            repeat=int(st.number_input("复测次数",1,5,1));seed=int(st.number_input("随机种子",0,999999,21))
            with st.expander("动态设置和验收门槛"):
                k=int(st.number_input("动态案例上限",0,60,20))
                th={key:st.number_input(key,value=value,min_value=0 if type(value) is int else 0.0) for key,value in DEFAULT.items()}
            synthetic=st.checkbox("仅隔离合成测试") if synthetic_allowed else False
            confirmed=st.checkbox("明确确认全部门槛、同一条件与冻结清单")
            if st.button("冻结 A/B/C 试验",disabled=not(confirmed and tasks and model and conditions)):
                tid=app.freeze(tasks,base,other,model=model,conditions=conditions,thresholds=th,repeats=repeat,seed=seed,
                    custom=json.loads(custom),dynamic={"case_limit":k},confirmed=True,simulated=synthetic)
                st.success("已冻结试验 "+tid)
        elif page=="独立音频记录":
            st.info("端到端音频仅记录独立说明，不与纯文本分母合并；未实现音频自动评分。")
            n=st.text_area("音频试验条件、人工用时或外部结果说明（本机）")
            if st.button("保存独立音频说明",disabled=not n.strip()):
                from engine.library import now
                import uuid
                with app.connect(True) as db:db.execute("INSERT INTO audio_sessions VALUES(?,?,?)",(uuid.uuid4().hex,n,now()))
                st.success("已记录，不计入纯文本。")
        else:
            trials=app.trials()
            if not trials:st.info("暂无冻结试验。正式成绩尚未验证。");return
            trial=st.selectbox("冻结试验",tuple(r["id"] for r in trials))
            if page=="执行和导入":
                run=_select(app.rows(trial),"运行顺序（随机盲编号）")
                if st.button("检验输入身份（不显示正文）"):
                    v=app.packet(run);st.write({k:v[k] for k in ("run_id","input_sha256","model","conditions","note")})
                confirm=st.checkbox("确认独立新对话并具备明确外部范围许可")
                if st.button("重审许可并复制测试输入",disabled=not confirm):
                    v=app.packet(run,external=True,confirmed=True);_copy(v["text"])
                data=st.text_area("导入输出 JSON：run_id、input_sha256、output、可选 external_seconds")
                if st.button("导入并评分",disabled=not data):
                    obj=json.loads(data)
                    if not isinstance(obj,dict) or set(obj)-{"run_id","input_sha256","output","external_seconds"} or obj.get("run_id")!=run:
                        raise ImportProblem("导入编号不匹配或字段不合法。")
                    app.put(run,obj.get("input_sha256"),obj.get("output"),obj.get("external_seconds"))
                    st.success("已绑定输入哈希并保存评分。")
            elif page=="盲审与计时":
                rows=[x for x in app.rows(trial) if x["done"]]
                if not rows:st.info("没有已导入输出。");return
                run=_select(rows,"选择盲审编号")
                view=app.blind(run)
                for col,label,field in zip(st.columns(3),("Full","人工标准","待评清稿"),("full","gold","output")):
                    col.caption(label);col.text(view[field])
                st.write(view["score"])
                labels=dict(zip(DECISIONS,("正确操作","清理错误","听辨错误排除","两种输出均可接受","无法确认")))
                decision=st.selectbox("人工结论",DECISIONS,format_func=labels.__getitem__)
                severe=st.checkbox("已确认属于严重保真错误")
                reason=st.text_input("复核理由")
                if st.button("保存盲审",disabled=not reason.strip()):
                    app.review(run,decision,reason,severe);st.success("盲审已保存。")
                for col,action,title in zip(st.columns(4),("start","pause","resume","end"),("开始计时","暂停计时","恢复计时","结束计时")):
                    if col.button(title):st.success(f"计时已记录：{app.timer(run,action):.2f} 秒。")
            else:
                unit=st.selectbox("评分单位",("word","char"))
                result=app.aggregate(trial,unit)
                st.write(result);st.caption("null 为不适用。机械分数不裁决可接受的替代答案；不同录音按来源宏平均。")
                st.dataframe(app.durations(trial),hide_index=True)
                confirm=st.checkbox("仅保存本地统计，不含稿件")
                if st.button("导出评估统计",disabled=not confirm):st.success(app.report(trial,unit,True)["path"])
                if st.button("标记该测试集已用于调参"):
                    app.exposed(trial);st.warning("不得再当作未见最终测试集。")
    except (ImportProblem,ValueError,KeyError,OSError,sqlite3.Error,RuntimeError) as e:st.error(str(e))