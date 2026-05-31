"""One-shot Qdrant reindex utility (admin-only).

Migrates legacy ChromaDB-only / per-owner-collection documents into the
unified Qdrant shared collection with the new payload schema (problem-
statement §13).

Endpoint:
    POST /api/admin/reindex/qdrant
Behaviour:
    For every `documents` row with status='ready' AND file_type != 'web':
      • re-extract the file from disk
      • chunk + embed
      • upsert into the shared Qdrant collection with the unified payload
    Web pages (file_type == 'web') are skipped — they live in Qdrant already
    via the crawler pipeline; re-crawling is the supported re-index path for
    those.

Returns a JSON summary. Idempotent: re-running upserts the same point IDs.
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from core.db import documents, knowledge_bases
from core.deps import ROLE_OWNER, require_role
from services.chunking import chunk_text
from services.qdrant.collections import ensure_collection
from services.qdrant.ingestion import add_chunks
from services.extraction import extract_text

logger = logging.getLogger("docchat.admin.reindex")

router = APIRouter(prefix="/admin/reindex", tags=["admin"])


@router.post("/qdrant")
async def reindex_qdrant(_: dict = Depends(require_role(ROLE_OWNER))):
    await ensure_collection()

    cursor = documents.find(
        {"status": "ready", "file_type": {"$ne": "web"}},
        {"_id": 0},
    )
    total = 0
    reindexed = 0
    skipped = 0
    failed = 0
    errors: list[dict] = []

    async for doc in cursor:
        total += 1
        try:
            disk = doc.get("disk_path")
            if not disk:
                skipped += 1
                continue
            p = Path(disk)
            if not p.exists():
                skipped += 1
                continue
            import asyncio
            pages = await asyncio.to_thread(extract_text, p, doc["filename"])
            if not pages:
                skipped += 1
                continue

            chunks: list[dict] = []
            counter = 0
            for page_num, page_text in pages:
                for ct in chunk_text(page_text):
                    chunks.append({"text": ct, "page": page_num, "chunk_index": counter})
                    counter += 1
            if not chunks:
                skipped += 1
                continue

            kb_id = doc.get("kb_id")
            assigned_to = doc.get("assigned_to") or []
            if isinstance(assigned_to, str):
                assigned_to = [assigned_to]
            if kb_id:
                kb = await knowledge_bases.find_one({"id": kb_id}, {"_id": 0, "assigned_editors": 1})
                if kb and kb.get("assigned_editors"):
                    assigned_to = list(set(assigned_to) | set(kb["assigned_editors"]))

            await add_chunks(
                doc_id=doc["id"],
                owner_id=doc["owner_id"],
                filename=doc["filename"],
                chunks=chunks,
                kb_id=kb_id,
                source="document",
                created_by=doc["owner_id"],
                assigned_editors=assigned_to,
            )
            await documents.update_one(
                {"id": doc["id"]},
                {"$set": {"chunk_count": len(chunks)}},
            )
            reindexed += 1
        except Exception as e:
            failed += 1
            errors.append({"id": doc.get("id"), "filename": doc.get("filename"), "error": str(e)[:300]})
            logger.warning("reindex failed for %s: %s", doc.get("id"), e)

    return {
        "ok": True,
        "total": total,
        "reindexed": reindexed,
        "skipped": skipped,
        "failed": failed,
        "errors": errors[:50],
    }
