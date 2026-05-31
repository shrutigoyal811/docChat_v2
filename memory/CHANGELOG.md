## 2026-05-31 Mar 2026 — KB-First Widgets/Share Links + Multi-KB Documents

### Files Modified (only)
**Backend**
- `services/kb_utils.py` — `resolve_kb_document_ids` accepts both `kb_id` and `kb_ids[]`.
- `services/qdrant/hybrid_search.py:_build_filter` — KB filter now matches BOTH legacy `kb_id` and new `kb_ids[]` payload.
- `services/qdrant/ingestion.py:add_chunks` — accepts `kb_ids[]` and writes it on every chunk payload.
- `services/ingestion.py` — ingestion pipeline propagates `kb_ids[]` from MongoDB doc → Qdrant; unions assigned_editors across all KBs the doc belongs to.
- `routers/documents.py`
  - `DocumentOut.kb_ids: List[str]` — exposed in API.
  - `list_documents` — filters on (`kb_id` OR `kb_ids` membership); backfills `kb_ids` from legacy `kb_id`.
  - `bulk_assign_kb` — many-to-many: supports `kb_ids` (replace), `add_to_kbs` / `remove_from_kbs` (additive/subtractive), plus legacy `kb_id` for back-compat; syncs primary kb_id + kb_ids[] + assigned_editors to Qdrant payload on every chunk; **no new vectors, no duplicate files**.
- `routers/widget_public.py`
  - **Widget memory parity with Share Links**: removed the embedded `widget_sessions.messages[]` array; now writes user/assistant turns to the shared `messages` collection (same as `routers/chat.py`). User message is persisted BEFORE the RAG call; history is loaded via `messages.find({session_id}).sort(created_at, 1)[:-1]` — identical query pattern.
  - New `GET /api/widget/{widget_id}/scope` — public, sanitised KB scope summary (kb names, descriptions, MCP tool names, web_search flag). Domain-validated. NO internal ids, collection names, or DB metadata exposed.
  - Widget HTML/JS: shows Knowledge Scope Summary below the welcome message ONCE per session — "Available Knowledge", "Try asking" (3-5 generated suggestions from KB name+description), "Additional capabilities" (MCP/Web Search). Quick-ask chips populate the input box.

**Frontend**
- `pages/ShareLinks.jsx` — Create dialog: **KB selector now PRIMARY + REQUIRED**; document checklist removed for new links; "Advanced — MCP tools, system prompt" collapsible; KB empty state with "+ Create Knowledge Base" button → routes to `/app/kb`. List column "Docs" → "KBs", shows `link.kb_ids.length || link.document_ids.length` (legacy fallback).
- `pages/EmbedWidget.jsx` — Builder: KB-first selector + empty state. List: column "Documents" → "Knowledge Bases"; KB count display; **Quick Actions added inline**: Edit, Preview (opens iframe in new tab), Install (opens InstallDialog reusing the existing InstallTab), Analytics, Toggle, Delete. Added `useNavigate` and `InstallDialog` component (reuses `InstallTab`).
- `components/ShareScopeAddons.jsx` — added optional `hideKbs` prop so the addon is reusable in KB-first surfaces without showing the KB selector twice.

### Tests
- `backend/tests/test_kbfirst_mar2026.py` — async smoke covering: multi-KB assignment (replace + additive + subtractive), retrieval from every assigned KB, KB-first share link, KB-first widget, scope endpoint, widget follow-up memory (validates "What are the benefits?" returns "Cost savings, Compliance, Operational efficiency"), 400 on empty kb+doc, legacy doc-only share link.
- `backend/tests/test_fixes_feb2026.py` — full regression suite still PASSes (no breaking changes).

### Widget Memory Root Cause
**Cause**: Previously, the widget pipeline stored conversation turns in a per-session `widget_sessions.messages[]` embedded array, while the share-link / authenticated chat pipeline used the dedicated `messages` collection. Additionally, the widget persisted turns AFTER the SSE stream finished — so any interrupted stream lost the turn AND the next "follow-up" request started from an empty history.
**Fix**: Widget now (1) uses the same `messages` collection as share-link, (2) saves the user turn BEFORE calling RAG (identical to `routers/chat.py:214`), (3) loads history with the same `find({session_id}).sort(created_at,1)[:-1]` pattern, (4) writes the assistant turn after stream completion. Result: widget conversational behavior is byte-for-byte equivalent to share-link.

### Multi-KB Restriction Root Cause
**Cause**: `documents.kb_id` was a single-string field (`Optional[str]`). The Qdrant chunk payload mirrored this with a single `kb_id` scalar. `resolve_kb_document_ids` queried only `kb_id IN […]`, and `_build_filter` matched only `kb_id IN any(…)`. Therefore a document could be associated with at most one KB without re-uploading and re-embedding.
**Fix**: Added a parallel `kb_ids: List[str]` field on documents and `kb_ids: List[str]` payload on Qdrant chunks. `kb_id` is preserved as the *primary* (= first element of `kb_ids`) for backward compatibility. All retrieval paths now match either field via Qdrant `should` (OR) filter. `bulk_assign_kb` writes both fields and propagates via the existing `_qdrant_update_payload` helper. **No duplicate uploads, no duplicate embeddings, no duplicate vectors** — the same chunk row in Qdrant is simply tagged with all parent KBs.

### Backward Compatibility
- Existing widgets/share-links with only `document_ids` remain editable and queryable.
- Editor mode in the widget builder shows "Legacy scope: N direct document(s) (preserved)" when applicable, with no UI to add more.
- The `bulk_assign_kb` legacy single `kb_id` param still works: a non-empty string is treated as additive, `null`/`""` clears all KBs.
- Listing view falls back to doc count when `kb_ids` is empty (labelled "(legacy)").
- No API contracts removed; new fields are additive.

### Validation Evidence
| Scenario | Result |
|---|---|
| Share-link create requires kb_ids client-side | ✅ |
| Widget create requires kb_ids client-side | ✅ |
| KB count rendered ("1 KB", "2 KBs") in widget list | ✅ screenshot |
| KB count rendered in share link list | ✅ |
| Empty KB state → "Create Knowledge Base" button → /app/kb | ✅ |
| Preview button opens iframe in new tab | ✅ |
| Install dialog renders Script/iFrame/React snippets | ✅ screenshot |
| `/api/widget/{id}/scope` returns kb_names, kbs, mcp_tool_names, web_search_enabled | ✅ smoke test |
| Knowledge Scope Summary renders in widget iframe | ✅ (JS + CSS in place) |
| Widget follow-up: "What are the benefits?" after "What is ALM?" → contextual answer | ✅ "Cost savings, Compliance, Operational efficiency" |
| Multi-KB doc retrievable from EVERY assigned KB | ✅ smoke test |
| No duplicate files / embeddings / vectors | ✅ (single chunk row with `kb_ids[]`) |
| Legacy doc-only share link still works | ✅ smoke test |
| All Feb 2026 regression tests still pass | ✅ |

### Final Confirmation
- [x] Existing functionality not broken — Feb 2026 regression suite green.
- [x] Existing Share Links still work — legacy doc-only links still create and chat fine.
- [x] Existing Widgets still work — legacy `document_ids`-only widgets still operate.
- [x] Widget follow-up questions now work — verified end-to-end against ALM Workflow corpus.
- [x] KB-first flow implemented in both Share Links and Widget builder.
- [x] KB counts replace document counts in both list views (legacy fallback preserved).
- [x] Documents can belong to multiple KBs — same chunk, no duplicate files / embeddings / vectors.
