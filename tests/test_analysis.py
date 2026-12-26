import csv
import io
import json
import random
import sqlite3
import time

import pytest
from streamlit.testing.v1 import AppTest

from engine.alignment import MODES, AlignmentProblem, align, tokenize
from engine.analysis_store import AnalysisStore, counts, export
from engine.ingest import ImportProblem
from engine.library import Library
from engine.migrate_analysis import migrate

FULL = "Speaker 1: Um, yeah, I-I chose four, I mean five."
CLEAN = "Speaker 1: Yes, I chose five."
HUMAN = "Speaker 1: Yes, I chose five!"


def named(lib, task_source, role, text):
    suffix = {"human_corrected": "human_corrected", "full_verbatim": "full_verbatim", "ai_cleaned": "ai_clean_verbatim"}
    result = lib.add(f"{task_source}_{suffix[role]}.txt", text.encode())
    return result["id"]


def fixture_task(lib, source_id="T9101", third=True):
    # No audio: an explicitly matched pair suffices.
    a = named(lib, source_id, "full_verbatim", FULL)
    task = lib.create_for(a, "full_verbatim")
    b = named(lib, source_id, "human_corrected", HUMAN)
    lib.assign(b, task, "human_corrected")
    if third:
        c = named(lib, source_id, "ai_cleaned", CLEAN)
        lib.assign(c, task, "ai_cleaned")
    return task, a, b


@pytest.fixture
def store(tmp_path):
    lib = Library(tmp_path / "phase03")
    migrate(lib.db, "up")
    return AnalysisStore(lib)


def compare(source, target, mode="full_human"):
    items = align(source, target, mode)
    for side, raw in (("source", source), ("target", target)):
        offset = 0
        for item in items:
            a, b = item[f"{side}_start"], item[f"{side}_end"]
            assert a == offset and a <= b
            assert item[f"{side}_text"] == raw[a:b]
            offset = b
        assert offset == len(raw)
        assert "".join(item[f"{side}_text"] for item in items) == raw
    return items


@pytest.mark.parametrize(("first", "second", "label"), [
    ("Um, walk with me.", "Walk with me.", "filler"),
    ("嗯，我们出发吧。", "我们出发吧。", "filler"),
    ("嗯，我们 go 吧。", "我们 go 吧！", "filler"),
    ("I think I think we should go.", "I think we should go.", "repetition"),
    ("Um, I think I think we should go.", "I think we should go.", "repetition"),
    ("It is very very important!", "It is very important!", "emphasis"),
    ("I-I went outside.", "I went outside.", "stutter"),
    ("Yeah, I'm here.", "Yes, I'm here.", "yeah_yes"),
    ("I paid six, I mean seven dollars.", "I paid seven dollars.", "self_repair"),
    ("We went to the pear.", "We went to the pier.", "mishearing"),
    ("I never said this was safe.", "I said this was safe.", "content_loss"),
    ("They left in the afternoon to see a friend.", "Everything was ready before the exam started.", "rewriting"),
    ("Well, let's start.", "Let's start.", "turn_start"),
    ("I, you know, agreed.", "I agreed.", "habit"),
])
def test_candidates_and_lossless_offsets(first, second, label):
    items = compare(first, second)
    assert any(label in i["tags"] for i in items)


def test_repetition_is_ambiguous_and_grammar_is_preserved():
    items = compare("I I seen it.  He don't know.\r\n", "I seen it.  He don't know.\r\n")
    assert any(i["confidence"] == "ambiguous" for i in items)
    assert "He don't know." in "".join(i["target_text"] for i in items if i["kind"] == "retain")
    assert all("He doesn't know" not in i["target_text"] for i in items)


def test_no_cleaning_decision_from_filler_list():
    items = compare("Um, it works.", "Um, it works.", "full_ai")
    marked = [i for i in items if "under_cleaning" in i["tags"]]
    assert len(marked) == 1
    assert marked[0]["source_text"] == "Um" and marked[0]["kind"] == "retain"
    assert not any("under_cleaning" in i["tags"] for i in compare("Um, it works.", "Um, it works.", "full_human"))


def test_formatting_only_does_not_replace_sentence():
    a = "[00:00:01] Speaker 1: **We go**, now.\n  中文测试 [00:01:02]"
    b = "[00:00:02] Speaker 2: We go! now.\n\n中文测试 [00:01:03]"
    items = compare(a, b)
    types = {i["kind"] for i in items}
    assert {"speaker", "timestamp", "markdown", "punctuation", "paragraph", "retain"} <= types
    assert not any(i["kind"] in ("replace", "delete", "insert") for i in items)
    speaker_change = next(i for i in items if i["kind"] == "speaker")
    assert speaker_change["source_speaker"]["start"] == "Speaker 1"
    assert speaker_change["target_speaker"]["start"] == "Speaker 2"
    assert any(i["kind"] == "case" for i in compare("Hello", "hello"))
    tokens, _ = tokenize(a)
    assert any(t.kind == "timestamp" and t.raw == "[00:01:02]" for t in tokens)
    assert any(t.kind == "space" for t in tokens)


@pytest.mark.parametrize(("a", "b"), [("", ""), ("", "Hello。"), ("你好\n", ""), ("\r\n", "\n")])
def test_empty_and_one_sided(a, b):
    compare(a, b)


def test_large_insert_and_omission():
    paragraph_a = "The first unique anchor.\n"
    paragraph_b = "The final independent anchor.\n"
    removed = "We took a ferry and missed a connecting bus. " * 100 + "\n"
    inserted = "我们今天不能公开材料，需要继续审查。 " * 150 + "\n"
    items = compare(paragraph_a + removed + paragraph_b, paragraph_a + paragraph_b + inserted)
    assert sum(len(i["source_text"]) for i in items if i["operation"] == "delete") > 4_000
    assert sum(len(i["target_text"]) for i in items if i["operation"] == "insert") > 2_000


def test_unicode_mixed_alignment_random_roundtrip():
    rng = random.Random(9487)
    atoms = ["A", "é", "嗯", "，", "\n", "\r\n", "\v", "👩‍🔬", " ", "你", "大", "好", "we", "’", "#", "</mark>"]
    for _ in range(65):
        a, b = ("".join(rng.choices(atoms, k=rng.randrange(38))) for _ in range(2))
        compare(a, b)


def test_migration_rollback_preserves_v1_rows_backups_v2_and_persists(tmp_path):
    lib = Library(tmp_path / "migrate")
    task, _, _ = fixture_task(lib)
    original_id = next(t["id"] for t in lib.tasks())
    up = migrate(lib.db, "up")
    assert (up["schema_before"], up["schema_after"]) == (1, 2)
    assert up["phase02_tables"]["files"]["count"] == 3
    assert migrate(lib.db, "up")["schema_before"] == 2
    saved = AnalysisStore(lib).analyze(task, "full_human")
    archive = tmp_path / "pre-down.sqlite3"
    down = migrate(lib.db, "down", archive)
    assert (down["schema_before"], down["schema_after"]) == (2, 1)
    assert original_id == next(t["id"] for t in Library(lib.root).tasks())
    assert down["phase02_tables"] == up["phase02_tables"]
    with sqlite3.connect(archive) as db:
        assert db.execute("SELECT id FROM analysis_runs").fetchone() == (saved["run_id"],)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with pytest.raises(ImportProblem):
        AnalysisStore(lib)
    assert migrate(lib.db, "up")["phase02_tables"] == up["phase02_tables"]


def test_migration_refuses_missing_database_and_unarchived_downgrade(store, tmp_path):
    missing = tmp_path / "bad.sqlite3"
    with pytest.raises(FileNotFoundError):
        migrate(missing, "up")
    assert not missing.exists()
    with pytest.raises(RuntimeError, match="归档"):
        migrate(store.library.db, "down")
    assert migrate(store.library.db, "status")["schema_after"] == 2


def test_three_modes_no_audio_persistence_review_reuse_and_exports(store):
    task, _, _ = fixture_task(store.library)
    runs = [store.analyze(task, key)["run_id"] for key in MODES]
    assert len(set(runs)) == 3
    assert store.analyze(task, "full_human") == {"run_id": runs[0], "reused": True}
    reopened = AnalysisStore(Library(store.library.root))
    result = reopened.run(runs[0])
    assert (result["source_text"], result["target_text"]) == (FULL, HUMAN)
    assert len(result["source_sha"]) == len(result["target_sha"]) == 64
    assert result["items"][0]["review_status"] == "pending"
    item = next(i for i in result["items"] if i["operation"] != "retain")
    reopened.review(item["id"], "confirmed", "模拟人工复核，不等于训练准入")
    new = reopened.run(runs[0])
    assert any(i["review_status"] == "confirmed" for i in new["items"])
    assert sum(counts(new)[0].values()) > 0
    assert list(csv.DictReader(io.StringIO(export(new, "csv").lstrip("\ufeff"))))[0]["task_id"] == str(task)
    exported = [json.loads(line) for line in export(new, "jsonl").splitlines()]
    assert exported[0]["record"] == "run" and exported[1]["source_sha"] == result["source_sha"]
    assert exported[1]["source_start"] == 0 and "audio_time" not in exported[1]
    with store.library.connect() as db:
        assert db.execute("SELECT count(*) FROM authorized_matched_files").fetchone()[0] == 0


def test_batch_dedup_eligibility_and_stale_after_source_replacement(store):
    lib = store.library
    task, source, _ = fixture_task(lib, third=False)
    run = store.analyze(task, "full_human")["run_id"]
    assert store.eligible_tasks("ai_human") == []
    assert len(store.batch([task, task, 9999], "full_human")) == 2
    # Metadata update leaves the same match in place.
    lib.update_metadata(source, "en", "pending", "unchanged")
    assert store.run(run)["stale_at"] is None
    lib.detach(source)
    item = store.run(run)["items"][0]
    with pytest.raises(ImportProblem, match="过期"):
        store.review(item["id"], "confirmed", "")
    assert store.run(run)["stale_at"]
    replacement = lib.add("T9101_full_verbatim (2).txt", b"Speaker 1: This is a replacement.")["id"]
    lib.assign(replacement, task, "full_verbatim")
    revised = store.analyze(task, "full_human")["run_id"]
    assert revised != run
    assert store.run(revised)["source_sha"] != store.run(run)["source_sha"]
    assert store.run(run)["source_text"] == FULL
    assert store.analyze(task, "full_human")["reused"]


def test_library_auto_reconcile_does_not_expire_unchanged_pair(store):
    lib = store.library
    source_id = "T2222"
    lib.add(source_id + ".wav", b"synthetic wav placeholder; not played")
    named(lib, source_id, "full_verbatim", FULL)
    named(lib, source_id, "human_corrected", HUMAN)
    task = lib.tasks()[0]["id"]
    run = store.analyze(task, "full_human")["run_id"]
    named(lib, "T2223", "full_verbatim", "Another independent text.")
    assert store.run(run)["stale_at"] is None


def test_external_source_change_expires_when_rechecked(store):
    lib = store.library
    task, source, _ = fixture_task(lib, third=False)
    existing = store.analyze(task, "full_human")["run_id"]
    row = next(f for f in lib.files(task) if f["id"] == source)
    (lib.root / row["local_path"]).write_text("simulated tampering", encoding="utf-8")
    with pytest.raises(ImportProblem, match="SHA-256"):
        store.analyze(task, "full_human")
    assert store.run(existing)["stale_at"]


def test_confirm_real_recording_across_source_and_can_split(store):
    lib = store.library
    a, _, _ = fixture_task(lib, "T71001", third=False)
    b_file = named(lib, "T71002", "full_verbatim", "Another cut of the same actual recording.")
    b = lib.create_for(b_file, "full_verbatim")
    with pytest.raises(ImportProblem):
        store.set_origin(a, "interview-01", "")
    assert store.set_origin(a, "interview-01", "合成同源证据") == store.set_origin(b, "INTERVIEW-01", "合成同源")
    assert [t["source_number"] for t in lib.tasks()] == ["T71002", "T71001"]
    assert store.set_origin(b, "interview-02", "合成切分复核") != store.origin(a)["origin_id"]
    store.clear_origin(b)
    assert store.origin(b) is None


def test_app_analysis_controls_review_and_prompt_integrity(store):
    task, _, _ = fixture_task(store.library)
    code = f"from pathlib import Path\nfrom engine.analysis_ui import render_analysis\nrender_analysis(Path({str(store.library.root)!r}))"
    page = AppTest.from_string(code).run(timeout=15)
    page.selectbox(key="analysis_task").set_value(task).run(timeout=15)
    next(w for w in page.button if w.label == "运行单任务分析").click().run(timeout=15)
    assert not page.exception
    run_id = store.runs(task)[0]["id"]
    assert any(m.label == "变化条目" and int(m.value) > 0 for m in page.metric)
    change = next(item for item in store.run(run_id)["items"] if item["operation"] != "retain")
    page.selectbox(key=f"diff_pick_{run_id}").set_value(change["id"]).run(timeout=15)
    assert not page.exception and any("⟦" in v.value for v in page.code)
    root_prompt = AppTest.from_string(
        "from engine.analysis_ui import prompt_panel\nfrom engine.environment import ROOT\nprompt_panel(ROOT)"
    ).run(timeout=15)
    assert not root_prompt.exception and "不要请求、参考或推断任何人工标准稿" in root_prompt.code[0].value


def simulated(minutes):
    # 150 English terms/minute plus Chinese and formatting, one line per utterance.
    count = minutes * 10
    left, right = [], []
    for i in range(count):
        left.append(f"Speaker 1: Turn {i}. Um, I I took the train, you know, then walked home yesterday. 好的。\n")
        right.append(f"Speaker 1: Turn {i}. I took the train, then walked home yesterday. 好的。\n")
    return "".join(left), "".join(right)


@pytest.mark.parametrize(("minutes", "cap"), [(5, 6.0), (60, 18.0)])
def test_synthetic_transcript_performance(minutes, cap):
    a, b = simulated(minutes)
    started = time.perf_counter()
    items = compare(a, b)
    elapsed = time.perf_counter() - started
    assert len(items) > minutes * 10 and elapsed < cap


def test_rejects_over_cap_instead_of_fabricating():
    with pytest.raises(AlignmentProblem, match="拆分"):
        align("A" * 240001, "", "full_human")


def test_structural_changes_remain_visible_when_adjacent_words_change():
    raw = "Speaker 1: Um, yeah, I-I bought four, I mean five books.\n嗯，我们 go 吧。"
    target = "Speaker 2: Yes, I bought five books!\n我们 go 吧。"
    items = compare(raw, target)
    assert any(i["kind"] == "speaker" and i["source_text"] == "Speaker 1:" for i in items)
    assert any(i["kind"] == "punctuation" and i["source_text"] == "." and i["target_text"] == "!" for i in items)
    assert any("yeah_yes" in i["tags"] for i in items)
