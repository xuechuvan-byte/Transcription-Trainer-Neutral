"""Split assignment is one per independently confirmed recording component."""
from __future__ import annotations

import random
from collections import defaultdict

from engine.ingest import ImportProblem
from engine.library import now

SPLITS=("train","validation","test")
SPLIT_ZH={"train":"训练集","validation":"验证集","test":"测试集"}


class Grouping:
    def __init__(self,db):
        self.origins={r["id"]:r["label"] for r in db.execute("SELECT id,label FROM recording_origins")}
        self.parents={n:n for n in self.origins}

        def union(a,b):
            a,b=self.root(a),self.root(b)
            if a!=b:self.parents[max(a,b)]=min(a,b)

        for pair in db.execute("SELECT first_id,second_id FROM kb_origin_aliases"):
            union(pair[0],pair[1])
        # Legacy related cuts and byte-identical source audio are conservative fences,
        # not proof of provenance or substitutes for a human origin confirmation.
        first={}
        for row in db.execute("""SELECT x.origin_id,t.group_id,f.sha256 FROM task_recording_origins x
           JOIN tasks t ON t.id=x.task_id LEFT JOIN files f ON f.task_id=x.task_id AND f.kind='audio'"""):
            refs=[("cuts",row["group_id"])]
            if row["sha256"]: refs.append(("audio",row["sha256"]))
            for ref in refs:
                union(row["origin_id"],first.setdefault(ref,row["origin_id"]))
        self.components=defaultdict(list)
        for n in sorted(self.origins):self.components[self.root(n)].append(n)
        self.assigned={r["origin_id"]:r["dataset"] for r in db.execute("SELECT origin_id,dataset FROM kb_allocations")}
        self.splits={group:{self.assigned[o] for o in members if o in self.assigned}
                     for group,members in self.components.items()}

    def root(self,n):
        if n not in self.parents:return None
        p=n
        while self.parents[p]!=p:p=self.parents[p]
        while n!=p:
            following=self.parents[n]
            self.parents[n]=p
            n=following
        return p

    def dataset(self, origin):
        root=self.root(origin)
        options=self.splits.get(root,set())
        if len(options)>1:
            return None,"origin_split_conflict"
        if origin not in self.assigned:
            return None,"no_dataset"
        return self.assigned[origin],None

    def rows(self):
        return [dict(origin_id=o,label=self.origins[o],component_id=self.root(o),dataset=self.assigned.get(o),
                     conflict=len(self.splits[self.root(o)])>1,related=len(self.components[self.root(o)]))
                for o in sorted(self.origins)]


def _require_reason(reason):
    if not isinstance(reason,str) or not (8<=len(reason.strip())<=2000):
        raise ImportProblem("请提供 8–2000 字符的人工依据。")
    return reason.strip()


def record_assignments(db,targets,reason,seed=None):
    reason=_require_reason(reason)
    previous={row["origin_id"]:row["dataset"] for row in db.execute("SELECT origin_id,dataset FROM kb_allocations")}
    leaving={o for o,split in targets.items() if previous.get(o)=="test" and split!="test"}
    if leaving:
        from pathlib import Path
        from contextlib import closing
        import json
        from engine.migrate_analysis import open_existing
        home=Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
        evaluation=home/"evaluation.sqlite3"
        if evaluation.is_file():
            with closing(open_existing(evaluation,"ro")) as ev:
                used={sample["proof"]["origin"] for row in ev.execute("SELECT frozen FROM trials")
                      for sample in json.loads(row[0])["samples"].values()}
            g=Grouping(db); used_roots={g.root(o) for o in used}
            requested={o for o in leaving if g.root(o) in used_roots}
            if requested:
                ledger=home/"workflow.sqlite3"
                if not ledger.is_file():raise ImportProblem("已有冻结试验的录音不得直接改变用途。")
                with closing(open_existing(ledger,"ro")) as work:
                    retired={row[0] for row in work.execute("SELECT origin FROM retired_origins")}
                if any(g.root(o) not in {g.root(x) for x in retired} for o in requested):
                    raise ImportProblem("先明确退役冻结试验录音。")
                replacement={g.root(o) for o,v in previous.items() if v=="test" and targets.get(o,"test")=="test"}-used_roots
                if not replacement:raise ImportProblem("先保留至少一个独立未见的测试录音组。")
    changed=0
    for oid,group in sorted(targets.items()):
        if group not in SPLITS: raise ImportProblem("未知数据集归属。")
        if previous.get(oid)==group: continue
        stamp=now()
        db.execute("""INSERT INTO kb_allocations VALUES(?,?,?) ON CONFLICT(origin_id)
                   DO UPDATE SET dataset=excluded.dataset,updated_at=excluded.updated_at""",(oid,group,stamp))
        db.execute("""INSERT INTO kb_allocation_history(origin_id,previous_dataset,dataset,seed,reason,at)
                   VALUES(?,?,?,?,?,?)""",(oid,previous.get(oid),group,seed,reason,stamp))
        changed+=1
    return changed


def seeded_plan(groups,seed):
    if type(seed) is not int or not (0<=seed<=2**31-1):
        raise ImportProblem("随机种子必须是 0–2147483647 的整数。")
    components=sorted(groups.components)
    n=len(components)
    if n<10:return dict(groups=n,seed=seed,counts={},targets={},small=True)
    random.Random(seed).shuffle(components)
    floors=[n*r//10 for r in (8,1,1)]
    order=sorted(range(3),key=lambda i: (-(n*(8,1,1)[i]%10),i))
    for index in order[:n-sum(floors)]:floors[index]+=1
    output={}
    cursor=0
    for label,count in zip(SPLITS,floors):
        for comp in components[cursor:cursor+count]:
            for origin in groups.components[comp]:output[origin]=label
        cursor+=count
    return dict(groups=n,seed=seed,counts=dict(zip(SPLITS,floors)),targets=output,small=False)
