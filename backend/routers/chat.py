"""Chat: streaming SSE retrieval-augmented generation + non-streaming fallback."""
import json
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from core.audit import log_analytics, log_event
from core.db import documents, messages, sessions, share_links
from core.deps import get_current_user, get_optional_user
from core.security import decode_guest_token
from services import rag

router = APIRouter(prefix="/v2", tags=["chat"])


class ChatRequest(BaseModel):
    query: str = Field(min_length=1)
    session_id: Optional[str] = None
    document_ids: Optional[List[str]] = None
    kb_ids: Optional[List[str]] = None
    share_token: Optional[str] = None
    guest_token: Optional[str] = None
    stream: bool = True
    # Optional MCP tool ids for tool-augmented answers (auth users only;
    # guests inherit the tool list embedded in their share link).
    mcp_tool_ids: Optional[List[str]] = None


async def _resolve_scope(
    user: Optional[dict], body: ChatRequest
) -> tuple[List[str], Optional[str], Optional[dict], List[str], Optional[str], List[str]]:
    """Returns (document_ids, actor_id, guest_payload, mcp_tool_ids, system_prompt, kb_ids)."""
    # Guest path: strictly scoped to guest token's document_ids
    if body.guest_token:
        payload = decode_guest_token(body.guest_token)
        if not payload or payload.get("type") != "guest":
            raise HTTPException(status_code=401, detail="Invalid guest token")
        link = await share_links.find_one(
            {"token": payload["share_token"]}, {"_id": 0}
        )
        if not link or link.get("revoked"):
            raise HTTPException(status_code=401, detail="Share link revoked")
        # Expiry check
        if link.get("expires_at"):
            exp = datetime.fromisoformat(link["expires_at"])
            if exp < datetime.now(timezone.utc):
                raise HTTPException(status_code=401, detail="Share link expired")
        scoped_ids = [d for d in payload["document_ids"] if d in link["document_ids"]]
        # Optional: extend with documents resolved from KBs attached to the link
        kb_ids = link.get("kb_ids") or []
        if kb_ids:
            from services.kb_utils import resolve_kb_document_ids
            extra = await resolve_kb_document_ids(kb_ids)
            for d in extra:
                if d not in scoped_ids:
                    scoped_ids.append(d)
        # Guests cannot override tools / system prompt from the client.
        return scoped_ids, None, payload, list(link.get("mcp_tool_ids") or []), link.get("system_prompt"), kb_ids

    # Authenticated user path
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")

    # Editors get: own uploads OR docs assigned by an Admin.
    # Admins always get: everything.
    if user["role"] in ("owner", "admin"):
        access_clause: dict = {}
    else:
        access_clause = {
            "$or": [
                {"owner_id": user["id"]},
                {"assigned_to": user["id"]},
            ]
        }

    # Resolve documents from kb_ids (auth users)
    requested_kb_ids = list(body.kb_ids or [])
    kb_doc_ids: List[str] = []
    if requested_kb_ids:
        from services.kb_utils import resolve_kb_document_ids
        kb_doc_ids = await resolve_kb_document_ids(requested_kb_ids)

    requested = list(body.document_ids or [])
    # Merge kb-resolved doc ids into the requested scope (additive)
    for d in kb_doc_ids:
        if d not in requested:
            requested.append(d)

    if not requested and not requested_kb_ids:
        # Default to all user-accessible documents
        docs = await documents.find(access_clause, {"_id": 0, "id": 1}).to_list(500)
        return [d["id"] for d in docs], user["id"], None, list(body.mcp_tool_ids or []), None, []

    if not requested and requested_kb_ids:
        # Only KB scope provided, but the KBs resolved to no docs — keep empty
        # so retrieval still queries Qdrant via kb_ids.
        return [], user["id"], None, list(body.mcp_tool_ids or []), None, requested_kb_ids

    # Verify user has access to each requested document
    query: dict = {"id": {"$in": requested}}
    if access_clause:
        query.update(access_clause)
    allowed = await documents.find(query, {"_id": 0, "id": 1}).to_list(500)
    return [d["id"] for d in allowed], user["id"], None, list(body.mcp_tool_ids or []), None, requested_kb_ids


async def _get_or_create_session(
    user_id: Optional[str],
    session_id: Optional[str],
    first_query: str,
    extra_fields: Optional[dict] = None,
) -> str:
    if session_id:
        existing = await sessions.find_one({"id": session_id}, {"_id": 0})
        if existing:
            return session_id
    new_id = session_id or str(uuid.uuid4())
    title = first_query[:60] + ("…" if len(first_query) > 60 else "")
    doc = {
        "id": new_id,
        "user_id": user_id,
        "title": title,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_fields:
        doc.update(extra_fields)
    await sessions.insert_one(doc)
    return new_id


async def _save_message(session_id: str, role: str, content: str, **extra) -> str:
    msg_id = str(uuid.uuid4())
    doc = {
        "id": msg_id,
        "session_id": session_id,
        "role": role,
        "content": content,
        "created_at": datetime.now(timezone.utc).isoformat(),
        **extra,
    }
    await messages.insert_one(doc)
    await sessions.update_one(
        {"id": session_id},
        {
            "$set": {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "last_active_at": datetime.now(timezone.utc).isoformat(),
            },
            "$inc": {"message_count": 1},
        },
    )
    return msg_id


@router.post("/chat")
async def chat(
    body: ChatRequest,
    request: Request,
    user: Optional[dict] = Depends(get_optional_user),
):
    document_ids, actor_id, guest_payload, mcp_tool_ids, system_prompt, kb_ids = await _resolve_scope(user, body)
    is_guest = guest_payload is not None

    # Sessions: guest sessions are local to share token
    session_owner = actor_id if not is_guest else f"guest:{guest_payload['share_token']}"
    session_extra: dict = {
        # Persist exact retrieval scope so reopening the chat history restores
        # the same document selection instead of defaulting to "all".
        "scope_doc_ids": list(document_ids) if document_ids else None,
        "scope_kb_ids": list(kb_ids) if kb_ids else None,
    }
    if is_guest:
        from services.visitor_meta import extract_visitor_meta

        meta = extract_visitor_meta(request)
        session_extra.update(
            {
                "is_guest": True,
                "share_token": guest_payload["share_token"],
                # Network
                "ip": meta.get("ip"),
                "ip_masked": meta.get("ip_masked"),
                "user_agent": meta.get("user_agent"),
                "accept_language": meta.get("accept_language"),
                "accept_encoding": meta.get("accept_encoding"),
                # Device
                "browser": meta.get("browser"),
                "browser_version": meta.get("browser_version"),
                "os": meta.get("os"),
                "os_version": meta.get("os_version"),
                "device_type": meta.get("device_type"),
                # Fingerprint
                "fingerprint": meta.get("fingerprint"),
                # Geo (filled async by enrich_session_geo)
                "geo_country": None,
                "geo_city": None,
            }
        )
    session_id = await _get_or_create_session(
        session_owner, body.session_id, body.query, extra_fields=session_extra
    )
    if is_guest and session_extra.get("ip"):
        # Fire-and-forget geo enrichment so chat latency isn't impacted.
        from services.visitor_meta import enrich_session_geo

        enrich_session_geo(session_id, session_extra["ip"])

    # Save user message
    await _save_message(session_id, "user", body.query, actor_id=actor_id or "guest")

    # Load short history
    history_docs = (
        await messages.find({"session_id": session_id}, {"_id": 0})
        .sort("created_at", 1)
        .to_list(20)
    )
    history = [{"role": m["role"], "content": m["content"]} for m in history_docs[:-1]]  # exclude the just-saved user msg

    await log_analytics(
        "chat.query",
        {
            "actor": actor_id or "guest",
            "session_id": session_id,
            "doc_count": len(document_ids),
            "kb_count": len(kb_ids or []),
            "is_guest": is_guest,
        },
    )

    # Resolve actor identity for Qdrant access control (problem-statement §6):
    #   - Authenticated admin/owner: is_admin=True (no payload filter).
    #   - Authenticated editor: actor_id = user id → matches created_by /
    #                           assigned_editors / legacy owner_id payload.
    #   - Guest: the share link IS the access gate (creator already verified
    #            doc/KB ownership at link-creation time), so we bypass the
    #            per-chunk access filter and rely on doc_ids / kb_ids scope.
    #            This fixes the bug where mixed-owner share links (e.g. editor
    #            docs + admin-assigned docs) returned only one owner's chunks.
    is_admin_flow = False
    rag_actor_id = actor_id
    rag_owner_id = actor_id
    if user and not is_guest:
        is_admin_flow = user.get("role") in ("owner", "admin")
    if is_guest and (kb_ids or document_ids):
        is_admin_flow = True
        rag_actor_id = None
        rag_owner_id = None

    if body.stream:
        async def event_gen():
            import time

            start = time.time()
            stream_iter, hits, confidence, tool_calls_made = await rag.answer_stream_with_tools(
                body.query, document_ids,
                mcp_tool_ids=mcp_tool_ids,
                history=history,
                system_prompt=system_prompt,
                kb_ids=kb_ids,
                owner_id=rag_owner_id,
                actor_id=rag_actor_id,
                is_admin=is_admin_flow,
            )
            # Send metadata event first
            citations = [
                {
                    "index": i + 1,
                    "filename": h["filename"],
                    "page": h["page"],
                    "document_id": h["document_id"],
                    "chunk_id": h["chunk_id"],
                    "text": h["text"][:400],
                }
                for i, h in enumerate(hits)
            ]
            yield f"event: meta\ndata: {json.dumps({'session_id': session_id, 'citations': citations, 'confidence': confidence})}\n\n"

            if tool_calls_made:
                # Truncate large tool results before serialising
                safe_calls = []
                for tc in tool_calls_made:
                    r = tc.get("result")
                    rs = json.dumps(r, default=str) if not isinstance(r, str) else r
                    safe_calls.append({
                        "tool_id": tc.get("tool_id"),
                        "tool_name": tc.get("tool_name"),
                        "input": tc.get("input"),
                        "result_preview": (rs[:800] + "…") if len(rs) > 800 else rs,
                        "elapsed_ms": tc.get("elapsed_ms"),
                    })
                yield f"event: tool_calls\ndata: {json.dumps({'tool_calls': safe_calls})}\n\n"

            full_text = []
            async for token in stream_iter:
                full_text.append(token)
                yield f"event: token\ndata: {json.dumps({'t': token})}\n\n"

            answer_text = "".join(full_text)
            msg_id = await _save_message(
                session_id,
                "assistant",
                answer_text,
                citations=citations,
                confidence=confidence,
                tool_calls=tool_calls_made,
                latency_ms=int((time.time() - start) * 1000),
            )
            try:
                followups = await rag.suggest_followups(body.query, answer_text, hits)
            except Exception:
                followups = []
            yield f"event: done\ndata: {json.dumps({'message_id': msg_id, 'followups': followups})}\n\n"

        return StreamingResponse(event_gen(), media_type="text/event-stream")

    # Non-streaming
    import time

    start = time.time()
    text, hits, confidence, tool_calls_made = await rag.answer_with_tools(
        body.query, document_ids,
        mcp_tool_ids=mcp_tool_ids,
        history=history,
        system_prompt=system_prompt,
        kb_ids=kb_ids,
        owner_id=rag_owner_id,
        actor_id=rag_actor_id,
        is_admin=is_admin_flow,
    )
    citations = [
        {
            "index": i + 1,
            "filename": h["filename"],
            "page": h["page"],
            "document_id": h["document_id"],
            "chunk_id": h["chunk_id"],
            "text": h["text"][:400],
        }
        for i, h in enumerate(hits)
    ]
    msg_id = await _save_message(
        session_id,
        "assistant",
        text,
        citations=citations,
        confidence=confidence,
        tool_calls=tool_calls_made,
        latency_ms=int((time.time() - start) * 1000),
    )
    try:
        followups = await rag.suggest_followups(body.query, text, hits)
    except Exception:
        followups = []
    return {
        "message_id": msg_id,
        "session_id": session_id,
        "answer": text,
        "citations": citations,
        "confidence": confidence,
        "tool_calls": tool_calls_made,
        "followups": followups,
    }
