"""Background document ingestion pipeline.

Migrated to Qdrant-only (problem-statement §3): all uploaded documents — both
standalone and KB-attached — are chunked and upserted into the unified Qdrant
collection via `services.qdrant.ingestion.add_chunks`.
"""
import asyncio
from datetime import datetime, timezone
from pathlib import Path

from core.db import documents, knowledge_bases
from services.chunking import chunk_text
from services.qdrant.ingestion import add_chunks
from services.extraction import extract_text


async def ingest_document(document_id: str, file_path: Path, filename: str, owner_id: str) -> None:
    """Extract -> chunk -> embed -> index. Updates document status in MongoDB.

    Extraction runs in a threadpool because OCR (tesseract, pdf2image),
    openpyxl, and python-pptx are all blocking CPU work and would otherwise
    stall the asyncio event loop.
    """
    try:
        await documents.update_one(
            {"id": document_id},
            {"$set": {"status": "extracting", "progress": 10}},
        )
        pages = await asyncio.to_thread(extract_text, file_path, filename)
        if not pages:
            raise ValueError("No extractable text found")

        await documents.update_one(
            {"id": document_id},
            {"$set": {"status": "chunking", "progress": 35}},
        )
        chunks_payload = []
        chunk_counter = 0
        for page_num, page_text in pages:
            for ct in chunk_text(page_text):
                chunks_payload.append(
                    {
                        "text": ct,
                        "page": page_num,
                        "chunk_index": chunk_counter,
                    }
                )
                chunk_counter += 1

        if not chunks_payload:
            raise ValueError("No chunks produced")

        await documents.update_one(
            {"id": document_id},
            {"$set": {"status": "embedding", "progress": 60}},
        )

        # Look up KB linkage / editor assignments so the Qdrant payload carries
        # the same access metadata as the MongoDB document row.
        doc_row = await documents.find_one(
            {"id": document_id},
            {"_id": 0, "kb_id": 1, "kb_ids": 1, "assigned_to": 1, "tags": 1, "category": 1},
        ) or {}
        kb_id = doc_row.get("kb_id")
        kb_ids_list: list[str] = list(doc_row.get("kb_ids") or [])
        if kb_id and kb_id not in kb_ids_list:
            kb_ids_list.append(kb_id)
        if kb_ids_list and not kb_id:
            kb_id = kb_ids_list[0]
        assigned_to = doc_row.get("assigned_to")
        assigned_editors = [assigned_to] if isinstance(assigned_to, str) else (assigned_to or [])
        # If document belongs to any KB(s), pull assigned_editors from each
        if kb_ids_list:
            kb_rows = await knowledge_bases.find(
                {"id": {"$in": kb_ids_list}}, {"_id": 0, "assigned_editors": 1}
            ).to_list(500)
            for kb in kb_rows:
                if kb.get("assigned_editors"):
                    assigned_editors = list(set(assigned_editors) | set(kb["assigned_editors"]))

        count = await add_chunks(
            doc_id=document_id,
            owner_id=owner_id,
            filename=filename,
            chunks=chunks_payload,
            kb_id=kb_id,
            kb_ids=kb_ids_list,
            source="document",
            created_by=owner_id,
            assigned_editors=assigned_editors,
        )

        await documents.update_one(
            {"id": document_id},
            {
                "$set": {
                    "status": "ready",
                    "progress": 100,
                    "chunk_count": count,
                    "page_count": len(pages),
                    "indexed_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )
    except Exception as e:
        await documents.update_one(
            {"id": document_id},
            {"$set": {"status": "failed", "progress": 0, "error": str(e)}},
        )
        raise
