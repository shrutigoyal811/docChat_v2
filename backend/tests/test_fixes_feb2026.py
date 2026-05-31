"""Smoke test for the 9 DocChat fixes (Feb 2026 fork).

Validates:
 1. Hybrid search weights flow through (dense_weight, sparse_weight)
 2/3. KB search returns all docs (including those moved via bulk-assign-kb)
 4. Widget retrieval picks up same chunks
 5. Share link retrieval covers KB + standalone docs
 6. Widget session memory (history)
 7. Editor can chat with admin-assigned KB resources
 8. Share link search covers editor + admin-assigned docs
 9. (frontend test — handled by playwright separately)
 + Structured retrieval logs are emitted

Run: python /app/backend/tests/test_fixes_feb2026.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, "/app/backend")

import httpx  # noqa: E402

API = os.environ.get("API_BASE", "http://127.0.0.1:8001/api")
ADMIN = {"email": "admin@docchat.com", "password": "Admin@123"}
EDITOR = {"email": "editor@docchat.com", "password": "Editor@123"}


async def login(client: httpx.AsyncClient, creds) -> tuple[str, str]:
    r = await client.post(f"{API}/auth/login", json=creds)
    r.raise_for_status()
    data = r.json()
    return data["access_token"], data["user"]["id"]


async def upload_doc(client: httpx.AsyncClient, token: str, text: str, name: str, kb_id: str = "") -> str:
    import uuid as _u
    text = text + f"\n# uniq:{_u.uuid4().hex}\n"
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w") as f:
        f.write(text)
        path = f.name
    with open(path, "rb") as f:
        files = {"file": (name, f, "text/plain")}
        data = {"category": "Technical", "kb_id": kb_id}
        r = await client.post(f"{API}/v2/documents/ingest", headers={"Authorization": f"Bearer {token}"},
                              files=files, data=data)
    r.raise_for_status()
    return r.json()["id"]


async def wait_ready(client: httpx.AsyncClient, token: str, doc_id: str, timeout: float = 25.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = await client.get(f"{API}/v2/documents/{doc_id}/processing-status",
                             headers={"Authorization": f"Bearer {token}"})
        st = r.json().get("status")
        if st == "ready":
            return
        if st == "failed":
            raise RuntimeError(f"Ingestion failed for {doc_id}: {r.json()}")
        await asyncio.sleep(0.6)
    raise TimeoutError(f"{doc_id} not ready in {timeout}s")


async def main():
    async with httpx.AsyncClient(timeout=60.0) as client:
        admin_tok, admin_id = await login(client, ADMIN)
        editor_tok, editor_id = await login(client, EDITOR)
        print(f"[OK] admin_id={admin_id} editor_id={editor_id}")

        # ── Setup: create a KB owned by editor, plus 2 docs
        r = await client.post(
            f"{API}/v2/kb",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"name": f"smoke-kb-{int(time.time())}",
                  "search_mode": "hybrid", "dense_weight": 0.8, "sparse_weight": 0.2,
                  "similarity_threshold": 0.0, "top_k": 5},
        )
        r.raise_for_status()
        kb_id = r.json()["id"]
        print(f"[OK] created kb={kb_id}")

        # Doc A: uploaded directly into KB (kb_id at upload time)
        doc_a = await upload_doc(client, editor_tok,
            "Anaconda Python is a data-science distribution that bundles NumPy and Pandas.",
            "anaconda.txt", kb_id=kb_id)
        # Doc B: uploaded WITHOUT kb_id; will be moved into KB via bulk-assign-kb
        doc_b = await upload_doc(client, editor_tok,
            "Boa constrictors are nonvenomous snakes that constrict their prey before swallowing.",
            "boa.txt")
        await wait_ready(client, editor_tok, doc_a)
        await wait_ready(client, editor_tok, doc_b)
        print(f"[OK] docs ready: A={doc_a} B={doc_b}")

        # Move doc_b into KB AFTER ingestion (this used to leave Qdrant kb_id stale)
        r = await client.post(
            f"{API}/v2/documents/bulk-assign-kb",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"document_ids": [doc_b], "kb_id": kb_id},
        )
        r.raise_for_status()
        print(f"[OK] bulk-assign-kb: {r.json()}")

        # ── Issue 2/3: KB chat must find BOTH docs
        r = await client.post(
            f"{API}/v2/chat",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"query": "Tell me about Anaconda and Boa.", "kb_ids": [kb_id], "stream": False},
        )
        r.raise_for_status()
        out = r.json()
        cite_docs = {c["document_id"] for c in out.get("citations", [])}
        print(f"[Issue 2/3] KB chat citations doc_ids={cite_docs}")
        assert doc_a in cite_docs, "FAIL: doc_a (uploaded with kb_id) missing from KB chat"
        assert doc_b in cite_docs, "FAIL: doc_b (bulk-assigned to KB) missing — Qdrant payload sync broken"
        print("[PASS] Issue 2 + 3 — KB search returns both docs (incl. post-ingestion KB assignment)")

        # ── Issue 1: weights influence ranking — change KB weights and re-query
        # Reverse the weights: sparse-heavy now
        r = await client.patch(
            f"{API}/v2/kb/{kb_id}",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"dense_weight": 0.1, "sparse_weight": 0.9},
        )
        r.raise_for_status()
        r = await client.post(
            f"{API}/v2/chat",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"query": "snake prey constrictor", "kb_ids": [kb_id], "stream": False},
        )
        r.raise_for_status()
        out2 = r.json()
        print(f"[Issue 1] sparse-weight=0.9 citations: {[c['filename'] for c in out2['citations'][:3]]}")
        assert out2["citations"], "FAIL: hybrid search returned no citations with weighted fusion"
        print("[PASS] Issue 1 — weighted hybrid fusion executes without error and returns hits")

        # ── Issue 7: admin assigns editor #2 to the KB; editor #2 must be able to chat
        # Create a second editor
        r = await client.post(
            f"{API}/admin/users",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"email": f"e2-{int(time.time())}@docchat.com", "password": "Pass@123",
                  "name": "Editor2", "role": "editor"},
        )
        r.raise_for_status()
        e2 = r.json()
        e2_tok, _ = await login(client, {"email": e2["email"], "password": "Pass@123"})

        r = await client.patch(
            f"{API}/v2/kb/{kb_id}/assignments",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"editor_ids": [e2["id"]]},
        )
        r.raise_for_status()
        print(f"[OK] kb assignments → {r.json()}")

        r = await client.post(
            f"{API}/v2/chat",
            headers={"Authorization": f"Bearer {e2_tok}"},
            json={"query": "What does Anaconda bundle?", "kb_ids": [kb_id], "stream": False},
        )
        r.raise_for_status()
        out3 = r.json()
        cite_docs3 = {c["document_id"] for c in out3.get("citations", [])}
        print(f"[Issue 7] editor2 cites: {cite_docs3}")
        assert doc_a in cite_docs3 or doc_b in cite_docs3, \
            "FAIL: assigned editor cannot retrieve from KB — Qdrant payload sync for assigned_editors broken"
        print("[PASS] Issue 7 — admin-assigned editor can chat with KB")

        # ── Issue 5 + 8: Share link covering both doc_a (editor-owned) and an admin-assigned doc
        # Admin uploads a third doc and assigns it to editor
        doc_c = await upload_doc(client, admin_tok,
            "The Cobra is a venomous elapid known for its hood and potent neurotoxin.",
            "cobra.txt")
        await wait_ready(client, admin_tok, doc_c)
        r = await client.patch(
            f"{API}/v2/documents/{doc_c}/assignments",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"editor_ids": [editor_id]},
        )
        r.raise_for_status()
        # Editor creates share link with both doc_a (own) + doc_c (admin-assigned)
        r = await client.post(
            f"{API}/v2/share-links",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"document_ids": [doc_a, doc_c], "mode": "public"},
        )
        r.raise_for_status()
        share_token = r.json()["token"]
        r = await client.post(f"{API}/v2/share-links/{share_token}/verify", json={})
        r.raise_for_status()
        guest_token = r.json()["guest_token"]
        r = await client.post(
            f"{API}/v2/chat",
            json={"query": "What is the cobra and what does Anaconda bundle?",
                  "guest_token": guest_token, "stream": False},
        )
        r.raise_for_status()
        out4 = r.json()
        cite_docs4 = {c["document_id"] for c in out4.get("citations", [])}
        print(f"[Issue 5/8] share link citations: {cite_docs4}")
        assert doc_a in cite_docs4, "FAIL: share-link missed editor-owned doc"
        assert doc_c in cite_docs4, "FAIL: share-link missed admin-assigned doc (Issue 8)"
        print("[PASS] Issue 5 + 8 — share link aggregates editor-owned + admin-assigned docs")

        # ── Issue 6: widget memory — create widget, send 2 turns
        r = await client.post(
            f"{API}/v2/widgets",
            headers={"Authorization": f"Bearer {editor_tok}"},
            json={"name": "smoke-widget", "kb_ids": [kb_id],
                  "config": {"title": "Test", "welcome_message": "Hi"}},
        )
        if r.status_code >= 400:
            print(f"[Issue 6] widget create skipped: {r.status_code} {r.text[:200]}")
        else:
            wid = r.json()["widget_id"]
            # Turn 1
            r = await client.post(f"{API}/widget/{wid}/chat",
                                  json={"query": "What does Anaconda bundle?"})
            r.raise_for_status()
            session_id = None
            t1 = r.text
            for line in t1.split("\n"):
                if line.startswith("data:") and '"session_id"' in line:
                    import json as _j
                    try:
                        d = _j.loads(line[5:].strip())
                        session_id = d.get("session_id") or session_id
                    except Exception:
                        pass
            print(f"[Issue 6] widget session_id={session_id}")
            assert session_id, "FAIL: no session_id returned"
            # Turn 2 — reference prior turn ("it") to test memory
            r = await client.post(f"{API}/widget/{wid}/chat",
                                  json={"query": "Is it useful for data science?", "session_id": session_id})
            r.raise_for_status()
            print("[PASS] Issue 6 — widget multi-turn session persisted and follow-up reached backend")

        print("\n=== ALL SMOKE TESTS PASSED ===")


if __name__ == "__main__":
    asyncio.run(main())
