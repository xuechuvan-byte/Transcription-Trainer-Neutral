"""Phase 06: one audited snapshot, scoped text heuristics, and effective event counts."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from engine.ingest import ImportProblem
from engine.knowledge_store import _rows, fingerprint
from engine.review_rules import key
VERSION="tt-patterns-1.0.0"
ACTIONS=("delete","keep","normalize")
ACTION_ZH={"delete":"删除","keep":"保留","normalize":"规范化替换","mixed":"同事件证据分歧"}
FEATURES={
    "discourse_boundary":"话轮插入语及停顿边界",
    "lexical_question":"问句中的实际语义成分",
    "lexical_complement":"带宾语／补语的实际语义成分",
    "turn_repeat":"疑似起句重复",
    "emphatic_repeat":"可能强调的连续重复",
    "plain_repeat":"重复但语气未判明",
    "filler_boundary":"独立填充或停顿标记",
    "stutter_trace":"词首结巴或断续线索",
    "affirmative_response":"独立肯定回应位置",
    "quoted_form":"可能是引语、朗读或讨论词本身",
    "other":"其他／局部条件未识别",
}
_HINTS={
    "discourse_boundary":("仅当短语是可移除的插入语，且原句命题与语气不受影响。", "问句谓语、带宾语或承担话语功能时不得机械删除。"),
    "lexical_question":("短语属于实际提问的谓语或所问内容时保留。","不要把含实际语义的问句当作停顿填充。"),
    "lexical_complement":("短语实际支配宾语、补语或承载句义时保留。","不能仅凭短语相同，把插话场景套用到此处。"),
    "turn_repeat":("仅在人工确认是非强调的起句/反复启动时考虑删除多余重复。","语气强调、复诵、节奏或对话回应必须另判。"),
    "emphatic_repeat":("重复承载强度、情感或对比时保留。","不把所有连续相同词当作可删重复。"),
    "plain_repeat":("先听取语气并检查重复是否承担意义，再决定。","未核对语气、角色或上下句，不自动处理。"),
    "filler_boundary":("仅当确认为独立填充，去掉不影响意义、回应或语气时可考虑删除。","若是实质回应、犹豫含义、引语或需要保留的停顿，不能套用。"),
    "stutter_trace":("若能确认只是词首结巴，可去掉断续部分而保留原来的完整词。","不把口误、故意断句、引用或重复强调当作结巴。"),
    "affirmative_response":("仅在肯定回应语境下考虑按用户规则 Yeah → Yes。","不得改写实际否定、引语、用于讨论的原词或未听清的内容。"),
    "quoted_form":("核实是否在引用、朗读或谈论词形，优先保留原话。","不把转述里的词机械当作发言人的填充或回应。"),
    "other":("局部标记不足；需要人工进一步界定可适用的句式与语气。","无音频语气证据或没有明确条件时，不泛化。"),
}
TOKEN=re.compile(r"[A-Za-zÀ-ɏ]+(?:['’][A-Za-zÀ-ɏ]+)*|[\u3400-\u9fff𠀀-𱊯]",re.I)
HABIT=re.compile(r"\byou\s+know\b|\bi\s+mean\b|\bkind\s+of\b|\bsort\s+of\b|那个|就是说|怎么说",re.I)
AFFIRM=re.compile(r"\byeah\b|\byes\b",re.I)
FILLERS={"um","uh","uhm","erm","hmm","嗯","呃","额","唔","呐"}
EMPHASIS={"very","really","so","never","too","太","很","真"}
QUEST=re.compile(r"\b(?:do|did|does|can|could|would|will|don't|didn't)\s*$", re.I)
OBJECT=re.compile(r"^\s+(?:me|him|her|them|it|us|that|what|why|how|the|a|this|those)\b",re.I)
STUT=re.compile(r"\b([a-z]{1,3})[-‐‑](?=\1)",re.I)
MIN_SAMPLES=5
MIN_ORIGINS=3
MAX_PER_ORIGIN=2


def thresholds(samples=5,origins=3,cap=2):
    if any(type(n) is not int for n in (samples,origins,cap)) or not (
            1<=samples<=500 and 1<=origins<=200 and 1<=cap<=20):
        raise ImportProblem("阈值仅用于候选：样本 1–500、独立来源 1–200、每来源支持额度 1–20。")
    return dict(samples=samples,origins=origins,cap=cap)


def feature_text(phrase,feature,action):
    when,avoid=_HINTS[feature]
    # Keep a two-sided statement even when this rule nominates only one action.
    return dict(when=when,avoid=avoid,
                delete_conditions="删除需有人审核实不承载语义、强调或互动功能；没有证据时不建议删除。",
                keep_conditions="短语担任谓语、宾语、回应、引语或加强语气时应保留；转折、否定、引用和不清楚处先核对。")


def _norm(text):
    return " ".join(text.casefold().replace("’","'").split())


def _touch(match,lo,hi):
    return match.start()<hi and lo<match.end() if lo!=hi else match.start()<=lo<=match.end()


def identify(raw,before,after,category):
    prefix=before[-56:]; suffix=after[:60]; joined=prefix+raw+suffix
    lo,hi=len(prefix),len(prefix)+len(raw)
    # Analytic context features are observable cues, not semantic proof.
    if category=="affirmation":
        found=next((m for m in AFFIRM.finditer(joined) if _touch(m,lo,hi)),None)
        if found:
            quoted=bool(re.search(r'["“「]\s*$',joined[:found.start()]))
            return "yeah","quoted_form" if quoted else "affirmative_response"
    for m in HABIT.finditer(joined):
        if not _touch(m,lo,hi):continue
        phrase=_norm(m.group()); left=joined[:m.start()]; following=joined[m.end():]
        if phrase=="you know" and QUEST.search(left):return phrase,"lexical_question"
        if phrase=="you know" and OBJECT.match(following):return phrase,"lexical_complement"
        if re.match(r'^\s*[,，、…]',following) or re.search(r'[,，]\s*$',left):return phrase,"discourse_boundary"
        return phrase,"other"
    if category in {"repeat","emphasis","stutter","false_start"}:
        stut=next((m for m in STUT.finditer(joined) if _touch(m,lo,hi)),None)
        if stut:return stut.group(1).lower(),"stutter_trace"
        tokens=list(TOKEN.finditer(joined))
        for a,b in zip(tokens,tokens[1:]):
            term=_norm(a.group())
            if term!=_norm(b.group()) or not (_touch(a,lo,hi) or _touch(b,lo,hi)):continue
            between=joined[a.end():b.start()]
            if not re.fullmatch(r'[\s,，、\-‐‑]*',between) or "\n" in between:continue
            feature="emphatic_repeat" if term in EMPHASIS or category=="emphasis" else (
                "turn_repeat" if re.search(r"[,，、]",between) or category in ("repeat","false_start") else "plain_repeat")
            return term,feature
        if category=="stutter":
            words=key(raw)
            if words:return words[0],"stutter_trace"
    words=key(raw)
    fillers=[w for w in words if w in FILLERS]
    if category=="filler" and fillers:
        return fillers[0],"filler_boundary"
    if not words:return None,"other"
    # Avoid inventing generic rules for arbitrary clauses, names, or content deletions.
    return (" ".join(words) if len(words)<=4 and len(raw)<=60 else None),"other"


def _unambiguous(values):
    members={v for v in values if v is not None}
    if len(members)==1:return next(iter(members))
    return "mixed" if members else "unknown"


def _series(event_rows,keyname):
    values=Counter(); recordings=defaultdict(set); tasks=defaultdict(set)
    for event,rows in event_rows:
        m=_unambiguous(r[keyname] for r in rows)
        values[m]+=1; recordings[m].add(event["origin"])
        tasks[m].update(t["task"] for t in rows)
    return [dict(value=k,count=v,independent_origins=len(recordings[k]),tasks=len(tasks[k])) for k,v in
            sorted(values.items(),key=lambda item:(-item[1],item[0]))]


def _focus(outcome,category):
    if outcome=="missed" and category in ("filler","habit","repeat","stutter"):
        return "missed_"+category
    if category=="affirmation" and outcome in ("missed","overclean","wrong_replace","rewrite"):
        return "affirmation_error"
    if outcome=="overclean" and category in ("meaningful_content","meaningful_habit","emphasis"):
        return "meaningful_loss"
    return outcome


class Analytics:
    """Always calls the same Phase-05 audit and training gate within the current transaction."""
    def __init__(self,kb,db,audited=None):
        head,source,grouping=kb._audit(db) if audited is None else audited
        qualified=kb.training_rows(head,grouping)
        self.excluded={"holdout_active":sum(row["status"]=="active" and row["dataset"]!="train" for row in head),
                       "inactive":sum(row["status"]!="active" for row in head),"unverified_snapshot":0}
        task_info={r["id"]:dict(r) for r in _rows(db,"SELECT id,start_sec,end_sec FROM tasks",
                   {row["task_id"] for row in qualified},key_="id")}
        requested={r["case_id"] for r in qualified}
        run_sql="""SELECT x.case_id,a.id,a.mode,a.source_file_id,a.target_file_id,a.source_sha,a.target_sha
                   FROM case_analysis_runs x JOIN analysis_runs a ON a.id=x.run_id"""
        refs=defaultdict(dict)
        for r in _rows(db,run_sql,requested,key_="x.case_id"):
            refs[r["case_id"]][r["mode"]]=dict(r)
        run_ids={x["id"] for modes in refs.values() for x in modes.values() if x["mode"] in ("full_human","full_ai")}
        raw={r["id"]:(r["source_text"],r["target_text"]) for r in _rows(db,
             "SELECT id,source_text,target_text FROM analysis_runs",run_ids,key_="id")}
        self.entries={}
        self.proofs={}
        parents={}

        def base(n):
            parents.setdefault(n,n)
            p=n
            while parents[p]!=p:p=parents[p]
            while n!=p:
                k=parents[n];parents[n]=p;n=k
            return p

        def unify(a,b):
            a,b=base(a),base(b)
            if a!=b:parents[max(a,b)]=min(a,b)

        for row in qualified:
            c=source[row["case_id"]]
            if c["human_category"]=="mishearing" or c["human_outcome"]=="suspected_mishearing":
                self.excluded["unverified_snapshot"]+=1;continue
            proof=refs[c["id"]].get("full_human")
            f,h=c["spans"].get("full_verbatim"),c["spans"].get("human_corrected")
            def check(proof,f,h,target_role):
                if not proof or not f or not h or proof["id"] not in raw:return False
                a,b=raw[proof["id"]]; ff,hh=c["sources"]["full_verbatim"],c["sources"][target_role]
                return ((proof["source_file_id"],proof["source_sha"],proof["target_file_id"],proof["target_sha"])==
                        (ff["file_id"],ff["sha256"],hh["file_id"],hh["sha256"]) and
                        0<=f["start"]<=f["end"]<=len(a) and 0<=h["start"]<=h["end"]<=len(b) and
                        a[f["start"]:f["end"]]==f["text"] and b[h["start"]:h["end"]]==h["text"])
            if (not check(proof,f,h,"human_corrected") or
                (row["kind"]=="ai_error" and not check(refs[c["id"]].get("full_ai"),f,c["spans"].get("ai_cleaned"),"ai_cleaned"))):
                self.excluded["unverified_snapshot"]+=1;continue
            text=raw[proof["id"]][0]
            left=text[max(0,f["start"]-56):f["start"]]; right=text[f["end"]:f["end"]+60]
            phrase,feature=identify(f["text"],left,right,row["category"])
            scope=task_info[row["task_id"]]
            origin=grouping.root(row["origin_id"])
            # Coordinates are document offsets, optionally in a known whole/slice task scope, never audio alignment.
            doc_key="file:"+fingerprint([origin,proof["source_sha"],f["start"],f["end"],f["text"]])
            anchor="anchor:"+fingerprint([origin,scope["start_sec"],scope["end_sec"],f["start"],f["end"],left,f["text"],right])
            unify(doc_key,anchor)
            ref=dict(entry_id=row["entry_id"],revision_id=row["revision_id"],revision=row["revision"],kind=row["kind"],
                     review_id=row["review_id"],task=row["task_id"],origin=origin,origin_id=row["origin_id"],language=row["language"],
                     rule_version=row["rule_version"],category=row["category"],action=row["treatment"],
                     outcome=row["ai_outcome"] if row["kind"]=="ai_error" else None,
                     phrase=phrase,feature=feature,offset=[f["start"],f["end"]],scope=[scope["start_sec"],scope["end_sec"]],
                     sha256=proof["source_sha"], anchor=anchor, caption=c["origin_label"])
            self.entries[ref["entry_id"]]=ref
            self.proofs[ref["entry_id"]]=(row,c)
        self.events={}
        for ref in self.entries.values():
            event_id=base(ref.pop("anchor"));ref["event_key"]=event_id
            event=self.events.setdefault(event_id,dict(id=event_id,origin=ref["origin"],refs=[]))
            event["refs"].append(ref)
        self.groups=defaultdict(list)
        for e in self.events.values():
            winner=min(e["refs"],key=lambda r:(r["kind"]!="standard",r["entry_id"]))
            e["ref"]=winner
            e["action"]=_unambiguous(r["action"] for r in e["refs"])
            e["language"]=_unambiguous(r["language"] for r in e["refs"])
            e["feature"]=_unambiguous(r["feature"] for r in e["refs"])
            e["phrase"]=_unambiguous(r["phrase"] for r in e["refs"])
            if e["phrase"] not in ("unknown","mixed") and e["language"]!="mixed":
                self.groups[(e["phrase"],e["language"])].append(e)

    def evidence(self, entry):
        r=self.entries.get(entry)
        if r is None:raise ImportProblem("该案例当前不是有效训练证据。")
        row,case=self.proofs[entry]
        payload={k:v for k,v in self._payload(row,case).items()}
        payload.update(event_key=r["event_key"],recording_component=r["origin"],source_offsets=r["offset"],
                       task_slice=r["scope"],feature=r["feature"],phrase=r["phrase"])
        return payload

    @staticmethod
    def _payload(row,case):
        from engine.knowledge_store import Knowledge
        return Knowledge.payload(row,case)

    def stats(self):
        per={}; leaderboard={}
        for kind in ("standard","ai_error"):
            items=[(e,[r for r in e["refs"] if r["kind"]==kind]) for e in self.events.values()]
            items=[(e,rs) for e,rs in items if rs]
            per[kind]=dict(records=sum(len(rs) for _,rs in items),events=len(items),
                           independent_origins=len({e["origin"] for e,_ in items}),
                           **{name:_series(items,name) for name in
                              ("category","action","phrase","feature","language","rule_version","origin")})
            if kind=="ai_error":
                per[kind]["outcome"]=_series(items,"outcome")
                focused=defaultdict(list)
                for e,rs in items:
                    label=_unambiguous(_focus(r["outcome"],r["category"]) for r in rs)
                    focused[label].append((e,rs))
                for label,group in focused.items():
                    leaderboard[label]=dict(key=label,count=len(group),share=len(group)/len(items),
                        independent_origins=len({e["origin"] for e,_ in group}),
                        tasks=len({t["task"] for e,rs in group for t in rs}))
        return dict(version=VERSION,active_records=len(self.entries),distinct_events=len(self.events),
                    independent_origins=len({e["origin"] for e in self.events.values()}),tracks=per,excluded=self.excluded,
                    errors=sorted(leaderboard.values(),key=lambda r:(-r["count"],r["key"])),
                    ai_denominator=per["ai_error"]["events"],metric_scope="recorded_error_events_not_performance_rate")

    def repeated_errors(self):
        found=defaultdict(dict)
        for event in self.events.values():
            error_refs=[x for x in event["refs"] if x["kind"]=="ai_error"]
            if not error_refs or event["phrase"] in ("unknown","mixed"):continue
            category=_unambiguous(_focus(r["outcome"],r["category"]) for r in error_refs)
            found[(event["phrase"],event["language"],category)][event["id"]]=(event["origin"],{x["task"] for x in error_refs})
        rows=[]
        for (phrase,lang,category),variants in found.items():
            tasks=set().union(*(item[1] for item in variants.values()))
            if len(tasks)>1 and len(variants)>1:
                rows.append(dict(phrase=phrase,language=lang,error=category,events=len(variants),tasks=len(tasks),
                                 independent_origins=len({r[0] for r in variants.values()})))
        return sorted(rows,key=lambda r:(-r["tasks"],-r["events"],r["phrase"],r["error"]))

    def matching_error(self,name):
        return {e["id"] for e in self.events.values() if
                _unambiguous(_focus(r["outcome"],r["category"]) for r in e["refs"] if r["kind"]=="ai_error")==name}

    def contrasts(self):
        rows=[]
        for (phrase,language),events in self.groups.items():
            actions=Counter(e["action"] for e in events)
            matrix=defaultdict(set)
            for e in events:matrix[e["feature"]].add(e["action"])
            rows.append(dict(phrase=phrase,language=language,events=len(events),delete=actions["delete"],keep=actions["keep"],
                             normalize=actions["normalize"],mixed=actions["mixed"],origins=len({e["origin"] for e in events}),
                             same_context_conflict=actions["mixed"]>0 or any(len(v)>1 for v in matrix.values()),
                             contexts=sorted(matrix),contrast=actions["delete"]>0 and actions["keep"]>0))
        return sorted(rows,key=lambda r:(-r["events"],r["phrase"],r["language"]))

    def rules(self,limits,phrase=None):
        for (term,lang),events in sorted(self.groups.items()):
            if phrase is not None and term!=phrase:continue
            buckets=defaultdict(list)
            for e in events:buckets[e["feature"]].append(e)
            for feature,observations in sorted(buckets.items()):
                if feature=="mixed":continue
                for action in sorted({o["action"] for o in observations}.intersection(ACTIONS)):
                    supports=[e for e in observations if e["action"]==action]
                    counters=[e for e in events if e["action"]!=action]
                    yield self.rule_model(term,lang,feature,action,supports,counters,limits)

    @staticmethod
    def rule_model(phrase,language,feature,action,supports,counters,limits):
        counter=Counter(e["origin"] for e in supports)
        count=sum(min(v,limits["cap"]) for v in counter.values())
        conflict=any(e["feature"] in (feature,"mixed") for e in counters)
        state="conflict" if conflict else "observation" if (feature in ("other","plain_repeat") or
             count<limits["samples"] or len(counter)<limits["origins"]) else "eligible"
        return dict(phrase=phrase,language=language,feature=feature,action=action,support=supports,counter=counters,
            events=len(supports),effective_samples=count,independent_origins=len(counter),conflict=conflict,state=state,
            thresholds=limits,wording=feature_text(phrase,feature,action))
