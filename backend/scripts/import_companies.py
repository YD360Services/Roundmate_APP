"""Load or refresh the company directory (companies + company_search_keys) from a CSV file.

    cd backend
    python -m scripts.import_companies path/to/companies.csv[.gz]

Uses DATABASE_URL like the app. Afterwards it regroups Interview Intelligence by the updated names and
aliases ("TCS" contributions join Tata Consultancy Services). Re-runnable: rows are upserted on (source, source_id), so running it again with a
newer file refreshes names, domains, logos and popularity. Prints counts only.

CSV columns (header required): source, source_id, name, domain, logo_url, popularity, aliases
  - aliases: other names separated by '|' ("TCS|Tata Consultancy")
  - popularity: integer, higher = better known (ranks suggestions)
"""
import asyncio
import csv
import gzip
import io
import sys
from typing import Iterator, List

from app.db import database
from app.services.company_directory import CompanyRecord, upsert_companies

BATCH = 2000


def read_records(path: str) -> Iterator[CompanyRecord]:
    raw = gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")
    with raw, io.TextIOWrapper(raw, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            name = (row.get("name") or "").strip()
            source_id = (row.get("source_id") or "").strip()
            if not name or not source_id:
                continue
            try:
                popularity = int(float(row.get("popularity") or 0))
            except ValueError:
                popularity = 0
            yield CompanyRecord(
                source=(row.get("source") or "import").strip()[:20],
                source_id=source_id[:64],
                name=name,
                domain=(row.get("domain") or "").strip() or None,
                logo_url=(row.get("logo_url") or "").strip() or None,
                popularity=popularity,
                aliases=[a.strip() for a in (row.get("aliases") or "").split("|") if a.strip()],
            )


async def run(path: str) -> int:
    total = 0
    batch: List[CompanyRecord] = []
    async with database.SessionLocal() as db:
        for rec in read_records(path):
            batch.append(rec)
            if len(batch) >= BATCH:
                total += await upsert_companies(db, batch)
                batch = []
                print(f"imported {total}", flush=True)
        if batch:
            total += await upsert_companies(db, batch)
        # New names and aliases may join Interview Intelligence contributions to their company ("TCS" -> TCS).
        from app.services.interview_intelligence import regroup_companies
        print(f"interview intelligence: {await regroup_companies(db)}")
    print(f"done: {total} companies")
    return total


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    asyncio.run(run(sys.argv[1]))
