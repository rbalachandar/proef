"""Shared helpers for the v1 routers."""
from __future__ import annotations

from fastapi import HTTPException, Request, UploadFile

from proef.analysis_store import MAX_UPLOAD_BYTES


def who(request: Request) -> str:
    """The acting person: the authenticated token's owner, never a body field
    (the guard middleware sets request.state.user)."""
    return getattr(request.state, "user", None) or "local-user"


def read_upload(file: UploadFile, limit: int | None = None) -> bytes:
    """The upload's bytes, refusing more than `limit` WITHOUT reading the rest into memory.

    Synchronous on purpose: route handlers that call it are plain `def`, which FastAPI runs in a threadpool, so
    parsing and storing a file never blocks the event loop that serves every other request."""
    limit = MAX_UPLOAD_BYTES if limit is None else limit
    data = file.file.read(limit + 1)
    if len(data) > limit:
        from proef.api.v1 import schemas as S
        raise HTTPException(413, S.Problem(
            type="upload-too-large", title="File too large",
            detail=f"limit is {limit // (1024 * 1024)} MB").model_dump())
    return data
