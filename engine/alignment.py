"""Lossless local transcript alignment. All labels are review candidates."""
from __future__ import annotations

import bisect
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from rapidfuzz import fuzz
from rapidfuzz.distance import LCSseq

VERSION = "tt-align-1.0.1"
MAX_CHARS = 240_000  # per decoded transcript
MAX_TOKENS = 90_000  # per transcript, including formatting
MAX_WINDOW_CELLS = 180_000_000
MAX_TOTAL_CELLS = 540_000_000
CONTEXT = 72
MODES = {
    "full_human": ("full_verbatim", "human_corrected", "AI Full Verbatim → 人工 Clean Verbatim"),
    "ai_human": ("ai_cleaned", "human_corrected", "AI Clean Verbatim → 人工 Clean Verbatim"),
    "full_ai": ("full_verbatim", "ai_cleaned", "AI Full Verbatim → AI Clean Verbatim"),
}
CANDIDATES = {
    "filler": "填充词 / 语气词", "habit": "口头禅", "repetition": "重复词",
    "emphasis": "可能是强调性重复", "stutter": "结巴", "turn_start": "起句变化",
    "self_repair": "自我修正", "yeah_yes": "Yeah / Yes 转换", "content_loss": "可能删除了有效内容",
    "mishearing": "疑似听辨差异", "rewriting": "疑似擅自改写", "format": "格式变化",
    "under_cleaning": "可能漏清理", "unknown": "无法确定",
}
KINDS = {
    "delete": "删除", "insert": "插入", "replace": "替换", "retain": "保留",
    "repetition": "重复词变化", "punctuation": "标点变化", "case": "大小写变化",
    "speaker": "说话人标签变化", "paragraph": "段落格式变化", "space": "空格变化",
    "markdown": "Markdown 变化", "timestamp": "稿件时间戳变化",
}
LEX = {"word", "han"}
# Speaker names not matching this conventional list remain body text, deliberately.
SPEAKER = re.compile(
    r"(?i)(?:\*{1,2})?(?:\[(?:speaker[ _-]*[\w-]{1,18}|说话人\s*[\w-]{1,12})\]"
    r"|(?:speaker[ _-]*[\w-]{1,18}|说话人\s*[\w-]{1,12}|s\d{1,3}|采访者|受访者|记者|主持人|interviewer|interviewee|narrator))"
    r"(?:\*{1,2})?\s*[:：](?:\*{1,2})?"
)
STAMP = re.compile(
    r"(?:\*{1,2})?(?:\[\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\]"
    r"|\(\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\))(?:\*{1,2})?"
)
TOKEN = re.compile(
    r"(?P<paragraph>\r\n|[\r\n\u2028\u2029])|(?P<space>[^\S\r\n\u2028\u2029]+)"
    r"|(?P<timestamp>\[\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\]|\(\d{1,3}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?\))"
    r"|(?P<han>[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af])"
    r"|(?P<word>[0-9A-Za-z\u00c0-\u024f]+(?:['’][0-9A-Za-z\u00c0-\u024f]+)*)"
    r"|(?P<markdown>\*{1,3}|_{1,3}|`{1,3}|~{2,}|#{1,6}|>(?=\s))|(?P<punctuation>[\s\S])"
)
FILLER = {"um", "uh", "erm", "uhm", "hmm", "嗯", "呃", "额", "唔", "啊", "呣"}
HABITS = ("you know", "i mean", "sort of", "kind of", "那个", "就是说", "怎么说", "然后呢")
REPAIR = re.compile(r"\b(?:i mean|sorry|rather|no,? wait|correction)\b|不对|我是说|更正|应该是", re.I)
STUTTER = re.compile(r"(?i)\b([a-z]{1,3})[-‐‑]\1[a-z]*\b|([\u4e00-\u9fff])[-‐‑]\2")
EMPHASIS = {"very", "really", "so", "never", "太", "很", "真"}


class AlignmentProblem(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Token:
    raw: str
    norm: str
    kind: str
    start: int
    end: int
    speaker: str | None


def _norm(text):
    return unicodedata.normalize("NFKC", text).casefold().replace("’", "'")


def tokenize(text):
    """Return lossless tokens and segment signatures. Offsets index original Unicode text."""
    tokens, segments = [], []
    current_speaker = None
    offset = 0
    for line in text.splitlines(keepends=True):
        begin = len(tokens)
        pos = 0
        while pos < len(line):
            spaces = re.match(r"[^\S\r\n\u2028\u2029]+", line[pos:])
            q = pos + (spaces.end() if spaces else 0)
            match = SPEAKER.match(line, q)
            kind = "speaker" if match else "timestamp"
            match = match or STAMP.match(line, q)
            if not match:
                break
            if q > pos:
                tokens.append(Token(line[pos:q], line[pos:q], "space", offset + pos, offset + q, current_speaker))
            raw = match.group()
            if kind == "speaker":
                current_speaker = raw.strip("* :：[]").strip()
            tokens.append(Token(raw, _norm(raw), kind, offset + q, offset + match.end(), current_speaker))
            pos = match.end()
        for match in TOKEN.finditer(line, pos):
            kind, raw = match.lastgroup, match.group()
            tokens.append(Token(raw, _norm(raw) if kind in LEX else raw, kind,
                                offset + match.start(), offset + match.end(), current_speaker))
        if len(tokens) > MAX_TOKENS:
            raise AlignmentProblem(f"单稿超过 {MAX_TOKENS:,} 个对齐单元。")
        signature = tuple(t.norm for t in tokens[begin:] if t.kind in LEX)
        segments.append((begin, len(tokens), signature))
        offset += len(line)
    return tokens, segments


def _anchors(a, b):
    """Unique common anchors, selecting a deterministic increasing chain."""
    left, right = Counter(a), Counter(b)
    targets = {key: i for i, key in enumerate(b) if key and right[key] == left[key] == 1}
    pairs = [(i, targets[key]) for i, key in enumerate(a) if key in targets]
    tails, owners, chain = [], [], []
    for index, (_, j) in enumerate(pairs):
        k = bisect.bisect_left(tails, j)
        chain.append(owners[k - 1] if k else -1)
        if k == len(tails):
            tails.append(j)
            owners.append(index)
        else:
            tails[k], owners[k] = j, index
    output, cursor = [], owners[-1] if owners else -1
    while cursor >= 0:
        output.append(pairs[cursor])
        cursor = chain[cursor]
    return output[::-1]


def _windows(a, b):
    i = j = 0
    for ai, bj in _anchors([row[2] for row in a], [row[2] for row in b]):
        a0, a1, _ = a[ai]
        b0, b1, _ = b[bj]
        if i != a0 or j != b0:
            yield i, a0, j, b0
        yield a0, a1, b0, b1
        i, j = a1, b1
    a_end = a[-1][1] if a else 0
    b_end = b[-1][1] if b else 0
    if (i, j) != (a_end, b_end):
        yield i, a_end, j, b_end


def _equal_lex(a, b, budget, anchor_width=0):
    # Remove guaranteed positional edge matches even in long unsegmented texts.
    prefix = 0
    while prefix < min(len(a), len(b)) and a[prefix] == b[prefix]:
        yield prefix, prefix
        prefix += 1
    x, y = len(a), len(b)
    while min(x, y) > prefix and a[x - 1] == b[y - 1]:
        x, y = x - 1, y - 1
    ac, bc = a[prefix:x], b[prefix:y]
    work = len(ac) * len(bc)
    if work:
        if work > MAX_WINDOW_CELLS or work > budget[0]:
            # Use only unique identical lexical phrases in monotone order; no proportional slicing.
            pins = []
            width = anchor_width
            while width >= 5 and not pins:
                left = [tuple(ac[i:i + width]) for i in range(len(ac) - width + 1)]
                right = [tuple(bc[i:i + width]) for i in range(len(bc) - width + 1)]
                p = q = 0
                for i,j in _anchors(left,right):
                    if i >= p and j >= q:
                        pins.append((i,j))
                        p,q = i + width,j + width
                if not pins:width -= 3
            if not pins:
                raise AlignmentProblem("长段缺乏可靠锚点或对齐预算已用尽；请按可信段落或音频切片分开分析。")
            p = q = 0
            for i,j in pins:
                for u,v in _equal_lex(ac[p:i],bc[q:j],budget,width-3):
                    yield prefix+p+u,prefix+q+v
                for k in range(width):yield prefix+i+k,prefix+j+k
                p,q=i+width,j+width
            for u,v in _equal_lex(ac[p:],bc[q:],budget,width-3):
                yield prefix+p+u,prefix+q+v
        else:
            budget[0] -= work
            for op in LCSseq.opcodes(ac, bc):
                if op.tag == "equal":
                    for i in range(op.src_end - op.src_start):
                        yield prefix + op.src_start + i, prefix + op.dest_start + i
    for i in range(len(a) - x):
        yield x + i, y + i


def _format_delta(a, b, i, x, j, y):
    """Keep punctuation edits separate from adjacent formatting edits."""
    def gaps(k, u, l, v):
        while k < u:
            end = k + 1
            while end < u and a[end].kind == a[k].kind:
                end += 1
            yield k, end, l, l
            k = end
        while l < v:
            end = l + 1
            while end < v and b[end].kind == b[l].kind:
                end += 1
            yield k, k, l, end
            l = end
    k, l = i, j
    for op in LCSseq.opcodes([t.kind for t in a[i:x]], [t.kind for t in b[j:y]]):
        if op.tag != "equal":
            continue
        u, v = i + op.src_start, j + op.dest_start
        yield from gaps(k, u, l, v)
        limit = i + op.src_end
        while u < limit:
            count = 1
            while u + count < limit and a[u + count].kind == a[u].kind:
                count += 1
            yield u, u + count, v, v + count
            u, v = u + count, v + count
        k, l = u, v
    yield from gaps(k, x, l, y)


def _detail_gap(a, b, i, x, j, y):
    # Structural runs are usually small; common edges are retained without an edit-distance pass.
    while i < x and j < y and (a[i].kind, a[i].raw) == (b[j].kind, b[j].raw):
        yield i, i + 1, j, j + 1
        i, j = i + 1, j + 1
    p, q = x, y
    while i < p and j < q and (a[p - 1].kind, a[p - 1].raw) == (b[q - 1].kind, b[q - 1].raw):
        p, q = p - 1, q - 1
    if i < p or j < q:
        sa, sb = a[i:p], b[j:q]
        if (not any(t.kind in LEX for t in sa + sb)
                and len(sa) * len(sb) <= 80_000):
            k, l = i, j
            keys = lambda seq: [(t.kind, t.raw) for t in seq]
            for op in LCSseq.opcodes(keys(sa), keys(sb)):
                if op.tag != "equal":
                    continue
                u, v = i + op.src_start, j + op.dest_start
                if (k, l) != (u, v):
                    yield from _format_delta(a, b, k, u, l, v)
                yield u, i + op.src_end, v, j + op.dest_end
                k, l = i + op.src_end, j + op.dest_end
            if (k, l) != (p, q):
                yield from _format_delta(a, b, k, p, l, q)
        else:
            yield i, p, j, q
    if (p, q) != (x, y):
        yield p, x, q, y


def _structural(a, b, i, x, j, y):
    """Keep paired speaker/timestamp/paragraph boundaries distinct even beside word edits."""
    fixed = {"speaker", "timestamp", "paragraph"}
    la = [k for k in range(i, x) if a[k].kind in fixed]
    lb = [k for k in range(j, y) if b[k].kind in fixed]
    if len(la) * len(lb) <= 80_000:
        for op in LCSseq.opcodes([a[k].kind for k in la], [b[k].kind for k in lb]):
            if op.tag != "equal":
                continue
            for p in range(op.src_end - op.src_start):
                u, v = la[op.src_start + p], lb[op.dest_start + p]
                yield from _detail_gap(a, b, i, u, j, v)
                yield u, u + 1, v, v + 1
                i, j = u + 1, v + 1
    yield from _detail_gap(a, b, i, x, j, y)


def _parts(a, b, i, x, j, y, budget, anchor_width=0):
    left = [k for k in range(i, x) if a[k].kind in LEX]
    right = [k for k in range(j, y) if b[k].kind in LEX]
    for k, l in _equal_lex([a[n].norm for n in left], [b[n].norm for n in right], budget, anchor_width):
        u, v = left[k], right[l]
        if (i, j) != (u, v):
            yield from _structural(a, b, i, u, j, v)
        yield u, u + 1, v, v + 1
        i, j = u + 1, v + 1
    if (i, j) != (x, y):
        yield from _structural(a, b, i, x, j, y)


def _span(tokens, start, end, length):
    first = tokens[start].start if start < len(tokens) else length
    last = tokens[end - 1].end if end > start else first
    return first, last


def _speaker(tokens, start, end):
    if not tokens:
        return None
    first = tokens[min(start, len(tokens) - 1)].speaker
    last = tokens[max(0, end - 1)].speaker if end > start else first
    return {"start": first, "end": last} if first or last else None


def _lex(tokens):
    return [t.norm for t in tokens if t.kind in LEX]


def _local_lex(tokens, start, end):
    return _lex(tokens[max(0, start - 12):min(len(tokens), end + 12)])


def _repeat_placement(words, near):
    if not words:
        return False
    # A mixed deletion may combine a filler plus a repeated phrase. Test phrase subspans
    # without treating every common single word in a larger clause as ambiguous.
    sizes = range(min(len(words), 6), 1, -1) if len(words) > 1 else (1,)
    for size in sizes:
        for left in range(min(len(words) - size + 1, 12)):
            needle = words[left:left + size]
            hits = [j for j in range(len(near) - size + 1) if near[j:j + size] == needle]
            if len(hits) >= 2 and hits[-1] - hits[0] >= size:
                return True
    return False

def _classify(ra, rb, left, right, near_a, near_b, around, mode):
    tags = set()
    wa, wb = _lex(left), _lex(right)
    kinds = {t.kind for t in left + right}
    if ra == rb:
        if mode in ("full_ai", "ai_human") and len(wa) == 1 and wa[0] in FILLER:
            tags.update(("filler", "under_cleaning"))
        return "retain", "exact", tags
    if not (wa or wb):
        for name in ("speaker", "timestamp", "paragraph", "markdown", "punctuation", "space"):
            if name in kinds:
                return name, "structural", {"format"}
    if wa == wb and len(wa) == 1 and ra != rb:
        return ("case" if ra.casefold() == rb.casefold() else "replace"), "normalized", (
            {"format"} if ra.casefold() == rb.casefold() else {"unknown"})
    operation = "delete" if not rb else "insert" if not ra else "replace"
    substantive_a = [w for w in wa if w not in FILLER]
    substantive_b = [w for w in wb if w not in FILLER]
    if (substantive_a, substantive_b) in ((["yeah"], ["yes"]), (["yes"], ["yeah"])):
        tags.add("yeah_yes")
    if any(w in FILLER for w in wa + wb):
        tags.add("filler")
        if mode == "ai_human" and any(w in FILLER for w in wa) and len(wb) < len(wa):
            tags.add("under_cleaning")
    combined = _norm(ra + " " + rb)
    if any(re.search(r"(?<![a-z])" + re.escape(h) + r"(?![a-z])", combined) for h in HABITS):
        tags.add("habit")
    if STUTTER.search(around):
        tags.add("stutter")
    if REPAIR.search(around):
        tags.add("self_repair")
    if re.search(r"(?:^|[.!?。？！\n])\s*(?:well\b|so\b|and\b|but\b|那个|呃|嗯)", around, re.I):
        tags.add("turn_start")
    repeats = _repeat_placement(wa, near_a) or _repeat_placement(wb, near_b)
    if repeats or (wa and len(wa) > len(set(wa))) or (wb and len(wb) > len(set(wb))):
        tags.add("repetition")
        if EMPHASIS.intersection(wa + wb) or ("stutter" not in tags and ("!" in ra + rb or "！" in ra + rb)):
            tags.add("emphasis")
    if wa and not wb and any(w not in FILLER for w in wa) and not (
            tags.intersection({"stutter", "repetition", "self_repair", "habit"}) and len(wa) <= 4):
        tags.add("content_loss")
    if wa and wb and "yeah_yes" not in tags:
        if max(len(wa), len(wb)) <= 4 and fuzz.ratio(" ".join(wa), " ".join(wb)) >= 58:
            tags.add("mishearing")
        if max(len(wa), len(wb)) >= 4 and fuzz.ratio(" ".join(wa), " ".join(wb)) < 58:
            tags.add("rewriting")
    kind = "repetition" if repeats and operation in ("delete", "insert") and (wa or wb) else operation
    return kind, "ambiguous" if repeats else "candidate", tags or {"unknown"}


def align(source, target, mode, *, phrase_anchors=False):
    if mode not in MODES:
        raise AlignmentProblem("无效的对比模式。")
    if max(len(source), len(target)) > MAX_CHARS:
        raise AlignmentProblem(f"单稿超过 {MAX_CHARS:,} 个 Unicode 字符；请拆分后分析。")
    a, sa = tokenize(source)
    b, sb = tokenize(target)
    result, budget = [], [MAX_TOTAL_CELLS]
    for i0, i1, j0, j1 in _windows(sa, sb):
        for i, x, j, y in _parts(a, b, i0, i1, j0, j1, budget, 12 if phrase_anchors else 0):
            s0, s1 = _span(a, i, x, len(source))
            t0, t1 = _span(b, j, y, len(target))
            ra, rb = source[s0:s1], target[t0:t1]
            if ra == rb:
                near_a = near_b = []
                around = ""
            else:
                near_a, near_b = _local_lex(a, i, x), _local_lex(b, j, y)
                around = source[max(0, s0 - 20):min(len(source), s1 + 20)][:500] + "\n" + target[max(0, t0 - 20):min(len(target), t1 + 20)][:500]
            kind, confidence, tags = _classify(ra, rb, a[i:x], b[j:y], near_a, near_b, around, mode)
            if kind == "retain" and not tags and result and result[-1]["kind"] == "retain" and not result[-1]["tags"]:
                last = result[-1]
                last["source_end"], last["target_end"] = s1, t1
                last["_indices"][1], last["_indices"][3] = x, y
            else:
                result.append(dict(kind=kind, confidence=confidence, tags=sorted(tags), operation=(
                    "retain" if ra == rb else "delete" if not rb else "insert" if not ra else "replace"),
                    source_start=s0, source_end=s1, target_start=t0, target_end=t1, _indices=[i, x, j, y]))
    for item in result:
        i, x, j, y = item.pop("_indices")
        for name, original, tokens, lo, hi in (("source", source, a, i, x), ("target", target, b, j, y)):
            start, end = item[f"{name}_start"], item[f"{name}_end"]
            item.update({f"{name}_text": original[start:end],
                         f"{name}_before": original[max(start - CONTEXT, 0):start],
                         f"{name}_after": original[end:end + CONTEXT],
                         f"{name}_speaker": _speaker(tokens, lo, hi)})
    return result
