# Transcription Trainer

Transcription Trainer (转录训练) is a local-first workspace for comparing verbatim transcripts with edited Clean Verbatim drafts, reviewing proposed edits, and turning approved examples into reusable guidance. It is intended for transcription quality control and supervised workflow improvement—not for training a speech or language model.

## Core features

| Capability | What the application does |
| --- | --- |
| Clean Verbatim processing | Imports full, AI-edited and human-corrected text, and uses their roles explicitly. Clean text is supplied by the user; the app does not automatically transcribe audio. |
| Text alignment and difference analysis | Aligns Chinese and English text and shows two- or three-manuscript comparisons. It separates identified speaker and formatting changes and flags uncertain cases. |
| Cleaning pattern extraction | Groups recurring edits, counts examples and surfaces contrasting keep/delete contexts. |
| Human-in-the-loop review | Lets the reviewer confirm, reject, skip, or split a proposed case; preserves provenance and review history. |
| Knowledge base management | Maintains reviewed entries with eligibility, authorization, recording provenance, and dataset separation. |
| Continuous learning workflow | Takes selected, reviewed examples into the knowledge base explicitly and updates local search and candidate rules. |
| Retrieval and prompt optimization | Finds comparable examples with SQLite FTS5 or a fallback, builds candidate prompt variants, and tracks their revisions. It does not publish prompts automatically. |
| Evaluation and testing | Supports hash-bound, manually collected outputs, blinded review, paired deletion metrics, and synthetic regression tests. |

## System architecture

The [architecture and workflow diagrams](docs/architecture.md) map the source modules and database boundaries.

## Daily workflow

1. Attach a full transcript and human reference to the same recording. Optionally include an AI-cleaned draft to distinguish observed AI edits from reference edits.
2. Compare the drafts, then review specific candidate edits instead of accepting all text differences as valid rules.
3. Confirm usage authorization and recording provenance before admitting cases. Keep held-out recordings out of learning and retrieval.
4. Refresh the index and draft a candidate prompt. Evaluate on a separate recording, using the same input across variants. Local review and evaluation do not trigger production deployment.

## Technology stack

Python 3.12, Streamlit, SQLite and FTS5, RapidFuzz, pandas, JiWER, PyYAML, python-docx, charset-normalizer, and pytest. The Windows launcher binds to localhost.

## Installation

Place the repository on **D:** on Windows and install Python 3.12. In the project directory run:

```powershell
.\install.bat
.\start.bat
```

If the installer cannot find Python, pass the full path to your installed interpreter as the first argument. The installer creates a project-local virtual environment and places its temporary files and package cache on D:. Open [the local workspace](http://127.0.0.1:8520). Run `.\stop.bat` to stop the verified project listener. Both start and stop accept a port argument.

## Usage

In the sidebar, open **添加任务** (Add task) to import data, **我的文件** (My files) to check roles and matches, and **稿件对比** (Compare drafts) to inspect the result. Case review, knowledge management, prompt candidates, evaluation, and backups are in **更多工具** (More tools).

The [synthetic demo](examples/README.md) contains three invented text files. No audio is necessary to try comparisons. Uncertain matches and missing authorization should be reviewed rather than bypassed.

## Testing

Run the full suite from the repository root. The test temp root should be new and disposable.

```powershell
New-Item -ItemType Directory .runtime\tmp -Force | Out-Null
$env:TEMP=(Resolve-Path .runtime\tmp).Path
$env:TMP=$env:TEMP
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider --basetemp=.runtime\pytest-local
```

See [verification](docs/testing.md) for the observed results.

## Roadmap

Implemented: local import, review, retrieval, prompt candidates, evaluation, and recovery tools. Future work: better long-recording alignment, finer adjudication for compound edits, and an independently controlled evaluation using explicitly authorized recordings.

## Limitations and data handling

A text difference does not establish intent, a transcription error, or a correct edit. Alignment can be uncertain, especially on repetitive or reordered passages. Automated counts and candidate scores are not real-world accuracy claims. External AI output is optional and supplied manually; the app does not train a model or call a paid model API. Local authorization is not permission to send a file to an external service.

The repository contains no customer recordings, reference manuscripts, runtime databases, local prompt baselines, or operational logs. This is a clean-start distribution; it is not an in-place migration of an existing workspace. A license has not been selected.

## Existing workspace compatibility

Before opening an existing workspace with this release, make a complete offline
backup and test on a copy. The catalog upgrades source-identification column
names without changing its schema version. The separate prompt database upgrades
the stored marker for user-confirmed baselines without modifying the baseline
bytes. Changes are transactional per database, not across both files. To go back
to the earlier application, restore both database copies from the same backup;
do not point the earlier application at upgraded databases.
