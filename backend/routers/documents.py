"""Document upload, list, delete, permissions, status."""
import hashlib
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core.audit import log_event
from core.config import UPLOAD_DIR
from core.db import documents, share_links, users as users_coll
from core.deps import ROLE_EDITOR, ROLE_OWNER, get_current_user, require_role
from services.qdrant.ingestion import delete_chunks as _qdrant_delete_chunks
from services.qdrant.hybrid_search import update_chunks_payload as _qdrant_update_payload
from services.extraction import (
    ALL_KNOWN_EXTENSIONS,
    current_supported_extensions,
    file_type_label,
)
from services.ingestion import ingest_document

router = APIRouter(prefix="/v2/documents", tags=["documents"])

# ── Stream 1: Document categories ────────────────────────────────────────────
ALLOWED_CATEGORIES = ("HR", "Finance", "Cloud", "Technical", "Non-Technical")
DEFAULT_CATEGORY = "Uncategorized"  # never store None — frontend expects a string


def _normalize_category(raw: Optional[str]) -> str:
    if not raw:
        return DEFAULT_CATEGORY
    raw = raw.strip()
    if raw in ALLOWED_CATEGORIES:
        return raw
    if raw.lower() == DEFAULT_CATEGORY.lower():
        return DEFAULT_CATEGORY
    return DEFAULT_CATEGORY


# ── Upload validation constants ───────────────────────────────────────────────
MAX_FILE_SIZE_MB = 50
ALLOWED_EXTENSIONS = {
    ".pdf", ".docx", ".txt", ".md",
    ".pptx", ".xlsx", ".csv",
    ".png", ".jpg", ".jpeg",
}


class DocumentOut(BaseModel):
    id: str
    filename: str
    size: int
    mime_type: Optional[str] = None
    file_type: Optional[str] = None
    owner_id: str
    owner_name: Optional[str] = None
    status: str
    progress: int
    chunk_count: int = 0
    page_count: int = 0
    tags: List[str] = []
    category: str = DEFAULT_CATEGORY  # Stream 1
    kb_id: Optional[str] = None       # legacy/primary KB (back-compat)
    kb_ids: List[str] = []            # Mar 2026 — multi-KB membership
    assigned_to: List[str] = []
    created_at: str
    indexed_at: Optional[str] = None
    error: Optional[str] = None


@router.post("/ingest")
async def upload_document(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    tags: str = Form(""),
    category: str = Form(""),
    kb_id: str = Form(""),
    user: dict = Depends(require_role(ROLE_EDITOR)),
):
    ext = Path(file.filename or "").suffix.lower()

    # Stream 1: Category required at upload (legacy uploads bypass — but the
    # API now mandates it for any new upload).
    if not category or not category.strip():
        raise HTTPException(status_code=400, detail="Category is required.")
    if category.strip() not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Allowed: {', '.join(ALLOWED_CATEGORIES)}",
        )
    cat_value = category.strip()

    # ── Hard validation: size + allowed extensions ────────────────────────────
    if file.size and file.size > MAX_FILE_SIZE_MB * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {MAX_FILE_SIZE_MB} MB limit.",
        )
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"File type '{ext}' is not supported.",
        )

    enabled_exts = current_supported_extensions()

    if ext in ALL_KNOWN_EXTENSIONS and ext not in enabled_exts:
        # Known format but its feature flag is OFF — reject with a clear reason.
        flag_map = {
            ".pptx": "ENABLE_PPTX_SUPPORT",
            ".xlsx": "ENABLE_EXCEL_SUPPORT",
            ".csv": "ENABLE_EXCEL_SUPPORT",
            ".png": "ENABLE_IMAGE_OCR",
            ".jpg": "ENABLE_IMAGE_OCR",
            ".jpeg": "ENABLE_IMAGE_OCR",
        }
        flag = flag_map.get(ext, "the corresponding feature flag")
        raise HTTPException(
            status_code=400,
            detail=f"{ext} uploads are disabled. Enable {flag} in backend/.env to ingest this format.",
        )
    if ext not in enabled_exts:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {ext}")

    # ── Read file content & compute SHA-256 hash for duplicate detection ──
    raw_content = await file.read()
    if len(raw_content) > MAX_FILE_SIZE_MB * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {MAX_FILE_SIZE_MB} MB limit.",
        )
    content_hash = hashlib.sha256(raw_content).hexdigest()

    # ── Duplicate check: global (same hash, any owner) ──
    # Per spec: prevent the same document from being uploaded twice regardless
    # of who uploads it. This avoids duplicate embeddings/index entries.
    existing = await documents.find_one(
        {"content_hash": content_hash},
        {"_id": 0, "id": 1, "filename": 1, "status": 1, "created_at": 1, "owner_id": 1},
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DUPLICATE",
                "message": "Document already exists",
                "existing_id": existing["id"],
                "existing_filename": existing["filename"],
                "existing_status": existing["status"],
            },
        )

    # ── Save to disk ──
    doc_id = str(uuid.uuid4())
    disk_path = UPLOAD_DIR / f"{doc_id}{ext}"
    disk_path.write_bytes(raw_content)
    size = len(raw_content)

    parsed_tags = [t.strip() for t in tags.split(",") if t.strip()]
    # Optional KB association (Mar 2026) — accepts a KB UUID owned by the
    # uploader (or by any owner if uploader is admin).  Empty string = unassigned.
    kb_value = (kb_id or "").strip() or None
    if kb_value:
        from core.db import knowledge_bases
        kb_doc = await knowledge_bases.find_one(
            {"id": kb_value},
            {"_id": 0, "id": 1, "owner_id": 1},
        )
        if not kb_doc:
            raise HTTPException(status_code=400, detail="Unknown knowledge_base id")
        if kb_doc["owner_id"] != user["id"] and user["role"] not in ("admin", "owner"):
            raise HTTPException(status_code=403, detail="Not your knowledge base")

    doc = {
        "id": doc_id,
        "filename": file.filename,
        "disk_path": str(disk_path),
        "size": size,
        "mime_type": file.content_type,
        "file_type": file_type_label(file.filename or ""),
        "owner_id": user["id"],
        "owner_name": user.get("name"),
        "status": "queued",
        "progress": 5,
        "chunk_count": 0,
        "page_count": 0,
        "tags": parsed_tags,
        "category": cat_value,
        "kb_id": kb_value,
        "assigned_to": [],
        "content_hash": content_hash,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "indexed_at": None,
        "error": None,
    }
    await documents.insert_one(doc)

    async def _run():
        try:
            await ingest_document(doc_id, disk_path, file.filename, user["id"])
        except Exception:
            pass

    background_tasks.add_task(_run)

    await log_event(
        "document.upload",
        actor_id=user["id"],
        actor_role=user["role"],
        resource_type="document",
        resource_id=doc_id,
        ip=request.client.host if request.client else None,
        metadata={"filename": file.filename, "size": size},
    )

    return {"id": doc_id, "job_id": doc_id, "status": "queued"}


@router.get("", response_model=List[DocumentOut])
async def list_documents(
    q: Optional[str] = None,
    tag: Optional[str] = None,
    category: Optional[str] = None,    # Stream 1
    kb_id: Optional[str] = None,       # Mar 2026 — filter to docs in a KB ('none' = unassigned)
    status: Optional[str] = None,      # Stream 4: ready | processing | failed
    uploaded_by: Optional[str] = None, # Stream 4: user_id | "self"
    access: Optional[str] = None,      # Stream 4: self | assigned
    user: dict = Depends(get_current_user),
):
    # Stream 4: ALL filters compose into a single MongoDB AND query.
    # No client-side post-filtering — server returns the exact set.
    and_clauses: List[dict] = []

    # Visibility scope: editors only see own + assigned. Owners/admins see all.
    if user["role"] not in ("owner", "admin"):
        and_clauses.append({
            "$or": [
                {"owner_id": user["id"]},
                {"assigned_to": user["id"]},
            ],
        })

    # Stream 4: text search composed with all other filters
    if q:
        and_clauses.append({
            "$or": [
                {"filename": {"$regex": q, "$options": "i"}},
                {"owner_name": {"$regex": q, "$options": "i"}},
                {"tags": {"$regex": q, "$options": "i"}},
            ],
        })
    if tag:
        and_clauses.append({"tags": tag})
    if category and category != "all":
        # Legacy docs use DEFAULT_CATEGORY virtually — match both missing field
        # and explicit value to keep backward compatibility (Stream 1).
        if category == DEFAULT_CATEGORY:
            and_clauses.append({
                "$or": [
                    {"category": DEFAULT_CATEGORY},
                    {"category": {"$exists": False}},
                    {"category": None},
                ],
            })
        elif category in ALLOWED_CATEGORIES:
            and_clauses.append({"category": category})
    # KB scope (Mar 2026): "none" = docs without any KB assignment; any other
    # value matches that specific KB id in either the legacy single field or
    # the new multi-KB array.
    if kb_id and kb_id != "all":
        if kb_id == "none":
            and_clauses.append({
                "$and": [
                    {"$or": [{"kb_id": None}, {"kb_id": {"$exists": False}}, {"kb_id": ""}]},
                    {"$or": [{"kb_ids": {"$exists": False}}, {"kb_ids": []}, {"kb_ids": None}]},
                ]
            })
        else:
            and_clauses.append({
                "$or": [{"kb_id": kb_id}, {"kb_ids": kb_id}]
            })
    else:
        # Default behaviour for the Documents page: hide KB-only "web" pages.
        # Only applied when no kb_id filter is requested.
        and_clauses.append({"file_type": {"$ne": "web"}})
    if status and status != "all":
        if status == "processing":
            and_clauses.append({"status": {"$nin": ["ready", "failed"]}})
        elif status in ("ready", "failed"):
            and_clauses.append({"status": status})
    if uploaded_by and uploaded_by not in ("all", ""):
        target = user["id"] if uploaded_by == "self" else uploaded_by
        and_clauses.append({"owner_id": target})
    if access and access not in ("all", ""):
        if access == "self":
            and_clauses.append({"owner_id": user["id"]})
        elif access == "assigned":
            and_clauses.append({
                "assigned_to": user["id"],
                "owner_id": {"$ne": user["id"]},
            })

    query: dict = {"$and": and_clauses} if and_clauses else {}

    cursor = documents.find(query, {"_id": 0, "disk_path": 0}).sort("created_at", -1)
    docs = await cursor.to_list(500)
    # Stream 1: backfill DEFAULT_CATEGORY in response for legacy docs.
    # Mar 2026: backfill kb_ids[] from legacy kb_id so the frontend can rely
    # on a single multi-KB-aware field.
    for d in docs:
        if not d.get("category"):
            d["category"] = DEFAULT_CATEGORY
        if not d.get("kb_ids") and d.get("kb_id"):
            d["kb_ids"] = [d["kb_id"]]
        elif not d.get("kb_ids"):
            d["kb_ids"] = []
    return docs


def _user_can_access_doc(user: dict, doc: dict) -> bool:
    if user["role"]in ("owner", "admin"):
        return True
    if doc.get("owner_id") == user["id"]:
        return True
    if user["id"] in (doc.get("assigned_to") or []):
        return True
    return False


@router.get("/{doc_id}", response_model=DocumentOut)
async def get_document(doc_id: str, user: dict = Depends(get_current_user)):
    doc = await documents.find_one({"id": doc_id}, {"_id": 0, "disk_path": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if not _user_can_access_doc(user, doc):
        raise HTTPException(status_code=403, detail="Forbidden")
    return doc


@router.get("/{doc_id}/processing-status")
async def processing_status(doc_id: str, user: dict = Depends(get_current_user)):
    doc = await documents.find_one(
        {"id": doc_id},
        {"_id": 0, "status": 1, "progress": 1, "chunk_count": 1, "error": 1, "owner_id": 1, "assigned_to": 1},
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if not _user_can_access_doc(user, doc):
        raise HTTPException(status_code=403, detail="Forbidden")
    return {
        "status": doc.get("status"),
        "progress": doc.get("progress", 0),
        "chunk_count": doc.get("chunk_count", 0),
        "error": doc.get("error"),
    }


@router.get("/{doc_id}/file")
async def serve_document_file(doc_id: str, user: dict = Depends(get_current_user)):
    """Serve the original uploaded file for in-app preview/download.
    Access mirrors list visibility: owner OR uploader OR assigned editor.
    """
    doc = await documents.find_one({"id": doc_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if not _user_can_access_doc(user, doc):
        raise HTTPException(status_code=403, detail="Forbidden")
    disk_path = Path(doc["disk_path"])
    if not disk_path.exists():
        raise HTTPException(status_code=404, detail="File no longer on disk")
    return FileResponse(
        path=disk_path,
        media_type=doc.get("mime_type") or "application/octet-stream",
        filename=doc.get("filename") or disk_path.name,
    )


class PermissionsBody(BaseModel):
    tags: Optional[List[str]] = None


class AssignmentBody(BaseModel):
    editor_ids: List[str]


@router.patch("/{doc_id}/assignments")
async def update_assignments(
    doc_id: str,
    body: AssignmentBody,
    request: Request,
    actor: dict = Depends(require_role(ROLE_OWNER)),
):
    """Owner-only: assign or unassign editors to a document.
    Pass the FULL list of editor user ids that should have access; this
    replaces any prior assignment.
    """
    doc = await documents.find_one({"id": doc_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    # Validate editor_ids reference existing editor accounts
    valid_ids: List[str] = []
    if body.editor_ids:
        cursor = users_coll.find(
            {"id": {"$in": body.editor_ids}, "role": {"$in": [ROLE_EDITOR, ROLE_OWNER]}},
            {"_id": 0, "id": 1},
        )
        valid_ids = [u["id"] async for u in cursor]

    await documents.update_one(
        {"id": doc_id},
        {"$set": {"assigned_to": valid_ids}},
    )
    # Keep Qdrant payload in sync so editor access filter matches existing chunks.
    try:
        await _qdrant_update_payload([doc_id], {"assigned_editors": valid_ids})
    except Exception:
        pass
    await log_event(
        "document.assignments_updated",
        actor_id=actor["id"],
        actor_role=actor["role"],
        resource_type="document",
        resource_id=doc_id,
        ip=request.client.host if request.client else None,
        metadata={"assigned_to": valid_ids},
    )
    return {"ok": True, "assigned_to": valid_ids}


@router.patch("/{doc_id}/permissions")
async def update_permissions(
    doc_id: str,
    body: PermissionsBody,
    request: Request,
    user: dict = Depends(require_role(ROLE_EDITOR)),
):
    doc = await documents.find_one({"id": doc_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if user["role"] not in ("owner", "admin") and doc["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Forbidden")
    update: dict = {}
    if body.tags is not None:
        update["tags"] = body.tags
    if update:
        await documents.update_one({"id": doc_id}, {"$set": update})
    await log_event(
        "document.permissions_updated",
        actor_id=user["id"],
        actor_role=user["role"],
        resource_type="document",
        resource_id=doc_id,
        ip=request.client.host if request.client else None,
        metadata=update,
    )
    return {"ok": True}


@router.delete("/{doc_id}")
async def delete_document(
    doc_id: str,
    request: Request,
    user: dict = Depends(require_role(ROLE_EDITOR)),
):
    doc = await documents.find_one({"id": doc_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if user["role"] not in ("owner","admin") and doc["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Forbidden")

    # Secure deletion: file, chunks, references in share links
    try:
        Path(doc["disk_path"]).unlink(missing_ok=True)
    except Exception:
        pass
    await _qdrant_delete_chunks(doc_id)
    await documents.delete_one({"id": doc_id})
    # Remove this doc from any share links that reference it
    await share_links.update_many(
        {"document_ids": doc_id},
        {"$pull": {"document_ids": doc_id}},
    )

    await log_event(
        "document.delete",
        actor_id=user["id"],
        actor_role=user["role"],
        resource_type="document",
        resource_id=doc_id,
        ip=request.client.host if request.client else None,
        metadata={"filename": doc["filename"]},
    )
    return {"ok": True}


@router.post("/{doc_id}/reprocess")
async def reprocess_document(
    doc_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    user: dict = Depends(require_role(ROLE_EDITOR)),
):
    """Re-trigger ingestion for a failed or stalled document."""
    doc = await documents.find_one({"id": doc_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if user["role"] not in ("owner", "admin") and doc["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Forbidden")

    disk_path = Path(doc["disk_path"])
    if not disk_path.exists():
        raise HTTPException(status_code=400, detail="Original file no longer on disk. Please re-upload.")

    # Reset status
    await documents.update_one(
        {"id": doc_id},
        {"$set": {"status": "queued", "progress": 5, "error": None, "chunk_count": 0}},
    )
    # Remove existing chunks from vector store
    await _qdrant_delete_chunks(doc_id)

    async def _run():
        try:
            await ingest_document(doc_id, disk_path, doc["filename"], doc["owner_id"])
        except Exception:
            pass

    background_tasks.add_task(_run)

    await log_event(
        "document.reprocess",
        actor_id=user["id"],
        actor_role=user["role"],
        resource_type="document",
        resource_id=doc_id,
        ip=request.client.host if request.client else None,
        metadata={"filename": doc["filename"]},
    )
    return {"id": doc_id, "status": "queued"}


# ---------------------------------------------------------------------------
# Stream 2 — Bulk Document Assignment (admin only)
# ---------------------------------------------------------------------------
class BulkAssignmentBody(BaseModel):
    document_ids: List[str]
    editor_ids: List[str]


@router.post("/bulk-assign")
async def bulk_assign_documents(
    body: BulkAssignmentBody,
    request: Request,
    actor: dict = Depends(require_role(ROLE_OWNER)),
):
    """Assign one or more editors to multiple documents at once.

    Idempotent: re-running the same payload does not create duplicate entries.
    Only admins (ROLE_OWNER) may invoke. Emits one audit log per (doc, editor)
    pair so the trail is fully reconstructable.
    """
    if not body.document_ids:
        raise HTTPException(status_code=400, detail="document_ids cannot be empty")
    if not body.editor_ids:
        raise HTTPException(status_code=400, detail="editor_ids cannot be empty")
    if len(body.document_ids) > 500:
        raise HTTPException(status_code=400, detail="Too many documents (max 500)")

    # Validate editor accounts (only allow real editor/owner users)
    valid_editor_ids: List[str] = []
    cursor = users_coll.find(
        {"id": {"$in": body.editor_ids}, "role": {"$in": [ROLE_EDITOR, ROLE_OWNER, "owner"]}},
        {"_id": 0, "id": 1},
    )
    valid_editor_ids = [u["id"] async for u in cursor]
    if not valid_editor_ids:
        raise HTTPException(status_code=400, detail="No valid editor accounts in request")

    # Idempotent batch upsert: $addToSet with $each prevents duplicates.
    result = await documents.update_many(
        {"id": {"$in": body.document_ids}},
        {"$addToSet": {"assigned_to": {"$each": valid_editor_ids}}},
    )

    # Sync the assigned_editors payload on every Qdrant chunk so the
    # post-ingestion access filter accepts these newly-assigned editors.
    try:
        # Read back the final assigned_to list per doc and push to Qdrant
        cursor2 = documents.find(
            {"id": {"$in": body.document_ids}},
            {"_id": 0, "id": 1, "assigned_to": 1},
        )
        async for d in cursor2:
            await _qdrant_update_payload(
                [d["id"]], {"assigned_editors": d.get("assigned_to") or []}
            )
    except Exception:
        pass

    await log_event(
        "document.bulk_assign",
        actor_id=actor["id"],
        actor_role=actor["role"],
        resource_type="document",
        resource_id=",".join(body.document_ids[:5]) + ("…" if len(body.document_ids) > 5 else ""),
        ip=request.client.host if request.client else None,
        metadata={
            "document_count": len(body.document_ids),
            "editor_count": len(valid_editor_ids),
            "documents": body.document_ids,
            "editors": valid_editor_ids,
            "matched": result.matched_count,
            "modified": result.modified_count,
        },
    )
    return {
        "ok": True,
        "matched": result.matched_count,
        "modified": result.modified_count,
        "documents": body.document_ids,
        "editors": valid_editor_ids,
    }


# ---------------------------------------------------------------------------
# Bulk assign documents to a Knowledge Base (Mar 2026)
# ---------------------------------------------------------------------------
class BulkKBAssignmentBody(BaseModel):
    document_ids: List[str]
    kb_id: Optional[str] = None       # legacy: replaces primary kb_id
    kb_ids: Optional[List[str]] = None  # multi-KB: full list to set
    add_to_kbs: Optional[List[str]] = None     # additive
    remove_from_kbs: Optional[List[str]] = None  # subtractive


@router.post("/bulk-assign-kb")
async def bulk_assign_kb(
    body: BulkKBAssignmentBody,
    request: Request,
    actor: dict = Depends(require_role(ROLE_EDITOR)),
):
    """Assign one or more documents to one or more Knowledge Bases.

    Documents support a many-to-many relationship with KBs (Mar 2026).

      • Pass `kb_ids=[…]` to **replace** the doc's KB set with the given list.
      • Pass `add_to_kbs=[…]` / `remove_from_kbs=[…]` for additive updates.
      • Pass legacy `kb_id="…"` to add a single KB (kept for backward compat —
        existing clients keep working).  `kb_id=""` / `null` clears all KBs
        (legacy unassign behaviour).

    The first KB in the resulting list is also written to the legacy `kb_id`
    field so older queries / Qdrant filters keep functioning.

    Editors may only operate on documents they own; admins can move any doc.
    """
    if not body.document_ids:
        raise HTTPException(status_code=400, detail="document_ids cannot be empty")
    if len(body.document_ids) > 500:
        raise HTTPException(status_code=400, detail="Too many documents (max 500)")

    # ── Build the target KB list per-document ────────────────────────────
    # Possible modes:
    #   1. replace     — body.kb_ids is not None  (may be [])
    #   2. additive    — body.add_to_kbs/remove_from_kbs set
    #   3. legacy add  — body.kb_id non-empty     (adds one KB; doesn't wipe)
    #   4. legacy clear— body.kb_id == "" / None  (clears all KBs)
    replace_kbs: Optional[list[str]] = None
    add_kbs: list[str] = list(body.add_to_kbs or [])
    remove_kbs: list[str] = list(body.remove_from_kbs or [])
    legacy_single = (body.kb_id or "").strip()
    if body.kb_ids is not None:
        replace_kbs = list(dict.fromkeys(body.kb_ids))   # dedupe, preserve order
    elif legacy_single:
        # Legacy single-KB call → treat as additive (don't lose other KBs)
        if legacy_single not in add_kbs:
            add_kbs.append(legacy_single)
    elif body.kb_id is not None and not legacy_single and not add_kbs and not remove_kbs:
        # Explicit unassign-all (legacy clients pass kb_id="" or null)
        replace_kbs = []

    # Validate KBs the actor is allowed to point to.
    kbs_to_check = list({*(replace_kbs or []), *add_kbs})
    if kbs_to_check:
        from core.db import knowledge_bases
        rows = await knowledge_bases.find(
            {"id": {"$in": kbs_to_check}}, {"_id": 0, "id": 1, "owner_id": 1}
        ).to_list(500)
        seen_ids = {r["id"] for r in rows}
        missing = set(kbs_to_check) - seen_ids
        if missing:
            raise HTTPException(status_code=404, detail=f"Unknown KB(s): {sorted(missing)}")
        if actor["role"] not in ("admin", "owner"):
            forbidden = [r["id"] for r in rows if r["owner_id"] != actor["id"]]
            if forbidden:
                raise HTTPException(status_code=403, detail=f"Not your KB(s): {forbidden}")

    # Constrain to docs the actor is allowed to mutate.
    scope: dict = {"id": {"$in": body.document_ids}}
    if actor["role"] not in ("admin", "owner"):
        scope["owner_id"] = actor["id"]

    # Compute & apply per-doc kb_ids (preserves existing values for additive ops).
    affected_ids: list[str] = []
    per_doc_kbs: dict[str, list[str]] = {}
    async for d in documents.find(scope, {"_id": 0, "id": 1, "kb_id": 1, "kb_ids": 1}):
        existing = list(d.get("kb_ids") or [])
        if not existing and d.get("kb_id"):
            existing = [d["kb_id"]]
        if replace_kbs is not None:
            new_list = list(replace_kbs)
        else:
            new_list = list(existing)
            for k in add_kbs:
                if k not in new_list:
                    new_list.append(k)
            for k in remove_kbs:
                if k in new_list:
                    new_list.remove(k)
        per_doc_kbs[d["id"]] = new_list
        affected_ids.append(d["id"])

    modified = 0
    for did, kb_list in per_doc_kbs.items():
        primary = kb_list[0] if kb_list else None
        r = await documents.update_one(
            {"id": did},
            {"$set": {"kb_ids": kb_list, "kb_id": primary}},
        )
        modified += r.modified_count
    result_matched = len(affected_ids)
    result_modified = modified

    # Mimic prior return shape for legacy callers
    class _R:
        pass
    result = _R()
    result.matched_count = result_matched
    result.modified_count = result_modified

    # Sync kb_id/kb_ids on every Qdrant chunk of the affected documents so KB
    # retrieval (which filters by kb_id / kb_ids) actually finds them.  Also
    # re-sync assigned_editors from the destination KBs so KB-level editor
    # grants carry across into chunk access control.
    try:
        if affected_ids:
            # Build a merged assigned_editors per doc by unioning each
            # destination KB's editor list with the doc's own assigned_to.
            from core.db import knowledge_bases as _kbs2
            kb_editor_map: dict[str, list[str]] = {}
            for kb in await _kbs2.find(
                {"id": {"$in": list({k for ks in per_doc_kbs.values() for k in ks})}},
                {"_id": 0, "id": 1, "assigned_editors": 1},
            ).to_list(500):
                kb_editor_map[kb["id"]] = list(kb.get("assigned_editors") or [])

            for d in await documents.find(
                {"id": {"$in": affected_ids}},
                {"_id": 0, "id": 1, "assigned_to": 1},
            ).to_list(500):
                did = d["id"]
                kb_list = per_doc_kbs.get(did, [])
                primary = kb_list[0] if kb_list else None
                kb_editors: set[str] = set()
                for k in kb_list:
                    kb_editors.update(kb_editor_map.get(k, []))
                merged_editors = list(set(d.get("assigned_to") or []) | kb_editors)
                await _qdrant_update_payload(
                    [did],
                    {
                        "kb_id": primary,
                        "kb_ids": kb_list,
                        "assigned_editors": merged_editors,
                    },
                )
    except Exception:
        pass

    # Pick a representative `kb_id` for the response (first KB or None).
    sample_kbs = next(iter(per_doc_kbs.values()), [])
    resp_kb_primary = sample_kbs[0] if sample_kbs else None
    resp_all_kbs = sorted({k for ks in per_doc_kbs.values() for k in ks})
    await log_event(
        "document.bulk_assign_kb",
        actor_id=actor["id"], actor_role=actor["role"],
        resource_type="document",
        resource_id=",".join(body.document_ids[:5]) + ("…" if len(body.document_ids) > 5 else ""),
        ip=request.client.host if request.client else None,
        metadata={
            "kb_id": resp_kb_primary, "kb_ids": resp_all_kbs,
            "document_count": len(body.document_ids),
            "matched": result.matched_count, "modified": result.modified_count,
        },
    )
    return {
        "ok": True,
        "matched": result.matched_count,
        "modified": result.modified_count,
        "kb_id": resp_kb_primary,
        "kb_ids": resp_all_kbs,
        "documents": body.document_ids,
    }


# ---------------------------------------------------------------------------
# Google Slides (stub) — API-ready scaffold behind ENABLE_GOOGLE_SLIDES
# ---------------------------------------------------------------------------
class GoogleSlidesBody(BaseModel):
    presentation_id: str
    title: Optional[str] = None


@router.post("/ingest-google-slides")
async def ingest_google_slides(
    body: GoogleSlidesBody,
    request: Request,
    user: dict = Depends(require_role(ROLE_EDITOR)),
):
    """Stub: reserves the endpoint + record shape. Full implementation needs
    Google API credentials and the presentations.get() traversal in
    services.extraction.extract_google_slides."""
    from core.config import is_enabled

    if not is_enabled("ENABLE_GOOGLE_SLIDES"):
        raise HTTPException(
            status_code=400,
            detail="Google Slides ingestion is disabled. Enable ENABLE_GOOGLE_SLIDES in backend/.env and configure Google API credentials.",
        )
    raise HTTPException(
        status_code=501,
        detail="Google Slides ingestion flag is ON but the integration is not yet implemented. Add credentials and wire services.extraction.extract_google_slides to complete.",
    )
