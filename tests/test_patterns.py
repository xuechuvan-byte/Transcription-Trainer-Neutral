from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from engine.ingest import ImportProblem
from engine.library import Library
from engine.migrate_analysis import migrate as p3
from engine.migrate_review import migrate as p4
from engine.migrate_knowledge import migrate as p5
from engine.migrate_patterns import migrate
from engine.pattern_analysis import identify,thresholds
from engine.pattern_export import save
from engine.pattern_store import Patterns
from test_knowledge import candidate,publish

HABIT=("You know, I went there.", "You know, I went there.", "I went there.")
OBJECT=("Do you know him?", None, "Do you know him?")


@pytest.fixture
def patterns(tmp_path):
    lib=Library(tmp_path/"patterns")
    p3(lib.db,"up"); p4(lib.db,"up"); p5(lib.db,"up"); migrate(lib.db,"up")
    return Patterns(lib)


def admitted(patterns,source_id,texts,category="filler",kind="standard",split="train"):
    case,files,_=candidate(patterns.kb,source_id,texts,split=split,category=category)
    entry=publish(patterns.kb,case,kind)
    return case,files,entry


def populate_fillers(p,start=920000,n=5):
    rows=[]
    for i in range(n):
        tail=f"local synthetic station {i} remains open."
        rows.append(admitted(p,f"T{start+i}",("Um, "+tail,None,tail.capitalize())))
    return rows


def gpt_rule(p,packet,phrase="you know",language="en",feature="discourse_boundary",action="delete"):
    snap,_=p.dashboard()
    with p.lib.connect() as db:
        items=[snap.entries[row[0]] for row in db.execute("SELECT entry_id FROM pattern_packet_items WHERE packet_id=?",(packet,))]
    return dict(packet_id=packet,phrase=phrase,language=language,feature=feature,action=action,
                when="仅在确认是真正的插入语时考虑删除。",avoid="用于真实问句或有实际宾语时不应用。",
                delete_conditions="只有不承担意义的独立语气插入才考虑删除。",
                keep_conditions="谓语、实际问句、宾语或表达态度时需保留。",
                support_ids=[r["entry_id"] for r in items if (r["feature"],r["action"])==(feature,action)],
                counter_ids=[r["entry_id"] for r in items if r["action"]!=action])


def test_separate_tracks_cross_library_event_and_no_rate_claim(patterns):
    case,_,entry=admitted(patterns,"T920101",HABIT,"habit","standard")
    e2=publish(patterns.kb,case,"ai_error")
    admitted(patterns,"T920102",OBJECT,"meaningful_habit")
    snap,_=patterns.dashboard()
    stats=snap.stats()
    assert stats["active_records"]==3 and stats["distinct_events"]==2
    assert stats["tracks"]["standard"]["events"]==2 and stats["tracks"]["ai_error"]["events"]==1
    assert stats["errors"]==[dict(key="missed_habit",count=1,share=1.0,independent_origins=1,tasks=1)]
    assert stats["ai_denominator"]==1 and "accuracy" not in stats and "not_performance" in stats["metric_scope"]
    assert snap.entries[entry]["event_key"]==snap.entries[e2]["event_key"]
    record=snap.evidence(e2)
    assert record["dataset"]=="train" and record["source_offsets"]==[0,10]
    assert record["review_id"] and record["contexts"]["source"]["after"]


def test_event_across_source_aliases_count_once_after_manually_confirming_source(patterns):
    a,_,one=admitted(patterns,"T920103",HABIT,"habit","standard")
    b,_,two=admitted(patterns,"T920104",HABIT,"habit","ai_error")
    assert patterns.dashboard()[0].stats()["distinct_events"]==2
    patterns.kb.link_origins(a["origin_id"],b["origin_id"],"已核对模拟同源别名和同一文稿位置。")
    snap,_=patterns.dashboard()
    assert snap.stats()["distinct_events"]==snap.stats()["independent_origins"]==1
    assert snap.entries[one]["event_key"]==snap.entries[two]["event_key"]


def test_origin_support_cap_preserves_events_without_inflating_independence(patterns):
    rows=populate_fillers(patterns,n=5)
    origin=rows[0][0]["origin_id"]
    for row,_,_ in rows[1:]:
        patterns.kb.link_origins(origin,row["origin_id"],"合成素材录音实为同一来源。")
    snap,_=patterns.dashboard()
    assert snap.stats()["distinct_events"]==5
    model=next(snap.rules(thresholds()))
    assert model["events"]==5 and model["effective_samples"]==2 and model["independent_origins"]==1
    assert model["state"]=="observation"


def test_context_opposite_is_not_blanket_delete_or_same_context_conflict(patterns):
    admitted(patterns,"T920105",HABIT,"habit","ai_error")
    admitted(patterns,"T920106",OBJECT,"meaningful_habit")
    snap,_=patterns.dashboard()
    contrast=snap.contrasts()[0]
    assert (contrast["phrase"],contrast["delete"],contrast["keep"])==("you know",1,1)
    assert contrast["contrast"] and not contrast["same_context_conflict"]
    rules={r["action"]:r for r in snap.rules(thresholds())}
    assert rules["delete"]["feature"]=="discourse_boundary" and rules["keep"]["feature"]=="lexical_question"
    assert rules["delete"]["counter"] and rules["keep"]["counter"]
    assert all(r["state"]=="observation" for r in rules.values())


def test_explicit_repeat_and_emphasis_are_different_contexts():
    assert identify("I,","", " I think so.","repeat")==("i","turn_repeat")
    assert identify("very, very","It’s ", " important.","emphasis")==("very","emphatic_repeat")


def test_same_context_contradiction_detected_and_refuses_confirm(patterns):
    admitted(patterns,"T920107",HABIT,"habit","ai_error")
    keep=("At the end, you know, it will work.","At the end, it will work.","At the end, you know, it will work.")
    admitted(patterns,"T920108",keep,"meaningful_content","ai_error")
    snap,_=patterns.dashboard()
    study=next(r for r in snap.contrasts() if r["phrase"]=="you know")
    assert study["same_context_conflict"] and study["delete"]==1 and study["keep"]==1
    got=patterns.generate(samples=1,origins=1,cap=2)
    assert got["created"]==2
    current=patterns.dashboard()[1]
    assert {r["health"] for r in current}=={"conflict"}
    with pytest.raises(ImportProblem,match="冲突"):
        patterns.review(current[0]["id"],"confirmed","不应跨过同上下文行为冲突。")
    patterns.review(current[0]["id"],"rejected","相同条件下有明确相反处理。")


def test_filter_holdouts_invalid_and_hearing_never_enter_stats(patterns):
    a,_,one=admitted(patterns,"T920110",HABIT,"habit","ai_error")
    admitted(patterns,"T920111",("You know, I waited.","You know, I waited.","I waited."),"habit","ai_error","validation")
    admitted(patterns,"T920112",("You know, I stayed.",None,"I stayed."),"habit","standard","test")
    c,_,invalid=admitted(patterns,"T920113",("Um, return now.",None,"Return now."))
    patterns.kb.set_enabled(invalid,False,"验收模拟停用一条合成案例。")
    assert patterns.dashboard()[0].stats()["excluded"]==dict(holdout_active=2,inactive=1,unverified_snapshot=0)
    assert list(patterns.dashboard()[0].entries)==[one]
    assert patterns.dashboard()[0].stats()["ai_denominator"]==1
    packet=patterns.make_packet(error="missed_habit",confirmed=True)
    assert "stayed" not in patterns.packet_text(packet,confirmed=True)


def test_invalidated_confirmation_and_reapproval_do_not_reuse_cache(patterns):
    rows=populate_fillers(patterns,n=5)
    created=patterns.generate()
    assert created["created"]==1
    rid=created["ids"][0]
    _,record,*_=patterns.detail(rid)
    assert record["health"]=="eligible" and record["numbers"]["effective_samples"]==5
    patterns.review(rid,"confirmed","核对了五个合成事件和对应语境。")
    assert patterns.detail(rid)[1]["human_state"]=="confirmed"
    file=rows[0][1]["human_corrected"]
    patterns.lib.update_metadata(file,"en","not_authorized","合成撤权。")
    snap,record,versions,history,_=patterns.detail(rid)
    assert snap.stats()["distinct_events"]==4 and record["health"]=="stale" and record["numbers"]["support_events"]==4
    assert record["human_state"]=="pending" and history[0]["invalidated_at"]
    with pytest.raises(ImportProblem,match="证据失效"):
        patterns.review(rid,"confirmed","不能批准授权已撤销的证据。")
    report=json.loads(Path(save(patterns,"jsonl",confirmed=True)["path"]).read_text(encoding="utf-8").splitlines()[0])
    assert report["active_records"]==4 and report["withheld_rules"]==1
    patterns.lib.update_metadata(file,"en","authorized","合成重新授权。")
    assert patterns.detail(rid)[1]["human_state"]=="pending"
    patterns.review(rid,"confirmed","重新核验授权后的合成证据。")
    assert patterns.detail(rid)[1]["human_state"]=="confirmed"


def test_alternate_revisions_preserve_history_after_file_and_review_change(patterns):
    rows=populate_fillers(patterns,n=6)
    rid=patterns.generate()["ids"][0]
    p=patterns.detail(rid)[1]
    patterns.review(rid,"confirmed","核实五个来源以上的虚构材料。",p["version_id"])
    kb_entry=rows[0][2]
    patterns.kb.request_review(kb_entry,"模拟撤回人工审核并发起重审。")
    assert patterns.detail(rid)[1]["health"]=="stale"
    assert patterns.generate()["ids"]==[rid]
    _,r,version_history,review_history,_=patterns.detail(rid)
    assert r["revision"]==2 and r["health"]=="eligible" and r["human_state"]=="pending"
    assert len(version_history)==2 and review_history[0]["invalidated_at"]
    changed=rows[1][1]["human_corrected"]
    info=next(x for x in patterns.lib.files() if x["id"]==changed)
    (patterns.lib.root/info["local_path"]).write_bytes(b"changed synthetic transcript")
    assert patterns.detail(rid)[1]["health"]=="stale"


def test_human_scope_text_revision_never_bypasses_review(patterns):
    populate_fillers(patterns)
    rid=patterns.generate()["ids"][0]
    old=patterns.detail(rid)[1]
    patterns.review(rid,"confirmed","沙箱中核对所有支持事件。",old["version_id"])
    new=patterns.edit(rid,old["wording"]|{"when":"仅在人审确认是多余停顿，且后句不受影响时才考虑。"},
                      "新增限制以避免扩大使用范围。",old["version_id"])
    assert new["id"]==rid and new["version_id"]!=old["version_id"]
    assert patterns.detail(rid)[1]["human_state"]=="pending"
    with pytest.raises(ImportProblem,match="一律"):
        patterns.edit(rid,old["wording"]|{"when":"见到就一律删除这个词。"},"这条过度扩展必须拒绝。")


def test_gpt_manual_authorized_packet_and_jsonl_never_confirms(patterns):
    admitted(patterns,"T920114",HABIT,"habit","ai_error")
    admitted(patterns,"T920115",OBJECT,"meaningful_habit")
    with pytest.raises(ImportProblem,match="默认"):
        patterns.make_packet("you know","en")
    packet=patterns.make_packet(error="missed_habit",confirmed=True)
    outgoing=patterns.packet_text(packet,confirmed=True)
    assert "Do " in outgoing and "不得给出无条件删词规则" in outgoing
    data=gpt_rule(patterns,packet)
    assert data["support_ids"] and data["counter_ids"]
    result=patterns.import_gpt((json.dumps(data,ensure_ascii=False)+"\n").encode("utf-8-sig"))
    assert result["saved"]==1
    row=patterns.detail(result["ids"][0])[1]
    assert row["origin"]=="gpt" and row["human_state"]=="pending" and row["health"]=="observation"
    assert patterns.import_gpt(json.dumps([data]))["duplicates"]==1


@pytest.mark.parametrize("bad",["nonexistent","wrong_scope","missing_counter","extra","blank_keep","duplicate_ref","unconditional"])
def test_gpt_scope_structure_and_phantom_refs_fail_closed(patterns,bad):
    admitted(patterns,"T920117",HABIT,"habit","ai_error")
    admitted(patterns,"T920118",OBJECT,"meaningful_habit")
    packet=patterns.make_packet("you know","en",confirmed=True)
    supplied=gpt_rule(patterns,packet)
    if bad=="nonexistent":supplied["support_ids"]=["not-a-real-id"]
    elif bad=="wrong_scope":supplied["feature"]="lexical_question"
    elif bad=="missing_counter":supplied["counter_ids"]=[]
    elif bad=="extra":supplied["publish"]=True
    elif bad=="blank_keep":supplied["keep_conditions"]=""
    elif bad=="unconditional":supplied["when"]="任何时候一律删除这个短语。"
    else:supplied["support_ids"]*=2
    with pytest.raises(ImportProblem):
        patterns.import_gpt(json.dumps(supplied))
    assert not patterns.dashboard()[1]


def test_gpt_revocation_and_heldout_refs_cannot_be_reintroduced(patterns):
    _,files,entry=admitted(patterns,"T920119",HABIT,"habit","ai_error")
    admitted(patterns,"T920120",OBJECT,"meaningful_habit")
    _,_,held=admitted(patterns,"T920121",("You know, I finally waited.",None,"I finally waited."),
                      "habit","standard","validation")
    packet=patterns.make_packet("you know","en",confirmed=True)
    data=gpt_rule(patterns,packet)
    with pytest.raises(ImportProblem,match="不存在于"):
        patterns.import_gpt(json.dumps(data|{"support_ids":[held]}))
    patterns.lib.update_metadata(files["human_corrected"],"en","not_authorized","合成撤权测试。")
    assert entry not in patterns.dashboard()[0].entries
    with pytest.raises(ImportProblem,match="失效"):
        patterns.packet_text(packet,confirmed=True)
    with pytest.raises(ImportProblem,match="失效"):
        patterns.import_gpt(json.dumps(data))


def test_repeat_error_counts_tasks_but_not_duplicate_event(patterns):
    admitted(patterns,"T920122",HABIT,"habit","ai_error")
    admitted(patterns,"T920123",("You know, I went north.","You know, I went north.","I went north."),"habit","ai_error")
    snap,_=patterns.dashboard()
    repeated=snap.repeated_errors()[0]
    assert repeated["events"]==2 and repeated["tasks"]==2 and repeated["independent_origins"]==2


def test_reproducible_and_export_jsonl_csv_markdown(patterns):
    populate_fillers(patterns)
    assert patterns.generate()["created"]==1
    assert patterns.generate()["reused"]==1
    one,_=patterns.dashboard()
    two,_=patterns.dashboard()
    assert one.stats()==two.stats() and one.contrasts()==two.contrasts()
    md=Path(save(patterns,"md",confirmed=True)["path"]).read_text(encoding="utf-8")
    csv=Path(save(patterns,"csv",confirmed=True)["path"]).read_text(encoding="utf-8-sig")
    js=Path(save(patterns,"jsonl",confirmed=True)["path"]).read_text(encoding="utf-8")
    assert "不计算真实准确率" in md and "cross_track_dedup" in csv
    assert any(json.loads(line).get("production_ready") is False for line in js.splitlines())


def test_empty_pattern_state_zero_and_ui_no_rate(patterns):
    snap,_=patterns.dashboard(); s=snap.stats()
    assert s["distinct_events"]==s["ai_denominator"]==0 and s["errors"]==[] and not snap.contrasts()
    assert patterns.generate()["created"]==0
    page=AppTest.from_string(f"from pathlib import Path\nfrom engine.pattern_ui import render_patterns\nrender_patterns(Path({str(patterns.lib.root)!r}))").run(timeout=20)
    assert not page.exception and any("没有有效训练案例" in m.value for m in page.info)
    assert Path(save(patterns,"md",confirmed=True)["path"]).is_file()


def test_nonempty_ui_overview_with_error_rank(patterns):
    admitted(patterns,"T920124",HABIT,"habit","ai_error")
    page=AppTest.from_string(f"from pathlib import Path\nfrom engine.pattern_ui import render_patterns\nrender_patterns(Path({str(patterns.lib.root)!r}))").run(timeout=20)
    assert not page.exception
    assert any(w.label=="已记录 AI 错误事件" and w.value=="1" for w in page.metric)


def test_schema_down_preserves_v4_and_keeps_rule_archive(patterns,tmp_path):
    admitted(patterns,"T920125",HABIT,"habit","ai_error")
    patterns.generate()
    before=migrate(patterns.lib.db,"status")
    with pytest.raises(RuntimeError,match="archive"):
        migrate(patterns.lib.db,"down")
    archive=tmp_path/"verified-v5.sqlite3"
    result=migrate(patterns.lib.db,"down",archive)
    assert result["schema_after"]==4 and result["phase05_tables"]==before["phase05_tables"]
    with sqlite3.connect(archive) as db:
        assert db.execute("PRAGMA user_version").fetchone()==(5,)
        assert db.execute("SELECT count(*) FROM pattern_rules").fetchone()==(1,)
    assert migrate(patterns.lib.db,"up")["schema_after"]==5
    assert patterns.dashboard()[0].stats()["distinct_events"]==1


def test_packet_local_export_rechecks_training_evidence(patterns):
    from engine.pattern_export import save_packet
    _,files,_=admitted(patterns,"T920131",HABIT,"habit","ai_error")
    admitted(patterns,"T920132",OBJECT,"meaningful_habit")
    packet=patterns.make_packet("you know","en",confirmed=True)
    with pytest.raises(ImportProblem,match="明确确认"):
        save_packet(patterns,packet)
    saved=save_packet(patterns,packet,confirmed=True)
    assert Path(saved["path"]).read_text(encoding="utf-8")==patterns.packet_text(packet,confirmed=True)
    patterns.lib.update_metadata(files["human_corrected"],"en","not_authorized","合成撤回。")
    with pytest.raises(ImportProblem,match="失效"):
        save_packet(patterns,packet,confirmed=True)
