"""Local version exports and narrowly scoped human-authorized external copy preparation."""
from __future__ import annotations

import difflib
import json
import uuid
from datetime import datetime

from engine.ingest import ImportProblem
from engine.knowledge_export import _emit
from engine.library import now
from engine.prompt_store import reason
from engine.retrieval_export import _files
from engine.retrieval_store import EXT_SCOPE

FORMATS=("txt","md")


def diff_view(view):
    row=view["version"]
    base=view["base"]
    bundle=view["bundle"]
    if base is None:
        return dict(diff="",unchanged=False,delta=0,added=[],held=[])
    diff=""
    if bundle is not None:
        diff="\n".join(difflib.unified_diff(base["text"].splitlines(),bundle["text"].splitlines(),
                          fromfile="原始基线",tofile=f"候选 {row['id']}",n=2,lineterm=""))
    return dict(diff=diff,unchanged=bool(bundle and bundle["text"].startswith(base["text"])),
        delta=row["chars"]-len(base["text"]),added=[b for b in row["plan"] if b["include"]],
        held=[b for b in row["plan"] if not b["include"]])


def _export_path(store,prefix,fmt):
    folder=(store.lib.root/"reports"/"prompt_exports").resolve()
    if folder.drive.upper()!="D:" or not folder.is_relative_to(store.lib.root/"reports"):
        raise ImportProblem("提示词导出只能写入 D 盘项目报告目录。")
    unique=datetime.now().strftime("%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:10]
    return folder,folder/f"{prefix}-{unique}.{fmt}"


def save(store,vid,fmt,manual=None,confirmed=False):
    if fmt not in FORMATS or confirmed is not True:
        raise ImportProblem("请选择 TXT 或 Markdown 并明确确认仅本地保存。")
    failure=None
    output=None
    with store.lib.connect(write=True) as cat,store.ret.index.connect(write=True) as idx,store.connect(True) as pdb:
        view=store._live(cat,idx,pdb,vid,manual)
        if view["bundle"] is None:
            failure=view["reason"]
        else:
            text=view["bundle"]["text"]
            if fmt=="md":
                # Markdown is the exact same source text: no wrapper can change baseline instructions.
                text=view["bundle"]["text"]
            folder,path=_export_path(store,"phase08-candidate",fmt)
            output=_emit(folder,path,text)
            store._event(pdb,"local_export",dict(format=fmt,sha256=output["sha256"]),vid,view["version"]["base_id"])
    if failure:raise ImportProblem(failure)
    return output


def _context(cat,idx,pdb,view):
    q,_,_=view["context"]
    live=view["bundle"]
    sources=_files(cat,q or {"file":None},{"cases":[{"evidence":e} for e in live["cases"]],"rules":live["rules"]})
    missing=[]
    for file,sha in sorted(sources.items()):
        current=cat.execute("SELECT authorization,sha256 FROM files WHERE id=?",(file,)).fetchone()
        external=idx.execute("SELECT enabled FROM disclosure_scope WHERE file_id=? AND sha256=? AND scope=?",
                             (file,sha,EXT_SCOPE)).fetchone()
        if not current or current["authorization"]!="authorized" or current["sha256"]!=sha or not external or not external[0]:
            missing.append(file)
    requires_manual=q is not None and q["file"] is None
    manual_ok=True
    if requires_manual:
        permit=idx.execute("SELECT enabled FROM disclosure_manual WHERE query_digest=? AND scope=?",(q["digest"],EXT_SCOPE)).fetchone()
        manual_ok=bool(permit and permit[0])
    base=view["base"]
    auth=pdb.execute("SELECT enabled FROM prompt_baseline_disclosure WHERE baseline_id=?",(base["id"],)).fetchone()
    base_ok=bool(auth and auth[0])
    return dict(baseline_allowed=base_ok,manual_required=requires_manual,manual_allowed=manual_ok,
                files=sorted(sources),missing_files=missing,ready=base_ok and manual_ok and not missing),sources


def scope(store,vid,manual=None):
    with store.lib.connect(write=True) as cat,store.ret.index.connect(write=True) as idx,store.connect(True) as pdb:
        view=store._live(cat,idx,pdb,vid,manual)
        if view["bundle"] is None:return dict(ready=False,reason=view["reason"],files=[],missing_files=[],blocked=True)
        return _context(cat,idx,pdb,view)[0]


def declare(store,vid,manual=None,*,baseline=False,manual_scope=False,files=(),enabled=True,confirmed=False,why=""):
    if confirmed is not True or type(enabled) is not bool:raise ImportProblem("必须独立明确确认或撤销 外部模型 外部披露权限。")
    why=reason(why,12)
    selected=set(files)
    if any(type(i) is not int for i in selected) or not (baseline or manual_scope or selected):
        raise ImportProblem("请明确选择原版、手输选段或实际证据文件。")
    failure=None
    result=None
    with store.lib.connect(write=True) as cat,store.ret.index.connect(write=True) as idx,store.connect(True) as pdb:
        view=store._live(cat,idx,pdb,vid,manual)
        if view["bundle"] is None:
            failure=view["reason"]
        else:
            status,allowed=_context(cat,idx,pdb,view)
            if not selected.issubset(allowed):raise ImportProblem("只可登记此候选实际引用且仍有效的文件。")
            if manual_scope and not status["manual_required"]:raise ImportProblem("此候选未使用手输原文。")
            stamp=now()
            bid=view["base"]["id"]
            q=view["context"][0]
            if baseline:
                pdb.execute("""INSERT INTO prompt_baseline_disclosure VALUES(?,?,?,?)
                            ON CONFLICT(baseline_id) DO UPDATE SET enabled=excluded.enabled,reason=excluded.reason,at=excluded.at""",
                            (bid,int(enabled),why,stamp))
            for fid in sorted(selected):
                sha=allowed[fid]
                current=cat.execute("SELECT authorization,sha256 FROM files WHERE id=?",(fid,)).fetchone()
                if enabled and (not current or current["authorization"]!="authorized" or current["sha256"]!=sha):
                    raise ImportProblem("普通本机资格未明确允许或文件发生变化，不能登记外部许可。")
                idx.execute("""INSERT INTO disclosure_scope VALUES(?,?,?,?,?,?) ON CONFLICT(file_id,sha256,scope)
                             DO UPDATE SET enabled=excluded.enabled,reason=excluded.reason,updated_at=excluded.updated_at""",
                            (fid,sha,EXT_SCOPE,int(enabled),why,stamp))
                idx.execute("INSERT INTO disclosure_events(created_at,target_type,reference,enabled,reason) VALUES(?,?,?,?,?)",
                            (stamp,"file",f"{fid}:{sha}",int(enabled),why))
            if manual_scope:
                idx.execute("""INSERT INTO disclosure_manual VALUES(?,?,?,?,?) ON CONFLICT(query_digest,scope)
                             DO UPDATE SET enabled=excluded.enabled,reason=excluded.reason,updated_at=excluded.updated_at""",
                            (q["digest"],EXT_SCOPE,int(enabled),why,stamp))
                idx.execute("INSERT INTO disclosure_events(created_at,target_type,reference,enabled,reason) VALUES(?,?,?,?,?)",
                            (stamp,"manual_query",q["digest"],int(enabled),why))
            store._event(pdb,"external_scope",dict(baseline=baseline,files=sorted(selected),manual=manual_scope,enabled=enabled,reason=why),
                         vid,bid)
            result=_context(cat,idx,pdb,view)[0]
    if failure:raise ImportProblem(failure)
    return result


def external(store,vid,manual=None,confirmed=False):
    if confirmed is not True:
        raise ImportProblem("必须由人明确选择准备外部 外部模型 复制，默认不提供。")
    failure=None
    text=None
    with store.lib.connect(write=True) as cat,store.ret.index.connect(write=True) as idx,store.connect(True) as pdb:
        view=store._live(cat,idx,pdb,vid,manual)
        if view["bundle"] is None:
            failure=view["reason"]
        else:
            decision,_=_context(cat,idx,pdb,view)
            if not decision["ready"]:
                failure="基线、任务 Full／手输原文，或案例与规律支持/反向来源缺少明确 外部模型 外部披露授权。"
            else:
                text=view["bundle"]["text"]
                store._event(pdb,"prepare_manual_copy",dict(sha256=view["bundle"]["sha"],external_scope=EXT_SCOPE),vid,view["base"]["id"])
    if failure:raise ImportProblem(failure)
    return text


def save_baseline(store,bid,confirmed=False):
    """Preserve the imported file's original bytes, including BOM and newlines."""
    if confirmed is not True:raise ImportProblem("必须确认在 D 盘保存原版副本。")
    from engine.prompt_store import _atomic_bytes
    with store.connect(True) as pdb:
        base=store._base(pdb,bid)
        folder,path=_export_path(store,"phase08-original","txt")
        folder.mkdir(parents=True,exist_ok=True)
        _atomic_bytes(path,base["original"])
        store._event(pdb,"original_local_export",dict(path=str(path),sha256=base["byte_sha256"]),base=bid)
        return dict(path=str(path),sha256=base["byte_sha256"],bytes=len(base["original"]))
