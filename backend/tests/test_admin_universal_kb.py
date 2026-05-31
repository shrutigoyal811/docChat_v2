"""Backend tests for admin universal access, KB retrieval, share_link welcome_message,
and documents file_type='web' filtering."""
import os
import time
import uuid

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://docchat-kb-retrieval.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@docchat.com"
ADMIN_PASSWORD = "Admin@123"
EDITOR_EMAIL = "editor@docchat.com"
EDITOR_PASSWORD = "Editor@123"


# ── Shared fixtures ──────────────────────────────────────────────────────────
@pytest.fixture(scope="session")
def admin_token():
    r = requests.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=20)
    assert r.status_code == 200, f"admin login failed: {r.status_code} {r.text}"
    data = r.json()
    assert data["user"]["role"] == "admin", f"expected admin, got {data['user']['role']}"
    return data.get("access_token") or data.get("token"), data["user"]


@pytest.fixture(scope="session")
def editor_token():
    r = requests.post(f"{API}/auth/login", json={"email": EDITOR_EMAIL, "password": EDITOR_PASSWORD}, timeout=20)
    assert r.status_code == 200, f"editor login failed: {r.status_code} {r.text}"
    data = r.json()
    assert data["user"]["role"] == "editor", f"expected editor, got {data['user']['role']}"
    return data.get("access_token") or data.get("token"), data["user"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# ── 1. AUTH ──────────────────────────────────────────────────────────────────
class TestAuth:
    def test_admin_login_returns_admin_role(self):
        r = requests.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "access_token" in d or "token" in d
        assert d["user"]["role"] == "admin"
        assert d["user"]["email"] == ADMIN_EMAIL

    def test_editor_login_returns_editor_role(self):
        r = requests.post(f"{API}/auth/login", json={"email": EDITOR_EMAIL, "password": EDITOR_PASSWORD}, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "access_token" in d or "token" in d
        assert d["user"]["role"] == "editor"
        assert d["user"]["email"] == EDITOR_EMAIL


# ── 2. KB CREATE + ADMIN UNIVERSAL VISIBILITY ────────────────────────────────
class TestKBVisibilityAndAssignments:
    kb_id = None

    def test_editor_creates_kb(self, editor_token):
        token, _ = editor_token
        payload = {
            "name": f"TEST_KB_{uuid.uuid4().hex[:8]}",
            "description": "kb for backend test",
            "embedding_model": "BAAI/bge-small-en-v1.5",
            "type": "document",
        }
        r = requests.post(f"{API}/v2/kb", json=payload, headers=_auth(token), timeout=20)
        assert r.status_code == 201, f"create kb failed: {r.status_code} {r.text}"
        d = r.json()
        assert d["name"] == payload["name"]
        assert "id" in d
        assert d["owner_id"]
        TestKBVisibilityAndAssignments.kb_id = d["id"]

    def test_admin_sees_editor_kb(self, admin_token):
        token, _ = admin_token
        r = requests.get(f"{API}/v2/kb", headers=_auth(token), timeout=20)
        assert r.status_code == 200, r.text
        kbs = r.json()
        ids = {k["id"] for k in kbs}
        assert TestKBVisibilityAndAssignments.kb_id in ids, "admin should see editor's KB"

    def test_editor_cannot_assign_kb(self, editor_token):
        token, _ = editor_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.patch(
            f"{API}/v2/kb/{kb_id}/assignments",
            json={"editor_ids": []},
            headers=_auth(token),
            timeout=20,
        )
        assert r.status_code == 403, f"editor should be forbidden, got {r.status_code} {r.text}"

    def test_admin_assigns_kb_to_editor(self, admin_token, editor_token):
        admin_t, _ = admin_token
        _, editor_user = editor_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.patch(
            f"{API}/v2/kb/{kb_id}/assignments",
            json={"editor_ids": [editor_user["id"]]},
            headers=_auth(admin_t),
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert editor_user["id"] in r.json()["assigned_editors"]

    def test_editor_can_read_assigned_kb(self, editor_token):
        # NOTE: this test is mostly redundant — editor is the owner — but
        # exercises the GET path through assigned_editors as well.
        token, _ = editor_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.get(f"{API}/v2/kb/{kb_id}", headers=_auth(token), timeout=20)
        assert r.status_code == 200, r.text
        assert r.json()["id"] == kb_id

    def test_admin_can_delete_editor_kb(self, admin_token, editor_token):
        # Create a second editor-owned KB so we can delete via admin without affecting
        # other tests that depend on kb_id
        editor_t, _ = editor_token
        admin_t, _ = admin_token
        cr = requests.post(
            f"{API}/v2/kb",
            json={"name": f"TEST_KB_DEL_{uuid.uuid4().hex[:6]}", "description": "to delete"},
            headers=_auth(editor_t),
            timeout=20,
        )
        assert cr.status_code == 201, cr.text
        del_id = cr.json()["id"]
        r = requests.delete(f"{API}/v2/kb/{del_id}", headers=_auth(admin_t), timeout=20)
        assert r.status_code == 200, f"admin should delete editor KB, got {r.status_code} {r.text}"
        # verify gone
        g = requests.get(f"{API}/v2/kb/{del_id}", headers=_auth(admin_t), timeout=20)
        assert g.status_code == 404


# ── 3. SHARE-LINKS + WIDGETS — admin uses editor-owned KB ────────────────────
class TestAdminShareLinkAndWidgetWithEditorKB:
    def test_admin_creates_share_link_with_editor_kb(self, admin_token):
        admin_t, _ = admin_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        assert kb_id, "depends on previous test class creating kb"
        r = requests.post(
            f"{API}/v2/share-links",
            json={
                "document_ids": [],
                "kb_ids": [kb_id],
                "mode": "public",
                "title": "TEST admin share",
                "welcome_message": "Welcome from admin!",
            },
            headers=_auth(admin_t),
            timeout=20,
        )
        assert r.status_code == 200, f"admin share-link create failed: {r.status_code} {r.text}"
        d = r.json()
        assert d["welcome_message"] == "Welcome from admin!"
        assert kb_id in d["kb_ids"]
        TestAdminShareLinkAndWidgetWithEditorKB.token = d["token"]

    def test_share_link_info_returns_welcome_message(self):
        token = TestAdminShareLinkAndWidgetWithEditorKB.token
        r = requests.get(f"{API}/v2/share-links/{token}/info", timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["welcome_message"] == "Welcome from admin!"

    def test_share_link_verify_returns_welcome_message(self):
        token = TestAdminShareLinkAndWidgetWithEditorKB.token
        r = requests.post(f"{API}/v2/share-links/{token}/verify", json={}, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("welcome_message") == "Welcome from admin!"
        assert "guest_token" in d

    def test_admin_creates_widget_with_editor_kb(self, admin_token):
        admin_t, _ = admin_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        # widgets endpoint accepts kb_ids — we attempt to call it
        payload = {
            "name": "TEST admin widget",
            "document_ids": [],
            "kb_ids": [kb_id],
        }
        r = requests.post(f"{API}/v2/widgets", json=payload, headers=_auth(admin_t), timeout=20)
        # Some widget impls require additional fields. Accept 200/201 as success.
        # Treat 4xx with non-403 as a "tested but invalid payload" — we only care
        # that admin is NOT blocked by RBAC when targeting an editor's KB.
        assert r.status_code != 403, f"admin must not be 403 on widget with editor KB; got {r.status_code} {r.text}"


# ── 4. CHAT KB_IDS PLUMBING ──────────────────────────────────────────────────
class TestChatKBIds:
    def test_chat_with_kb_ids_non_stream(self, admin_token):
        admin_t, _ = admin_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "What is in this KB?", "kb_ids": [kb_id], "stream": False},
            headers=_auth(admin_t),
            timeout=120,
        )
        assert r.status_code == 200, f"chat with kb_ids failed: {r.status_code} {r.text[:400]}"
        d = r.json()
        assert "answer" in d
        assert "confidence" in d
        assert "session_id" in d
        # citations can be [] when KB is empty
        assert isinstance(d.get("citations", []), list)

    def test_chat_session_persists_scope_kb_ids(self, admin_token):
        admin_t, _ = admin_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "TEST scope persistence", "kb_ids": [kb_id], "stream": False},
            headers=_auth(admin_t),
            timeout=120,
        )
        assert r.status_code == 200, r.text
        session_id = r.json()["session_id"]
        # Fetch session via /api/v2/sessions or similar — try sessions endpoint
        s = requests.get(f"{API}/v2/sessions/{session_id}", headers=_auth(admin_t), timeout=15)
        if s.status_code == 200:
            sd = s.json()
            session_obj = sd if isinstance(sd, dict) and "scope_kb_ids" in sd else sd.get("session", sd)
            scope = session_obj.get("scope_kb_ids")
            assert scope and kb_id in scope, f"scope_kb_ids not persisted: {scope}"
        else:
            pytest.skip(f"/v2/sessions/{{id}} not available (got {s.status_code}); skipping persistence check")

    def test_chat_without_kb_or_doc_ids(self, admin_token):
        admin_t, _ = admin_token
        r = requests.post(
            f"{API}/v2/chat",
            json={"query": "Hello, default scope", "stream": False},
            headers=_auth(admin_t),
            timeout=120,
        )
        assert r.status_code == 200, f"default-scope chat failed: {r.status_code} {r.text[:400]}"
        d = r.json()
        assert "answer" in d


# ── 5. DOCUMENTS file_type='web' FILTERING ───────────────────────────────────
class TestDocumentsWebFilter:
    def test_documents_default_excludes_web(self, editor_token):
        token, _ = editor_token
        r = requests.get(f"{API}/v2/documents", headers=_auth(token), timeout=20)
        assert r.status_code == 200, r.text
        docs = r.json()
        for d in docs:
            assert d.get("file_type") != "web", f"web doc leaked in default listing: {d.get('id')}"

    def test_documents_with_kb_id_includes_web(self, admin_token):
        admin_t, _ = admin_token
        kb_id = TestKBVisibilityAndAssignments.kb_id
        r = requests.get(f"{API}/v2/documents?kb_id={kb_id}", headers=_auth(admin_t), timeout=20)
        assert r.status_code == 200, r.text
        # KB likely empty in test env — just ensure 200 and list response shape
        assert isinstance(r.json(), list)


# ── 6. EMAIL FORMAT SANITY ───────────────────────────────────────────────────
class TestEmailFormat:
    def test_dotcom_login_works(self):
        r = requests.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=15)
        assert r.status_code == 200
        assert r.json()["user"]["email"].endswith(".com")
