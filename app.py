import os
import re

import streamlit as st

from engine.catalog_ui import render_catalog
from engine.analysis_ui import prompt_panel, render_analysis
from engine.review_ui import render_review
from engine.knowledge_ui import render_knowledge
from engine.pattern_ui import render_patterns
from engine.retrieval_ui import render_retrieval
from engine.prompt_ui import render_prompt
from engine.eval_ui import render_eval
from engine.workflow_ui import render_workflow

from engine.environment import ROOT, load_system_snapshot, runtime_status

st.set_page_config(page_title="Transcription Trainer V1.0", layout="wide")
from engine.home_ui import home, nav, simple_home
from engine.summary_ui import render_summary
st.html("""<style>
.block-container {max-width:1130px;padding-top:2.5rem;padding-bottom:4rem}
[data-testid=stSidebar] .stButton button {justify-content:flex-start;border-radius:10px;min-height:38px}
[data-testid=stSidebar] [data-testid=stVerticalBlock]{gap:.4rem}
[data-testid=stMetric]{background:#fff;border-radius:14px;padding:16px 20px}
[data-testid=stMetricValue]{color:#116863;font-weight:650}
[data-testid=stVerticalBlockBorderWrapper]{border-radius:15px}
h2,h3{letter-spacing:-.02em}div.stButton>button{border-radius:9px}
[data-testid=stHeader]{background:transparent}
@media(max-width:650px){.block-container{padding-top:3rem}}
</style>""")
status = runtime_status()
catalog_root = ROOT
sandbox = os.environ.get("GTCT_SANDBOX", "")
if sandbox:
    candidate = (ROOT / ".runtime" / "sandboxes" / sandbox).resolve()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,60}", sandbox) or not candidate.is_relative_to(ROOT / ".runtime"):
        st.error("无效的测试沙箱名称。")
        st.stop()
    catalog_root = candidate
    st.warning("独立验收沙箱：不读写正式暂存库。")

area=nav()
if area == "首页":
    from engine.triple_ui import ImportProblem,AlignmentProblem,sqlite3
    try:simple_home(catalog_root)
    except (ImportProblem,AlignmentProblem,sqlite3.Error,OSError) as exc:st.error(str(exc))
elif area=="项目文件":
    home(catalog_root,folder=area=="项目文件")
elif area == "三稿清理分析":
    from engine.triple_ui import render_triple,ImportProblem,AlignmentProblem,sqlite3
    try:render_triple(catalog_root)
    except (ImportProblem,AlignmentProblem,sqlite3.Error,OSError) as exc:st.error(str(exc))
elif area == "两稿差异摘要":
    render_summary(catalog_root)
elif area in ("持续学习工作台","新建/批量导入","安全流水线","更新与生成","逐差异评估","版本推荐与历史","备份恢复"):
    if area=="新建/批量导入":st.button("从项目文件夹导入已有录音和最终稿",on_click=lambda:st.session_state.update(workspace_area="项目文件"))
    render_workflow(catalog_root,"概览" if area=="持续学习工作台" else area)
elif area=="数据管理":
    render_catalog(catalog_root)
elif area == "文本差异分析":
    render_analysis(catalog_root)
elif area == "案例审核":
    render_review(catalog_root)
elif area == "Clean 知识库":
    render_knowledge(catalog_root)
elif area == "清理规律分析":
    render_patterns(catalog_root)
elif area == "动态案例检索":
    render_retrieval(catalog_root)
elif area == "提示词优化":
    render_prompt(catalog_root,synthetic_allowed=bool(sandbox))
elif area == "版本管理":
    render_prompt(catalog_root,view="versions")
elif area == "效果评估":
    render_eval(catalog_root,synthetic_allowed=bool(sandbox))
else:
    prompt_panel(ROOT)

with st.sidebar.expander("系统状态与项目路径"):
    st.title("Transcription Trainer V1.0")
    if status["ready"]:st.success("基础环境就绪")
    else:st.error("基础环境检查未全部通过。")
    st.text(f"项目路径：{ROOT}")
    st.divider()
    st.subheader("实时运行环境")
    st.text(f"Python {status['python']} · {status['executable']}")
    st.write(f"项目虚拟环境：{'正常' if status['isolated'] else '未使用项目虚拟环境'}")
    st.write(f"SQLite {status['sqlite']} · FTS5：{'通过' if status['fts5'] else '失败'}")
    st.caption(status["fts_detail"])
    for name, installed in status["packages"].items():
        st.text(f"{name}：{installed or '未安装'}")
    missing = [name for name, exists in status["directories"].items() if not exists]
    st.text("数据与工作目录：" + ("缺少 " + "、".join(missing) if missing else "齐全"))

    st.subheader("系统环境检测快照")
    try:
        system = load_system_snapshot()
    except (OSError, ValueError):
        st.warning("无法读取环境检测快照。")
        system = None
    if system:
        st.caption(f"采集时间：{system['collected_at']}。磁盘空间是当时的数值。")
        windows = system["windows"]
        st.text(f"系统：{windows['name']} {windows['release']}（{windows['build']}）")
        for cpu in system["cpu"]:
            st.text(f"CPU：{cpu['name']} · {cpu['cores']} 核 / {cpu['threads']} 线程")
        st.text(f"内存：{system['ram_gib']:.2f} GiB")
        for gpu in system["gpu"]:
            st.text(f"GPU：{gpu['name']} · 驱动 {gpu['driver']}")
        for disk in system["disks"]:
            st.text(f"磁盘 {disk['drive']}：可用 {disk['free_gib']:.2f} / {disk['total_gib']:.2f} GiB")
        st.text(f"Git：{system['git']['version']}")
        st.text(f"FFmpeg：{system['ffmpeg']['version'] or '未在已检查路径发现（本阶段不需要）'}")
    else:
        st.info("当前没有系统检测快照；上方实时检查仍可使用。")
    st.caption("全部在本机运行。不调用 API、不做音频强制对齐或模型训练；学习文本导出仅包含仍有效的训练集案例。")
