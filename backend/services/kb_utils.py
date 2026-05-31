"""Knowledge-Base helper utilities shared between routers and the chat pipeline.

These functions are intentionally side-effect free so they can be safely called
from public widget / share-link paths without leaking authentication state.
"""
from __future__ import annotations

from typing import List, Optional

from core.db import documents


async def resolve_kb_document_ids(kb_ids: Optional[List[str]]) -> List[str]:
    """Return the list of ready document IDs that belong to the given KBs.

    Supports BOTH legacy single-KB schema (`kb_id` string) AND multi-KB schema
    (`kb_ids` array).  A document is returned if EITHER field intersects with
    the requested set.

    - Empty / None input returns [].
    - Only documents with `status == "ready"` are returned so callers don't
      try to retrieve from chunks that are still ingesting.
    """
    if not kb_ids:
        return []
    kb_list = list(kb_ids)
    cursor = documents.find(
        {
            "status": "ready",
            "$or": [
                {"kb_id": {"$in": kb_list}},
                {"kb_ids": {"$in": kb_list}},
            ],
        },
        {"_id": 0, "id": 1},
    )
    return [d["id"] async for d in cursor]
