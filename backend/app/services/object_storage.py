"""
S3-compatible object storage (LLD #52): Cloudflare R2, AWS S3 or any S3 API.

Render disks are ephemeral, so original uploads are only kept when a bucket is configured
(`S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, optional `S3_ENDPOINT_URL`/`S3_REGION`).
Without one, production keeps just the extracted text in Postgres (as before) and says so: nothing
is written to local disk or held in process memory pretending to be durable. Local dev and tests
get an in-memory store.

Requests are signed with AWS Signature V4 over httpx (already a dependency), so no SDK is needed.
Object keys are tenant-scoped and hold ids only: `tenants/{user_id}/{kind}/{document_id}/original`.
Credentials and object contents are never logged.
"""
import datetime as _dt
import hashlib
import hmac
import logging
import urllib.parse
from typing import Any, Dict, Optional

from app.core.config import settings

logger = logging.getLogger("roundmate.object_storage")


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method: str, url: str, body: bytes, region: str, access_key: str, secret_key: str,
                  extra_headers: Optional[Dict[str, str]] = None, now: Optional[_dt.datetime] = None) -> Dict[str, str]:
    """AWS Signature Version 4 headers for one S3 request (service "s3")."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    parsed = urllib.parse.urlsplit(url)
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"host": parsed.netloc, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    for k, v in (extra_headers or {}).items():
        headers[k.lower()] = v
    signed = sorted(headers)
    canonical_headers = "".join(f"{h}:{headers[h].strip()}\n" for h in signed)
    signed_headers = ";".join(signed)
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in sorted(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    )
    canonical_request = "\n".join([method, parsed.path or "/", canonical_query, canonical_headers,
                                   signed_headers, payload_hash])
    scope = f"{datestamp}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()])
    signing_key = _sign(("AWS4" + secret_key).encode("utf-8"), datestamp)
    signing_key = _sign(_sign(_sign(signing_key, region), "s3"), "aws4_request")
    signature = hmac.new(signing_key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                                f"SignedHeaders={signed_headers}, Signature={signature}")
    headers.pop("host")  # httpx sets it
    return headers


def object_key_for(user_id: Any, kind: str, document_id: Any) -> str:
    return f"tenants/{user_id}/{kind}/{document_id}/original"


class ObjectStorageClient:
    def __init__(self) -> None:
        self._memory_store: Dict[str, bytes] = {}
        self._transport: Any = None   # tests inject an httpx.MockTransport

    # configuration is read per call so a settings change (or a test) takes effect immediately
    @property
    def bucket(self) -> str:
        return settings.S3_BUCKET

    @property
    def enabled(self) -> bool:
        return bool(settings.S3_BUCKET and settings.S3_ACCESS_KEY_ID and settings.S3_SECRET_ACCESS_KEY
                    and self._endpoint_allowed())

    @staticmethod
    def _endpoint_allowed() -> bool:
        """Resumes never travel unencrypted: production and staging accept only an https endpoint.
        (At rest, R2 and S3 encrypt every object themselves, so no header is needed for that.)"""
        endpoint = (settings.S3_ENDPOINT_URL or "").strip().lower()
        return (not endpoint or endpoint.startswith("https://")
                or (settings.ENVIRONMENT or "local").lower() not in ("production", "staging"))

    @property
    def memory_fallback(self) -> bool:
        return not self.enabled and settings.ENVIRONMENT not in ("production", "staging")

    @property
    def backend(self) -> str:
        return "s3" if self.enabled else ("memory" if self.memory_fallback else "none")

    def _url(self, object_key: str) -> str:
        base = (settings.S3_ENDPOINT_URL or f"https://s3.{settings.S3_REGION}.amazonaws.com").rstrip("/")
        return f"{base}/{self.bucket}/{urllib.parse.quote(object_key, safe='/-_.~')}"

    async def _request(self, method: str, object_key: str, body: bytes = b"",
                       content_type: Optional[str] = None):
        import httpx
        url = self._url(object_key)
        extra = {"content-type": content_type} if content_type else None
        headers = sigv4_headers(method, url, body, settings.S3_REGION or "auto", settings.S3_ACCESS_KEY_ID,
                                settings.S3_SECRET_ACCESS_KEY, extra)
        async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
            return await client.request(method, url, content=body, headers=headers)

    @staticmethod
    def compute_checksum(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    async def upload_bytes(self, object_key: str, data: bytes, content_type: str = "application/octet-stream") -> Dict[str, str]:
        checksum = self.compute_checksum(data)
        if self.enabled:
            res = await self._request("PUT", object_key, data, content_type)
            if res.status_code >= 300:
                raise RuntimeError(f"object storage PUT failed with HTTP {res.status_code}")
            return {"storage_key": object_key, "checksum": checksum, "backend": "s3"}
        if self.memory_fallback:
            self._memory_store[object_key] = data
            return {"storage_key": object_key, "checksum": checksum, "backend": "memory"}
        return {"storage_key": "", "checksum": checksum, "backend": "none"}

    async def download_bytes(self, object_key: str) -> Optional[bytes]:
        if self.enabled:
            res = await self._request("GET", object_key)
            if res.status_code == 404:
                return None
            if res.status_code >= 300:
                raise RuntimeError(f"object storage GET failed with HTTP {res.status_code}")
            return res.content
        return self._memory_store.get(object_key)

    async def delete_object(self, object_key: str) -> bool:
        if not object_key:
            return False
        if self.enabled:
            res = await self._request("DELETE", object_key)
            if res.status_code not in (200, 204, 404):
                raise RuntimeError(f"object storage DELETE failed with HTTP {res.status_code}")
            return True
        return self._memory_store.pop(object_key, None) is not None


object_storage = ObjectStorageClient()


async def store_original_upload(db, user_id: Any, kind: str, document_id: Any, data: bytes,
                                content_type: Optional[str]) -> Optional[str]:
    """Keep the uploaded original (LLD #52) and record where it lives in `source_provenance`.
    Returns the object key, or None when no durable store is configured or the write failed; the
    upload itself still succeeds because the extracted text is already in Postgres."""
    from app.core.telemetry import metrics_registry
    if object_storage.backend == "none" or not data:
        return None
    key = object_key_for(user_id, kind, document_id)
    try:
        res = await object_storage.upload_bytes(key, data, content_type or "application/octet-stream")
    except Exception as e:
        metrics_registry.incr("storage.object_put_failed")
        logger.warning(f"[ObjectStorage] upload of {kind} original failed ({type(e).__name__}); text kept in DB")
        return None
    metrics_registry.incr("storage.object_put")
    from app.db.models import SourceProvenance
    db.add(SourceProvenance(tenant_id=str(user_id), user_id=str(user_id), document_id=str(document_id),
                            access_scope="private", checksum=res["checksum"], storage_key=key))
    await db.commit()
    return key


async def load_original(db, document_id: Any, user_id: Any) -> Optional[bytes]:
    """The stored original of one of `user_id`'s documents (LLD #34), or None when there is none, the
    store can't be read, or the bytes don't match the checksum recorded at upload (counted as
    storage.checksum_mismatch). Callers fall back to the text kept in Postgres."""
    from sqlalchemy import select
    from app.core.telemetry import metrics_registry
    from app.db.models import SourceProvenance
    row = (await db.execute(
        select(SourceProvenance)
        .where(SourceProvenance.document_id == str(document_id), SourceProvenance.user_id == str(user_id))
        .order_by(SourceProvenance.created_at.desc()).limit(1)
    )).scalars().first()
    if row is None or not row.storage_key:
        return None
    try:
        data = await object_storage.download_bytes(row.storage_key)
    except Exception as e:
        metrics_registry.incr("storage.object_get_failed")
        logger.warning(f"[ObjectStorage] reading an original failed ({type(e).__name__}); using DB text")
        return None
    if data is None:
        return None
    if row.checksum and ObjectStorageClient.compute_checksum(data) != row.checksum:
        metrics_registry.incr("storage.checksum_mismatch")
        logger.warning("[ObjectStorage] stored original failed its checksum; using DB text")
        return None
    return data


async def delete_document_objects(db, document_id: Any) -> int:
    """Delete the stored originals and provenance rows of one document. Returns objects deleted."""
    from sqlalchemy import delete, select
    from app.db.models import SourceProvenance
    rows = (await db.execute(select(SourceProvenance).where(SourceProvenance.document_id == str(document_id)))).scalars().all()
    deleted = await _delete_keys([r.storage_key for r in rows])
    await db.execute(delete(SourceProvenance).where(SourceProvenance.document_id == str(document_id)))
    return deleted


async def delete_tenant_objects(db, tenant_id: Any) -> int:
    from sqlalchemy import select
    from app.db.models import SourceProvenance
    rows = (await db.execute(select(SourceProvenance.storage_key).where(SourceProvenance.tenant_id == str(tenant_id)))).all()
    return await _delete_keys([r[0] for r in rows])


async def _delete_keys(keys) -> int:
    n = 0
    for key in keys:
        if not key:
            continue
        try:
            if await object_storage.delete_object(key):
                n += 1
        except Exception as e:
            # Surface it: a failed object delete means the deletion request is not complete.
            raise RuntimeError(f"object delete failed ({type(e).__name__})") from e
    return n
