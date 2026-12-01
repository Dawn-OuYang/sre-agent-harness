#!/bin/sh
set -eu

NEED_INGEST=0
if [ "${FORCE_REINGEST:-0}" = "1" ] || [ ! -f "${RAG_DB}" ]; then
  NEED_INGEST=1
else
  DOC_COUNT=$(python -c "import sqlite3; c=sqlite3.connect('${RAG_DB}'); print(c.execute('SELECT COUNT(*) FROM documents').fetchone()[0])" 2>/dev/null || echo 0)
  if [ "$DOC_COUNT" -lt 15 ]; then
    NEED_INGEST=1
  fi
fi

if [ "$NEED_INGEST" = "1" ]; then
  echo "[rag-ingest] initializing ${RAG_DB}..."
  rag-gate init-db
  rag-gate ingest corpus_harness/base --glob "**/*.md" --license reference
  rag-gate ingest corpus_harness/runbooks --glob "**/*.md" --license internal-runbook
  rag-gate index build --embed-backend bge
else
  echo "[rag-ingest] existing index found (docs=${DOC_COUNT}), ensuring index cache..."
  rag-gate index build --embed-backend bge
fi
