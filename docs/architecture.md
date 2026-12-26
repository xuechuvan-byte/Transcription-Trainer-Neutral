# Architecture and workflow

```mermaid
flowchart LR
  UI["Streamlit workspace"] --> IMP["Ingest and match: ingest.py / library.py"]
  IMP --> DB[("Catalog: Schema v5")]
  DB --> ANA["Alignment and differences: alignment.py / analysis_store.py"]
  ANA --> REV["Case review: review_store.py"]
  REV --> KB["Review-gated knowledge base: knowledge_store.py"]
  KB --> PAT["Patterns: pattern_store.py"]
  KB --> IDX[("Local retrieval index")]
  PAT --> PROMPT["Prompt candidates: prompt_store.py"]
  IDX --> PROMPT
  PROMPT --> EVAL["Independent evaluation: eval_store.py"]
  FLOW["Workflow coordinator: workflow.py"] -.-> UI
  FLOW -.-> KB
  FLOW -.-> EVAL
```

```mermaid
flowchart TD
  A["Import full / human / optional AI draft"] --> B["Match source and references"]
  B --> C["Compare text and flag uncertain differences"]
  C --> D["Human review and authorization check"]
  D --> E["Admit eligible examples with provenance"]
  E --> F["Retrieve examples and draft conditional guidance"]
  F --> G["Evaluate on isolated recordings"]
  G --> H["Explicit local decision; no automatic publication"]
```

The catalog, retrieval, prompt versions, evaluation, and workflow ledgers are local SQLite files. The backup tool copies and verifies local snapshots; it does not upload them. Runtime files are deliberately excluded from version control.
