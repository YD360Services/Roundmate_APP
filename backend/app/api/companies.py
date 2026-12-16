"""Company suggestions for the target-company field (web Start Live Session wizard / Edit Session, desktop setup).

- GET /companies/search?q=<typed text>&limit=8   best matches from our own company directory (name, domain, logo)

Public (the desktop setup can show it before a backend session exists) and rate limited. The query is not logged.
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limiter import rate_limit
from app.db.database import get_db
from app.services.company_directory import MAX_LIMIT, search_companies

router = APIRouter()


@router.get("/companies/search",
            dependencies=[Depends(rate_limit(max_requests=240, window_seconds=60, key_prefix="companies"))])
async def company_search(q: str = Query("", max_length=100), limit: int = Query(8, ge=1, le=MAX_LIMIT),
                         db: AsyncSession = Depends(get_db)):
    return {"companies": await search_companies(db, q, limit)}
