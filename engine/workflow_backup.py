"""Consistent local snapshots. Restore only into an empty independent target."""
import hashlib,json,os,shutil,sqlite3
from contextlib import ExitStack,closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from engine.ingest import ImportProblem
from engine.migrate_analysis import open_existing,verify,dump_digest

DBS=("catalog.sqlite3","retrieval.sqlite3","prompt_versions.sqlite3","evaluation.sqlite3","workflow.sqlite3")
FILES=("app.py","config.yaml","requirements.txt","README.md","start.bat","install.bat","launcher.py","stop.bat")
TREES=("data","prompts","engine","tests",".streamlit","docs","datasets")
BACKUP=Path("D:/CodexBackups/Transcription Trainer/V1.0")

def sha(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()

def _safe(path):
    return not path.is_symlink() and not (getattr(path.lstat(),"st_file_attributes",0)&1024)

def inventory(root):
    root=Path(root).resolve()
    out=[root/n for n in FILES if (root/n).is_file()]
    out += [root/"database"/n for n in DBS if (root/"database"/n).is_file()]
    for t in TREES:
        folder=root/t
        if not folder.exists():continue
        pending=[folder]
        while pending:
            p=pending.pop()
            if not _safe(p):raise ImportProblem("拒绝备份符号链接或重解析点。")
            if p.is_dir():pending.extend(x for x in p.iterdir() if x.name!="__pycache__")
            elif p.is_file():out.append(p)
    for p in out:
        if not _safe(p) or not p.resolve().is_relative_to(root):raise ImportProblem("备份路径越界。")
    return sorted(p.relative_to(root).as_posix() for p in out)

def create(root,destination=BACKUP,confirmed=False):
    if confirmed is not True:raise ImportProblem("请确认创建本地完整备份。")
    root=Path(root).resolve(); directory=Path(destination).resolve()
    if directory.drive.upper()!="D:" or directory.is_relative_to(root):raise ImportProblem("备份必须放在项目之外的 D 盘。")
    directory.mkdir(parents=True,exist_ok=True)
    target=directory/(datetime.now().strftime("V1.0-%Y%m%d-%H%M%S-")+uuid4().hex[:8])
    target.mkdir()
    manifest={}
    with ExitStack() as stack:
        # Same lock order as operational cross-database transfers.
        for n in DBS:
            p=root/"database"/n
            if p.exists():
                lock=stack.enter_context(closing(open_existing(p)))
                lock.execute("BEGIN IMMEDIATE")
        paths=inventory(root)
        for rel in paths:
            src=root/rel; dst=target/rel
            dst.parent.mkdir(parents=True,exist_ok=True)
            if rel.startswith("database/"):
                with closing(open_existing(src,"ro")) as live,closing(sqlite3.connect(dst)) as clone:
                    live.backup(clone);verify(clone)
                    if dump_digest(live)!=dump_digest(clone):raise ImportProblem("SQLite 快照读回不一致。")
                    version=clone.execute("PRAGMA user_version").fetchone()[0]
            else:
                before=sha(src);shutil.copyfile(src,dst);version=None
                if before!=sha(dst) or before!=sha(src):raise ImportProblem("备份期间文件变化。")
            manifest[rel]=dict(sha256=sha(dst),bytes=dst.stat().st_size,schema=version)
        if paths!=inventory(root):raise ImportProblem("备份期间文件清单变化；不生成完整标记。")
        if any(sha(root/r)!=meta["sha256"] for r,meta in manifest.items() if meta["schema"] is None):
            raise ImportProblem("备份期间原件发生变化。")
    (target/"manifest.json").write_text(json.dumps(dict(format=1,files=manifest),ensure_ascii=False,indent=2),encoding="utf-8")
    check(target)
    return target

def check(target):
    target=Path(target).resolve(strict=True)
    if target.drive.upper()!="D:":raise ImportProblem("仅支持 D 盘备份。")
    raw=json.loads((target/"manifest.json").read_text(encoding="utf-8"))
    if raw["format"]!=1 or "database/catalog.sqlite3" not in raw["files"]:raise ImportProblem("备份清单缺项或格式未知。")
    for rel,m in raw["files"].items():
        p=(target/rel).resolve(strict=True)
        if not p.is_relative_to(target) or p.stat().st_size!=m["bytes"] or sha(p)!=m["sha256"]:
            raise ImportProblem("文件哈希、字节数或路径不匹配。")
        if m["schema"] is not None:
            with closing(open_existing(p,"ro")) as db:
                verify(db)
                if db.execute("PRAGMA user_version").fetchone()[0]!=m["schema"] or rel=="database/catalog.sqlite3" and m["schema"]!=5:
                    raise ImportProblem("数据库版本不匹配。")
    return raw["files"]

def restore(source,target,confirmed=False):
    if confirmed is not True:raise ImportProblem("必须确认恢复到新独立目录。")
    source,target=Path(source).resolve(strict=True),Path(target).resolve()
    if target.drive.upper()!="D:" or target.exists() or target.is_relative_to(source):
        raise ImportProblem("目标必须是 D 盘上不存在的独立目录，不覆盖正式数据。")
    files=check(source);target.mkdir(parents=True)
    for name in files:
        dst=target/name;dst.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source/name,dst)
    shutil.copyfile(source/"manifest.json",target/"manifest.json")
    check(target)
    return target