"""Hybrid (dense + sparse) retrieval against Qdrant.

When `ENABLE_QDRANT_HYBRID` is on:
  • If `dense_weight` / `sparse_weight` are provided we run two prefetches
    (dense via cosine + sparse via dot-product) and fuse the scores manually
    with the supplied weights (min-max normalised per list).
  • Otherwise we fall back to Qdrant's native `FusionQuery=RRF` fusion.

Falls back to dense-only when sparse vectors are disabled or unavailable.
Returns a list of hit dicts with a stable shape:
   {chunk_id, text, score, doc_id, filename, page, chunk_index, kb_id}
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from core.config import is_enabled
from services import config_service

from .client import get_client
from .collections import get_collection_name
from .ingestion import _embed_dense, _embed_sparse

logger = logging.getLogger("docchat.qdrant.hybrid_search")


def _build_filter(
    owner_id: str,
    doc_ids: Optional[list],
    kb_ids: Optional[list],
    actor_id: Optional[str] = None,
    is_admin: bool = False,
):
    """Build the Qdrant payload filter for the unified collection.

    Semantics (problem-statement §6):
      - ADMIN  → no access filter (sees everything)
      - EDITOR → access filter = (created_by == actor_id) OR
                                 (assigned_editors contains actor_id) OR
                                 (owner_id == actor_id)  [legacy fallback]
    """
    from qdrant_client.http import models as rest
    must: list = []

    if not is_admin:
        actor = actor_id or owner_id
        if actor:
            must.append(
                rest.Filter(should=[
                    rest.FieldCondition(key="created_by", match=rest.MatchValue(value=actor)),
                    rest.FieldCondition(key="assigned_editors", match=rest.MatchValue(value=actor)),
                    rest.FieldCondition(key="owner_id", match=rest.MatchValue(value=actor)),
                ])
            )

    if doc_ids:
        # Match either unified `document_id` or legacy `doc_id`
        must.append(
            rest.Filter(should=[
                rest.FieldCondition(key="document_id", match=rest.MatchAny(any=doc_ids)),
                rest.FieldCondition(key="doc_id", match=rest.MatchAny(any=doc_ids)),
            ])
        )
    if kb_ids:
        # Match either the legacy single `kb_id` payload OR the new multi-KB
        # `kb_ids` array payload — supports docs assigned to multiple KBs
        # without duplicating chunks/vectors.
        must.append(
            rest.Filter(should=[
                rest.FieldCondition(key="kb_id", match=rest.MatchAny(any=kb_ids)),
                rest.FieldCondition(key="kb_ids", match=rest.MatchAny(any=kb_ids)),
            ])
        )
    return rest.Filter(must=must) if must else None


def _hit_to_dict(point) -> dict:
    p = point.payload or {}
    return {
        "chunk_id": p.get("chunk_id") or str(point.id),
        "text": p.get("text", ""),
        "score": float(getattr(point, "score", 0.0)),
        "document_id": p.get("document_id") or p.get("doc_id"),
        "doc_id": p.get("doc_id") or p.get("document_id"),    # back-compat
        "filename": p.get("filename"),
        "page": p.get("page"),
        "chunk_index": p.get("chunk_index"),
        "kb_id": p.get("kb_id"),
        "source": p.get("source") or ("web" if p.get("file_type") == "web" else "document"),
        "tags": p.get("tags", []),
    }


def _debug_log(event: str, **fields):
    """Emit a structured JSON line for retrieval observability."""
    try:
        payload = {"evt": event, **fields}
        logger.info("retrieval %s", json.dumps(payload, default=str))
    except Exception:
        pass


def _minmax_normalize(values: list[float]) -> list[float]:
    if not values:
        return values
    lo = min(values)
    hi = max(values)
    if hi <= lo:
        return [1.0 for _ in values]
    span = hi - lo
    return [(v - lo) / span for v in values]


async def vector_only_search(
    query: str,
    owner_id: str,
    doc_ids: Optional[list] = None,
    kb_ids: Optional[list] = None,
    top_k: int = 5,
    threshold: float = 0.0,
    actor_id: Optional[str] = None,
    is_admin: bool = False,
) -> list[dict]:
    client = await get_client()
    name = get_collection_name()
    qvec = (await _embed_dense([query]))[0]
    flt = _build_filter(owner_id, doc_ids, kb_ids, actor_id=actor_id, is_admin=is_admin)
    res = await client.query_points(
        collection_name=name,
        query=qvec,
        using="dense",
        query_filter=flt,
        limit=top_k,
        score_threshold=threshold or None,
        with_payload=True,
    )
    hits = [_hit_to_dict(p) for p in res.points]
    _debug_log(
        "vector_only_search",
        query=query[:120], top_k=top_k, threshold=threshold,
        doc_ids=doc_ids, kb_ids=kb_ids, actor_id=actor_id, is_admin=is_admin,
        hit_count=len(hits),
    )
    return hits


async def keyword_search(
    query: str,
    owner_id: str,
    doc_ids: Optional[list] = None,
    kb_ids: Optional[list] = None,
    top_k: int = 5,
    actor_id: Optional[str] = None,
    is_admin: bool = False,
) -> list[dict]:
    if not is_enabled("ENABLE_SPARSE_VECTORS"):
        return await vector_only_search(query, owner_id, doc_ids, kb_ids, top_k,
                                        actor_id=actor_id, is_admin=is_admin)
    from qdrant_client.http import models as rest

    client = await get_client()
    name = get_collection_name()
    sparse = await _embed_sparse([query])
    if not sparse:
        return await vector_only_search(query, owner_id, doc_ids, kb_ids, top_k,
                                        actor_id=actor_id, is_admin=is_admin)
    sv = sparse[0]
    flt = _build_filter(owner_id, doc_ids, kb_ids, actor_id=actor_id, is_admin=is_admin)
    res = await client.query_points(
        collection_name=name,
        query=rest.SparseVector(indices=list(sv.indices), values=list(sv.values)),
        using="sparse",
        query_filter=flt,
        limit=top_k,
        with_payload=True,
    )
    hits = [_hit_to_dict(p) for p in res.points]
    _debug_log(
        "keyword_search",
        query=query[:120], top_k=top_k,
        doc_ids=doc_ids, kb_ids=kb_ids, actor_id=actor_id, is_admin=is_admin,
        hit_count=len(hits),
    )
    return hits


async def search(
    query: str,
    owner_id: str,
    doc_ids: Optional[list] = None,
    kb_ids: Optional[list] = None,
    top_k: int = 5,
    dense_weight: Optional[float] = None,
    sparse_weight: Optional[float] = None,
    similarity_threshold: float = 0.0,
    filters: Optional[dict] = None,  # reserved for future payload filters
    actor_id: Optional[str] = None,
    is_admin: bool = False,
) -> list[dict]:
    if not is_enabled("ENABLE_QDRANT_HYBRID") or not is_enabled("ENABLE_SPARSE_VECTORS"):
        return await vector_only_search(query, owner_id, doc_ids, kb_ids, top_k, similarity_threshold,
                                        actor_id=actor_id, is_admin=is_admin)

    from qdrant_client.http import models as rest
    client = await get_client()
    name = get_collection_name()

    dvec = (await _embed_dense([query]))[0]
    sparse = await _embed_sparse([query])
    if not sparse:
        return await vector_only_search(query, owner_id, doc_ids, kb_ids, top_k, similarity_threshold,
                                        actor_id=actor_id, is_admin=is_admin)
    sv = sparse[0]

    flt = _build_filter(owner_id, doc_ids, kb_ids, actor_id=actor_id, is_admin=is_admin)
    prefetch_k = max(top_k * 4, 20)

    # Decide fusion mode:
    #   - manual weighted (when weights are explicitly provided and non-equal)
    #   - native RRF otherwise
    use_weighted = (
        dense_weight is not None and sparse_weight is not None
        and (dense_weight + sparse_weight) > 0
    )

    if use_weighted:
        dw = float(dense_weight)
        sw = float(sparse_weight)
        # Run the two prefetches as standalone queries so we can read each
        # raw score list, then fuse with weighted min-max normalised scores.
        dense_res = await client.query_points(
            collection_name=name, query=dvec, using="dense",
            query_filter=flt, limit=prefetch_k, with_payload=True,
        )
        sparse_res = await client.query_points(
            collection_name=name,
            query=rest.SparseVector(indices=list(sv.indices), values=list(sv.values)),
            using="sparse", query_filter=flt, limit=prefetch_k, with_payload=True,
        )
        dense_hits = [_hit_to_dict(p) for p in dense_res.points]
        sparse_hits = [_hit_to_dict(p) for p in sparse_res.points]
        d_norm = _minmax_normalize([h["score"] for h in dense_hits])
        s_norm = _minmax_normalize([h["score"] for h in sparse_hits])
        merged: dict[str, dict] = {}
        for h, ns in zip(dense_hits, d_norm):
            cid = h["chunk_id"]
            h2 = dict(h)
            h2["score"] = dw * ns
            h2["dense_score"] = h["score"]
            h2["sparse_score"] = 0.0
            merged[cid] = h2
        for h, ns in zip(sparse_hits, s_norm):
            cid = h["chunk_id"]
            if cid in merged:
                merged[cid]["score"] += sw * ns
                merged[cid]["sparse_score"] = h["score"]
            else:
                h2 = dict(h)
                h2["score"] = sw * ns
                h2["dense_score"] = 0.0
                h2["sparse_score"] = h["score"]
                merged[cid] = h2
        hits = sorted(merged.values(), key=lambda x: x["score"], reverse=True)[:top_k]
        if similarity_threshold and similarity_threshold > 0:
            hits = [h for h in hits if h["score"] >= similarity_threshold]
        _debug_log(
            "hybrid_search_weighted",
            query=query[:120], top_k=top_k,
            dense_weight=dw, sparse_weight=sw,
            dense_hit_count=len(dense_hits), sparse_hit_count=len(sparse_hits),
            fused_hit_count=len(hits),
            doc_ids=doc_ids, kb_ids=kb_ids,
            actor_id=actor_id, is_admin=is_admin,
            threshold=similarity_threshold,
        )
        return hits

    # ── Native RRF fusion path (no explicit weights) ─────────────────────────
    res = await client.query_points(
        collection_name=name,
        prefetch=[
            rest.Prefetch(query=dvec, using="dense", filter=flt, limit=prefetch_k),
            rest.Prefetch(
                query=rest.SparseVector(indices=list(sv.indices), values=list(sv.values)),
                using="sparse", filter=flt, limit=prefetch_k,
            ),
        ],
        query=rest.FusionQuery(fusion=rest.Fusion.RRF),
        limit=top_k,
        with_payload=True,
    )
    hits = [_hit_to_dict(p) for p in res.points]
    if similarity_threshold and similarity_threshold > 0:
        hits = [h for h in hits if h["score"] >= similarity_threshold]
    _debug_log(
        "hybrid_search_rrf",
        query=query[:120], top_k=top_k,
        doc_ids=doc_ids, kb_ids=kb_ids,
        actor_id=actor_id, is_admin=is_admin,
        hit_count=len(hits), threshold=similarity_threshold,
    )
    return hits


# ── Payload sync helper ─────────────────────────────────────────────────────
async def update_chunks_payload(
    doc_ids: list[str], set_fields: dict
) -> int:
    """Update payload fields on all Qdrant chunks for the given doc_ids.

    Used when a document's KB linkage or editor assignment changes after
    ingestion — keeps the Qdrant payload in lock-step with MongoDB so
    KB / access filters continue to match.

    Returns the number of doc_ids targeted (Qdrant API does not surface
    matched-point counts uniformly across versions).
    """
    if not doc_ids or not set_fields:
        return 0
    from qdrant_client.http import models as rest
    client = await get_client()
    collection = get_collection_name()
    selector = rest.Filter(should=[
        rest.FieldCondition(key="document_id", match=rest.MatchAny(any=list(doc_ids))),
        rest.FieldCondition(key="doc_id", match=rest.MatchAny(any=list(doc_ids))),
    ])
    try:
        await client.set_payload(
            collection_name=collection,
            payload=set_fields,
            points=rest.FilterSelector(filter=selector),
            wait=True,
        )
        _debug_log("payload_update", doc_count=len(doc_ids), fields=list(set_fields.keys()))
        return len(doc_ids)
    except Exception as e:
        logger.warning("update_chunks_payload failed: %s", e)
        return 0
