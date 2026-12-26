from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from engine.analysis_store import AnalysisStore
from engine.ingest import ImportProblem
from engine.knowledge_edit import edit
from engine.knowledge_export import backup, export
from engine.knowledge_store import Knowledge
from engine.library import Library
from engine.migrate_analysis import archive_verified, migrate as migrate3
from engine.migrate_knowledge import migrate
from engine.migrate_review import migrate as migrate4
from test_review import USER, seed, values, wav

STD=("Um, the local train has arrived.\nYou know him.",None,"The local train has arrived.\nYou know him.")
ERR=("Uh, put the blue file away.","Uh, put the blue file away.","Put the blue file away.")


@pytest.fixture
def kb(tmp_path):
    library=Library(tmp_path/"kb")
    migrate3(library.db,"up")
    migrate4(library.db,"up")
    migrate(library.db,"up")
    return Knowledge(library)


def candidate(kb,source_id,texts=STD,split="train",auth="authorized",approve=True,category="filler",origin=True):
    task,files=seed(kb.library,source_id,texts,auth,origin)
    ids=kb.review.build(task)["ids"]
    rows=[kb.review.case(n) for n in ids]
    chosen=next(r for r in rows if r["suggested_category"]==category)
    if approve:
        kb.review.review(chosen["id"],values(chosen,risk_checked=True),actor=USER)
    if split and origin:
        kb.assign(chosen["origin_id"],split,"合成数据明确分配依据。")
    return chosen,files,rows


def publish(kb,row,kind="standard"):
    return kb.admit([row["id"]],kind,confirmed=True)[0]["id"]


def export_json(kb,kind=None):
    path=export(kb,"training",kind=kind,confirmed=True)["path"]
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def test_two_text_standard_has_no_ai_results_and_not_three_gate(kb):
    row,_,_=candidate(kb,"T810001")
    eid=publish(kb,row)
    doc=kb.detail(eid)["payload"]
    assert doc["kind"]=="standard" and doc["raw_text"].startswith("Um") and doc["clean_text"]==""
    assert doc["ai_text"] is None and doc["ai_error"] is None and doc["contexts"]["ai"] is None
    assert {f["role"] for f in doc["files"]}=={"full_verbatim","human_corrected"}
    assert export_json(kb,"standard")[0]["id"]==eid
    with pytest.raises(ImportProblem,match="稿件"):
        publish(kb,row,"ai_error")
    assert kb.admit([row["id"]],"standard",confirmed=True)[0]["reused"]
    assert len(kb.detail(eid)["revisions"])==1


def test_three_text_error_uses_original_stage4_gate_and_only_errors(kb):
    row,_,_=candidate(kb,"T810002",ERR)
    eid=publish(kb,row,"ai_error")
    doc=kb.detail(eid)["payload"]
    assert doc["ai_text"].startswith("Uh") and doc["ai_error"]=="missed"
    assert len(doc["files"])==3 and doc["recording_origin_id"]
    approved,_,_=candidate(kb,"T810003",("Um, I know.","I know.","I know."))
    assert kb.review.case(approved["id"])["eligible"]
    with pytest.raises(ImportProblem,match="不是 AI"):
        publish(kb,approved,"ai_error")


def test_two_text_standard_requires_full_and_human_not_ai_human(kb):
    task,_=seed(kb.library,"T810004",(None,"It's sunny.","It is sunny."))
    out=kb.review.build(task)
    assert out["ids"]
    q=kb.candidates("standard",out["ids"])[0]
    assert "missing_roles" in q["reasons"] and "no_standard_run" in q["reasons"]


@pytest.mark.parametrize(("auth","split","origin","approve","expected"),[
    ("pending","train",True,True,"unauthorized"),("authorized",None,True,True,"no_dataset"),
    ("authorized",None,False,True,"no_origin"),("authorized","train",True,False,"not_approved"),
])
def test_admission_requires_authorization_review_origin_and_allocation(kb,auth,split,origin,approve,expected):
    row,_,_=candidate(kb,"T810006",auth=auth,split=split,origin=origin,approve=approve)
    assert expected in kb.candidates("standard",[row["id"]])[0]["reasons"]
    with pytest.raises(ImportProblem):
        publish(kb,row)
    assert kb.audit()==[]


def test_gpt_assistance_is_not_human_approval(kb):
    from test_review import gpt_record
    row,_,_=candidate(kb,"T810007",approve=False)
    kb.review.import_gpt(json.dumps(gpt_record(row)))
    assert "not_approved" in kb.candidates("standard",[row["id"]])[0]["reasons"]


def test_range_split_merge_adjust_no_text_input_or_inherited_approval(kb):
    task,_=seed(kb.library,"T810008",("Um, uh, open the door.",None,"Open the door."))
    ids=kb.review.build(task)["ids"]
    parent=next(kb.review.case(i) for i in ids if "Um, uh" in (kb.review.case(i)["spans"]["full_verbatim"]["text"]))
    kb.review.review(parent["id"],values(parent),actor=USER)
    kb.assign(parent["origin_id"],"train","合成数据明确分配依据。")
    entry=publish(kb,parent)
    a=parent["spans"]["full_verbatim"]
    b=parent["spans"]["human_corrected"]
    output=edit(kb,"split",[parent["id"]],cuts={"full_verbatim":a["start"]+4,"human_corrected":b["start"]},
                before=12,after=12,reason="分开两个相邻填充词依据。")
    new=[kb.review.case(x) for x in output["children"]]
    assert "".join(x["spans"]["full_verbatim"]["text"] for x in new)==a["text"]
    assert all(x["review_state"]=="pending" and not x["history"] for x in new)
    assert kb.review.case(parent["id"])["review_state"]=="approved"
    assert "superseded" in kb.detail(entry)["entry"]["issues"]
    with pytest.raises(ImportProblem,match="新案例"):
        kb.review.review(parent["id"],values(parent),actor=USER)
    merged=edit(kb,"merge",output["children"],reason="合成演练重新合并相邻词组。")
    m=kb.review.case(merged["children"][0])
    assert m["spans"]["full_verbatim"]["text"]==a["text"] and m["review_state"]=="pending"
    adjusted=edit(kb,"adjust",[m["id"]],ranges={"full_verbatim":(a["start"],a["end"]),
                  "human_corrected":(b["start"],b["end"])},before=0,after=5,reason="调整用于复核的新上下文。")
    final=kb.review.case(adjusted["children"][0])
    assert len(final["spans"]["full_verbatim"]["after"])==5 and final["spans"]["full_verbatim"]["before"]==""
    with kb.library.connect() as db:
        assert db.execute("SELECT count(*) FROM kb_case_edits").fetchone()[0]==3


def test_editor_rejects_fake_or_cross_recording_coordinates(kb):
    a,_,_=candidate(kb,"T810009")
    b,_,_=candidate(kb,"T810010")
    with pytest.raises(ImportProblem):
        edit(kb,"adjust",[a["id"]],ranges={"full_verbatim":(0,999999),"human_corrected":(0,0)},reason="错误范围测试不能保存。")
    with pytest.raises(ImportProblem,match="同一"):
        edit(kb,"merge",[a["id"],b["id"]],reason="跨任务范围测试不能保存。")


def test_exact_duplicates_pending_then_canonical_no_deletion(kb):
    a,_,_=candidate(kb,"T810011")
    b,_,_=candidate(kb,"T810012")
    one,two=publish(kb,a),publish(kb,b)
    relation=next(r for r in kb.relations() if r["kind"]=="exact")
    assert not relation["same_origin"]
    assert all(r["status"]=="invalid" for r in kb.audit())
    kb.resolve(relation["id"],one,"人工选择更合适的一条作为规范。")
    assert kb.detail(one)["entry"]["status"]=="active"
    assert "canonical_other" in kb.detail(two)["entry"]["issues"]
    assert len(kb.audit())==2


def test_exact_duplicate_same_origin_flag_and_near_never_deletes(kb):
    first,_,_=candidate(kb,"T810013")
    second,_,_=candidate(kb,"T810014")
    kb.link_origins(first["origin_id"],second["origin_id"],"独立测试：两个编号是同一录音。")
    publish(kb,first);publish(kb,second)
    assert next(r for r in kb.relations() if r["kind"]=="exact")["same_origin"]
    a,_,_=candidate(kb,"T810015",("Um, I walked across the quiet station and looked around.",None,
              "I walked across the quiet station and looked around."))
    b,_,_=candidate(kb,"T810016",("Um, I walked across the quiet station and looked outside.",None,
              "I walked across the quiet station and looked outside."))
    aa,bb=publish(kb,a),publish(kb,b)
    near=next(r for r in kb.relations() if r["kind"]=="near" and aa in (r["first_id"],r["second_id"]) and bb in (r["first_id"],r["second_id"]))
    assert kb.detail(aa)["entry"]["status"]==kb.detail(bb)["entry"]["status"]=="active"
    with pytest.raises(ImportProblem,match="近似"):
        kb.resolve(near["id"],aa,"近似建议不能做强制删除。")
    kb.resolve(near["id"],None,"语境相似但保留两个样本。")
    assert kb.detail(bb)["entry"]["status"]=="active"


def test_same_words_different_context_do_not_collapse(kb):
    _,_,ra=candidate(kb,"T810017",("I, you know, went there.",None,"I went there."),category="habit")
    _,_,rb=candidate(kb,"T810018",("You know him. He lives here.",None,"You know him. He lives here."),category="meaningful_habit")
    a=next(r for r in ra if r["suggested_category"]=="habit")
    b=next(r for r in rb if r["suggested_category"]=="meaningful_habit")
    ka,kb2=publish(kb,a),publish(kb,b)
    assert kb.detail(ka)["payload"]["action"]=="delete"
    assert kb.detail(kb2)["payload"]["action"]=="keep"
    assert not kb.relations()


def test_same_full_context_conflicting_treatments_are_flagged(kb):
    text="You know him, and I stayed."
    one,_,_=candidate(kb,"T810019",(text,None,text),category="meaningful_habit")
    t,_=seed(kb.library,"T810020",(text,None,", and I stayed."))
    ids=kb.review.build(t)["ids"]
    other=next(kb.review.case(i) for i in ids if "You know him" in kb.review.case(i)["spans"]["full_verbatim"]["text"])
    assert other["spans"]["full_verbatim"]==one["spans"]["full_verbatim"]
    kb.review.review(other["id"],dict(state="approved",category="habit",treatment="delete",ai_outcome="unknown",
                   reason="故意注入相反人工判断以验证冲突。",risk_checked=True),actor=USER)
    kb.assign(other["origin_id"],"train","合成数据明确分配依据。")
    a=publish(kb,one); b=publish(kb,other)
    r=next(r for r in kb.relations() if r["kind"]=="conflict")
    assert "relation_pending" in kb.detail(a)["entry"]["issues"] and not kb.detail(b)["payload"]
    kb.resolve(r["id"],a,"接受有意义短语保留规则，冲突稿不入池。")
    assert kb.detail(a)["payload"]["action"]=="keep"


def test_origin_alias_collisions_and_history_block_catalog_and_export(kb):
    a,_,_=candidate(kb,"T810021")
    b,_,_=candidate(kb,"T810022",("Uh, close the window.",None,"Close the window."),split="test")
    one,two=publish(kb,a),publish(kb,b)
    assert len(export_json(kb))==1
    kb.link_origins(a["origin_id"],b["origin_id"],"模拟核对确认是同一录音来源。")
    assert all("origin_split_conflict" in r["issues"] for r in kb.audit())
    with pytest.raises(ImportProblem,match="没有通过"):
        export_json(kb)
    assert kb.assign(b["origin_id"],"test","整组统一设为测试集，阻断训练。")==1
    assert {r["dataset"] for r in kb.groups()}=={"test"}
    assert len(kb.allocations())==3
    rec=kb.admit([a["id"]],"standard",confirmed=True)[0]
    assert rec["id"]==one and rec["revision"]==2 and kb.detail(two)["entry"]["status"]=="active"
    with pytest.raises(ImportProblem):
        export_json(kb)


def test_train_export_excludes_val_test_even_when_active_and_tracks_exact_leak(kb):
    samples=[
        ("T810023","train","Um, duty station Alpha."),
        ("T810024","validation","Uh, duty station Bravo."),
        ("T810025","test","Um, duty station Charlie."),
    ]
    rows={}
    for source_id,split,source in samples:
        f=source.split(", ")[1].capitalize()
        row,_,_=candidate(kb,source_id,(source,None,f),split=split)
        rows[split]=publish(kb,row)
    assert {d["id"] for d in export_json(kb)}=={rows["train"]}
    assert kb.query(dataset="validation")[0]["entry_id"]==rows["validation"]
    duplicate,_,_=candidate(kb,"T810026",("Um, duty station Alpha.",None,"Duty station alpha."),split="test")
    publish(kb,duplicate)
    assert "exact_cross_split" in kb.detail(rows["train"])["entry"]["issues"]
    with pytest.raises(ImportProblem):
        export_json(kb)
    manifest=export(kb,"manifest",confirmed=True)
    assert "raw_text" not in Path(manifest["path"]).read_text(encoding="utf-8-sig")


def test_same_source_slices_and_byte_identical_audio_same_component(kb):
    origin_assert=[]
    for name,seq in (("T810027_00-00-00_00-00-05.wav",71),("T810027_00-00-05_00-00-10.wav",72),("T810028.wav",72)):
        a=kb.library.add(name,wav(seq),authorization="authorized")
        r=next(x for x in kb.library.files() if x["id"]==a["id"])
        task=r["task_id"] or kb.library.create_for(r["id"],"audio")
        oid=AnalysisStore(kb.library).set_origin(task,"synthetic_"+name,"合成录音来源确认测试。")
        origin_assert.append(oid)
    group={r["origin_id"]:r for r in kb.groups()}
    assert len({group[o]["component_id"] for o in origin_assert})==1
    assert kb.assign(origin_assert[0],"validation","同源的所有片段放在验证集。")==3
    assert {r["dataset"] for r in kb.groups()}=={"validation"}


def test_small_dataset_and_reproducible_seed(kb):
    for i in range(9):seed(kb.library,f"T810{100+i}",(None,None,None))
    small=kb.allocation_plan(17)
    assert small["small"] and not small["targets"]
    with pytest.raises(ImportProblem,match="不足十组"):
        kb.apply_seed(17,small["token"],"小样本不能虚构比例。",confirmed=True)
    seed(kb.library,"T810110",(None,None,None))
    a=kb.allocation_plan(17)
    assert a==kb.allocation_plan(17) and a["counts"]=={"train":8,"validation":1,"test":1}
    assert a["targets"]!=kb.allocation_plan(29)["targets"]
    assert kb.apply_seed(17,a["token"],"记录可重复的随机分配。",confirmed=True)==10


def test_revoked_authorization_prevents_export_even_if_earlier_export_succeeded(kb):
    row,files,_=candidate(kb,"T810031")
    entry=publish(kb,row)
    assert len(export_json(kb))==1
    kb.library.update_metadata(files["human_corrected"],"en","not_authorized","撤销")
    assert kb.query()==[]
    assert "unauthorized" in kb.detail(entry)["entry"]["issues"]
    with pytest.raises(ImportProblem):export_json(kb)
    audit=export(kb,"audit",confirmed=True)
    assert "未获授权" in Path(audit["path"]).read_text(encoding="utf-8")
    assert "local train" not in Path(audit["path"]).read_text(encoding="utf-8")


def test_disk_change_missing_match_and_review_undo(kb):
    row,files,_=candidate(kb,"T810032")
    entry=publish(kb,row)
    kb.review.undo(USER)
    assert "review_changed" in kb.detail(entry)["entry"]["issues"]
    kb.review.review(row["id"],values(row),actor=USER)
    assert kb.admit([row["id"]],"standard",confirmed=True)[0]["revision"]==2
    source=next(f for f in kb.library.files() if f["id"]==files["full_verbatim"])
    path=kb.library.root/source["local_path"]
    raw=path.read_bytes()
    path.write_bytes(raw.replace(b"train",b"drain"))
    assert "source_changed" in kb.detail(entry)["entry"]["issues"]
    path.write_bytes(raw)
    path.unlink()
    assert "source_changed" in kb.audit()[0]["issues"]
    kb.library.detach(files["full_verbatim"])
    assert "upstream_stale" in kb.audit()[0]["issues"]


def test_reasoned_re_review_and_immutable_versions(kb):
    row,_,_=candidate(kb,"T810033")
    entry=publish(kb,row)
    assert kb.request_review(entry,"本机知识库重新发起复核。")==row["id"]
    assert kb.detail(entry)["payload"] is None
    kb.review.review(row["id"],values(row)|{"reason":"人工再次核验这条样本。"},actor=USER)
    assert kb.admit([row["id"]],"standard",confirmed=True)[0]["id"]==entry
    newer=kb.detail(entry)
    assert [x["revision"] for x in newer["revisions"]]==[2,1]
    assert newer["payload"]["reason"]=="人工再次核验这条样本。"
    kb.set_enabled(entry,False,"人工暂时停用这条记录。")
    assert kb.detail(entry)["entry"]["status"]=="disabled"
    kb.set_enabled(entry,True,"人工审计后恢复这条记录。")
    assert kb.detail(entry)["entry"]["status"]=="active"


def test_confirmed_origin_change_invalidates_even_same_dataset(kb):
    row,_,_=candidate(kb,"T810034")
    e=publish(kb,row)
    o=AnalysisStore(kb.library).set_origin(row["task_id"],"new independent synthetic origin","复核改变实际录音来源。")
    kb.assign(o,"train","合成数据同一集合不同来源。")
    assert "origin_changed" in kb.detail(e)["entry"]["issues"]


def test_down_archive_and_backup_recover_in_independent_copy(kb,tmp_path):
    row,_,_=candidate(kb,"T810035")
    e=publish(kb,row)
    original=backup(kb)
    recovery=tmp_path/"restore-v4.sqlite3"
    assert archive_verified(original,recovery)==str(recovery)
    with sqlite3.connect(recovery) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        assert db.execute("SELECT id FROM kb_entries").fetchone()==(e,)
    before=migrate(kb.library.db,"status")
    with pytest.raises(RuntimeError,match="archive"):
        migrate(kb.library.db,"down")
    down_dest=tmp_path/"archive-before-down.sqlite3"
    result=migrate(kb.library.db,"down",down_dest)
    assert result["schema_after"]==3 and result["phase04_tables"]==before["phase04_tables"]
    assert kb.review.case(row["id"])["review_state"]=="approved"
    with sqlite3.connect(down_dest) as db:
        assert db.execute("SELECT count(*) FROM kb_revisions").fetchone()[0]==1
    assert migrate(kb.library.db,"up")["phase04_tables"]==before["phase04_tables"]


def test_streamlit_phase05_awaiting_and_stats_export_controls(kb):
    row,_,_=candidate(kb,"T810036")
    page=AppTest.from_string(
        f"from pathlib import Path\nfrom engine.knowledge_ui import render_knowledge\nrender_knowledge(Path({str(kb.library.root)!r}))"
    ).run(timeout=20)
    assert not page.exception
    pick=next(m for m in page.multiselect if m.label=="选择已通过检查的案例")
    pick.set_value([row["id"]])
    next(c for c in page.checkbox if "明确确认" in c.label).check()
    page.run(timeout=20)
    next(b for b in page.button if b.label=="批量纳入正式库").click().run(timeout=20)
    assert not page.exception and len(kb.query())==1
    next(w for w in page.radio if w.label=="知识库功能").set_value("本地导出及备份").run(timeout=20)
    assert not page.exception and any("仅" in x.value or "只" in x.value for x in page.warning)
    assert next(b for b in page.button if b.label=="重新审计并保存").proto.disabled


def test_learning_api_has_no_holdout_bypass_and_rechecks_permissions(kb):
    row,files,_=candidate(kb,"T810041")
    holdout,_,_=candidate(kb,"T810042",("Uh, move the green folder.",None,"Move the green folder."),split="test")
    a=publish(kb,row); b=publish(kb,holdout)
    assert {m["entry_id"] for m in kb.query()}=={a,b}  # Management metadata.
    assert [m["id"] for m in kb.query_training()]==[a]
    kb.library.update_metadata(files["human_corrected"],"en","pending","合成撤回。")
    assert kb.query_training()==[]
