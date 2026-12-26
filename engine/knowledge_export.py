"""Verified local exports; the only bulk learning text feed is explicitly train-only."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import tempfile
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from engine.ingest import ImportProblem
from engine.knowledge_store import ISSUES, dumps
from engine.migrate_analysis import archive_verified

MODES={
    "training":"经重新审计的训练集 JSONL", "statistics":"案例统计 CSV（无文本）",
    "readable":"训练集人工阅读 Markdown", "manifest":"数据集分配清单 CSV（无文本）",
    "audit":"质量审计 Markdown（无文本）",
}


def _csv(rows,keys):
    out=io.StringIO(newline="")
    writer=csv.DictWriter(out,fieldnames=keys)
    writer.writeheader()
    for r in rows:writer.writerow({k:r[k] for k in keys})
    return "\ufeff"+out.getvalue()


def _block(text):
    # Indentation is inert Markdown; user content cannot terminate a fenced code block.
    return "\n".join("    "+line for line in (text or "∅").splitlines())


def _emit(folder,path,text):
    if folder.drive.upper()!="D:" or not path.is_relative_to(folder):
        raise ImportProblem("只能写入 D 盘项目指定导出位置。")
    folder.mkdir(parents=True,exist_ok=True)
    data=text.encode("utf-8")
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as stream:
            tmp=Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp,path)  # Atomic publication without replacing an existing export.
    finally:
        if tmp is not None:tmp.unlink(missing_ok=True)
    read=path.read_bytes()
    if read!=data:
        raise ImportProblem("导出已写入，但读回校验不一致。")
    return dict(path=str(path),bytes=len(data),sha256=hashlib.sha256(read).hexdigest())


def export(kb,mode,*,kind=None,confirmed=False):
    if mode not in MODES or kind not in (None,"standard","ai_error"):
        raise ImportProblem("导出类型无效。")
    if confirmed is not True:
        raise ImportProblem("请明确确认本地导出。")
    folder=(kb.library.root/"reports"/"knowledge_exports").resolve()
    if not folder.is_relative_to(kb.library.root/"reports") or folder.drive.upper()!="D:":
        raise ImportProblem("导出目录不在 D 盘项目报告目录。")
    with kb.library.connect(write=True) as db:
        rows,corpus,groups=kb._audit(db)
        picked=[r for r in rows if kind is None or r["kind"]==kind]
        active=[r for r in picked if r["status"]=="active"]
        train=kb.training_rows(rows,groups,kind)
        if mode in ("training","readable") and not train:
            raise ImportProblem("没有通过实时审计的训练案例；未生成空学习导出。")
        if mode=="training":
            body="".join(dumps(kb.payload(r,corpus[r["case_id"]]))+"\n" for r in train)
            count,ext=len(train),"jsonl"
        elif mode=="readable":
            content=["# 正式训练集案例", "已验证授权和质量；不含验证、测试或待审核样本。"]
            for r in train:
                item=kb.payload(r,corpus[r["case_id"]])
                content += [f"## {item['id']} · {item['kind']} · 版本 {item['revision']}",
                            "原文","",_block(item["raw_text"]),"","正确结果","",_block(item["clean_text"])]
                if item["ai_text"] is not None:content += ["","AI 结果","",_block(item["ai_text"])]
                content += ["","审核原因","",_block(item["reason"]),""]
            body="\n".join(content)+"\n"
            count,ext=len(train),"md"
        elif mode=="statistics":
            breakdown=Counter((r["dataset"],r["status"],r["kind"],r["category"] or "") for r in picked)
            vals=[dict(dataset=a,status=b,kind_mask=c,category=d,count=n) for (a,b,c,d),n in sorted(breakdown.items())]
            body=_csv(vals,("dataset","status","kind_mask","category","count")); count,ext=len(vals),"csv"
        elif mode=="manifest":
            vals=[{k:r[k] for k in ("entry_id","revision","origin_id","dataset","kind")} for r in active]
            for row in vals:row["component_id"]=groups.root(row["origin_id"])
            body=_csv(vals,("entry_id","revision","origin_id","component_id","dataset","kind"));count,ext=len(vals),"csv"
        else:
            lines=["# Clean 知识库质量审计（仅元数据）",
                   f"正式记录：{len(picked)}；通过：{len(active)}；训练可导出：{len(train)}。",
                   "审核草稿不在正式库；无源文本或片段。",""]
            issue_counts=Counter(i for row in picked for i in row["issues"])
            lines.extend(f"- {ISSUES[i]}：{n}" for i,n in sorted(issue_counts.items()))
            for row in picked:
                issues="；".join(ISSUES[i] for i in row["issues"]) or "通过"
                lines.append(f"- `{row['entry_id']}` 版本 {row['revision']} · {row['dataset']} · {row['status']} · {issues}")
            body="\n".join(lines)+"\n"
            count,ext=len(picked),"md"
        stem=datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:10]
        saved=_emit(folder,folder/f"phase05-{mode}-{stem}.{ext}",body)
        kb.event(db,None,"local_export",{"mode":mode,"kind":kind,"rows":count,"sha256":saved["sha256"]})
        return dict(**saved,rows=count,mode=mode)


def backup(kb):
    # The independent migration/restore CLI is used when a chosen recovery path is needed.
    folder=Path("D:/CodexBackups/Transcription Trainer/knowledge")
    folder.mkdir(parents=True,exist_ok=True)
    dest=folder/(datetime.now().strftime("v4-%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:10]+".sqlite3")
    return archive_verified(kb.library.db,dest)
