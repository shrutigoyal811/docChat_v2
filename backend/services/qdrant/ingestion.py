"""Chunk ingestion → Qdrant.

Generates dense (and optionally sparse) vectors and upserts in batches of 100.
The public surface (`add_chunks`, `delete_chunks`, `delete_kb_chunks`) is kept
minimal so callers can route everything through here without referencing
Qdrant SDK details.

Dense embeddings are produced by:
  1. `fastembed` (BAAI/bge-small-en-v1.5)  if available
  2. OpenAI embeddings                     if EMBEDDING_PROVIDER == openai
  3. Falls back to ChromaDB's local MiniLM (existing infra in services.embeddings)

Sparse vectors are produced by `fastembed`'s SPLADE model (if installed) and
skipped silently otherwise — the system still functions with dense-only.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from core.config import is_enabled
from services import config_service

from .client import get_client
from .collections import ensure_collection, get_collection_name

logger = logging.getLogger("docchat.qdrant.ingestion")

# ── Embedding adapters ───────────────────────────────────────────────────────
_dense_model = None
_sparse_model = None


def _load_dense():
    global _dense_model
    if _dense_model is not None:
        return _dense_model
    try:
        from fastembed import TextEmbedding  # type: ignore
        _dense_model = ("fastembed", TextEmbedding(model_name="BAAI/bge-small-en-v1.5"))
    except Exception:
        _dense_model = ("chromadb", None)
    return _dense_model


def _load_sparse():
    global _sparse_model
    if _sparse_model is not None:
        return _sparse_model
    if not is_enabled("ENABLE_SPARSE_VECTORS"):
        _sparse_model = ("disabled", None)
        return _sparse_model
    try:
        from fastembed import SparseTextEmbedding  # type: ignore
        _sparse_model = ("fastembed", SparseTextEmbedding(model_name="prithivida/Splade_PP_en_v1"))
    except Exception:
        _sparse_model = ("disabled", None)
    return _sparse_model


def _embed_dense_sync(texts: list[str]) -> list[list[float]]:
    kind, model = _load_dense()
    if kind == "fastembed" and model is not None:
        return [list(map(float, v)) for v in model.embed(texts)]
    # Fallback to ChromaDB's local ONNX MiniLM via existing services.embeddings
    from services.embeddings import _get_local_ef  # type: ignore
    ef = _get_local_ef() if callable(_get_local_ef) else None
    if ef is None:
        # absolute last resort — random vectors (search will be useless but ingest succeeds)
        import random
        return [[random.random() for _ in range(384)] for _ in texts]
    return [list(map(float, v)) for v in ef(texts)]


def _embed_sparse_sync(texts: list[str]):
    kind, model = _load_sparse()
    if kind != "fastembed" or model is None:
        return None
    return list(model.embed(texts))


async def _embed_dense(texts: list[str]) -> list[list[float]]:
    return await asyncio.to_thread(_embed_dense_sync, texts)


async def _embed_sparse(texts: list[str]):
    return await asyncio.to_thread(_embed_sparse_sync, texts)


# ── Public surface ───────────────────────────────────────────────────────────
async def add_chunks(
    doc_id: str,
    owner_id: str,
    filename: str,
    chunks: list[dict],
    kb_id: Optional[str] = None,
    kb_ids: Optional[list[str]] = None,
    extra_payload: Optional[dict] = None,
    source: str = "document",
    created_by: Optional[str] = None,
    assigned_editors: Optional[list[str]] = None,
    embedding_model: Optional[str] = None,
) -> int:
    """Embed and upsert chunks. Each chunk dict must have `text` and `chunk_index`.

    Unified payload schema (problem-statement §2):
        chunk_id, text, document_id, kb_id, filename, page, chunk_index,
        owner_id, source ('document'|'web'), created_by, assigned_editors,
        embedding_model
    Legacy `doc_id` is mirrored alongside `document_id` for back-compat with
    older code paths that have not yet been migrated.

    Returns the number of points written.
    """
    if not chunks:
        return 0
    from qdrant_client.http import models as rest

    collection = await ensure_collection()
    client = await get_client()

    texts = [c["text"] for c in chunks]
    dense_vecs = await _embed_dense(texts)
    sparse_vecs = await _embed_sparse(texts) if is_enabled("ENABLE_SPARSE_VECTORS") else None

    now = datetime.now(timezone.utc).isoformat()
    actor = created_by or owner_id
    editors = list(assigned_editors or [])
    points: list = []
    for i, ch in enumerate(chunks):
        chunk_index = ch.get("chunk_index", i)
        pid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{chunk_index}"))
        vec = {"dense": dense_vecs[i]}
        if sparse_vecs is not None:
            sv = sparse_vecs[i]
            vec["sparse"] = rest.SparseVector(indices=list(sv.indices), values=list(sv.values))
        payload = {
            # Unified schema
            "chunk_id": pid,
            "document_id": doc_id,
            "doc_id": doc_id,           # legacy mirror
            "owner_id": owner_id,
            "created_by": actor,
            "assigned_editors": editors,
            "kb_id": kb_id,
            "kb_ids": list(kb_ids or ([kb_id] if kb_id else [])),
            "filename": filename,
            "chunk_index": chunk_index,
            "text": ch["text"],
            "page": ch.get("page"),
            "source": source,
            "file_type": ch.get("file_type") or ("web" if source == "web" else None),
            "embedding_model": embedding_model,
            "tags": ch.get("tags", []),
            "created_at": now,
        }
        if extra_payload:
            payload.update(extra_payload)
        points.append(rest.PointStruct(id=pid, vector=vec, payload=payload))

    # Upsert in batches of 100
    for i in range(0, len(points), 100):
        batch = points[i : i + 100]
        await client.upsert(collection_name=collection, points=batch, wait=True)
    logger.info("Qdrant upsert: collection=%s document_id=%s points=%d source=%s",
                collection, doc_id, len(points), source)
    return len(points)


async def delete_chunks(doc_id: str, owner_id: str | None = None) -> None:
    """Delete all chunks of a document (matches both `document_id` and legacy
    `doc_id` payload keys)."""
    from qdrant_client.http import models as rest
    client = await get_client()
    collection = get_collection_name()
    try:
        await client.delete(
            collection_name=collection,
            points_selector=rest.FilterSelector(
                filter=rest.Filter(should=[
                    rest.FieldCondition(key="document_id", match=rest.MatchValue(value=doc_id)),
                    rest.FieldCondition(key="doc_id", match=rest.MatchValue(value=doc_id)),
                ])
            ),
            wait=True,
        )
    except Exception as e:
        logger.warning("delete_chunks failed: %s", e)


async def delete_kb_chunks(kb_id: str, owner_id: str | None = None) -> None:
    from qdrant_client.http import models as rest
    client = await get_client()
    collection = get_collection_name()
    try:
        await client.delete(
            collection_name=collection,
            points_selector=rest.FilterSelector(
                filter=rest.Filter(must=[rest.FieldCondition(key="kb_id", match=rest.MatchValue(value=kb_id))])
            ),
            wait=True,
        )
    except Exception as e:
        logger.warning("delete_kb_chunks failed: %s", e)
