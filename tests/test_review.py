from __future__ import annotations

import io
import json
import sqlite3
import wave

import pytest
from streamlit.testing.v1 import AppTest

from engine.analysis_store import AnalysisStore
from engine.ingest import ImportProblem
from engine.library import Library
from engine.migrate_analysis import migrate as migrate3
from engine.migrate_review import migrate
from engine.review_rules import ROLES, key
from engine.review_store import ReviewStore

AUTH="authorized"
USER="synthetic-reviewer"
TEXT_A=("You know him.\nUm, it is ready.\nThe pear arrived.\nYeah, okay.",
        "You know him.\nUm, it is ready.\nThe pear arrived.\nYes, okay.",
        "You know him.\nIt is ready.\nThe pier arrived.\nYes, okay.")
ROLE_SUFFIX=("full_verbatim","ai_clean_verbatim","human_corrected")


def wav(value=1):
    output=io.BytesIO()
    with wave.open(output,"wb") as w:
        w.setparams((1,2,8000,0,"NONE","not compressed"))
        w.writeframes(value.to_bytes(2,"little",signed=True)*800)
    return output.getvalue()


def seed(lib,source_id,texts=TEXT_A,auth=AUTH,origin=True):
    value=int(source_id[1:])%250+1
    audio=lib.add(source_id+".wav",wav(value),authorization=auth)
    f=next(f for f in lib.files() if f["id"]==audio["id"])
    task=f["task_id"] or lib.create_for(f["id"],"audio")
    files={}
    for role,suffix,text in zip(ROLES,ROLE_SUFFIX,texts):
        if text is not None:
            r=lib.add(f"{source_id}_{suffix}.txt",text.encode(),authorization=auth)
            files[role]=r["id"]
            if not next(f for f in lib.files() if f["id"]==r["id"])["task_id"]:
                lib.assign(r["id"],task,role)
    if origin:
        AnalysisStore(lib).set_origin(task,"mock-origin-"+source_id,"虚构录音编号用于测试。")
    return task,files


@pytest.fixture
def store(tmp_path):
    lib=Library(tmp_path/"review")
    migrate3(lib.db,"up")
    migrate(lib.db,"up")
    return ReviewStore(lib)


def built(store,source_id,texts=TEXT_A,auth=AUTH,origin=True):
    task,files=seed(store.lib,source_id,texts,auth,origin)
    result=store.build(task)
    return task,files,[store.case(i) for i in result["ids"]]


def values(item,**kwargs):
    return dict(state="approved",category=item["suggested_category"],treatment=item["suggested_treatment"],
                ai_outcome=item["suggested_outcome"],reason="核对本地虚构三稿，该类型的处理与证据一致。",notes="",**kwargs)


def gpt_record(item):
    text=lambda role:item["spans"][role]["text"] if item["spans"][role] is not None else None
    return dict(case_id=item["id"],case_key=item["case_key"],source_text=text("full_verbatim"),
                ai_text=text("ai_cleaned"),human_text=text("human_corrected"),category=item["suggested_category"],
                treatment=item["suggested_treatment"],ai_outcome=item["suggested_outcome"],reason="这是模拟 外部模型 建议。")


def item_for(items,category):
    return next(item for item in items if item["suggested_category"]==category)


def test_three_comparison_modes_associate_against_full_positions(store):
    text=("A: Um, go north.\nIt is fine.", "A: Uh, go north.\nIt is fine.", "A: Go north.\nIt is fine.")
    _,_,items=built(store,"T80001",text)
    row=next(i for i in items if "Um" in i["spans"]["full_verbatim"]["text"])
    assert {r["mode"] for r in row["runs"]}=={"full_human","full_ai","ai_human"}
    assert {r["mode"] for r in row["links"]}=={"full_human","full_ai","ai_human"}
    assert row["spans"]["full_verbatim"]["text"].strip().startswith("Um")
    assert row["spans"]["ai_cleaned"]["text"].strip().startswith("Uh")
    assert row["spans"]["human_corrected"]["text"]==""
    assert row["base_role"]=="full_verbatim" and row["source_complete"] and row["origin_id"]
    for role,original in zip(ROLES,text):
        span=row["spans"][role]
        assert span["text"]==original[span["start"]:span["end"]]
    assert len(row["sources"])==3 and all(len(f["sha256"])==64 for f in row["sources"])


def test_joint_merge_groups_multiple_adjacent_diffs_but_not_unrelated_sentence(store):
    left="He said, you know, I I walked.\nThe pear arrived."
    ai="He said, I walked.\nThe pear arrived."
    human="He said, I walked.\nThe pier arrived."
    _,_,items=built(store,"T80002",(left,ai,human))
    multi=next(i for i in items if "you know" in i["spans"]["full_verbatim"]["text"])
    assert len({l["diff_id"] for l in multi["links"]})>=3
    assert "pear" not in multi["spans"]["full_verbatim"]["text"]
    assert any("pear" in i["spans"]["full_verbatim"]["text"] and i["speech_risk"] for i in items)


@pytest.mark.parametrize("missing",range(3))
def test_two_text_mode_never_fills_missing_document_or_ai_outcome(store,missing):
    texts=list(TEXT_A)
    texts[missing]=None
    _,_,rows=built(store,"T80010",texts)
    assert rows
    for item in rows:
        assert item["spans"][ROLES[missing]] is None
        assert not item["source_complete"] and item["suggested_outcome"]=="unknown" and not item["eligible"]
        assert len(item["runs"])==1
    filler=next((i for i in rows if i["suggested_category"]=="filler"),None)
    if missing==1:
        assert filler is not None
        store.review(filler["id"],values(filler),actor=USER)
        assert store.case(filler["id"])["review_state"]=="approved" and not store.case(filler["id"])["eligible"]
    saved=gpt_record(rows[0])
    saved["ai_outcome"]="correct_keep"
    with pytest.raises(ImportProblem,match="缺稿"):
        store.import_gpt(json.dumps(saved))


def test_context_retains_meaningful_you_know_but_other_is_habit(store):
    t=("You know him.\nI, you know, found it.\nShe saw a dog.", "You know him.\nI found it.\nShe saw a dog.",
       "You know him.\nI found it.\nShe saw a dog.")
    _,_,items=built(store,"T80021",t)
    retained=item_for(items,"meaningful_habit")
    habit=item_for(items,"habit")
    assert retained["retained"] and key(retained["spans"]["full_verbatim"]["text"])==("you","know","him")
    assert retained["suggested_outcome"]=="correct_keep" and not retained["links"]
    assert habit["suggested_outcome"]=="correct_delete" and habit["suggested_treatment"]=="delete"
    assert not any("She saw" in i["spans"]["full_verbatim"]["text"] for i in items)


def test_disfluent_and_emphatic_repetition_not_conflated(store):
    t=("I I walked back.\nIt was very very cold!", "I walked back.\nIt was very cold!",
       "I walked back.\nIt was very very cold!")
    _,_,items=built(store,"T80022",t)
    r=item_for(items,"repeat")
    e=item_for(items,"emphasis")
    assert r["high_ambiguity"] and r["suggested_treatment"]=="delete"
    assert e["high_ambiguity"] and e["suggested_treatment"]=="keep" and e["suggested_outcome"]=="overclean"
    assert store.queue()[0]["high_ambiguity"]
    with pytest.raises(ImportProblem,match="歧义"):
        store.review(r["id"],values(r),actor=USER)
    store.review(r["id"],values(r,risk_checked=True),actor=USER)
    assert store.case(r["id"])["eligible"]


def test_overclean_missed_and_rewrite_are_separate(store):
    t=("Um, return first.\nI never gave permission.\nHe has a red ball today.",
       "Um, return first.\nI gave permission.\nTomorrow the concert is outside.",
       "Return first.\nI never gave permission.\nHe has a red ball today.")
    _,_,items=built(store,"T80023",t)
    outcomes={i["suggested_outcome"] for i in items}
    assert {"overclean","missed","rewrite"}<=outcomes
    assert item_for(items,"filler")["suggested_outcome"]=="missed"


def test_hearing_is_pending_then_separate_exclusion_not_learning(store):
    _,_,items=built(store,"T80024")
    h=item_for(items,"mishearing")
    assert h["speech_risk"] and h["suggested_treatment"]=="pending"
    assert h["suggested_outcome"]=="suspected_mishearing"
    with pytest.raises(ImportProblem,match="听辨风险"):
        store.review(h["id"],dict(state="approved",category="meaningful_content",treatment="keep",ai_outcome="unknown",
                     reason="试图错误批准"),actor=USER)
    store.review(h["id"],dict(state="excluded",category="mishearing",treatment="exclude",
                 ai_outcome="suspected_mishearing",reason="模拟听辨排除"),actor=USER)
    h=store.case(h["id"])
    assert not h["eligible"] and h["review_state"]=="excluded" and store.stats()["hearing_excluded"]==1


def test_gpt_consent_validation_json_jsonl_dedup_and_no_auto_approval(store):
    _,_,items=built(store,"T80025")
    r,h=items[:2]
    with pytest.raises(ImportProblem,match="默认"):
        store.external_package([r["id"]])
    prompt=store.external_package([r["id"],h["id"]],confirmed=True)
    assert str(r["id"]) in prompt and "不得修改" in prompt and "不是批准" in prompt
    records=[gpt_record(r),gpt_record(h)]
    assert store.import_gpt(json.dumps(records,ensure_ascii=False))=={"saved":2,"duplicates":0}
    jsonl="\n".join(json.dumps(x,ensure_ascii=False) for x in records)
    assert store.import_gpt(jsonl.encode("utf-8-sig"))=={"saved":0,"duplicates":2}
    row=store.case(r["id"])
    assert row["gpt"][0]["category"]==records[0]["category"]
    assert row["review_state"]=="pending" and not row["history"] and not row["eligible"]


@pytest.mark.parametrize("mutator",[
    lambda x:x.update(case_id=100000),
    lambda x:x.update(case_id=True),
    lambda x:x.update(case_key="0"*64),
    lambda x:x.update(source_text=x["source_text"]+" added"),
    lambda x:x.update(category="Invented"),
    lambda x:x.update(treatment=[]),
    lambda x:x.update(ai_outcome="approve automatically"),
    lambda x:x.update(extra="new field"),
    lambda x:x.pop("case_key"),
])
def test_gpt_batch_invalid_rolls_back_all(store,mutator):
    _,_,items=built(store,"T80026")
    rows=[gpt_record(i) for i in items[:2]]
    mutator(rows[1])
    with pytest.raises(ImportProblem):
        store.import_gpt(json.dumps(rows))
    assert not store.case(items[0]["id"])["gpt"]


def test_gpt_invalid_json_duplicate_keys_and_repeated_id(store):
    _,_,items=built(store,"T80027")
    row=gpt_record(items[0])
    for bad in ("not JSON",json.dumps(row)[:-1]+',"reason":"dup"}',json.dumps([row,row])):
        with pytest.raises(ImportProblem):
            store.import_gpt(bad)


def test_single_auth_revocation_rechecks_pool_and_external_package_immediately(store):
    _,files,items=built(store,"T80030")
    row=item_for(items,"filler")
    with store.lib.connect() as db:
        assert not db.execute("SELECT 1 FROM clean_learning_candidates").fetchone()
    store.review(row["id"],values(row),actor=USER,seconds=1.3)
    assert store.case(row["id"])["eligible"]
    previous=gpt_record(row)
    store.lib.update_metadata(files["human_corrected"],"en","not_authorized","撤回")
    assert store.case(row["id"])["review_state"]=="approved" and not store.case(row["id"])["eligible"]
    assert store.stats()["unqualified"]==1
    with pytest.raises(ImportProblem,match="授权"):
        store.external_package([row["id"]],confirmed=True)
    with pytest.raises(ImportProblem,match="授权"):
        store.import_gpt(json.dumps(previous))


def test_no_origin_exclusion_then_origin_can_requalify(store):
    task,_,items=built(store,"T80031",origin=False)
    row=item_for(items,"affirmation")
    store.review(row["id"],values(row),actor=USER)
    assert not store.case(row["id"])["eligible"]
    AnalysisStore(store.lib).set_origin(task,"verified local origin","合成核验依据")
    assert store.case(row["id"])["eligible"]
    AnalysisStore(store.lib).clear_origin(task)
    assert not store.case(row["id"])["eligible"]


def test_new_source_invalidates_persists_old_review_and_regenerates_distinct_cases(store):
    task,files,items=built(store,"T80032")
    row=item_for(items,"filler")
    store.review(row["id"],values(row),actor=USER)
    store.lib.detach(files["full_verbatim"])
    fresh=store.lib.add("T80032_full_verbatim (1).txt",b"You know him.\nUh, it is ready.\nThe pear arrived.\nYeah, okay.",
                        authorization=AUTH)["id"]
    if not next(i for i in store.lib.files() if i["id"]==fresh)["task_id"]:
        store.lib.assign(fresh,task,"full_verbatim")
    assert not store.case(row["id"])["fresh"] and not store.case(row["id"])["eligible"]
    assert store.case(row["id"])["history"]
    distinct=store.build(task)
    assert distinct["created"]>0 and row["id"] not in distinct["ids"]
    assert store.stats()["stale"]>=1
    assert store.build(task)["created"]==0


def test_disk_change_and_engine_policy_invalidate(store):
    task,files,items=built(store,"T80033")
    row=item_for(items,"filler")
    file=next(x for x in store.lib.files(task) if x["id"]==files["human_corrected"])
    (store.lib.root/file["local_path"]).write_bytes(b"synthetic external replacement")
    assert not store.case(row["id"])["fresh"]
    with store.lib.connect(write=True) as db:
        db.execute("UPDATE review_policy SET engine_version='changed' WHERE id=1")
    with pytest.raises(ImportProblem,match="版本"):
        ReviewStore(store.lib)


def test_batch_preview_guard_confirm_audit_and_undo_atomically(store):
    a,_,rows1=built(store,"T80041")
    b,_,rows2=built(store,"T80042")
    ids=[item_for(rows,"filler")["id"] for rows in (rows1,rows2)]
    plan=store.preview_batch(ids)
    assert plan["allowed"] and len(plan["rows"])==2 and a!=b
    with pytest.raises(ImportProblem,match="明确确认"):
        store.commit_batch(ids,plan["token"],actor=USER,reason="明确看过句子")
    assert all(store.case(i)["review_state"]=="pending" for i in ids)
    assert store.commit_batch(ids,plan["token"],actor=USER,reason="明确看过两条句子",confirmed=True,seconds=2.4)==2
    assert all(store.case(i)["eligible"] for i in ids)
    assert store.undo(USER)==2
    for i in ids:
        r=store.case(i)
        assert not r["eligible"] and r["review_state"]=="pending"
        assert [h["action_kind"] for h in r["history"]]==["undo","batch"]
    newer=ReviewStore(Library(store.lib.root))
    assert len(newer.case(ids[0])["history"])==2


def test_batch_conditions_protect_against_concurrent_authorization_change(store):
    _,files,a=built(store,"T80043")
    _,_,b=built(store,"T80044")
    ids=[item_for(rows,"filler")["id"] for rows in (a,b)]
    assert store.preview_batch([ids[0],item_for(b,"affirmation")["id"]])["mixed"]
    plan=store.preview_batch(ids)
    store.lib.update_metadata(files["ai_cleaned"],"en","pending","回收授权")
    with pytest.raises(ImportProblem,match="预览"):
        store.commit_batch(ids,plan["token"],actor=USER,reason="不应写入",confirmed=True)
    assert all(not store.case(i)["history"] for i in ids)


def test_undo_conflict_prevents_overwriting_other_review_and_can_restore_prior(store):
    _,_,items=built(store,"T80045")
    row=item_for(items,"filler")
    v=values(row)
    store.review(row["id"],v,actor=USER,expected=0)
    with pytest.raises(ImportProblem,match="另一"):
        store.review(row["id"],v,actor="other",expected=0)
    store.review(row["id"],v|{"notes":"second"},actor=USER)
    assert store.undo(USER)==1 and store.case(row["id"])["notes"]==""
    assert store.undo(USER)==1 and store.case(row["id"])["review_state"]=="pending"
    store.review(row["id"],v,actor=USER)
    store.review(row["id"],v,actor="other")
    with pytest.raises(ImportProblem,match="其他审核"):
        store.undo(USER)


def test_migration_nonempty_existing_phase3_and_rollback_archive(tmp_path):
    lib=Library(tmp_path/"phase03_and_review")
    migrate3(lib.db,"up")
    task,_=seed(lib,"T80501")
    rid=AnalysisStore(lib).analyze(task,"full_human")["run_id"]
    up=migrate(lib.db,"up")
    assert (up["schema_before"],up["schema_after"])==(2,3) and up["phase03_tables"]["analysis_runs"]["rows"]==1
    store=ReviewStore(lib)
    row=item_for([store.case(i) for i in store.build(task)["ids"]],"filler")
    store.review(row["id"],values(row),actor=USER)
    snapshot=migrate(lib.db,"status")["phase03_tables"]
    with pytest.raises(RuntimeError,match="archive"):
        migrate(lib.db,"down")
    archive=tmp_path/"verified-v3.sqlite3"
    down=migrate(lib.db,"down",archive=archive)
    assert down["phase03_tables"]==snapshot and down["schema_after"]==2
    assert AnalysisStore(lib).run(rid)["source_text"]==TEXT_A[0]
    with sqlite3.connect(archive) as db:
        assert db.execute("PRAGMA user_version").fetchone()==(3,)
        assert db.execute("SELECT count(*) FROM clean_learning_candidates").fetchone()==(1,)
    assert migrate(lib.db,"up")["phase03_tables"]==snapshot


def test_streamlit_review_page_actual_form_does_not_approve_without_reason(store):
    task,_,items=built(store,"T80502")
    row=item_for(items,"filler")
    page=AppTest.from_string(
        f"from pathlib import Path\nfrom engine.review_ui import render_review\nrender_review(Path({str(store.lib.root)!r}))"
    ).run(timeout=15)
    assert not page.exception
    next(w for w in page.selectbox if w.label=="按任务查看审核").set_value(task).run(timeout=15)
    page.selectbox(key=f"review_pick_{task}").set_value(row["id"]).run(timeout=15)
    assert not page.exception
    button=next(b for b in page.button if b.label=="确认删除")
    button.click().run(timeout=15)
    assert not page.exception and not store.case(row["id"])["history"]
    assert any("必须填写原因" in err.value for err in page.error)
    next(x for x in page.text_input if "人工审核原因" in x.label).set_value("有声核对的模型测试依据。")
    page.run(timeout=15)
    next(b for b in page.button if b.label=="确认删除").click().run(timeout=15)
    assert not page.exception and store.case(row["id"])["review_state"]=="approved"


def test_extended_han_and_accented_words_are_not_treated_as_empty():
    assert key("𠀀 càfé") == ("𠀀","càfé")
