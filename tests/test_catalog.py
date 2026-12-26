from __future__ import annotations

import hashlib
import io
import subprocess
import sys
import wave

import pytest
from docx import Document
from streamlit.testing.v1 import AppTest

from engine.ingest import ImportProblem, parse_name, parse_text, read_source, scan_folder
from engine.library import Library

SOURCE = "T9001231"
OTHER = "T9001232"


def wav(value=0):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(value.to_bytes(2, "little", signed=True) * 800)
    return buffer.getvalue()


@pytest.fixture
def lib(tmp_path):
    return Library(tmp_path / "isolated")


def by_name(lib):
    return {file["original_name"]: file for file in lib.files()}


def test_filename_metadata_and_download_suffix():
    value = parse_name("t9001231_00-40-00_00-45-00 (1) (2).MP3")
    assert (value.source_id, value.start, value.end, value.extension) == (SOURCE, 2400, 2700, ".mp3")
    assert value.filename.endswith("(1) (2).MP3")
    assert value.canonical == "t9001231_00-40-00_00-45-00.mp3"
    assert parse_name(SOURCE + ".txt", "human_corrected").kind == "human_corrected"
    assert parse_name(SOURCE + "_full_verbatim.txt").kind == "full_verbatim"
    assert parse_name(SOURCE + "_ai_clean_verbatim.md").kind == "ai_cleaned"
    assert parse_name(SOURCE + "_00-99-00_00-45-00.mp3").issue
    assert parse_name(f"{SOURCE}_{OTHER}.txt").issue


@pytest.mark.parametrize("ext", ["mp3", "wav", "m4a", "flac", "ogg"])
def test_supported_audio_extensions(ext):
    assert parse_name(f"{SOURCE}.{ext}").kind == "audio"


def test_single_import_copies_bytes_unchanged_and_keeps_metadata(lib, tmp_path):
    origin = tmp_path / f"{SOURCE}_00-40-00_00-45-00 (1).wav"
    origin.write_bytes(wav())
    result = lib.add(origin.name, read_source(origin), language="en", notes="synthetic")
    row = lib.files()[0]
    assert result["status"] == "auto"
    assert row["original_name"] == origin.name
    assert row["sha256"] == hashlib.sha256(wav()).hexdigest()
    assert row["size"] == len(wav())
    assert row["imported_at"].endswith("+00:00")
    assert row["notes"] == "synthetic"
    assert row["language"] == "en"
    assert row["authorization"] == "pending"
    assert lib.tasks()[0]["group_id"] == "SOURCE:" + SOURCE
    path, mime = lib.preview(row)
    assert mime == "audio/wav" and path.read_bytes() == origin.read_bytes() == wav()


def test_folder_batch_recursion_and_four_slots(lib, tmp_path):
    source = tmp_path / "incoming"
    source.mkdir()
    (source / "sub").mkdir()
    payloads = {f"{SOURCE}.wav": wav(), f"{SOURCE}_human_corrected.txt": "你好，世界。".encode(),
                f"{SOURCE}_full_verbatim.txt": b"Hello um world.",
                f"{SOURCE}_ai_clean_verbatim.md": b"Hello world."}
    for index, (name, raw) in enumerate(payloads.items()):
        (source / ("sub" if index % 2 else "") / name).write_bytes(raw)
    (source / "ignored.zip").write_bytes(b"not supported")
    assert len(scan_folder(str(source), lib.root)) == 2
    for path in scan_folder(str(source), lib.root, recursive=True):
        lib.add(path.name, read_source(path), source="scan")
    assert len(lib.tasks()) == 1
    assert {record["kind"] for record in lib.tasks()[0]["files"]} == {
        "audio", "human_corrected", "full_verbatim", "ai_cleaned"}
    docs = {f["kind"]: f["language"] for f in lib.files()}
    assert docs["human_corrected"] == "zh" and docs["ai_cleaned"] == "en"
    with pytest.raises(ImportProblem):
        scan_folder(str(lib.root / "database"), lib.root)
    with pytest.raises(ImportProblem):
        scan_folder(r"\\server\share", lib.root)


def test_matching_short_names_and_text_before_audio(lib):
    item = lib.add(f"{SOURCE}.txt", b"Edited.", kind="human_corrected")
    assert item["status"] == "pending"
    assert lib.add(f"{SOURCE}_full_verbatim.txt", b"Um edited. NO. Test")["status"] == "pending"
    lib.add(f"{SOURCE}.wav", wav())
    assert all(row["task_id"] == lib.tasks()[0]["id"] for row in lib.files())
    item = lib.add(f"{OTHER}.txt", b"Other untyped")
    assert item["status"] == "pending"
    assert lib.files()[0]["kind"] == "unclassified"


def test_identical_download_copy_is_duplicate_and_does_not_enlarge_storage(lib):
    lib.add(f"{SOURCE}.wav", wav())
    duplicate = lib.add(f"{SOURCE} (2).WAV", wav(), authorization="authorized")
    assert duplicate["result"] == "duplicate"
    assert len(lib.files()) == 1
    assert lib.files()[0]["authorization"] == "pending"
    with lib.connect() as db:
        assert db.execute("SELECT count(*) FROM blobs").fetchone()[0] == 1
        event = db.execute("SELECT supplied_name,result FROM import_events ORDER BY id DESC").fetchone()
        assert tuple(event) == (f"{SOURCE} (2).WAV", "duplicate")


def test_hash_collision_across_tasks_requires_review_and_never_merges(lib):
    lib.add(f"{SOURCE}.wav", wav())
    row = lib.add(f"{OTHER}.wav", wav(), authorization="authorized")
    assert row["result"] == "shared_content" and row["status"] == "conflict"
    assert len(lib.tasks()) == 1
    file = by_name(lib)[f"{OTHER}.wav"]
    assert file["task_id"] is None
    wrong_task = lib.tasks()[0]["id"]
    with pytest.raises(ImportProblem, match="来源编号"):
        lib.assign(file["id"], wrong_task, "audio")
    correct = lib.create_for(file["id"], "audio")
    assert correct != wrong_task and len(lib.tasks()) == 2
    with lib.connect() as db:
        assert db.execute("SELECT count(*) FROM blobs").fetchone()[0] == 1


def test_exact_slice_joins_never_mix_other_task_or_slice(lib):
    a, b = "00-40-00_00-45-00", "00-45-00_00-50-00"
    lib.add(f"{SOURCE}_{a}.wav", wav(1))
    lib.add(f"{SOURCE}_{b}.wav", wav(2))
    lib.add(f"{OTHER}_{a}.wav", wav(3))
    first = f"{SOURCE}_{a}_human_corrected.txt"
    wrong = f"{OTHER}_{b}_human_corrected.txt"
    range_less = f"{SOURCE}_full_verbatim.txt"
    assert lib.add(first, b"Right slice")["status"] == "auto"
    assert lib.add(wrong, b"Other task no such slice")["status"] == "pending"
    assert lib.add(range_less, b"Ambiguous")["status"] == "conflict"
    files = by_name(lib)
    assert files[first]["task_id"] == files[f"{SOURCE}_{a}.wav"]["task_id"]
    assert files[first]["task_id"] != files[f"{SOURCE}_{b}.wav"]["task_id"]
    with pytest.raises(ImportProblem, match="范围"):
        lib.assign(files[first]["id"], files[f"{SOURCE}_{b}.wav"]["task_id"], "human_corrected")
    tasks = lib.tasks()
    assert len(tasks) == 3
    assert len({t["group_id"] for t in tasks if t["source_number"] == SOURCE}) == 1


def test_late_slice_triggers_recheck_but_never_displaces_manual_match(lib):
    lib.add(f"{SOURCE}.wav", wav(1))
    loose = f"{SOURCE}_human_corrected.txt"
    lib.add(loose, b"Edited")
    original = by_name(lib)[loose]
    assert original["status"] == "auto"
    lib.add(f"{SOURCE}_00-10-00_00-11-00.wav", wav(2))
    assert by_name(lib)[loose]["status"] == "conflict"
    lib.assign(original["id"], original["task_id"], "human_corrected")
    lib.add(f"{SOURCE}_00-11-00_00-12-00.wav", wav(3))
    assert by_name(lib)[loose]["status"] == "manual"


def test_slot_conflict_hold_supplement_and_missing_file(lib):
    lib.add(f"{SOURCE}.wav", wav(1))
    first, second = f"{SOURCE}_human_corrected.txt", f"{SOURCE}_human_corrected (1).txt"
    lib.add(first, b"Version one")
    assert lib.add(second, b"Version two")["status"] == "conflict"
    files = by_name(lib)
    assert files[first]["status"] == "conflict"
    task_id = lib.tasks()[0]["id"]
    assert len(lib.files(task_id)) == 1
    lib.assign(files[first]["id"], task_id, "human_corrected")
    assert by_name(lib)[second]["status"] == "conflict"
    lib.detach(files[first]["id"])
    assert by_name(lib)[first]["task_id"] is None
    assert by_name(lib)[second]["status"] == "auto"
    missing = by_name(lib)[second]
    (lib.root / missing["local_path"]).unlink()
    with pytest.raises(ImportProblem, match="缺失"):
        lib.preview(missing)
    assert by_name(lib)[second]["id"] == missing["id"]
    supp = lib.add("draft.md", b"Manual supplement", kind="ai_cleaned", target=task_id)
    assert supp["status"] == "manual"
    conflict = lib.add(f"{OTHER}_full_verbatim.txt", b"Different SOURCE", target=task_id)
    assert conflict["status"] == "conflict" and by_name(lib)[f"{OTHER}_full_verbatim.txt"]["task_id"] is None


@pytest.mark.parametrize(("encoding", "sample"), [
    ("utf-8", "Hello"), ("utf-8-sig", "听写练习"), ("utf-16", "中文"),
    ("gb18030", "简体中文语音转录校对样本𠀀"), ("cp950", "繁體中文語音轉錄校對樣本"),
])
def test_txt_chinese_english_and_legacy_encodings(encoding, sample):
    data = sample.encode(encoding)
    assert parse_text(data, ".txt", encoding)[0] == sample
    if encoding != "cp950":
        assert parse_text(data, ".txt")[0] == sample
    else:
        # Legacy code pages can both decode the same bytes; explicit selection is authoritative.
        assert parse_text(data, ".txt")[1] in ("cp950", "gb18030")


def test_docx_paragraphs_and_tables_and_bad_input(lib):
    document = Document()
    document.add_paragraph("你好 English")
    document.add_table(rows=1, cols=2).rows[0].cells[0].text = "样本"
    buffer = io.BytesIO()
    document.save(buffer)
    lib.add(f"{SOURCE}_human_corrected.docx", buffer.getvalue())
    row = lib.files()[0]
    assert row["encoding"] == "docx" and row["language"] == "zh-en"
    assert lib.preview(row)[0] == "你好 English\n样本\t"
    with pytest.raises(ImportProblem):
        lib.add("bad.docx", b"not docx")
    assert len(lib.files()) == 1


def test_authorization_view_is_fail_closed_for_pending_unmatched_and_revoked(lib):
    lib.add(f"{SOURCE}.wav", wav())
    lib.add(f"{SOURCE}_human_corrected.txt", b"Candidate")
    lib.add(f"{OTHER}_full_verbatim.txt", b"Authorized yet unmatched", authorization="authorized")
    candidate = by_name(lib)[f"{SOURCE}_human_corrected.txt"]["id"]
    def eligible():
        with lib.connect() as db:
            return [row[0] for row in db.execute("SELECT id FROM authorized_matched_files")]
    assert eligible() == []
    lib.update_metadata(candidate, "en", "authorized", "explicit")
    assert eligible() == [candidate]
    lib.update_metadata(candidate, "en", "not_authorized", "revoked")
    assert eligible() == []


def test_new_process_restores_database_and_blobs(lib):
    code_insert = """
import sys
from engine.library import Library
r=Library(sys.argv[1]).add('T6111_human_corrected.txt', '重启恢复'.encode(), source='paste')
print(r['id'])
"""
    code_restore = """
import sys
from engine.library import Library
l=Library(sys.argv[1])
f=l.files()[0]
assert l.preview(f)[0] == '重启恢复'
print(f['id'])
"""
    common = dict(check=True, capture_output=True, text=True, timeout=15)
    first = subprocess.run([sys.executable, "-B", "-c", code_insert, str(lib.root)], **common)
    second = subprocess.run([sys.executable, "-B", "-c", code_restore, str(lib.root)], **common)
    assert first.stdout.strip() == second.stdout.strip() == "1"
    with lib.connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_streamlit_paste_and_catalog_tabs(lib):
    page = AppTest.from_string(
        f"from pathlib import Path\nfrom engine.catalog_ui import render_catalog\nrender_catalog(Path({str(lib.root)!r}))"
    ).run(timeout=15)
    assert not page.exception
    assert [tab.label for tab in page.tabs] == ["数据导入", "任务列表", "文件匹配", "任务详情"]
    page.radio(key="import_source").set_value("粘贴文本").run(timeout=15)
    next(w for w in page.text_input if w.label == "文稿文件名").set_value(f"{SOURCE}_human_corrected.txt")
    next(w for w in page.text_area if w.label == "粘贴文稿").set_value("模拟稿件 English")
    page.run(timeout=15)
    next(w for w in page.button if w.label == "保存粘贴文本").click().run(timeout=15)
    assert not page.exception
    assert lib.files()[0]["original_name"] == f"{SOURCE}_human_corrected.txt"
    assert lib.preview(lib.files()[0])[0] == "模拟稿件 English"


def test_single_and_batch_in_streamlit_file_picker(lib):
    page = AppTest.from_string(
        f"from pathlib import Path\nfrom engine.catalog_ui import render_catalog\nrender_catalog(Path({str(lib.root)!r}))"
    ).run(timeout=15)
    audio_name = f"{SOURCE}.wav"
    page.file_uploader[0].set_value((audio_name, wav(), "audio/wav")).run(timeout=15)
    next(w for w in page.button if w.label == "导入所选文件").click().run(timeout=15)
    assert not page.exception and len(lib.files()) == 1
    page.radio(key="main_count").set_value("批量文件").run(timeout=15)
    page.file_uploader[0].set_value([
        (f"{SOURCE}_human_corrected.txt", b"Synthetic clean", "text/plain"),
        (f"{SOURCE}_full_verbatim.txt", b"Synthetic, um, full", "text/plain"),
    ]).run(timeout=15)
    next(w for w in page.button if w.label == "导入所选文件").click().run(timeout=15)
    assert not page.exception and len(lib.files(lib.tasks()[0]["id"])) == 3


def test_unrecognized_range_style_is_not_treated_as_a_whole_recording(lib):
    literal = f"{SOURCE}_00-40-00-00-45-00.wav"
    result = lib.add(literal, wav())
    assert result["status"] == "conflict"
    assert not lib.tasks()


def test_task_detail_renders_audio_and_document_previews(lib):
    audio_name = f"{SOURCE}.wav"
    text_name = f"{SOURCE}_human_corrected.txt"
    lib.add(audio_name, wav())
    lib.add(text_name, "预览中文 Preview".encode())
    from_fixture = f"from pathlib import Path\nfrom engine.catalog_ui import render_catalog\nrender_catalog(Path({str(lib.root)!r}))"
    page = AppTest.from_string(from_fixture).run(timeout=15)
    task_id = lib.tasks()[0]["id"]
    next(w for w in page.selectbox if w.label == "选择任务查看详情").set_value(task_id).run(timeout=15)
    audio_row = by_name(lib)[audio_name]
    text_row = by_name(lib)[text_name]
    page.selectbox(key=f"details_file_{task_id}").set_value(audio_row["id"]).run(timeout=15)
    page.checkbox(key=f"detail_preview_{audio_row['id']}").check().run(timeout=15)
    assert not page.exception and len(page.get("audio")) == 1
    page.selectbox(key=f"details_file_{task_id}").set_value(text_row["id"]).run(timeout=15)
    page.checkbox(key=f"detail_preview_{text_row['id']}").check().run(timeout=15)
    assert not page.exception and any(item.value == "预览中文 Preview" for item in page.code)
