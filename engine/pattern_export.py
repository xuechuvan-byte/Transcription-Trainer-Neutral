"""D-drive reports from an audited training-only snapshot; not deployable prompts."""
import csv
import io
import uuid
from datetime import datetime

from engine.ingest import ImportProblem
from engine.knowledge_export import _emit
from engine.knowledge_store import dumps
from engine.pattern_analysis import Analytics

FORMATS={"jsonl":"JSONL（结构化候选与统计）","csv":"CSV（统计及候选摘要）","md":"Markdown（人工阅读报告）"}


def _excel(value):
    if isinstance(value,str) and value.lstrip(" \t\r\n").startswith(("=","+","-","@")):
        return "'"+value
    return value


def save(store,fmt,confirmed=False):
    if fmt not in FORMATS or confirmed is not True:raise ImportProblem("请选择格式并明确确认本地保存。")
    folder=(store.lib.root/"reports"/"pattern_exports").resolve()
    if not folder.is_relative_to(store.lib.root/"reports") or folder.drive.upper()!="D:":
        raise ImportProblem("本地导出只能存入 D 盘项目报告目录。")
    with store.lib.connect(write=True) as db:
        snap=Analytics(store.kb,db)
        rules=store._refresh(db,snap)
        summary=snap.stats(); comparisons=snap.contrasts(); repeats=snap.repeated_errors()
        safe_rules=[r for r in rules if r["health"] in ("eligible","observation") and r["human_state"]!="rejected"]
        hidden=len(rules)-len(safe_rules)
        if fmt=="jsonl":
            objects=[dict(record="overview",**summary,withheld_rules=hidden,no_performance_rate=True)]
            objects.extend(dict(record="error_rank",**item) for item in summary["errors"])
            objects.extend(dict(record="contrast",**row) for row in comparisons)
            objects.extend(dict(record="repeat_across_tasks",**r) for r in repeats)
            objects.extend(dict(record="research_candidate",rule_id=r["id"],revision=r["revision"],
                   scope={k:r[k] for k in ("phrase","language","feature","action")},health=r["health"],
                   human_state=r["human_state"],thresholds=r["thresholds"],metrics=r["numbers"],wording=r["wording"],
                   evidence={side:[x["entry_id"] for x in r["live"][side]] for side in ("support","counter")},
                   production_ready=False) for r in safe_rules)
            body="".join(dumps(obj)+"\n" for obj in objects)
            count=len(objects)
        elif fmt=="csv":
            buf=io.StringIO(newline="")
            writer=csv.writer(buf)
            writer.writerow(("section","track","dimension","value","events","origins","tasks","recorded_error_share","state"))
            rows=[]
            for kind,track in summary["tracks"].items():
                rows.append(("coverage",kind,"active_records","",track["records"],track["independent_origins"],"","",""))
                rows.append(("coverage",kind,"distinct_events","",track["events"],track["independent_origins"],"","",""))
                for dimension,series in track.items():
                    if isinstance(series,list):
                        rows.extend(("distribution",kind,dimension,r["value"],r["count"],r["independent_origins"],r["tasks"],"","") for r in series)
            rows.extend(("error_rank","ai_error","recorded_error_share",r["key"],r["count"],r["independent_origins"],r["tasks"],r["share"],"")
                        for r in summary["errors"])
            for row in comparisons:
                for action in ("delete","keep","normalize","mixed"):
                    rows.append(("contrast","cross_track_dedup",action,row["phrase"],row[action],row["origins"],"","",
                                 "same_context_conflict" if row["same_context_conflict"] else ""))
            rows.extend(("repeat_across_tasks","ai_error",r["error"],r["phrase"],r["events"],r["independent_origins"],r["tasks"],"","")
                        for r in repeats)
            rows.extend(("research_candidate","cross_track_dedup",r["action"],r["phrase"],r["numbers"]["support_events"],r["numbers"]["origins"],"","","candidate_"+r["health"])
                        for r in safe_rules)
            for row in rows:writer.writerow([_excel(x) for x in row])
            body="\ufeff"+buf.getvalue();count=len(rows)
        else:
            lines=["# 清理规律分析（当前有效训练证据）","",
                   "仅报告已收录 AI 错误，不计算真实准确率、误删率或漏删率。规则是研究候选，不会写入生产提示词。",
                   f"训练库记录 {summary['active_records']}；跨库去重事件 {summary['distinct_events']}；"
                   f"独立来源 {summary['independent_origins']}；未导出候选 {hidden}。","",
                   f"标准库证据事件：{summary['tracks']['standard']['events']}；三稿 AI 错误事件：{summary['ai_denominator']}。"]
            if not summary["active_records"]:lines.extend(["","暂无有效训练案例；没有生成虚构指标。"])
            for row in summary["errors"]:
                lines.append(f"- AI 错误 `{row['key']}`：{row['count']}（已记录错误类别占比 {row['share']:.1%}）")
            lines += ["","## 删除与保留对照"]
            for c in comparisons:
                lines.append(f"- {c['phrase']} [{c['language']}]：删除 {c['delete']}，保留 {c['keep']}，"
                             f"替换 {c['normalize']}，独立来源 {c['origins']}，同上下文冲突：{c['same_context_conflict']}。")
            lines += ["","## 研究候选（不部署）"]
            for r in safe_rules:
                lines += [f"- {r['phrase']} · {r['action']} · v{r['revision']} · {r['health']} · {r['human_state']}",
                          "    适用："+r["wording"]["when"].replace("\n"," "),
                          "    禁止："+r["wording"]["avoid"].replace("\n"," ")]
            body="\n".join(lines)+"\n";count=len(lines)
        name=datetime.now().strftime("phase06-%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:10]+"."+fmt
        emitted=_emit(folder,folder/name,body)
        store._event(db,None,"report_export",dict(format=fmt,rows=count,sha256=emitted["sha256"],valid_training=summary["active_records"]))
        return dict(**emitted,rows=count,training=summary["active_records"],withheld_rules=hidden)


def save_packet(store,packet,confirmed=False):
    """Local copy of the representative package; authorization is rechecked at save time."""
    if confirmed is not True:
        raise ImportProblem("未明确确认本地保存已授权的代表案例。")
    folder=(store.lib.root/"reports"/"pattern_exports").resolve()
    if not folder.is_relative_to(store.lib.root/"reports") or folder.drive.upper()!="D:":
        raise ImportProblem("代表性证据包只能保存到 D 盘项目报告目录。")
    with store.lib.connect(write=True) as db:
        snapshot=Analytics(store.kb,db)
        store._refresh(db,snapshot)
        body=store._packet_text(db,snapshot,packet)
        name=datetime.now().strftime("phase06-gpt-%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:10]+".txt"
        proof=_emit(folder,folder/name,body)
        store._event(db,None,"packet_saved_locally",dict(packet_id=packet,sha256=proof["sha256"]))
        return proof
