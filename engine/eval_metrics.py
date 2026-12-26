"""Frozen evaluation units and deterministic text-only scoring."""
import re
from collections import Counter
from bisect import bisect_left,bisect_right
from rapidfuzz.distance import Levenshtein
from engine.ingest import ImportProblem

VERSION="tt-eval-1"
LEX=re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]|[A-Za-zÀ-ɏ0-9]+(?:['’][A-Za-zÀ-ɏ0-9]+)*|[^\w\s]",re.UNICODE)
RISK={
 "number":r"[$￥¥€]?\s*\d+(?:[.,]\d+)*%?",
 "negation":r"\b(?:not|no|never|cannot|don't|didn't|won't|without)\b|不|没|未|无|别",
 "speaker":r"(?m)^\s*(?:Speaker\s*[\w-]+|说话人\s*\d+|采访者|受访者)\s*[:：]",
 "proper_name":r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b",
 "emphasis":r"\b(?:very|really|so)\s*[,，]?\s*(?:very|really|so)\b|真的真的",
 "meaningful_expression":r"\byou know\s+(?:him|her|them|me|what|that)\b",
 "affirmation":r"\byeah\b",
 "punctuation":r"[^\w\s]",
 "format":r"\n+|\r\n|(?m:^[-*#]+\s)",
}
def ratio(n,d):
    return n/d if d else None

def annotations(full,gold,items):
    if not isinstance(items,list) or len(items)>5000:raise ImportProblem("评分标注必须是有界 JSON 数组。")
    cursor=0; parts=[]; output=[]
    for row in items:
        if not isinstance(row,dict) or set(row)-{"start","end","action","target","reason"}:raise ImportProblem("未知标注字段。")
        a,b,action=row.get("start"),row.get("end"),row.get("action")
        if type(a) is not int or type(b) is not int or not cursor<=a<b<=len(full) or action not in ("delete","normalize","exclude","keep"):
            raise ImportProblem("字符区间必须按顺序且不重叠；动作必须有效。")
        why=row.get("reason")
        if not isinstance(why,str) or not why.strip():raise ImportProblem("每项必须说明人工依据。")
        target=row.get("target","" if action=="delete" else full[a:b])
        if not isinstance(target,str) or action=="delete" and target!="" or action=="keep" and target!=full[a:b] or action=="normalize" and (not target or target==full[a:b]):
            raise ImportProblem("动作与目标文本不一致。")
        parts.extend((full[cursor:a],target))
        output.append(dict(start=a,end=b,action=action,target=target,reason=why))
        cursor=b
    if "".join(parts)+full[cursor:]!=gold:
        raise ImportProblem("标注及排除范围不能逐字重建人工稿；请把所有未核定差异明确标为排除或指定替换。")
    return output

def _units(text,unit):
    if unit=="char":return [(x,i,i+1) for i,x in enumerate(text) if not x.isspace()]
    return [(m.group(),m.start(),m.end()) for m in LEX.finditer(text) if any(c.isalnum() for c in m.group())]

def _distance(a,b):
    return [o for o in Levenshtein.opcodes(a,b) if o.tag!="equal"]

def score(full,gold,out,marks,unit="word"):
    if unit not in ("word","char"):raise ImportProblem("评分单位错误。")
    left=_units(full,unit);right=_units(out,unit)
    src=[t[0] for t in left];dst=[t[0] for t in right]
    starts=[a for _,a,_ in left];ends=[b for _,_,b in left]
    covered=lambda row:set(range(bisect_right(ends,row["start"]),bisect_left(starts,row["end"])))
    def combined(name):
        return set().union(*(covered(m) for m in marks if m["action"]==name))
    excluded=combined("exclude"); wanted=combined("delete")-excluded; norm=combined("normalize")-excluded
    keep=set(range(len(left)))-wanted-norm-excluded
    actual=set(); rewritten=set(); inserts=0; normalized=0
    edits=_distance(src,dst)
    for op in edits:
        indexes=set(range(op.src_start,op.src_end))
        if op.tag=="delete":actual|=indexes-excluded
        elif op.tag=="replace":rewritten|=indexes-excluded
        elif not any(i in excluded for i in (op.src_start,op.src_start-1)):
            inserts+=op.dest_end-op.dest_start
    ev_total=ev_ok=0
    for mark in marks:
        ix=covered(mark)-excluded
        if mark["action"]=="delete":
            ev_total+=1;ev_ok+=bool(ix and ix<=actual)
        if mark["action"]=="normalize" and ix:
            if any(((set(range(o.src_start,o.src_end))==ix and dst[o.dest_start:o.dest_end]==[x[0] for x in _units(mark["target"],unit)]) or (o.src_end-o.src_start==o.dest_end-o.dest_start and min(ix)>=o.src_start and max(ix)<o.src_end and dst[o.dest_start+min(ix)-o.src_start:o.dest_start+max(ix)-o.src_start+1]==[x[0] for x in _units(mark["target"],unit)]))
                   for o in edits):
                normalized+=1
    common=len(wanted&actual)
    extra=actual-wanted
    event_actual=sum(bool(covered(m)&actual) for m in marks if m["action"]=="delete")+sum(i-1 not in extra for i in extra)
    counts=dict(correct_delete=common,actual_delete=len(actual),should_delete=len(wanted),keep=len(keep),wrong_delete=len(keep&actual),
               norm_ok=normalized,norm_total=sum(m["action"]=="normalize" and bool(covered(m)-excluded) for m in marks),
               rewrite_units=len(rewritten&keep)+inserts,excluded=len(excluded),event_ok=ev_ok,event_total=ev_total,event_actual=event_actual)
    # Flags are review candidates, never automatically confirmed severe errors.
    flags=[]
    for name,rx in RISK.items():
        origin=Counter(re.findall(rx,full,re.I)); other=Counter(re.findall(rx,out,re.I))
        if origin!=other:flags.append(name)
    if inserts:flags.append("added_content")
    if rewritten&keep:flags.append("wording_or_grammar")
    if (keep&actual):flags.append("valid_content_loss")
    if actual and inserts and Counter(src)==Counter(dst):flags.append("order")
    if any(re.search(r"\byeah\b",full[m["start"]:m["end"]],re.I) and m["action"]=="normalize" for m in marks) and re.search(r"\byeah\b",out,re.I):
        flags.append("missed_yeah_normalization")
    counts["rewrite_events"]=sum((o.tag=="replace" and bool(set(range(o.src_start,o.src_end))&keep)) or
                                 (o.tag=="insert" and not any(i in excluded for i in (o.src_start-1,o.src_start))) for o in edits)
    counts["important_candidate_types"]=len(set(flags)&{"number","negation","proper_name","valid_content_loss","emphasis","meaningful_expression"})
    # Reference metrics are raw and explicitly include any excluded spans.
    gwords=re.findall(r"[\u3400-\u9fff]|[^\W_]+",gold); owords=re.findall(r"[\u3400-\u9fff]|[^\W_]+",out)
    counts.update(wer_edits=Levenshtein.distance(gwords,owords),wer_total=len(gwords),
                  cer_edits=Levenshtein.distance(gold,out),cer_total=len(gold))
    return dict(unit=unit,counts=counts,metrics=metrics(counts),flags=sorted(set(flags)),
                excluded_ranges=sum(m["action"]=="exclude" for m in marks))

def metrics(c):
    d=c["should_delete"];a=c["actual_delete"];n=c["correct_delete"]
    return dict(precision=ratio(n,a),recall=ratio(n,d),f1=ratio(2*n,a+d),
      missed=ratio(d-n,d),overdelete=ratio(c["wrong_delete"],c["keep"]),
      normalization=ratio(c["norm_ok"],c["norm_total"]),event_precision=ratio(c["event_ok"],c["event_actual"]),event_f1=ratio(2*c["event_ok"],c["event_actual"]+c["event_total"]),event_recall=ratio(c["event_ok"],c["event_total"]),
      wer=ratio(c["wer_edits"],c["wer_total"]),cer=ratio(c["cer_edits"],c["cer_total"]))