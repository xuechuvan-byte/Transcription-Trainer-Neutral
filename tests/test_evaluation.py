import json
from pathlib import Path
import pytest
from engine.eval_metrics import annotations,score
from engine.eval_store import Evaluation,DEFAULT
from engine.ingest import ImportProblem
from engine.library import Library
from engine.migrate_analysis import migrate as a
from engine.migrate_review import migrate as b
from engine.migrate_knowledge import migrate as c
from engine.migrate_patterns import migrate as d
from test_prompt import baseline,examples
from test_review import seed

FULL="Um, I never agreed."
GOLD="I never agreed."
MARK=[dict(start=0,end=4,action="delete",reason="合成的独立停顿")]

@pytest.fixture
def fixture(tmp_path):
    lib=Library(tmp_path/"eval")
    a(lib.db,"up");b(lib.db,"up");c(lib.db,"up");d(lib.db,"up")
    e=Evaluation(lib);bid=baseline(e.prompts);examples(e.prompts);gid=e.prompts.generate(bid,"global")
    task,files=seed(lib,"T991019",(FULL,None,GOLD))
    return e,bid,gid,task,files

def frozen(fixture):
    e,b,g,t,files=fixture
    o=e.prompts.patterns.kb.groups()
    root=next(x["origin_id"] for x in o if "T991019" in x["label"])
    e.prompts.kb.assign(root,"test","独立评估合成录音分组。")
    e.setup(t,MARK,True)
    return e.freeze([t],b,g,model="模拟模型",conditions="一致的纯文本条件",thresholds=DEFAULT,confirmed=True,simulated=True)

def test_metrics_and_fidelity():
    marks=annotations(FULL,GOLD,MARK)
    m=score(FULL,GOLD,GOLD,marks)
    assert m["metrics"]["precision"]==m["metrics"]["recall"]==m["metrics"]["f1"]==1
    assert score(FULL,GOLD,FULL,marks)["metrics"]["missed"]==1
    assert score(FULL,GOLD,FULL,marks)["metrics"]["precision"] is None
    wrong=score(FULL,GOLD,"I agreed.",marks)
    assert wrong["metrics"]["overdelete"]==1/3 and "negation" in wrong["flags"]
    assert score("Yes.","Yes.","Yes.",[])["metrics"]["recall"] is None

def test_exclusion_and_normalization():
    source="Yeah, unclear. Work."
    target="Yes, [unknown]. Work."
    marks=annotations(source,target,[dict(start=0,end=4,action="normalize",target="Yes",reason="肯定"),
                dict(start=6,end=13,action="exclude",target="[unknown]",reason="听不清")])
    res=score(source,target,target,marks)
    assert res["metrics"]["normalization"]==1 and res["excluded_ranges"]==1 and res["counts"]["excluded"]>0
    with pytest.raises(ImportProblem):annotations(source,target,[])

def test_dataset_freeze_blind_binding_pairing_and_export(fixture):
    e,_,_,t,files=fixture
    with pytest.raises(ImportProblem):e.setup(t,MARK,True)
    trial=frozen(fixture)
    visible=e.rows(trial)
    assert all("arm" not in x for x in visible) and len(visible)==3
    for r in e.rows(trial,False):
        pack=e.packet(r["id"])
        assert FULL in pack["text"] and MARK[0]["reason"] not in pack["text"]
        assert GOLD not in pack["text"].replace(FULL,"")
        with pytest.raises(ImportProblem):e.packet(r["id"],True,True)
        with pytest.raises(ImportProblem):e.put(r["id"],"wrong",GOLD)
        e.put(r["id"],pack["input_sha256"],GOLD if r["arm"]!="A" else FULL)
        with pytest.raises(ImportProblem):e.put(r["id"],pack["input_sha256"],GOLD)
        assert "arm" not in e.blind(r["id"])
        e.review(r["id"],"correct" if r["arm"]!="A" else "error","模拟人工复核。")
    report=e.aggregate(trial)
    assert report["complete_ABC"]==1 and report["comparisons"]["B"]["pairs"]==1
    assert len(report["comparisons"]["B"]["by_recording"])==1
    assert report["comparisons"]["B"]["status"]=="不判定优于基线"
    path=Path(e.report(trial,confirmed=True)["path"])
    assert FULL not in path.read_text(encoding="utf-8")
    e.exposed(trial)

def test_timer_and_blind_alternative_revoke(fixture):
    e,_,_,_,files=fixture;trial=frozen(fixture)
    r=e.rows(trial)[0]["id"];p=e.packet(r)
    e.put(r,p["input_sha256"],GOLD)
    e.timer(r,"start");e.timer(r,"pause");e.timer(r,"resume");assert e.timer(r,"end")>=0
    e.review(r,"acceptable","另一个合成处理可以接受。")
    assert e.aggregate(trial)["missing"]==2
    e.lib.update_metadata(files["human_corrected"],"en","pending","合成撤权")
    assert e.aggregate(trial)["invalid"]==1
    with pytest.raises(ImportProblem):e.packet(r)
    with pytest.raises(ImportProblem):e.blind(r)

def test_packet_does_not_open_human_gold(fixture,monkeypatch):
    e,_,_,_,files=fixture; trial=frozen(fixture)
    forbidden=next(f["local_path"] for f in e.lib.files() if f["id"]==files["human_corrected"])
    original=e.lib._blob_path
    def guarded(path):
        assert path!=forbidden
        return original(path)
    monkeypatch.setattr(e.lib,"_blob_path",guarded)
    for row in e.rows(trial):
        assert GOLD not in e.packet(row["id"])["text"].replace(FULL,"")


def test_recording_reuse_is_not_unseen(fixture):
    e,_,_,_,_=fixture
    first=frozen(fixture);e.exposed(first)
    second=frozen(fixture)
    assert e.aggregate(second)["previously_used_for_tuning"]