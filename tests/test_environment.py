import importlib
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from engine.environment import ROOT, check_fts5, load_config, runtime_status


@pytest.mark.parametrize("module", ["streamlit", "rapidfuzz", "pandas", "jiwer", "yaml", "docx", "pytest"])
def test_dependency_imports(module):
    assert importlib.import_module(module)


def test_project_venv_and_required_directories():
    assert runtime_status()["isolated"]
    assert all(runtime_status()["directories"].values())
    assert all((ROOT / d).is_dir() for d in ("engine", "tests", "data"))


def test_project_configuration():
    config = load_config()
    assert config["project"] == {"name": "Transcription Trainer", "version": "1.0", "phase": "01"}
    for key in ("audio", "human_corrected", "full_verbatim", "ai_cleaned"):
        assert Path(config["paths"][key]) == Path("data") / key


def test_sqlite_fts5_match():
    ok, detail = check_fts5()
    assert ok, detail


def test_streamlit_page_runs():
    page = AppTest.from_file(str(ROOT / "app.py")).run(timeout=15)
    assert not page.exception
    assert page.title[0].value == "Transcription Trainer V1.0"
    assert page.success[0].value == "基础环境就绪"
    assert any(str(ROOT) in item.value for item in page.text)
