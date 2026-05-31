# DocChat — PRD (post-Feb-2026 patch fork)

## Problem Statement (verbatim summary)
DocChat existing app needed 9 targeted bug fixes without rewriting the architecture:
1. Hybrid search dense/sparse weights ignored (behaves like dense-only).
2. KB search does not search all documents in the KB.
3. Documents assigned to a KB from the Documents page are not searchable.
4. Widgets share the broken retrieval.
5. Share Links ignore some documents.
6. Widget follow-up questions lose conversation memory.
7. Editor cannot chat with admin-assigned resources.
8. Editor's own resources are ignored when mixed with admin-assigned in share links.
9. Share Link modal has broken scrolling (overflows viewport).
Plus: Qdrant audit (already active in embedded mode), structured retrieval debug logs.

## User Personas
- **Admin** (role=`admin`/`owner`): universal access — every doc/KB/share/widget.
- **Editor** (role=`editor`): own uploads + admin-assigned docs/KBs.
- **Guest** (token via share-link / widget visitor): scoped to link/widget docs+KBs.

## Core Architecture
- FastAPI backend on :8001 (supervised), MongoDB, Qdrant (KB chunks; embedded mode → `/app/backend/uploads/qdrant_local`).
- React frontend on :3000 (CRA + craco + tailwind). All API calls via `REACT_APP_BACKEND_URL` + `/api`.
- LLM via Emergent Universal Key (`emergent` provider, OpenAI-compatible).
- Embeddings: fastembed BAAI/bge-small-en-v1.5 (dense) + Splade_PP_en_v1 (sparse). Chroma MiniLM as fallback embedder.

## What's Been Implemented

### 2026-05-29 (prior fork)
See git log for the full Module 2 (KB management), Module 5 (workflows), Module 6 (MCP) wiring and the iteration_1/2 reports under `/app/test_reports/`.

### 2026-05-31 (this fork) — 9 targeted fixes
**Backend**
- `services/qdrant/hybrid_search.py`
  - **Issue 1 fix**: `search()` now performs a manual weighted fusion (min-max normalised dense + sparse scores) when `dense_weight`/`sparse_weight` are set; falls back to native Qdrant RRF otherwise.
  - New `update_chunks_payload(doc_ids, set_fields)` helper used by all post-ingestion access/KB metadata changes.
  - Added structured JSON debug events: `vector_only_search`, `keyword_search`, `hybrid_search_weighted`, `hybrid_search_rrf`, `payload_update`.
- `services/rag.py:retrieve` — loads KB config (`dense_weight`, `sparse_weight`, `similarity_threshold`, `search_mode`) and passes it through to the strategy. Emits a `rag.retrieve` JSON log. Picks the strategy named in `kb.search_mode`.
- `routers/documents.py`
  - `update_assignments` and `bulk_assign_documents` push `assigned_editors` into the Qdrant payload (**Issue 7**).
  - `bulk_assign_kb` pushes new `kb_id` AND merged `assigned_editors` into the Qdrant payload (**Issues 3 + 7**).
- `routers/knowledge_base.py:update_kb_assignments` — sync per-doc `assigned_editors` payload across every chunk in the KB (**Issue 7**).
- `routers/chat.py` — for guest paths, set `is_admin=True` so the per-chunk access filter is bypassed; share-link creator already validated doc/KB ownership at creation time (**Issues 5 + 8**).
- `routers/widget_public.py`
  - Loads prior `messages[]` from the widget session as RAG `history` (**Issue 6**).
  - Persists user + assistant messages back to the session.
  - Switched to `is_admin=True` so multi-owner widget docs all return hits.

**Frontend**
- `pages/ShareLinks.jsx` — Create-share dialog now uses `max-h-[90vh] overflow-y-auto`, so the modal stays inside the viewport and scrolls internally (**Issue 9**).

**Tests**
- `backend/tests/test_fixes_feb2026.py` — async smoke test for all 9 fixes; PASS in 14s on the current pod.

### Auth / Seed
- Bootstrap admin: `admin@docchat.com / Admin@123` (role=admin, id `be58a438-…`)
- Editor user: `editor@docchat.com / Editor@123` (role=editor, id `59f16733-…`)
- Stored in `/app/memory/test_credentials.md`.

### Qdrant audit
- Already active in **embedded mode** (`/app/backend/uploads/qdrant_local`). No migration required.
- Collection schema supports both `dense` (384-d cosine) and `sparse` named vectors.

## Validation
- All 9 issues PASS in `tests/test_fixes_feb2026.py` (single-run smoke).
- Issue 9 verified via Playwright screenshot — dialog `maxHeight: 630px`, `overflowY: auto`, scrollable content height 863 > 628.
- Structured logs emitted on every retrieval call; weighted fusion path confirmed in logs (`hybrid_search_weighted dense_weight=0.1 sparse_weight=0.9 dense_hit_count=2 sparse_hit_count=2 fused_hit_count=2`).

## Prioritized Backlog
- **P1** Add a `/api/v2/admin/reindex-payload` housekeeping endpoint to rebuild stale `assigned_editors`/`kb_id` payloads for pre-fix data on a one-shot basis.
- **P1** Surface dense_weight/sparse_weight in the KB settings UI sliders (today they're saved but only mutable via API/PATCH).
- **P2** Promote `enable_reranking` & `enable_query_rewriting` from KB config into `rag.retrieve` paths (currently only honoured by `services.qdrant.retrieval.retrieve` which is not on the chat path).
- **P2** Surface 503 from `/api/v2/chat` when Qdrant is unreachable (today silently returns empty hits).
- **P2** End-to-end frontend test for KB chat citations across mixed-ownership KBs.

## Enhancement Idea
Add a per-KB "Hybrid tuning" panel in Knowledge Base settings — a single dual-handle slider that updates `dense_weight` + `sparse_weight` and immediately re-runs the latest query against the KB so editors can _see_ ranking change in real-time. Hybrid retrieval is now genuinely weighted, but most users will never type a query, save, re-query — a tactile slider with a live "before / after" hit list converts a hidden capability into a sticky power-user feature.
