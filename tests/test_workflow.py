from pathlib import Path
import pytest
from engine.eval_metrics import score,annotations
from engine.ingest import ImportProblem
from engine.workflow import Flow
from engine.workflow_backup import create,restore,check
from test_evaluation import fixture,frozen
from test_prompt import baseline
from test_review import seed,values

@pytest.mark.parametrize(("full","gold","output","expected"),[
 ("Um hi"," hi","Um hi",0),("Um hi","Um hi"," hi",0),("Um hi","Um hi","Um hi",None)])
def test_f1_edges(full,gold,output,expected):
    marks=annotations(full,gold,[dict(start=0,end=2,action="delete",reason="synthetic")] if full!=gold else [])
    for unit in ("word","char"):
        r=score(full,gold,output,marks,unit)["metrics"]
        assert r["f1"]==expected
        assert r["event_f1"]==expected

def test_wizard_workflow_idempotence_and_recovery(fixture,monkeypatch):
    ev,*_=fixture
    w=Flow(ev.lib)
    task,_=w.ingest("B",{"full_verbatim":("T990078_full_verbatim.txt",b"Um, we carry the lantern."),
                         "human_corrected":("T990078_human_corrected.txt",b"We carry the lantern.")},True)
    assert task
    original=w.review.build
    def fail(task):raise RuntimeError("simulated interruption")
    monkeypatch.setattr(w.review,"build",fail)
    with pytest.raises(RuntimeError):w.run(task,True)
    with w.db() as db:assert db.execute("SELECT step FROM checkpoints WHERE task=?",(task,)).fetchone()[0]=="待恢复"
    monkeypatch.setattr(w.review,"build",original)
    first=w.run(task,True);second=w.run(task,True)
    assert first["created"] and second["created"]==0 and first["ids"]==second["ids"]
    with pytest.raises(ImportProblem):w.admit(task,"standard",first["ids"],True)
    from engine.analysis_store import AnalysisStore
    oid=AnalysisStore(ev.lib).set_origin(task,"synthetic-lantern","合成验收来源核实")
    w.kb.assign(oid,"train","合成单独来源用于训练。")
    for f in ev.lib.files(task):ev.lib.update_metadata(f["id"],"en","authorized","合成本地测试授权")
    c=next(w.review.case(i) for i in first["ids"] if w.review.case(i)["suggested_category"]=="filler")
    w.review.review(c["id"],values(c),actor="synthetic")
    assert w.admit(task,"standard",[c["id"]],True)[0]["id"]
    assert w.admit(task,"standard",[c["id"]],True)[0]["reused"]
    assert w.ret.index.status()["documents"]>=1

def test_three_genuine_roles_and_required_human(fixture):
    ev,*_=fixture;w=Flow(ev.lib)
    t,_=seed(ev.lib,"T990081",("Uh, the crate is loose.","Uh, the crate is loose.","The crate is loose."))
    rows=w.run(t,True)
    assert rows["mode_count"]==3
    assert not any(x["eligible"] for x in w.eligibility(t,"ai_error"))

def test_adjudication_and_simulation_never_recommend(fixture):
    ev,_,gid,_,_=fixture;w=Flow(ev.lib);trial=frozen(fixture)
    r=ev.rows(trial)[0]["id"];p=ev.packet(r)
    ev.put(r,p["input_sha256"],"I never agreed.")
    for x in w.diffs(r):w.adjudicate(r,x["id"],"correct","none","合成逐差异核对")
    assert w.adjudicated(r)["coverage"]==1 and w.adjudicated(r)["human"]
    with pytest.raises(ImportProblem):w.recommend(gid,trial,"B",True,True,"不得通过合成成绩。")
    assert w.rollback(True) is None

def test_backup_restore_no_overwrite(fixture,tmp_path):
    ev,*_=fixture;w=Flow(ev.lib)
    snapshot=create(ev.lib.root,tmp_path/"archives",True)
    assert "database/workflow.sqlite3" in check(snapshot)
    dest=restore(snapshot,tmp_path/"restored",True)
    assert check(dest)==check(snapshot)
    with pytest.raises(ImportProblem):restore(snapshot,dest,True)

def test_frozen_holdout_no_direct_reassignment(fixture):
    ev,_,_,task,_=fixture;w=Flow(ev.lib);trial=frozen(fixture)
    oid=next(x["origin_id"] for x in w.kb.groups() if "T991019" in x["label"])
    with pytest.raises(ImportProblem):w.kb.assign(oid,"train","合成禁止绕过退役。")
    w.retire_test(trial,"合成测试用途已消耗，退役。",True)
    with pytest.raises(ImportProblem):w.kb.assign(oid,"train","没有替代组，仍不能转换。")