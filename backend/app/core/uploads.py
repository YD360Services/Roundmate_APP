"""Bounded reads for uploaded files.

`await file.read()` with no limit loads the whole upload into memory, so one large request can exhaust the
service. Uploads are read in chunks up to settings.MAX_UPLOAD_BYTES and refused with 413 past that.
"""
from fastapi import HTTPException, UploadFile, status

from app.core.config import settings

_CHUNK = 1024 * 1024


async def read_upload_limited(file: UploadFile, max_bytes: int = 0) -> bytes:
    limit = int(max_bytes or settings.MAX_UPLOAD_BYTES)
    size = getattr(file, "size", None)
    if size is not None and size > limit:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail=f"File is too large. The limit is {limit // (1024 * 1024)} MB.")
    buf = bytearray()
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                detail=f"File is too large. The limit is {limit // (1024 * 1024)} MB.")
    return bytes(buf)
