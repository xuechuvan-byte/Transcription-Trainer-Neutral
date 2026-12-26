"""Conservative filename parsing and local, non-destructive import helpers."""
from __future__ import annotations

import ctypes
import io
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

from charset_normalizer import from_bytes
from docx import Document

AUDIO = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
         ".flac": "audio/flac", ".ogg": "audio/ogg"}
TEXT = {".txt", ".docx", ".md", ".markdown"}
KINDS = ("audio", "human_corrected", "full_verbatim", "ai_cleaned")
ENCODINGS = ("auto", "utf-8", "utf-8-sig", "gb18030", "cp950", "utf-16", "utf-16-le", "utf-16-be")
AUDIO_MAX = 200 * 1024**2
TEXT_MAX = 16 * 1024**2
DOCX_EXPANDED_MAX = 32 * 1024**2
SOURCE_PATTERN = re.compile(r"(?<![A-Za-z0-9])T[0-9]{1,20}(?![A-Za-z0-9])", re.I)
RANGE_PATTERN = re.compile(r"(?<![\d-])(\d{1,3}-\d{1,2}-\d{1,2})[_\s]+(\d{1,3}-\d{1,2}-\d{1,2})(?![\d-])")
TIME_PATTERN = re.compile(r"(?<!\d)\d{1,3}-\d{1,2}-\d{1,2}(?!\d)")
ROLE_PATTERNS = {
    "human_corrected": r"human[_ -]+corrected|人工校对(?:稿)?",
    "full_verbatim": r"(?:ai[_ -]+)?full[_ -]+verbatim|逐字稿",
    "ai_cleaned": r"ai[_ -]+clean(?:ed|[_ -]+verbatim)|clean[_ -]+verbatim|AI清理稿",
}
DOWNLOAD_COPY = re.compile(r"\s*\(\d+\)\s*$")


class ImportProblem(ValueError):
    """A file or operation requires correction or review."""


@dataclass(frozen=True)
class NameInfo:
    filename: str
    canonical: str
    extension: str
    source_id: str | None
    start: int | None
    end: int | None
    kind: str
    issue: str


def _seconds(stamp):
    hour, minute, second = map(int, stamp.split("-"))
    if minute >= 60 or second >= 60:
        raise ValueError
    return hour * 3600 + minute * 60 + second


def parse_name(name, requested="auto"):
    # Path supplied by a client is metadata, never a destination filename.
    name = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or len(name) > 255 or any(ord(c) < 32 for c in name):
        raise ImportProblem("文件名为空、过长或包含控制字符。")
    ext = Path(name).suffix.lower()
    if ext not in AUDIO and ext not in TEXT:
        raise ImportProblem(f"不支持的文件扩展名：{ext or '无'}")
    stem = name[:-len(ext)]
    while (normalized := DOWNLOAD_COPY.sub("", stem)) != stem:
        stem = normalized
    hits = set(m.group().upper() for m in SOURCE_PATTERN.finditer(stem))
    source_id = next(iter(hits)) if len(hits) == 1 else None
    issue = "文件名包含多个不同 来源编号。" if len(hits) > 1 else ""
    stamps = list(RANGE_PATTERN.finditer(stem))
    start = end = None
    if stamps or TIME_PATTERN.search(stem):
        try:
            if len(stamps) != 1 or len(TIME_PATTERN.findall(stem)) != 2:
                raise ValueError
            start, end = map(_seconds, stamps[0].groups())
            if start >= end:
                raise ValueError
        except ValueError:
            start = end = None
            issue = " ".join(filter(None, [issue, "文件名中的切片时间范围无效或不唯一。"]))
    inferred = [
        kind for kind, pattern in ROLE_PATTERNS.items()
        if re.search(rf"(?<![A-Za-z0-9])(?:{pattern})(?![A-Za-z0-9])", stem, re.I)
    ]
    if requested not in (*KINDS, "auto"):
        raise ImportProblem("未知文件类型。")
    if ext in AUDIO:
        if requested not in ("auto", "audio"):
            raise ImportProblem("音频文件不能按文稿类型导入。")
        kind = "audio"
    elif requested == "audio":
        raise ImportProblem("文稿不能按原始音频导入。")
    elif requested != "auto":
        kind = requested
    elif len(inferred) == 1:
        kind = inferred[0]
    else:
        kind = "unclassified"
    return NameInfo(name, stem.casefold() + ext, ext, source_id, start, end, kind, issue)


def parse_text(data, extension, encoding="auto"):
    if len(data) > TEXT_MAX:
        raise ImportProblem("文稿超过 16 MiB。")
    if extension == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if (len(entries) > 4000
                        or sum(entry.file_size for entry in entries) > DOCX_EXPANDED_MAX):
                    raise ImportProblem("DOCX 解压体积或条目数超过本地限制。")
            doc = Document(io.BytesIO(data))
            items = []
            for block in doc.iter_inner_content():
                if hasattr(block, "paragraph_format"):
                    items.append(block.text)
                else:
                    items.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
            return "\n".join(items), "docx"
        except ImportProblem:
            raise
        except Exception as error:
            raise ImportProblem("无法解析 DOCX；文件可能损坏或不是 DOCX。") from error
    if encoding not in ENCODINGS:
        raise ImportProblem("未知文本编码。")
    if encoding != "auto":
        trial = [encoding]
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        trial = ["utf-16"]
    elif data.startswith(b"\xef\xbb\xbf"):
        trial = ["utf-8-sig"]
    else:
        try:
            return _decoded(data, "utf-8"), "utf-8"
        except ImportProblem:
            pass
        best = from_bytes(data, cp_isolation=["gb18030", "cp950"]).best()
        trial = list(dict.fromkeys(([best.encoding] if best else []) + ["gb18030", "cp950"]))
    for choice in trial:
        try:
            return _decoded(data, choice), choice
        except ImportProblem:
            continue
    raise ImportProblem("无法可靠解码文稿；请在导入时手动指定编码。")


def _decoded(data, encoding):
    try:
        text = data.decode(encoding).removeprefix("\ufeff")
    except UnicodeError as error:
        raise ImportProblem(f"无法按 {encoding} 解码。") from error
    if "\0" in text:
        raise ImportProblem("文稿含空字符；如为 UTF-16 无 BOM，请指定字节序。")
    return text


def guess_language(text):
    han = bool(re.search(r"[\u3400-\u9fff]", text))
    english = bool(re.search(r"\b[A-Za-z]{2,}\b", text))
    return "zh-en" if han and english else "zh" if han else "en" if english else "unknown"


def _is_reparse(path):
    info = path.lstat()
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or path.is_symlink()


def _fixed_local_absolute(path):
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise ImportProblem("请输入本地磁盘上的绝对路径，不支持网络、设备路径或相对路径。")
    if path.drive and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):
        raise ImportProblem("仅支持本地磁盘，不支持映射网络盘。")


def scan_folder(value, project_root, recursive=False, limit=200):
    typed = Path(value.strip().strip('"'))
    _fixed_local_absolute(typed)
    folder = typed.resolve(strict=True)
    _fixed_local_absolute(folder)
    if not folder.is_dir():
        raise ImportProblem("指定路径不是文件夹。")
    protected = tuple((project_root / part).resolve() for part in
                      ("data", "database", ".venv", ".runtime", "logs", "reports"))
    if any(folder.is_relative_to(part) for part in protected):
        raise ImportProblem("不能扫描项目的托管数据、数据库、环境或日志目录。")
    results, visited = [], 0
    stack = [folder]
    while stack:
        current = stack.pop()
        for item in current.iterdir():
            visited += 1
            if visited > 20000:
                raise ImportProblem("扫描目录条目过多；请选择更具体的文件夹。")
            if _is_reparse(item) or any(item.is_relative_to(part) for part in protected):
                continue
            if item.is_dir() and recursive:
                stack.append(item)
            elif item.suffix.lower() in AUDIO.keys() | TEXT and item.is_file():
                results.append(item)
                if len(results) > limit:
                    raise ImportProblem(f"本次扫描超过 {limit} 个文件；请缩小扫描范围。")
    return sorted(results, key=lambda path: str(path).casefold())


def read_source(path):
    limit = AUDIO_MAX if path.suffix.lower() in AUDIO else TEXT_MAX
    if _is_reparse(path) or not path.is_file():
        raise ImportProblem("来源不是普通文件或已变为链接。")
    _fixed_local_absolute(path.resolve(strict=True))
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ImportProblem(f"源文件超过 {limit // 1024**2} MiB。")
    return data
