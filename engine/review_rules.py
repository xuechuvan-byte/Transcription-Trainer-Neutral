"""Local review taxonomy and conservative three-text evidence association."""
from __future__ import annotations

import bisect
import re

from rapidfuzz.fuzz import ratio

VERSION = "tt-review-1.0.0"
CATEGORIES = {
    "filler": "无意义填充词", "habit": "无意义口头禅", "repeat": "无意义重复",
    "stutter": "结巴", "false_start": "无意义起句", "self_repair": "自我修正",
    "emphasis": "强调性重复", "meaningful_habit": "有意义口头禅", "affirmation": "肯定词规范化",
    "meaningful_content": "其他有效内容", "mishearing": "听辨错误", "format": "格式及标点", "unknown": "无法确定",
}
TREATMENTS = {"delete": "删除", "keep": "保留", "normalize": "规范化替换", "exclude": "排除", "pending": "待确认"}
OUTCOMES = {
    "correct_delete": "正确删除", "correct_keep": "正确保留", "correct_replace": "正确替换",
    "missed": "漏清理", "overclean": "过度清理", "wrong_replace": "错误替换", "rewrite": "擅自改写",
    "suspected_mishearing": "疑似听辨错误", "unknown": "无法判断",
}
ROLES = ("full_verbatim", "ai_cleaned", "human_corrected")
ROLE_LABELS = {"full_verbatim": "AI Full Verbatim", "ai_cleaned": "AI Clean Verbatim", "human_corrected": "人工 Clean Verbatim"}
# Enrollment semantics; text alignment categories are not this taxonomy.
APPROVABLE = {
    "filler": {"delete"}, "habit": {"delete"}, "repeat": {"delete"}, "stutter": {"delete", "normalize"},
    "false_start": {"delete"}, "self_repair": {"delete", "normalize"}, "emphasis": {"keep"},
    "meaningful_habit": {"keep"}, "affirmation": {"normalize"}, "meaningful_content": {"keep"},
}
STATES = {"pending": "待审核", "approved": "人工确认", "excluded": "已排除", "skipped": "暂时跳过"}
SAFE_FORMAT = {"speaker", "timestamp", "paragraph", "space", "markdown", "punctuation", "case"}
WORDS = re.compile(r"[a-z0-9\u00c0-\u024f]+(?:['’][a-z0-9\u00c0-\u024f]+)*|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]", re.I)
FILLERS = {"um", "uh", "uhm", "erm", "hmm", "嗯", "呃", "额", "唔"}
SOCIAL = re.compile(r"\b(?:you know|I mean|kind of|sort of)\b", re.I)
KEEP = re.compile(r"\byou know\s+(?:him|her|them|me|that|what|the|this|a)\b|\b(?:very very|really really|never never)\b|真的真的", re.I)
EMPHASIS = re.compile(r"\b(?:very\s+very|really\s+really|never\s+never|so\s+so)\b|真的真的|很很", re.I)
REPAIR = re.compile(r"\b(?:I mean|sorry|rather|no,? wait)\b|不对|我是说|更正", re.I)
BOUNDARY = re.compile(r"[.!?。？！\r\n]")

def key(text):
    return tuple(x.lower().replace("’", "'") for x in WORDS.findall(text or ""))


class Pair:
    """Bidirectional, conservative piecewise offset map over exact Phase-03 snapshots."""
    def __init__(self, run):
        self.run = run
        self.items = run["items"]
        self.starts = {axis: [i[axis + "_start"] for i in self.items] for axis in ("source", "target")}

    def get(self, start, end, reverse=False):
        a, b = ("target", "source") if reverse else ("source", "target")
        aa, az, ba, bz = a + "_start", a + "_end", b + "_start", b + "_end"
        spans, uncertain = [], False
        # Diff items partition both manuscripts monotonically; include zero-width edits at boundaries.
        n = bisect.bisect_left(self.starts[a], start)
        for i in self.items[max(n - 1, 0):max(n, bisect.bisect_right(self.starts[a], end))]:
            s, t = i[aa], i[az]
            l, r = i[ba], i[bz]
            if s == t and (start == end == s or start < s < end or (not reverse and start <= s <= end)):
                spans.append((l, r))
            elif start == end and s <= start <= t:
                if i["operation"] == "retain":
                    spans.append((l + start - s, l + start - s))
                elif start == s:
                    spans.append((l, l))
                elif start == t:
                    spans.append((r, r))
                else:
                    spans.append((l, r))
                    uncertain |= l != r
            elif start < t and end > s:
                if i["operation"] == "retain":
                    spans.append((l + max(start - s, 0), r - max(t - end, 0)))
                else:
                    spans.append((l, r))
                    uncertain |= (start > s or end < t) and r > l
        if not spans:
            limit = len(self.run[b + "_text"])
            return (limit, limit, bool(limit and start != end))
        return min(x[0] for x in spans), max(x[1] for x in spans), uncertain


def _overlaps(a, b, c, d):
    if a == b or c == d:
        return max(a, c) <= min(b, d)
    return max(a, c) < min(b, d)


def _compatible(text, cluster, event):
    a, b = cluster["start"], cluster["end"]
    c, d = event["start"], event["end"]
    if _overlaps(a, b, c, d):
        if cluster["meta"] != event["meta"]:
            return False
        return True
    if cluster["meta"] or event["meta"]:
        return False
    gap = text[b:c]
    # Never bridge a sentence/paragraph or chain across large stretches.
    return 0 <= c-b <= 5 and not BOUNDARY.search(gap) and (not key(gap) or key(gap) in {("i",), ("and",), ("的",)})


def _entry(item, start, end, mode, uncertain=False):
    return dict(start=start, end=end, mode=mode, id=item["id"], kind=item["kind"],
                meta=item["kind"] if item["kind"] in {"speaker", "timestamp", "case", "paragraph"} else "",
                high=bool(uncertain or item["confidence"] == "ambiguous"), tags=item["tags"])


def _grade(category, treatment, original, ai, human, hearing):
    if any(text is None for text in (original, ai, human)):
        return "unknown"
    f, m, h = (key(text) for text in (original, ai, human))
    if hearing:
        return "suspected_mishearing"
    if category in ("format", "unknown") or treatment == "pending":
        return "unknown"
    if m == h:
        return {"delete": "correct_delete", "keep": "correct_keep", "normalize": "correct_replace"}.get(treatment, "unknown")
    if h and not m:
        return "overclean"
    if m == f and h != f:
        return "missed"
    if h and f and m and len(m) < len(h) and set(m) <= set(h):
        return "overclean"
    if h and (max(len(m), len(h)) >= 3 and ratio(" ".join(m), " ".join(h)) < 55):
        return "rewrite"
    if not h and m:
        return "missed" if set(m) <= set(f) else "wrong_replace"
    return "wrong_replace"


def choose(spans, members, retained=False):
    raw, ai, human = (spans[r]["text"] if spans[r] is not None else None for r in ROLES)
    a, h = key(raw), key(human)
    tags = {t for e in members for t in e["tags"]}
    kinds = {e["kind"] for e in members}
    is_human_grounded = raw is not None and human is not None
    context = spans["full_verbatim"] or spans["ai_cleaned"] or {}
    near = context.get("before", "")[-30:] + (raw or "") + context.get("after", "")[:24]
    category, action, hearing = "unknown", "pending", False
    explanation = "文本只能提供候选线索；请核对原语境和音频，不能据此无条件删词。"
    if kinds and kinds <= SAFE_FORMAT and a == h:
        category, action = "format", "exclude"
        explanation = "变化只出现在格式/标点层，单独记录，不作为 Clean 词语规则。"
    elif is_human_grounded and raw and human and a == h:
        action = "keep"
        if EMPHASIS.search(near) and (EMPHASIS.search(raw) or retained):
            category = "emphasis"
            explanation = "重复可能承担强调作用；人工稿保留，应核对语气，避免机械去重。"
        elif KEEP.search(raw + context.get("after", "")[:24]) and re.search(r"\byou know\b", raw, re.I):
            category = "meaningful_habit"
            explanation = "该短语带有实际宾语或语义，不能按口头禅无条件删除。"
        else:
            category = "meaningful_content"
            explanation = "人工稿与原文在这段内容上一致；重点核对 AI 是否遗漏或擅改。"
    elif is_human_grounded and tuple(x for x in a if x not in FILLERS) == ("yeah",) and h == ("yes",):
        category, action = "affirmation", "normalize"
        explanation = "此处是肯定语境下的 Yeah → Yes 候选；仅做用户指定的规范化，不润色其余原话。"
    elif is_human_grounded and a and all(w in FILLERS for w in a) and not h:
        category, action = "filler", "delete"
        explanation = "短语只含疑似填充成分，人工稿删除；需核实它是不是回应、犹豫或具有语义的语气。"
    elif is_human_grounded and "stutter" in tags and a and (
              not h and (len(a) <= 2 and len((raw or "").strip()) <= 7)
              or h and "".join(a)[-len("".join(h)):] == "".join(h) and len(a) <= 3):
        category, action = "stutter", "normalize" if h else "delete"
        explanation = "候选结巴成分；保留完整词和语法，不把重音或真实重复当成结巴。"
    elif is_human_grounded and SOCIAL.fullmatch((raw or "").strip(" ,.!?;:，。！？；：\r\n\t")) and not h:
        if not KEEP.search(raw or "") and ("," in (raw or "") or "，" in (raw or "") or "habit" in tags):
            category, action = "habit", "delete"
            explanation = "此处是独立的会话插入语候选；如承担主谓、宾语或转折含义则应保留。"
    elif is_human_grounded and a and not h and "repetition" in tags:
        if EMPHASIS.search(near) or "emphasis" in tags:
            category = "emphasis"
            explanation = "原文附近可能存在强调性重复，人工稿有删减，必须结合音频确认。"
        else:
            category, action = "repeat", "delete"
            explanation = "疑似无意义重复，但具体对应位置或语义需要人工复核。"
    elif is_human_grounded and a and REPAIR.search(raw or "") and ("self_repair" in tags):
        category, action = "self_repair", "normalize" if h else "delete"
        explanation = "疑似被纠正的起句或局部自我修正；须核实真正保留的说法。"
    elif is_human_grounded and a and not h and "turn_start" in tags and len(a) <= 2 and a[0] in ("well", "so", "and", "那个"):
        category, action = "false_start", "delete"
        explanation = "可能是没有语义作用的起句，若承担衔接或逻辑关系，不应删除。"
    if is_human_grounded and a != h and category == "unknown":
        iterator=iter(a)
        subsequence=all(any(candidate==word for candidate in iterator) for word in h)
        hearing = bool("mishearing" in tags or (a and h and not subsequence))
        if hearing:
            explanation = "逐字稿和人工稿存在非规则性词义替换，无法排除听辨错误；先听音频，不能当作清理规则。"
    elif not is_human_grounded:
        explanation = "缺少逐字稿或人工校对稿，只能暂存局部证据；不推断未提供稿件和正确处理。"
    grade = _grade(category, action, raw, ai, human, hearing)
    if hearing and is_human_grounded:
        category, action = "mishearing", "pending"
    return dict(category=category, treatment=action, ai_outcome=grade, explanation=explanation, speech_risk=hearing)


def generate(runs, texts):
    """Group related differences and project each group into available texts only."""
    if "full_verbatim" in texts:
        axis = "full_verbatim"
        directs = [(mode, role) for mode, role in (("full_human", "human_corrected"), ("full_ai", "ai_cleaned")) if mode in runs]
    else:
        axis, directs = "ai_cleaned", [("ai_human", "human_corrected")]
    base = texts[axis]
    projections = {role: Pair(runs[mode]) for mode, role in directs}
    events = []
    for mode, _ in directs:
        for item in runs[mode]["items"]:
            if item["operation"] != "retain":
                events.append(_entry(item, item["source_start"], item["source_end"], mode))
    if axis == "full_verbatim" and len(projections) == 2 and "ai_human" in runs:
        for item in runs["ai_human"]["items"]:
            if item["operation"] == "retain":
                continue
            p, q, x = projections["ai_cleaned"].get(item["source_start"], item["source_end"], True)
            u, v, y = projections["human_corrected"].get(item["target_start"], item["target_end"], True)
            match = _overlaps(p, q, u, v)
            lo, hi = (min(p,u), max(q,v)) if match else (p,q)
            events.append(_entry(item, lo, hi, "ai_human", x or y or not match))
    groups = []
    for event in sorted(events, key=lambda i: (i["start"], i["end"], i["mode"])):
        if (groups and _compatible(base, groups[-1], event)
                and (event["end"] - groups[-1]["start"] <= 170 or event["start"] < groups[-1]["end"])):
            groups[-1]["end"] = max(groups[-1]["end"], event["end"])
            groups[-1]["members"].append(event)
        else:
            groups.append(dict(start=event["start"], end=event["end"], meta=event["meta"], members=[event]))
    # Only contextual, lexically meaningful retained candidates; never emit the whole retained stream.
    if axis == "full_verbatim" and "human_corrected" in projections:
        extra = 0
        for match in KEEP.finditer(base):
            if extra >= 24:
                break
            s, e = match.span()
            if any(_overlaps(s, e, g["start"], g["end"]) for g in groups):
                continue
            u, v, risk = projections["human_corrected"].get(s, e)
            if risk or key(base[s:e]) != key(texts["human_corrected"][u:v]):
                continue
            if "ai_cleaned" in projections:
                u, v, risk = projections["ai_cleaned"].get(s, e)
                if risk or key(base[s:e]) != key(texts["ai_cleaned"][u:v]):
                    continue
            groups.append(dict(start=s, end=e, meta="", members=[], retained=True))
            extra += 1
    output = []
    for group in sorted(groups, key=lambda g: (g["start"], g["end"], g["meta"])):
        lo, hi = group["start"], group["end"]
        spans, risk = {}, any(m["high"] for m in group["members"])
        for role in ROLES:
            if role not in texts:
                spans[role] = None
                continue
            s, e, unsure = (lo, hi, False) if role == axis else projections[role].get(lo, hi)
            risk |= unsure
            text = texts[role]
            spans[role] = dict(start=s, end=e, before=text[max(0,s-84):s], text=text[s:e], after=text[e:e+84])
        suggestions = choose(spans, group["members"], group.get("retained", False))
        output.append(dict(base_role=axis, start=lo, end=hi, spans=spans, linked=group["members"],
                           high_ambiguity=bool(risk), retained=group.get("retained", False), **suggestions))
    return output
