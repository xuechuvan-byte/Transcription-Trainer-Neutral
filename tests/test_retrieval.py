from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from engine.ingest import ImportProblem
from engine.library import Library
from engine.migrate_analysis import migrate as a
from engine.migrate_review import migrate as b
from engine.migrate_knowledge import migrate as c
from engine.migrate_patterns import migrate as d
from engine.retrieval_export import declare,external,save,scope_status
from engine.retrieval_store import Retrieval,settings
from engine.retrieval_text import core,objects
from test_knowledge import candidate,publish
from test_review import seed

DELETE=("You know, we went there.",None,"We went there.")
KEEP=("Do you know him?",None,"Do you know him?")
CHINESE=("嗯，我们已经完成仓库登记。",None,"我们已经完成仓库登记。")
MIXED=("嗯，please keep the green folder.",None,"Please keep the green folder.")
NORM=("Yeah, it is ready.","Yeah, it is ready.","Yes, it is ready.")


@pytest.fixture
def service(tmp_path):
    lib=Library(tmp_path/"search")
    a(lib.db,"up");b(lib.db,"up");c(lib.db,"up");d(lib.db,"up")
    return Retrieval(lib)


def add(service,source_id,texts=DELETE,cat="habit",kind="standard",split="train"):
    row,files,_=candidate(service.kb,source_id,texts,split=split,category=cat)
    return row,files,publish(service.kb,row,kind)


def ids(report):
    return {row["entry_id"] for row in report["cases"]}


def test_english_same_phrase_opposite_evidence_and_explainable_actual_fts(service):
    _,_,left=add(service,"T970001")
    _,_,right=add(service,"T970002",KEEP,"meaningful_habit")
    result=service.search("You know, I think it’s fine.")
    assert result["index"]["mode"]=="fts5"
    assert ids(result)=={left,right} and {r["action"] for r in result["cases"]}=={"delete","keep"}
    assert result["cases"][0]["entry_id"]==left
    assert result["objects"][0]["feature"]=="discourse_boundary"
    assert all(abs(sum(row["contributions"].values())-row["score"])<.001 for row in result["cases"])
    question=service.search("Do you know him?")
    assert question["cases"][0]["entry_id"]==right and ids(question)=={left,right}


def test_chinese_continuous_bigrams_and_mixed_retrieval(service):
    _,_,right=add(service,"T970003",CHINESE,"filler")
    _,_,other=add(service,"T970004",("嗯，雪山支线已经封闭。",None,"雪山支线已经封闭。"),"filler")
    _,_,mixed=add(service,"T970005",MIXED,"filler")
    assert "c2:仓库" in core("仓库登记") and "c2:登记" in core("仓库登记")
    result=service.search("嗯，仓库登记工作已经完成。",options={"language_filter":"zh"})
    assert result["cases"][0]["entry_id"]==right and mixed not in ids(result)
    guarded=service.search("嗯，请 please keep the green folder.",options={"language_filter":"zh-en"})
    assert ids(guarded)=={mixed}


def test_normalization_and_ai_error_linked_with_variants(service):
    row,_,eid=add(service,"T970008",NORM,"affirmation","ai_error")
    publish(service.kb,row,"standard")  # Must not appear twice as independent evidence.
    res=service.search("Yeah, this is ready.")
    assert len(res["cases"])==1 and res["cases"][0]["action"]=="normalize"
    assert res["cases"][0]["evidence"]["clean_text"]=="Yes"
    assert res["cases"][0]["evidence"]["ai_error"]=="missed"


def test_repeat_and_emphasis_extract_distinct_actual_spans(service):
    assert objects("I, I think so.")[0]["feature"]=="turn_repeat"
    assert objects("It’s very, very important.")[0]["feature"]=="emphatic_repeat"
    text=("I, I think so.",None,"I think so.")
    _,_,d0=add(service,"T970009",text,"repeat")
    emph=("I I walked back.\nIt was very very cold!","I walked back.\nIt was very cold!","I walked back.\nIt was very very cold!")
    _,_,k0=add(service,"T970010",emph,"emphasis","ai_error")
    assert service.search("I, I think we go.")["cases"][0]["entry_id"]==d0
    assert service.search("It is very, very important.")["cases"][0]["entry_id"]==k0


def test_fallback_index_postings_chinese_and_english(service):
    _,_,one=add(service,"T970013")
    _,_,two=add(service,"T970014",KEEP,"meaningful_habit")
    _,_,zh=add(service,"T970015",CHINESE,"filler")
    fallback=Retrieval(service.lib,allow_fts=False)
    assert fallback.rebuild()["mode"]=="fallback"
    result=fallback.search("You know, I think it is fine.")
    assert result["index"]["mode"]=="fallback" and ids(result)=={one,two}
    assert fallback.search("嗯，仓库登记完成。")["cases"][0]["entry_id"]==zh
    with fallback.index.connect() as db:
        assert db.execute("SELECT count(*) FROM search_terms").fetchone()[0]>0


def test_history_and_export_fail_closed_after_auth_change_file_edit_and_heldout(service):
    row,files,active=add(service,"T970016")
    _,_,held=add(service,"T970017",("You know, we wait there.",None,"We wait there."),split="validation")
    _,_,testing=add(service,"T970018",("You know, we leave there.",None,"We leave there."),split="test")
    text="You know, we went inside."
    res=service.search(text)
    assert ids(res)=={active}
    first=save(service,res["history_id"],"json",text,confirmed=True)
    assert first["cases"]==1
    payload=json.loads(Path(first["path"]).read_text(encoding="utf-8"))
    assert ids(payload)=={active} and held not in ids(payload) and testing not in ids(payload)
    service.lib.update_metadata(files["human_corrected"],"en","not_authorized","撤回模拟样本的普通授权。")
    fresh=service.reopen(res["history_id"],text)
    assert not fresh["cases"] and fresh["index"]["removed"]==1
    assert save(service,res["history_id"],"jsonl",text,confirmed=True)["cases"]==0
    service.lib.update_metadata(files["human_corrected"],"en","authorized","合成重新取得内部资格。")
    assert ids(service.search(text))=={active}
    blob=next(f for f in service.lib.files() if f["id"]==files["full_verbatim"])
    (service.lib.root/blob["local_path"]).write_bytes(b"Externally overwritten synthetic file.")
    assert not service.search(text)["cases"]


def test_query_only_full_never_loads_same_source_human_or_holdout_answer(service,monkeypatch):
    protection=[]
    train,train_files,train_id=add(service,"T970020")
    other,_,other_id=add(service,"T970021",KEEP,"meaningful_habit")
    held,hfiles,_=add(service,"T970022",("You know, heldout sentinel source.",None,
                                         "Heldout sentinel source."),split="test")
    group=service.kb.link_origins(train["origin_id"],held["origin_id"],"模拟已确认两个 来源编号都从同一录音切出。")
    protection=[f["local_path"] for f in service.lib.files() if f["id"] in
                (train_files["human_corrected"],hfiles["human_corrected"])]
    original=service.lib._blob_path
    def no_hidden(path):
        assert path not in protection,"attempted to open same-origin/heldout answer"
        return original(path)
    monkeypatch.setattr(service.lib,"_blob_path",no_hidden)
    answer=service.search(task=held["task_id"])
    assert "heldout sentinel" in answer["query_text"]
    assert answer["excluded_tasks"]>=2 and train_id not in ids(answer) and other_id in ids(answer)
    assert ids(service.reopen(answer["history_id"]))=={other_id}
    assert group


def test_batch_excludes_all_queries_and_known_same_audio(service):
    first,_,one=add(service,"T970024")
    second,_,two=add(service,"T970025",KEEP,"meaningful_habit")
    batch=service.batch([first["task_id"],second["task_id"]])
    assert len(batch)==2 and all(ids(r).isdisjoint({one,two}) for r in batch)
    assert all(r["excluded_tasks"]==2 for r in batch)


def test_manual_exclusion_and_canonical_origin_limits(service):
    row,_,id1=add(service,"T970026")
    similar,_,id2=add(service,"T970027",("You know, I walked there.",None,"I walked there."))
    service.kb.link_origins(row["origin_id"],similar["origin_id"],"合成同源关系已明确人工确认。")
    full=service.search("You know, I watched it.",options={"max_per_origin":1})
    assert len(full["cases"])==1
    excluded=service.search("You know, I watched it.",exclude_origins=[similar["origin_id"]])
    assert ids(excluded).isdisjoint({id1,id2})
    settled=service.search("You know, I watched it.")
    assert ids(settled)=={id1,id2}
    assert ids(service.reopen(settled["history_id"],"You know, I watched it.",[id1]))=={id2}


def test_index_incremental_and_rebuild_keep_results_and_history(service):
    add(service,"T970028")
    text="You know, it is fine."
    base=service.search(text)
    assert base["index"]["added"]==1
    add(service,"T970029",KEEP,"meaningful_habit")
    next_=service.search(text)
    assert next_["index"]["added"]==1 and not next_["index"]["rebuild"]
    assert set(ids(next_))>set(ids(base))
    assert service.rebuild()["rebuild"] and service.index.status()["documents"]==2
    new=service.search(text)
    assert [(x["entry_id"],x["score"]) for x in new["cases"]]==[(x["entry_id"],x["score"]) for x in next_["cases"]]
    assert ids(service.reopen(base["history_id"],text))==ids(base)


def test_maximum_and_exact_selection_and_no_context_leak_in_history(service):
    add(service,"T970030")
    q="Intro one. You know, I think it is fine. Closing words."
    start=q.index("You")
    end=q.index(" Closing")
    res=service.search(q,selection=(start,end))
    assert res["query_text"]==q[start:end] and res["objects"][0]["start"]==start
    with pytest.raises(ImportProblem,match="出现多次"):
        service.search("You know, then You know",selection="You know")
    with pytest.raises(ImportProblem,match="超过"):
        service.search("text "*90,options={"max_text":60})
    with pytest.raises(ImportProblem,match="已变更"):
        service.reopen(res["history_id"],q.replace("think","thank"))
    with service.index.connect() as db:
        record=dict(db.execute("SELECT * FROM search_history WHERE id=?",(res["history_id"],)).fetchone())
    assert q not in json.dumps(record) and q.encode() not in service.index.path.read_bytes()


def test_no_results_high_threshold_weight_configuration_and_no_index_qualifications(service):
    add(service,"T970031")
    assert service.search("zyzzyva xylophone quasar.")["cases"]==[]
    assert service.search("You know, something.",options={"min_score":.999})["cases"]==[]
    with pytest.raises(ImportProblem,match="权重"):
        service.search("You know.",options={"weights":{"invalid":1}})
    assert settings()["max_results"]==20


def test_external_disclosure_defaults_disabled_requires_specific_file_and_query_scopes(service):
    row,files,entry=add(service,"T970032")
    text="You know, I think it is fine."
    r=service.search(text); ident=r["history_id"]
    gate=scope_status(service,ident,text)
    assert not gate["ready"] and gate["manual_missing"] and gate["missing_files"]
    with pytest.raises(ImportProblem,match="范围授权"):
        external(service,ident,text,confirmed=True)
    for f in gate["files"]:
        declare(service,ident,text,file_ids=[f],confirmed=True,reason="合成样本外部用途明确授权用于验收测试。")
    assert not scope_status(service,ident,text)["ready"]
    declare(service,ident,text,manual_query=True,confirmed=True,reason="合成手输选段明确允许外部范围复制。")
    external_json=json.loads(external(service,ident,text,confirmed=True))
    assert ids(external_json)=={entry}
    service.lib.update_metadata(files["human_corrected"],"en","not_authorized","模拟普通授权撤销。")
    service.lib.update_metadata(files["human_corrected"],"en","authorized","重新允许本地，但不意味着外部。")
    assert files["human_corrected"] in scope_status(service,ident,text)["missing_files"]
    assert not scope_status(service,ident,text)["ready"]


def test_package_all_formats_permissions_and_revision_pins(service):
    a,_,entry=add(service,"T970033")
    t="You know, likely yes."
    r=service.search(t)
    for fmt in ("jsonl","json","md","txt"):
        output=save(service,r["history_id"],fmt,t,confirmed=True)
        assert output["cases"]==1 and Path(output["path"]).read_text(encoding="utf-8")
    service.kb.request_review(entry,"此处是用于验收的再次人审。")
    assert save(service,r["history_id"],"txt",t,confirmed=True)["cases"]==0
    assert not service.reopen(r["history_id"],t)["cases"]


def test_retrieves_confirmed_condition_and_hides_it_when_support_excluded(service):
    for index in range(5):
        text=f"You know, I passed zone {index} safely."
        add(service,f"T97004{index}",(text,None,f"I passed zone {index} safely."))
    add(service,"T970049",KEEP,"meaningful_habit")
    service.patterns.generate()
    _,rules=service.patterns.dashboard()
    ready=next(r for r in rules if r["action"]=="delete" and r["health"]=="eligible")
    service.patterns.review(ready["id"],"confirmed","核验五份合成样本及相关反例。")
    assert service.search("You know, I think it’s fine.")["rules"]
    all_origins=[r["origin_id"] for r in service.kb.groups()]
    result=service.search("You know, I think it’s fine.",exclude_origins=all_origins[:1])
    assert not result["rules"] and "规则" in " ".join(result["notices"])


def test_streamlit_empty_actual_page_controls(service):
    page=AppTest.from_string(f"from pathlib import Path\nfrom engine.retrieval_ui import render_retrieval\nrender_retrieval(Path({str(service.lib.root)!r}))").run(timeout=20)
    assert not page.exception and any("尚无检索历史" in w.value for w in page.info)
    page.text_area(key="r_manual").set_value("You know, there is nothing yet.").run(timeout=20)
    next(w for w in page.button if w.label=="开始本地检索").click().run(timeout=20)
    assert not page.exception and any("没有本轮可检索的有效训练案例" in v.value for v in page.info)


def test_protected_metadata_only_is_not_a_review_text_or_label(service):
    row,_,_=add(service,"T970055",("You know, heldout private.",None,"Heldout private."),split="test")
    with service.lib.connect() as db:
        hidden=service.kb._current(db,[row["id"]],metadata_only=True)[row["id"]]
        assert not hidden["human_reason"] and not hidden["human_notes"] and not hidden["human_treatment"]
        assert all(span=={} for span in hidden["spans"].values())
    assert not service.search(task=row["task_id"])["cases"]


def test_dataset_changes_and_rebuild_cannot_resurrect_heldout(service):
    r,_,eid=add(service,"T970075")
    text="You know, this is fine."
    hit=service.search(text)
    assert ids(hit)=={eid}
    service.kb.assign(r["origin_id"],"test","合成来源改为测试，索引必须去除。")
    assert service.rebuild()["documents"]==0
    assert not service.reopen(hit["history_id"],text)["cases"]
    # Re-publishing after an explicit holdout reassignment still never enters train.
    updated=service.kb.admit([r["id"]],"standard",confirmed=True)
    assert updated[0]["revision"]==2
    assert not service.search(text)["cases"]


def test_rule_retrieval_revalidates_revoked_support_on_existing_history(service):
    created=[]
    for index in range(5):
        text=f"You know, path {index} is clear now."
        created.append(add(service,f"T97008{index}",(text,None,f"Path {index} is clear now.")))
    add(service,"T970089",KEEP,"meaningful_habit")
    service.patterns.generate()
    r=next(r for r in service.patterns.dashboard()[1] if r["action"]=="delete" and r["health"]=="eligible")
    service.patterns.review(r["id"],"confirmed","仅在这五份虚构插话语境核对专家反例。")
    q="You know, I think it is clear."
    history=service.search(q)
    assert history["rules"]
    service.lib.update_metadata(created[0][1]["human_corrected"],"en","pending","隔离撤回支持证据")
    assert not service.reopen(history["history_id"],q)["rules"]
