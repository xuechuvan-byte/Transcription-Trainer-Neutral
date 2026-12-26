"""Current local evidence packages; separate and explicit 外部模型 disclosure rights."""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from engine.ingest import ImportProblem
from engine.knowledge_export import _emit
from engine.knowledge_store import dumps
from engine.library import now
from engine.retrieval_store import EXT_SCOPE

FORMATS=("jsonl","json","md","txt")


def _files(db,q,result):
    ids={}
    if q["file"] is not None:
        ids[q["file"]["id"]]=q["file"]["sha256"]
    for item in result["cases"]:
        for row in item["evidence"]["files"]:
            ids[row["file_id"]]=row["sha256"]
    for rule in result["rules"]:
        for entry in rule["evidence_ids"]:
            current=db.execute("""SELECT e.case_id,r.sources_json FROM kb_entries e JOIN kb_revisions r
                                  ON r.id=e.head_revision_id AND r.entry_id=e.id WHERE e.id=?""",(entry,)).fetchone()
            if current is None:raise ImportProblem("规则所引正式案例已被移除。")
            for row in json.loads(current["sources_json"]):
                ids[row["file_id"]]=row["sha256"]
            for row in db.execute("SELECT file_id,sha256 FROM case_sources WHERE case_id=?",(current["case_id"],)):
                ids[row["file_id"]]=row["sha256"]
    return ids


def _need(db,ix,q,result):
    targets=_files(db,q,result)
    missing=[]
    for file,sha in sorted(targets.items()):
        current=db.execute("SELECT sha256,authorization FROM files WHERE id=?",(file,)).fetchone()
        declared=ix.execute("SELECT enabled FROM disclosure_scope WHERE file_id=? AND sha256=? AND scope=?",
                            (file,sha,EXT_SCOPE)).fetchone()
        if not current or current["sha256"]!=sha or current["authorization"]!="authorized" or not declared or not declared[0]:
            missing.append(file)
    manual=q["file"] is None
    allowed=True
    if manual:
        row=ix.execute("SELECT enabled FROM disclosure_manual WHERE query_digest=? AND scope=?",(q["digest"],EXT_SCOPE)).fetchone()
        allowed=bool(row and row[0])
    return dict(files=sorted(targets),missing_files=missing,manual_missing=not allowed,ready=(not missing and allowed))


def scope_status(service,ident,manual=None,omitted=()):
    with service.lib.connect(write=True) as db,service.index.connect(write=True) as ix:
        q,result=service._reopen(db,ix,ident,manual,omitted)
        return _need(db,ix,q,result)


def declare(service,ident,manual=None,omitted=(),*,file_ids=(),manual_query=False,confirmed=False,grant=True,reason=""):
    if confirmed is not True or type(grant) is not bool or not isinstance(reason,str) or not 12<=len(reason.strip())<=1600:
        raise ImportProblem("必须明确确认外部范围并记录 12–1600 字符的授权依据；本机授权不自动等于外部授权。")
    choices=set(file_ids)
    if any(type(i) is not int for i in choices) or (not choices and manual_query is not True):
        raise ImportProblem("请明确选择本次包实际涉及的文件，或明确选择当前手输原文。")
    with service.lib.connect(write=True) as db,service.index.connect(write=True) as ix:
        q,result=service._reopen(db,ix,ident,manual,omitted)
        files=_files(db,q,result)
        if not choices<=set(files):raise ImportProblem("只能登记当前仍有效参考包实际涉及的具体文件。")
        if manual_query and q["file"] is not None:raise ImportProblem("导入的 Full 必须通过文件范围授权。")
        for fid in sorted(choices):
            sha=files[fid]
            current=db.execute("SELECT sha256,authorization FROM files WHERE id=?",(fid,)).fetchone()
            if grant and (not current or current["authorization"]!="authorized" or current["sha256"]!=sha):
                raise ImportProblem("普通本地使用授权尚未确认，不能登记该文件的外部范围。")
            ix.execute("""INSERT INTO disclosure_scope VALUES(?,?,?,?,?,?)
                         ON CONFLICT(file_id,sha256,scope) DO UPDATE SET
                         enabled=excluded.enabled,reason=excluded.reason,updated_at=excluded.updated_at""",
                       (fid,sha,EXT_SCOPE,int(grant),reason.strip(),now()))
            ix.execute("""INSERT INTO disclosure_events(created_at,target_type,reference,enabled,reason)
                          VALUES(?,?,?,?,?)""",(now(),"file",f"{fid}:{sha}",int(grant),reason.strip()))
        if manual_query:
            ix.execute("""INSERT INTO disclosure_manual VALUES(?,?,?,?,?)
                         ON CONFLICT(query_digest,scope) DO UPDATE SET enabled=excluded.enabled,
                         reason=excluded.reason,updated_at=excluded.updated_at""",
                       (q["digest"],EXT_SCOPE,int(grant),reason.strip(),now()))
            ix.execute("""INSERT INTO disclosure_events(created_at,target_type,reference,enabled,reason)
                          VALUES(?,?,?,?,?)""",(now(),"manual_query",q["digest"],int(grant),reason.strip()))
        return _need(db,ix,q,result)


def external(service,ident,manual=None,omitted=(),confirmed=False):
    if confirmed is not True:
        raise ImportProblem("默认不生成外部披露资料，须另有范围授权且人工明确执行。")
    with service.lib.connect(write=True) as db,service.index.connect(write=True) as ix:
        q,result=service._reopen(db,ix,ident,manual,omitted)
        missing=_need(db,ix,q,result)
        if not missing["ready"]:
            raise ImportProblem("没有完整的明确外部范围授权，不能准备供 外部模型 使用的参考资料。")
        return json.dumps(dict(result,用途="仅为人工选择复制的授权参考资料，不是生产提示词；应用不发送。"),
                          ensure_ascii=False,indent=2)


def _block(text):
    return "\n".join("    "+line for line in (text or "∅").splitlines())


def _encode(result,fmt):
    if fmt=="json":return json.dumps(result,ensure_ascii=False,indent=2)+"\n"
    if fmt=="jsonl":
        head={k:v for k,v in result.items() if k not in ("cases","rules")}
        rows=[dict(record="query",**head)]
        rows.extend(dict(record="case",**x) for x in result["cases"])
        rows.extend(dict(record="confirmed_rule",**r) for r in result["rules"])
        return "\n".join(dumps(x) for x in rows)+"\n"
    lines=["# 本地 Clean 参考资料（非生产提示词）",f"任务：{result['task_id']}；查询字符范围：{result['query_span']}",
           result["ranking_notice"],"",_block(result["query_text"]),""]
    lines.extend("- "+n for n in result["notices"])
    for o in result["objects"]:
        lines.append(f"- 对象 {o['id']}：{o['term']} · {o['cue']} · {o['feature']} · [{o['start']}, {o['end']})")
    for item in result["cases"]:
        e=item["evidence"]
        lines.extend(["",f"## {e['id']} · {e['kind']} · {e['action']} · 版本 {e['revision']} · {item['score']:.3f}",
                      f"任务 #{e['task_id']}；确认来源组 {e['recording_origin_id']}；审核 #{e['review_id']}；规则 {e['rule_version']}",
                      "原话及上下文","",_block(e["contexts"]["source"]["before"]+" ⟦ "+(e["raw_text"] or "∅")+" ⟧ "+e["contexts"]["source"]["after"]),
                      "人工正确稿及上下文","",_block(e["contexts"]["target"]["before"]+" ⟦ "+(e["clean_text"] or "∅")+" ⟧ "+e["contexts"]["target"]["after"]),
                      "人工理由","",_block(e["reason"]),"排序权重贡献及 SHA-256","",_block(dumps(item["contributions"])+ "\n"+dumps(e["files"]))])
        if e["ai_text"] is not None:
            lines.extend(["AI 清理稿（历史错误证据）","",_block(e["ai_text"])])
    for rule in result["rules"]:
        lines+=["",f"## 人工确认规律 {rule['id']} v{rule['version']}",_block(dumps(rule["conditions"]))]
    return "\n".join(lines)+"\n"


def save(service,ident,fmt,manual=None,omitted=(),confirmed=False):
    if fmt not in FORMATS or confirmed is not True:
        raise ImportProblem("请选择格式并明确确认本地保存。")
    folder=(service.lib.root/"reports"/"retrieval_exports").resolve()
    if not folder.is_relative_to(service.lib.root/"reports") or folder.drive.upper()!="D:":
        raise ImportProblem("本地参考资料只写 D 盘项目报告目录。")
    with service.lib.connect(write=True) as db,service.index.connect(write=True) as ix:
        _,result=service._reopen(db,ix,ident,manual,omitted)
        name=datetime.now().strftime("phase07-%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:10]+"."+fmt
        proof=_emit(folder,folder/name,_encode(result,fmt))
        return dict(**proof,cases=len(result["cases"]),rules=len(result["rules"]),format=fmt,history_id=ident)
