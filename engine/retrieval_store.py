"""On-device retrieval. The sidecar accelerates search, never confers eligibility."""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections import Counter,defaultdict
from pathlib import Path

from rapidfuzz import fuzz

from engine.ingest import TEXT_MAX,ImportProblem,parse_text
from engine.knowledge_groups import Grouping
from engine.knowledge_store import Knowledge,dumps,fingerprint
from engine.library import now
from engine.pattern_analysis import Analytics,FEATURES
from engine.pattern_store import Patterns
from engine.retrieval_index import LANES,SearchIndex,VERSION
from engine.retrieval_text import CUE_CATEGORIES,code,compact,core,language,norm,objects,tokens

WEIGHTS=dict(phrase=.30,context=.19,fts=.08,language=.065,category=.065,syntax=.10,action=.045,
             quality=.025,version=.02,rule=.04,diversity=.06)
WEIGHT_ZH={"phrase":"短语","context":"前后文","fts":"索引匹配","language":"语言","category":"清理类别",
           "syntax":"语境线索","action":"处理动作","quality":"已审核","version":"规则版本","rule":"人工已确认规律","diversity":"来源多样性"}
LANG=("any","en","zh","zh-en","unknown")
EXT_SCOPE="gpt_reference"
MAX_TEXT=50_000


def settings(max_results=20,max_per_phrase=6,max_per_origin=2,max_text=18000,min_score=.23,
             balance=True,language_filter="any",dedup="event",weights=None):
    for n,lo,hi in ((max_results,1,60),(max_per_phrase,1,20),(max_per_origin,1,12),(max_text,20,MAX_TEXT)):
        if type(n) is not int or not lo<=n<=hi:raise ImportProblem("检索数量或最大文本长度超出允许范围。")
    if not isinstance(min_score,(int,float)) or not math.isfinite(min_score) or not 0<=min_score<=1:
        raise ImportProblem("最低相关性须在 0 与 1 之间。")
    if language_filter not in LANG or dedup not in ("event","source_phrase") or type(balance) is not bool:
        raise ImportProblem("语言、正反平衡或去重设置无效。")
    if weights is None:weights=dict(WEIGHTS)
    elif not isinstance(weights,dict) or set(weights)!=set(WEIGHTS) or any(
            type(x) not in (int,float) or not math.isfinite(x) or not 0<=x<=10 for x in weights.values()):
        raise ImportProblem("权重需覆盖全部因素，调整值应在 0–10 之间。")
    if sum(weights.values())<=0:raise ImportProblem("至少需要一个非零排序权重。")
    return dict(max_results=max_results,max_per_phrase=max_per_phrase,max_per_origin=max_per_origin,max_text=max_text,
                min_score=float(min_score),balance=balance,language_filter=language_filter,dedup=dedup,weights=weights)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sets(a,b):
    return len(a&b)/max(1,len(a|b))


class Retrieval:
    def __init__(self,library,allow_fts=True):
        self.lib=library
        self.kb=Knowledge(library)
        self.patterns=Patterns(library)
        path=(library.root/"database"/"retrieval.sqlite3").resolve()
        if not path.is_relative_to(library.root/"database"):
            raise ImportProblem("索引路径超出项目数据库目录。")
        self.index=SearchIndex(path,allow_fts=allow_fts)

    def list_tasks(self):
        with self.lib.connect() as db:
            return [dict(r) for r in db.execute("""SELECT t.id,t.start_sec,t.end_sec,g.source_number,f.original_name
                         FROM tasks t JOIN recording_groups g ON g.id=t.group_id JOIN files f ON f.task_id=t.id
                         WHERE f.kind='full_verbatim' AND f.status IN ('auto','manual') ORDER BY t.id DESC""")]

    @staticmethod
    def _tasks(db):
        # Identity metadata only; no transcript content or previews from other roles.
        return {r["id"]:dict(r) for r in db.execute("""SELECT t.id,t.group_id,x.origin_id,
                  a.sha256 AS audio_sha,f.sha256 AS full_sha FROM tasks t
                  LEFT JOIN task_recording_origins x ON x.task_id=t.id
                  LEFT JOIN files a ON a.task_id=t.id AND a.kind='audio'
                  LEFT JOIN files f ON f.task_id=t.id AND f.kind='full_verbatim'""")}

    def _full(self,db,task):
        r=db.execute("""SELECT f.id,f.sha256,f.encoding,f.extension,f.authorization,b.local_path
                        FROM files f JOIN blobs b ON b.sha256=f.sha256 WHERE f.task_id=?
                        AND f.kind='full_verbatim' AND f.status IN ('auto','manual')""",(task,)).fetchone()
        if r is None:raise ImportProblem("所选任务没有匹配的 Full Verbatim；不会尝试读取人工稿或 AI Clean。")
        file=self.lib._blob_path(r["local_path"])
        try:
            with file.open("rb") as handle:raw=handle.read(TEXT_MAX+1)
        except OSError as err:raise ImportProblem("所选 Full Verbatim 无法读取。") from err
        if len(raw)>TEXT_MAX or hashlib.sha256(raw).hexdigest()!=r["sha256"]:
            raise ImportProblem("所选 Full Verbatim 的实有文件或 SHA-256 已变化。")
        return parse_text(raw,r["extension"],r["encoding"] if r["encoding"]!="docx" else "auto")[0],dict(r)

    def full_query(self,task):
        with self.lib.connect() as db:
            return self._full(db,task)[0]

    @staticmethod
    def _section(text,pick,maximum):
        if not isinstance(text,str) or len(text)>1_000_000:raise ImportProblem("只接受有效文本，全文输入不可超过 1,000,000 字符；建议分段。")
        if isinstance(pick,str):
            if not pick or text.find(pick)<0:raise ImportProblem("选中片段必须逐字出现在当前原文。")
            a=text.find(pick)
            if text.find(pick,a+1)>=0:
                raise ImportProblem("选段在原文出现多次，请改用明确字符坐标。")
            b=a+len(pick)
        elif pick is None:a,b=0,len(text)
        elif isinstance(pick,(list,tuple)) and len(pick)==2 and all(type(n) is int for n in pick):
            a,b=pick
        else:raise ImportProblem("选段必须是原文或有效的字符区间。")
        if not 0<=a<b<=len(text) or not text[a:b].strip():raise ImportProblem("没有有效待检索内容。")
        if b-a>maximum:raise ImportProblem(f"查询超过 {maximum} 字符；未截断，请选段或调整上限。")
        return text[a:b],(a,b)

    def _input(self,db,task,manual,selection,opts):
        if task is not None:
            if type(task) is not int:raise ImportProblem("任务 ID 无效。")
            full,file=self._full(db,task)
        else:
            full,file=manual,None
        selected,where=self._section(full,selection,opts["max_text"])
        return dict(task_id=task,text=selected,selection=list(where),file=file,digest=_sha(selected))

    def _scope(self,db,queries,excluded_origins):
        known=Grouping(db)
        tasks=self._tasks(db)
        if any(type(o) is not int or o not in known.origins for o in excluded_origins):
            raise ImportProblem("排除的真实录音来源不存在。")
        roots={known.root(o) for o in excluded_origins}
        direct={q["task_id"] for q in queries if q["task_id"] is not None}
        known_groups=set();audio=set();full=set()
        for t in direct:
            m=tasks.get(t)
            if not m:raise ImportProblem("待检索任务已不存在。")
            if m["origin_id"] is not None:roots.add(known.root(m["origin_id"]))
            known_groups.add(m["group_id"])
            if m["audio_sha"]:audio.add(m["audio_sha"])
            if m["full_sha"]:full.add(m["full_sha"])
        # Expand through stage-05 family plus metadata aliases, without reading any answer.
        old=None; forbidden=set()
        while old!=(len(roots),len(known_groups),len(audio),len(full),len(forbidden)):
            old=(len(roots),len(known_groups),len(audio),len(full),len(forbidden))
            for t,row in tasks.items():
                group=known.root(row["origin_id"])
                if (t in direct or group is not None and group in roots or row["group_id"] in known_groups
                        or row["audio_sha"] in audio or row["full_sha"] in full):
                    forbidden.add(t);known_groups.add(row["group_id"])
                    if group is not None:roots.add(group)
                    if row["audio_sha"]:audio.add(row["audio_sha"])
                    if row["full_sha"]:full.add(row["full_sha"])
        return set(tasks)-forbidden,forbidden,roots

    def _snapshot(self,db,queries,excluded_origins):
        allowed,forbidden,roots=self._scope(db,queries,excluded_origins)
        audit=self.kb._audit(db,retrieval_tasks=allowed)
        analytics=Analytics(self.kb,db,audited=audit)
        # A source exclusion must not cause writes to globally reviewed Phase-06 rules.
        # If a TRAIN source was purposely excluded, we also avoid claiming global rule standing
        # without examining that source's answers. In that case the query still uses other cases.
        suppressed_train=any(r["saved_dataset"]=="train" and r["task_id"] in forbidden for r in audit[0])
        rules=[] if suppressed_train else [r for r in self.patterns._refresh(db,analytics,record=False)
                                            if r["health"]=="eligible" and r["human_state"]=="confirmed"]
        return analytics,rules,forbidden,roots,suppressed_train

    @staticmethod
    def _make_fields(analytics,eid,r):
        _,c=analytics.proofs[eid]
        source=c["spans"]["full_verbatim"]
        phrase=(r["phrase"] or "")+" "+source["text"]
        context=source["before"]+" "+source["text"]+" "+source["after"]
        return compact(phrase,maximum=140),compact(context,maximum=450)

    def _sync(self,ix,snapshot,rebuild=False):
        docs={}
        old={x["entry"]:x["signature"] for x in ix.execute("SELECT entry,signature FROM search_docs")}
        meta=dict(ix.execute("SELECT name,value FROM search_meta"))
        force=rebuild or meta.get("version")!=VERSION or meta.get("mode")!=("fts5" if self.index.has_fts else "fallback")
        for key,r in snapshot.entries.items():
            sig=fingerprint([VERSION,r["revision_id"],r["sha256"],r["offset"],r["category"],r["phrase"],r["language"],r["action"]])
            phrase,context="",""
            if force or old.get(key)!=sig:
                phrase,context=self._make_fields(snapshot,key,r)
            docs[key]=dict(signature=sig,phrase=phrase,context=context,action=r["action"],language=r["language"])
        return self.index.sync(ix,docs,rebuild)

    def rebuild(self):
        with self.lib.connect(write=True) as db,self.index.connect(write=True) as ix:
            snap,_,_,_,_=self._snapshot(db,[],[])
            return self._sync(ix,snap,True)

    @staticmethod
    def _rule_scope(obj,rules):
        return [r for r in rules if r["phrase"]==obj["term"] and r["feature"]==obj["feature"]
                and obj["language"] in (r["language"],"unknown","zh-en")]

    def _factors(self,obj,candidate,source,rank_quality,rules):
        term=obj["term"]
        raw=norm(source["text"]); stored=candidate["phrase"] or ""
        expected=core(term) or set(tokens(term,include_stops=True))
        if not expected:return None
        observed=core(raw+" "+stored)|set(tokens(raw+" "+stored,include_stops=True))
        overlap=expected&observed
        if not overlap:return None
        phrase=(1.0 if stored==term or raw==term else min(.97,.63*len(overlap)/len(expected)+
                .34*fuzz.ratio(term,stored or raw[:90])/100))
        if phrase<.36:return None
        query_context=norm(obj["before"]+" "+obj["text"]+" "+obj["after"])
        context=norm(source["before"]+" "+source["text"]+" "+source["after"])
        context_score=.52*fuzz.ratio(query_context,context)/100+.48*_sets(core(query_context),core(context))
        lang=.6 if candidate["language"]=="unknown" or obj["language"]=="unknown" else (
            1.0 if obj["language"]==candidate["language"] else .78 if "zh-en" in (obj["language"],candidate["language"]) else .20)
        syntax=1.0 if obj["feature"]==candidate["feature"] and obj["feature"]!="other" else (
            .54 if "other" in (obj["feature"],candidate["feature"]) else .30)
        category=1.0 if candidate["category"] in CUE_CATEGORIES.get(obj["cue"],set()) else .45
        leaning={"lexical_question":"keep","lexical_complement":"keep","emphatic_repeat":"keep","discourse_boundary":"delete",
                 "turn_repeat":"delete","filler_boundary":"delete","affirmative_response":"normalize"}.get(obj["feature"])
        return dict(phrase=phrase,context=context_score,fts=rank_quality,language=lang,category=category,syntax=syntax,
                    action=(1.0 if candidate["action"]==leaning else .62 if leaning else .72),
                    quality=1.0,version=1.0,rule=1.0 if any(r["action"]==candidate["action"] for r in rules) else 0.0)

    def _score(self,ix,snap,cues,opts,rules,visible,omitted):
        weights=opts["weights"]; denominator=sum(weights.values())
        pool=[]
        by=defaultdict(list)
        cap=max(24,min(144,opts["max_results"]*5))
        for obj in cues:
            terms=sorted(core(obj["term"]) or set(tokens(obj["term"],include_stops=True)))
            # Keep the query term first; contextual hints cannot crowd it out.
            extra=list(sorted(core(obj["before"]+" "+obj["after"])))
            encoded=list(dict.fromkeys(code(t) for t in terms[:18]+extra[:24]))
            applicable=self._rule_scope(obj,rules)
            for lane in LANES:
                subset=self.index.candidates(ix,encoded,lane,cap)
                maximum=max((score for _,score in subset),default=0.0)
                for eid,value in subset:
                    if eid not in snap.entries or eid in omitted or (visible is not None and eid not in visible):
                        continue
                    ref=snap.entries[eid]; row,case=snap.proofs[eid]
                    if opts["language_filter"]!="any" and row["language"]!=opts["language_filter"]:continue
                    if visible is not None and row["revision_id"]!=visible[eid]:continue
                    factors=self._factors(obj,ref,case["spans"]["full_verbatim"],value/maximum if maximum else 0.,applicable)
                    if factors is None:continue
                    base=sum(v*weights[k] for k,v in factors.items())/denominator
                    if base+weights["diversity"]/denominator<opts["min_score"]:continue
                    item=dict(entry_id=eid,revision_id=row["revision_id"],event_key=ref["event_key"],
                              origin=ref["origin"],kind=ref["kind"],action=lane,object_id=obj["id"],term=obj["term"],
                              base=base,factors=factors)
                    pool.append(item);by[(obj["id"],lane)].append(item)
        chosen=[]; origins=Counter(); terms=Counter(); used=set(); unique=set()
        def score(item):
            return item["base"]+weights["diversity"]/(denominator*(1+origins[item["origin"]]))
        def qualify(item):
            if item["entry_id"] in used or item["event_key"] in unique or origins[item["origin"]]>=opts["max_per_origin"]:return False
            if terms[item["term"]]>=opts["max_per_phrase"] or score(item)<opts["min_score"]:return False
            if opts["dedup"]=="source_phrase" and (item["origin"],item["term"],item["action"]) in unique:return False
            return True
        def prefer(items):
            return sorted((r for r in items if qualify(r)),key=lambda r:(-score(r),r["kind"]!="ai_error",r["entry_id"],r["object_id"]))
        def add(item):
            total=score(item)
            value=1/(1+origins[item["origin"]])
            f=dict(item["factors"],diversity=value)
            contrib={k:round(v*weights[k]/denominator,4) for k,v in f.items()}
            chosen.append(dict(item,score=round(total,4),factors={k:round(v,4) for k,v in f.items()},
                               contributions=contrib,weights={k:round(v/denominator,4) for k,v in weights.items()}))
            used.add(item["entry_id"]);unique.add(item["event_key"])
            unique.add((item["origin"],item["term"],item["action"]))
            origins[item["origin"]]+=1;terms[item["term"]]+=1
        if opts["balance"]:
            # Reserve one case in each available action before allocating by individual cue.
            for lane in ("delete","keep","normalize"):
                if len(chosen)>=opts["max_results"]:break
                ranked=prefer([r for obj in cues for r in by[(obj["id"],lane)]])
                if ranked:add(ranked[0])
            for obj in cues:
                for lane in ("delete","keep","normalize"):
                    if len(chosen)>=opts["max_results"]:break
                    if any(x["object_id"]==obj["id"] and x["action"]==lane for x in chosen):continue
                    ranked=prefer(by[(obj["id"],lane)])
                    if ranked:add(ranked[0])
        while len(chosen)<opts["max_results"]:
            ranked=prefer(pool)
            if not ranked:break
            add(ranked[0])
        return sorted(chosen,key=lambda item:(-item["score"],item["entry_id"]))

    def _render_result(self,ix,snap,rules,query,opts,index_info,forbidden,roots,suppressed,visible=None,omitted=(),rule_pin=None):
        cues=objects(query["text"],query["selection"][0])
        scored=self._score(ix,snap,cues,opts,rules,visible,set(omitted))
        selected=[];support=defaultdict(set)
        for item in scored:
            source=snap.evidence(item["entry_id"])
            score_summary={k:item[k] for k in ("entry_id","revision_id","event_key","origin","object_id","term","action","score","factors","contributions","weights")}
            selected.append(dict(score_summary,evidence=source))
            support[item["object_id"]].add(item["action"])
        confirmed={}
        for obj in cues:
            for r in self._rule_scope(obj,rules):
                if rule_pin is not None and (r["id"],r["version_id"]) not in rule_pin:continue
                confirmed[r["id"]]=dict(id=r["id"],version=r["revision"],version_id=r["version_id"],phrase=r["phrase"],
                    language=r["language"],feature=r["feature"],action=r["action"],conditions=r["wording"],
                    evidence_ids=sorted(x["entry_id"] for side in r["live"].values() for x in side),
                    support_origins=r["numbers"]["origins"],rule_version=r["engine_version"],state="human_confirmed_current")
        notices=[]
        if not snap.entries:notices.append("没有本轮可检索的有效训练案例（含同源排除）。")
        elif not selected:notices.append("没有达到相关性阈值且符合限制的案例；未补入无关条目。")
        for obj in cues:
            acts=support[obj["id"]]
            if not {"delete","keep"}<=acts:
                notices.append(f"「{obj['term']}」删除与保留对照不足或受数量/来源限额影响，不生成强制删除建议。")
        if query["task_id"] is None:
            notices.append("手输文本未绑定录音，只能排除明确指定的来源；不能声称已识别未知跨源同录。")
        if suppressed:notices.append("本轮排除了与查询相关的训练来源；为避免读取其答案，未使用需全局复核的阶段06规则。")
        return dict(task_id=query["task_id"],query_text=query["text"],query_span=query["selection"],query_digest=query["digest"],
                    query_file_id=query["file"]["id"] if query["file"] else None,
                    query_file_sha=query["file"]["sha256"] if query["file"] else None,
                    objects=cues,cases=selected,rules=sorted(confirmed.values(),key=lambda r:r["id"]),
                    notices=notices,settings=opts,index=dict(index_info,mode="fts5" if self.index.has_fts else "fallback"),excluded_tasks=len(forbidden),excluded_origins=sorted(roots),
                    ranking_notice="相关性分值是本地排序依据，不是准确率或正确概率。")

    def _new(self,queries,opts,excluded_origins):
        with self.lib.connect(write=True) as db,self.index.connect(write=True) as ix:
            material=[self._input(db,*q,opts) for q in queries]
            snap,rules,forbidden,roots,suppressed=self._snapshot(db,material,excluded_origins)
            sync=self._sync(ix,snap)
            results=[]
            for q in material:
                result=self._render_result(ix,snap,rules,q,opts,sync,forbidden,roots,suppressed)
                ident=str(uuid.uuid4());result["history_id"]=ident
                pins=[{k:x[k] for k in ("entry_id","revision_id","object_id","score","factors","contributions")} for x in result["cases"]]
                rule_pins=[[r["id"],r["version_id"]] for r in result["rules"]]
                # Retain query fingerprints and coordinates only, never raw query/answer in history.
                ix.execute("INSERT INTO search_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ident,now(),q["task_id"],result["query_file_id"],result["query_file_sha"],q["digest"],dumps(q["selection"]),
                     dumps(opts),dumps(dict(origins=list(excluded_origins),tasks=[m["task_id"] for m in material if m["task_id"] is not None])),
                     dumps(pins),dumps(rule_pins),result["index"]["mode"]))
                results.append(result)
            return results

    def search(self,manual=None,*,task=None,selection=None,options=None,exclude_origins=()):
        opts=settings(**(options or {}))
        return self._new([(task,manual,selection)],opts,tuple(dict.fromkeys(exclude_origins)))[0]

    def batch(self,tasks,*,options=None,exclude_origins=()):
        ids=list(dict.fromkeys(tasks))
        if not 1<=len(ids)<=20:raise ImportProblem("批量仅接受 1–20 个已匹配 Full 的任务。")
        return self._new([(tid,None,None) for tid in ids],settings(**(options or {})),tuple(dict.fromkeys(exclude_origins)))

    def history(self):
        with self.index.connect() as ix:
            return [dict(id=r["id"],created_at=r["created_at"],task_id=r["task_id"],index_mode=r["index_mode"],
                         originally_matched=len(json.loads(r["result_json"])),requires_original_input=r["task_id"] is None)
                    for r in ix.execute("SELECT id,created_at,task_id,index_mode,result_json FROM search_history ORDER BY created_at DESC,rowid DESC LIMIT 150")]

    def _reopen(self,db,ix,ident,manual,omitted=()):
        old=ix.execute("SELECT * FROM search_history WHERE id=?",(ident,)).fetchone()
        if old is None:raise ImportProblem("检索历史不存在。")
        opts=settings(**json.loads(old["settings_json"]));span=json.loads(old["selection_json"])
        q=self._input(db,old["task_id"],manual,span,opts)
        if q["digest"]!=old["query_digest"] or (q["file"] and (q["file"]["id"],q["file"]["sha256"])!=(old["file_id"],old["file_sha"])):
            raise ImportProblem("原始查询或 Full 文件已变更；旧历史不显示，请使用当前原文重新检索。")
        exclusions=json.loads(old["excludes_json"])
        peers=[dict(task_id=t) for t in exclusions["tasks"] if t!=q["task_id"]]
        snap,rules,forbidden,roots,suppressed=self._snapshot(db,[q,*peers],exclusions["origins"])
        sync=self._sync(ix,snap)
        pins={x["entry_id"]:x["revision_id"] for x in json.loads(old["result_json"])}
        result=self._render_result(ix,snap,rules,q,opts,sync,forbidden,roots,suppressed,pins,omitted,
                                   {tuple(r) for r in json.loads(old["rules_json"])})
        result.update(history_id=ident,original_count=len(pins))
        if len(result["cases"])<len(pins):
            result["notices"].append("历史结果中的失效、授权变化、版本变化、手动排除或不再符合阈值的案例未显示。")
        return q,result

    def reopen(self,ident,manual=None,omitted=()):
        with self.lib.connect(write=True) as db,self.index.connect(write=True) as ix:
            _,result=self._reopen(db,ix,ident,manual,omitted)
            return result
