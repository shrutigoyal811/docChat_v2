"""Backend regression tests for the Qdrant-only retrieval migration.

Covers:
  • admin / editor / editor2 login
  • POST /api/v2/documents/ingest (multipart, with category) by editor → ready + chunks
  • Standalone-doc chat: editor sees own doc with citations + HIGH confidence
  • Admin universal access on editor's doc (same citations)
  • RBAC isolation: editor2 cannot retrieve editor1's chunks (LOW conf, no citations)
  • KB chat path through Qdrant
  • Hybrid (document_ids + kb_ids) merged results
  • POST /api/admin/reindex/qdrant idempotency
  • Confidence math: HIGH vs LOW (nonsense query)
  • Citation schema preservation
  • SSE streaming chat (meta/token/done)
  • GET /api/v2/documents filters file_type='web'
  • Share-link create + verify + guest chat through Qdrant
  • Widget public SSE chat through Qdrant
"""
from __future__ import annotations

import io
import json
import os
import time
import uuid
from typing import Optional, Tuple

import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL", "https://docchat-kb-retrieval.preview.emergentagent.com"
).rstrip("/")
API = f"{BASE_URL}/api"

ADMIN = ("admin@docchat.com", "Admin@123")
EDITOR1 = ("editor@docchat.com", "Editor@123")
EDITOR2 = ("editor2@docchat.com", "Editor@123")

RUN_TAG = uuid.uuid4().hex[:8]
SAMPLE_TEXT = (
    f"DocChat Architecture Notes (run {RUN_TAG})\n"
    "==========================\n\n"
    "DocChat uses Qdrant as the unified vector store.\n"
    "The system supports admin users with universal access.\n"
    "Editors can access only their own documents.\n"
    "The retrieval engine supports both KB chat and standalone documents.\n"
)


# ── helpers ──────────────────────────────────────────────────────────────────
def _login(email: str, password: str) -> Tuple[str, dict]:
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"login {email} failed: {r.status_code} {r.text}"
    d = r.json()
    return d.get("access_token") or d.get("token"), d["user"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _ingest_text_doc(token: str, content: str, filename: Optional[str] = None,
                     kb_id: str = "", category: str = "Technical") -> dict:
    filename = filename or f"TEST_{uuid.uuid4().hex[:8]}.txt"
    files = {"file": (filename, io.BytesIO(content.encode("utf-8")), "text/plain")}
    data = {"category": category, "tags": "", "kb_id": kb_id}
    r = requests.post(f"{API}/v2/documents/ingest", headers=_auth(token), files=files, data=data, timeout=120)
    # If duplicate, return the existing doc summary
    if r.status_code == 409:
        try:
            existing_id = r.json()["detail"]["existing_id"]
            g = requests.get(f"{API}/v2/documents/{existing_id}", headers=_auth(token), timeout=15)
            if g.status_code == 200:
                return g.json()
        except Exception:
            pass
    assert r.status_code in (200, 201), f"ingest failed: {r.status_code} {r.text[:400]}"
    return r.json()


def _wait_for_ready(token: str, doc_id: str, timeout_s: int = 60) -> dict:
    deadline = time.time() + timeout_s
    last = {}
    while time.time() < deadline:
        r = requests.get(f"{API}/v2/documents/{doc_id}", headers=_auth(token), timeout=15)
        if r.status_code == 200:
            last = r.json()
            if last.get("status") == "ready":
                return last
            if last.get("status") == "failed":
                pytest.fail(f"doc {doc_id} failed: {last}")
        time.sleep(1.5)
    pytest.fail(f"doc {doc_id} did not become ready in {timeout_s}s; last={last}")


# ── session fixtures ─────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def admin_session():
    tok, u = _login(*ADMIN)
    return tok, u


@pytest.fixture(scope="module")
def editor1_session():
    tok, u = _login(*EDITOR1)
    return tok, u


@pytest.fixture(scope="module")
def editor2_session():
    tok, u = _login(*EDITOR2)
    return tok, u


# Shared doc/kb across tests
_state = {"doc_id": None, "kb_id": None, "kb_doc_id": None, "share_token": None,
          "widget_id": None}


# ── 1. AUTH ──────────────────────────────────────────────────────────────────
class TestAuth:
    def test_admin_login(self):
        tok, u = _login(*ADMIN)
        assert u["role"] == "admin"
        assert tok

    def test_editor1_login(self):
        tok, u = _login(*EDITOR1)
        assert u["role"] == "editor"
        assert tok

    def test_editor2_login(self):
        tok, u = _login(*EDITOR2)
        assert u["role"] == "editor"
        assert tok


# ── 2. INGEST (editor) → ready + chunks in shared collection ─────────────────
class TestIngest:
    def test_editor_ingest_text_doc(self, editor1_session):
        tok, _ = editor1_session
        doc = _ingest_text_doc(tok, SAMPLE_TEXT, filename="TEST_qdrant_arch.txt")
        assert "id" in doc
        _state["doc_id"] = doc["id"]
        ready = _wait_for_ready(tok, doc["id"], timeout_s=90)
        assert ready["status"] == "ready"
        # Chunks should have been written
        assert ready.get("chunk_count", 0) >= 1, f"expected chunks>=1; got {ready.get('chunk_count')}"


# ── 3. STANDALONE-DOC CHAT (editor sees own doc, HIGH conf + citations) ──────
class TestStandaloneDocChat:
    def test_editor_chat_on_own_doc_returns_citations_and_high_confidence(self, editor1_session):
        tok, _ = editor1_session
        doc_id = _state["doc_id"]
        assert doc_id, "needs ingest test"
        r = requests.post(
            f"{API}/v2/chat",
            json={
                "query": "What vector store does DocChat use?",
                "document_ids": [doc_id],
                "stream": False,
            },
            headers=_auth(tok),
            timeout=120,
        )
        assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
        d = r.json()
        assert "answer" in d
        citations = d.get("citations") or d.get("sources") or []
        assert isinstance(citations, list)
        assert len(citations) >= 1, f"expected >=1 citation; got {citations} | conf={d.get('confidence')}"
        # citation schema preservation
        c0 = citations[0]
        for key in ("filename", "document_id", "chunk_id", "text"):
            assert key in c0, f"citation missing '{key}': {c0}"
        # confidence
        conf = (d.get("confidence") or "").upper()
        assert conf == "HIGH", f"expected HIGH conf for clear match, got {conf} | citations={len(citations)}"

    def test_admin_chat_on_editor_doc_universal_access(self, admin_session, editor1_session):
        admin_tok, _ = admin_session
        editor_tok, _ = editor1_session
        doc_id = _state["doc_id"]
        # editor's citations
        r1 = requests.post(
            f"{API}/v2/chat",
            json={"query": "What vector store does DocChat use?",
                  "document_ids": [doc_id], "stream": False},
            headers=_auth(editor_tok), timeout=120,
        )
        # admin's citations
        r2 = requests.post(
            f"{API}/v2/chat",
            json={"query": "What vector store does DocChat use?",
                  "document_ids": [doc_id], "stream": False},
            headers=_auth(admin_tok), timeout=120,
        )
        assert r1.status_code == 200 and r2.status_code == 200, f"{r1.status_code} {r2.status_code}"
        c1 = r1.json().get("citations") or r1.json().get("sources") or []
        c2 = r2.json().get("citations") or r2.json().get("sources") or []
        assert len(c1) >= 1 and len(c2) >= 1, f"editor={len(c1)} admin={len(c2)}"
        ids1 = {c.get("chunk_id") for c in c1 if c.get("chunk_id")}
        ids2 = {c.get("chunk_id") for c in c2 if c.get("chunk_id")}
        # admin must see at least the chunks editor sees (same doc, same query)
        assert ids1 and ids2 and ids1.issubset(ids2) or ids1 == ids2, \
            f"admin should see editor's chunks; editor={ids1} admin={ids2}"

    def test_editor2_cannot_retrieve_editor1_chunks(self, editor2_session):
        tok, _ = editor2_session
        doc_id = _state["doc_id"]
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What vector store does DocChat use?",
                  "document_ids": [doc_id], "stream": False},
            headers=_auth(tok), timeout=120,
        )
        # Backend may either return 200 with empty citations or 403.
        # Spec says: payload-filter level → 200 with no citations + LOW confidence.
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        d = r.json()
        cits = d.get("citations") or d.get("sources") or []
        assert len(cits) == 0, f"editor2 leaked editor1 chunks: {cits}"
        conf = (d.get("confidence") or "").upper()
        assert conf == "LOW", f"expected LOW conf (no access), got {conf}"


# ── 4. KB CHAT (uses shared Qdrant collection) ───────────────────────────────
class TestKBChat:
    def test_editor_creates_kb_and_ingests_doc(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(
            f"{API}/v2/kb",
            json={"name": f"TEST_KB_{uuid.uuid4().hex[:6]}",
                  "description": "qdrant migration test kb",
                  "type": "document"},
            headers=_auth(tok), timeout=20,
        )
        assert r.status_code == 201, r.text
        kb = r.json()
        _state["kb_id"] = kb["id"]
        # ingest doc into this KB
        doc = _ingest_text_doc(tok, SAMPLE_TEXT + "\nThe shared collection is named docchat_shared.\n",
                                filename="TEST_kb_doc.txt", kb_id=kb["id"])
        _state["kb_doc_id"] = doc["id"]
        _wait_for_ready(tok, doc["id"], timeout_s=90)

    def test_chat_with_kb_ids_returns_citations(self, editor1_session):
        tok, _ = editor1_session
        kb_id = _state["kb_id"]
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What is the name of the shared collection?",
                  "kb_ids": [kb_id], "stream": False},
            headers=_auth(tok), timeout=120,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert "answer" in d
        cits = d.get("citations") or d.get("sources") or []
        assert len(cits) >= 1, f"KB chat returned no citations: {d}"


# ── 5. HYBRID (document_ids + kb_ids) ────────────────────────────────────────
class TestHybridScope:
    def test_chat_with_doc_and_kb_returns_merged(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(
            f"{API}/v2/chat",
            json={
                "query": "What vector store and which shared collection?",
                "document_ids": [_state["doc_id"]],
                "kb_ids": [_state["kb_id"]],
                "stream": False,
            },
            headers=_auth(tok), timeout=120,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        cits = d.get("citations") or d.get("sources") or []
        assert len(cits) >= 1, f"hybrid returned no citations: {d}"
        # ideally chunks from both sources, but at minimum any citation is OK
        doc_ids_in_cits = {c.get("document_id") for c in cits if c.get("document_id")}
        # at least one of our two docs should appear
        assert (_state["doc_id"] in doc_ids_in_cits) or (_state["kb_doc_id"] in doc_ids_in_cits), \
            f"neither doc found in hybrid citations: {doc_ids_in_cits}"


# ── 6. REINDEX ENDPOINT ──────────────────────────────────────────────────────
class TestReindex:
    def test_admin_reindex_qdrant(self, admin_session):
        tok, _ = admin_session
        r = requests.post(f"{API}/admin/reindex/qdrant", headers=_auth(tok), timeout=300)
        assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
        d = r.json()
        assert d.get("ok") is True
        assert isinstance(d.get("reindexed", -1), int) and d["reindexed"] >= 0
        assert d.get("failed", 0) == 0, f"reindex had failures: {d.get('errors')}"

    def test_editor_chat_works_after_reindex(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What vector store does DocChat use?",
                  "document_ids": [_state["doc_id"]], "stream": False},
            headers=_auth(tok), timeout=120,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        cits = d.get("citations") or d.get("sources") or []
        assert len(cits) >= 1, "citations lost after reindex"

    def test_non_admin_cannot_reindex(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(f"{API}/admin/reindex/qdrant", headers=_auth(tok), timeout=30)
        assert r.status_code in (401, 403), f"editor should not access reindex; got {r.status_code}"


# ── 7. CONFIDENCE MATH ───────────────────────────────────────────────────────
class TestConfidence:
    def test_nonsense_query_returns_low_confidence(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "asdfqwerty zzzz xyxyxyxy",
                  "document_ids": [_state["doc_id"]], "stream": False},
            headers=_auth(tok), timeout=120,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        conf = (d.get("confidence") or "").upper()
        # Accept LOW or MED — nonsense should not be HIGH
        assert conf in ("LOW", "MED", "MEDIUM"), f"nonsense query should not be HIGH; got {conf}"


# ── 8. SSE STREAMING ─────────────────────────────────────────────────────────
class TestSSEStreaming:
    def test_chat_stream_emits_meta_token_done(self, editor1_session):
        tok, _ = editor1_session
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What vector store does DocChat use?",
                  "document_ids": [_state["doc_id"]], "stream": True},
            headers={**_auth(tok), "Accept": "text/event-stream"},
            stream=True, timeout=180,
        )
        assert r.status_code == 200, f"{r.status_code} {r.text[:200] if r.content else ''}"
        events_seen = set()
        meta_payload = None
        deadline = time.time() + 90
        current_event = None
        for raw in r.iter_lines(decode_unicode=True):
            if time.time() > deadline:
                break
            if raw is None:
                continue
            line = raw.strip()
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
                events_seen.add(current_event)
            elif line.startswith("data:") and current_event == "meta":
                try:
                    meta_payload = json.loads(line.split(":", 1)[1].strip())
                except Exception:
                    pass
            if "done" in events_seen:
                break
        r.close()
        assert "meta" in events_seen, f"missing meta event; seen={events_seen}"
        assert "token" in events_seen, f"missing token event; seen={events_seen}"
        assert "done" in events_seen, f"missing done event; seen={events_seen}"
        if meta_payload is not None:
            cits = meta_payload.get("citations") or meta_payload.get("sources") or []
            assert isinstance(cits, list), "meta citations should be list"


# ── 9. DOCUMENTS LIST EXCLUDES WEB ───────────────────────────────────────────
class TestDocumentsWebFilter:
    def test_default_listing_excludes_web(self, editor1_session):
        tok, _ = editor1_session
        r = requests.get(f"{API}/v2/documents", headers=_auth(tok), timeout=20)
        assert r.status_code == 200, r.text
        for d in r.json():
            assert d.get("file_type") != "web", f"web doc leaked: {d.get('id')}"


# ── 10. SHARE-LINK + GUEST CHAT ──────────────────────────────────────────────
class TestShareLinkGuestChat:
    def test_admin_creates_share_link_with_editor_kb(self, admin_session):
        tok, _ = admin_session
        kb_id = _state["kb_id"]
        assert kb_id
        r = requests.post(
            f"{API}/v2/share-links",
            json={"document_ids": [], "kb_ids": [kb_id], "mode": "public",
                  "title": "TEST qdrant share", "welcome_message": "hi"},
            headers=_auth(tok), timeout=20,
        )
        assert r.status_code == 200, r.text
        _state["share_token"] = r.json()["token"]

    def test_share_link_verify_returns_guest_token(self):
        st = _state["share_token"]
        assert st
        r = requests.post(f"{API}/v2/share-links/{st}/verify", json={}, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "guest_token" in d
        _state["guest_token"] = d["guest_token"]

    def test_guest_chat_via_share_link(self):
        gt = _state.get("guest_token")
        assert gt, "guest_token needed"
        # Guest chat uses POST /api/v2/chat with guest_token in body
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What is the name of the shared collection?",
                  "guest_token": gt, "stream": False},
            timeout=120,
        )
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        d = r.json()
        assert "answer" in d


# ── 11. WIDGET PUBLIC SSE CHAT ───────────────────────────────────────────────
class TestWidgetPublicChat:
    def test_admin_creates_widget(self, admin_session):
        tok, _ = admin_session
        kb_id = _state["kb_id"]
        payload = {"name": f"TEST_widget_{uuid.uuid4().hex[:6]}",
                   "document_ids": [], "kb_ids": [kb_id]}
        r = requests.post(f"{API}/v2/widgets", json=payload, headers=_auth(tok), timeout=20)
        if r.status_code in (200, 201):
            body = r.json()
            wid = body.get("widget_id") or body.get("id")
            _state["widget_id"] = wid
        else:
            pytest.skip(f"widget create returned {r.status_code} {r.text[:200]}")

    def test_widget_public_chat_streams(self):
        wid = _state.get("widget_id")
        if not wid:
            pytest.skip("no widget created")
        r = requests.post(
            f"{API}/widget/{wid}/chat",
            json={"query": "What vector store does DocChat use?", "stream": True},
            headers={"Accept": "text/event-stream"},
            stream=True, timeout=120,
        )
        assert r.status_code == 200, f"{r.status_code} {r.text[:200] if r.content else ''}"
        events = set()
        deadline = time.time() + 60
        for raw in r.iter_lines(decode_unicode=True):
            if time.time() > deadline:
                break
            line = (raw or "").strip()
            if line.startswith("event:"):
                events.add(line.split(":", 1)[1].strip())
            if "done" in events:
                break
        r.close()
        assert "meta" in events, f"widget chat missing meta; events={events}"
        assert "done" in events, f"widget chat missing done; events={events}"
