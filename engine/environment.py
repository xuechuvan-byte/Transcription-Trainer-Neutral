"""Local, read-only runtime diagnostics for phase 01."""
import json
import sqlite3
import sys
from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPENDENCIES = ("streamlit", "rapidfuzz", "pandas", "jiwer", "PyYAML", "python-docx", "pytest")


def load_config():
    with (ROOT / "config.yaml").open(encoding="utf-8") as stream:
        return yaml.safe_load(stream)


def load_system_snapshot():
    path = ROOT / "reports" / "environment.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def check_fts5():
    """Verify actual MATCH behavior without creating a project database."""
    try:
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
            connection.executemany(
                "INSERT INTO probe(content) VALUES (?)",
                [("clean transcript",), ("original audio",)],
            )
            rows = connection.execute(
                "SELECT content FROM probe WHERE probe MATCH ?", ("transcript",)
            ).fetchall()
    except sqlite3.Error as error:
        return False, str(error)
    if rows != [("clean transcript",)]:
        return False, f"意外的 MATCH 结果：{rows!r}"
    return True, "已验证内存索引的写入和 MATCH 查询"


def runtime_status():
    packages = {}
    for name in DEPENDENCIES:
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    fts_ok, fts_detail = check_fts5()
    directories = {name: (ROOT / path).is_dir() for name, path in load_config()["paths"].items()}
    isolated = Path(sys.prefix).resolve() == (ROOT / ".venv").resolve() and sys.prefix != sys.base_prefix
    return {
        "ready": fts_ok and isolated and all(packages.values()) and all(directories.values()),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "isolated": isolated,
        "sqlite": sqlite3.sqlite_version,
        "fts5": fts_ok,
        "fts_detail": fts_detail,
        "packages": packages,
        "directories": directories,
    }
