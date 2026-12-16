"""Company directory: target-company suggestions served from our own database.

Search is a prefix match on normalized keys (lowercase, accents and punctuation removed, so "L&T" is found by
"l&t", "lt" or "l t"; "J.P. Morgan" by "jp morgan" or "jpmorgan"). Ranking is by popularity (how well known the
company is), with a bonus for an exact name/alias match and a penalty for a match at a later word only
("consultancy" finds Tata Consultancy Services); see EXACT_BONUS.

Rows come from scripts/import_companies.py (upsert by source + source id, so it is re-run to refresh).
"""
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Company, CompanySearchKey

MAX_KEY_LEN = 200
MAX_WORD_KEYS = 6            # later-word keys per name ("consultancy services", "services", ...)
MIN_WORD_KEY_LEN = 3         # don't index later words shorter than this ("of", "&", "co")
MAX_LIMIT = 20
# Ranking score = popularity + match bonus. Wikidata popularity is 100000 + 10 per Wikipedia/Wikimedia page, so
# an exact name match counts like 100 extra pages (CRED for "cred" beats Credit Suisse) without letting an obscure
# exact match beat a famous prefix match (Google for "goo", not a company called GOO); a match on a later word
# counts like 200 fewer pages.
EXACT_BONUS = 1000
ALIAS_EXACT_BONUS = 300      # aliases are often ambiguous acronyms ("HCL" is also a library's alias)
WORD_PENALTY = 2000
# Later words that would match half the directory and help nobody find a company.
_GENERIC_WORDS = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "corp", "corporation", "company", "co",
    "group", "holdings", "holding", "the", "and", "gmbh", "ag", "sa", "nv", "bv", "pvt", "private", "pte",
    "srl", "spa", "kk", "oy", "ab", "as", "sas", "sarl",
}

# Legal-form words dropped from the end of a name for an extra key, so "netflix" is an exact match for
# "Netflix, Inc." and "infosys" for "Infosys Limited".
_LEGAL_SUFFIXES = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "corp", "corporation", "co", "company",
    "gmbh", "ag", "sa", "nv", "bv", "pvt", "private", "pte", "srl", "spa", "kk", "oy", "ab", "as", "sas", "sarl",
}

_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def normalize(text: str) -> str:
    """Lowercase ASCII words separated by single spaces; '&' and other punctuation join their neighbours
    ("L&T" -> "lt", "J.P. Morgan" -> "jp morgan", "Nestlé" -> "nestle")."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    # Punctuation inside a word joins it ("l&t", "j.p.", "e-bay"); whitespace separates words.
    words = [_NON_ALNUM.sub("", w) for w in t.split()]
    return " ".join(w for w in words if w)[:MAX_KEY_LEN]


def domain_label(domain: Optional[str]) -> str:
    """First label of a domain, the brand people type ("hcltech" for hcltech.com, "zeptonow" for zeptonow.com)."""
    if not domain:
        return ""
    d = domain.lower().strip()
    d = re.sub(r"^[a-z]+://", "", d).split("/")[0]
    if d.startswith("www."):
        d = d[4:]
    return normalize(d.split(".")[0])


def clean_domain(domain: Optional[str]) -> Optional[str]:
    if not domain:
        return None
    d = domain.lower().strip()
    d = re.sub(r"^[a-z]+://", "", d).split("/")[0].split("?")[0].split(":")[0]
    if d.startswith("www."):
        d = d[4:]
    return d[:255] if "." in d else None


def build_keys(name: str, aliases: Iterable[str] = (), domain: Optional[str] = None) -> List[Tuple[str, str]]:
    """(key, kind) pairs a company is found by. kind: name | alias | word."""
    keys: Dict[str, str] = {}

    def add(key: str, kind: str) -> None:
        key = key[:MAX_KEY_LEN].strip()
        if key and key not in keys:
            keys[key] = kind

    n = normalize(name)
    add(n, "name")
    add(n.replace(" ", ""), "name")
    core = n.split(" ")
    while len(core) > 1 and core[-1] in _LEGAL_SUFFIXES:
        core.pop()
    add(" ".join(core), "name")
    for alias in aliases:
        a = normalize(alias)
        add(a, "alias")
        add(a.replace(" ", ""), "alias")
    label = domain_label(domain)
    if len(label) >= MIN_WORD_KEY_LEN:
        add(label, "alias")
    words = n.split(" ")
    added = 0
    for i in range(1, len(words)):
        if added >= MAX_WORD_KEYS:
            break
        if len(words[i]) < MIN_WORD_KEY_LEN or words[i] in _GENERIC_WORDS:
            continue
        add(" ".join(words[i:]), "word")
        added += 1
    return list(keys.items())


@dataclass
class CompanyRecord:
    source: str
    source_id: str
    name: str
    domain: Optional[str] = None
    logo_url: Optional[str] = None
    popularity: int = 0
    aliases: List[str] = field(default_factory=list)


async def upsert_companies(db: AsyncSession, records: Sequence[CompanyRecord]) -> int:
    """Insert or update a batch (matched on source + source id) and rebuild their search keys. Commits."""
    if not records:
        return 0
    by_src: Dict[Tuple[str, str], CompanyRecord] = {}
    for r in records:
        name = (r.name or "").strip()[:200]
        if not name or not normalize(name):
            continue
        by_src[(r.source, r.source_id)] = r
    if not by_src:
        return 0
    sources = {s for s, _ in by_src}
    existing: Dict[Tuple[str, str], Company] = {}
    for src in sources:
        ids = [sid for s, sid in by_src if s == src]
        rows = (await db.execute(select(Company).where(Company.source == src, Company.source_id.in_(ids)))).scalars()
        existing.update({(c.source, c.source_id): c for c in rows})

    companies: List[Tuple[Company, CompanyRecord]] = []
    for key, r in by_src.items():
        c = existing.get(key)
        if c is None:
            c = Company(source=r.source, source_id=r.source_id)
            db.add(c)
        c.name = r.name.strip()[:200]
        c.domain = clean_domain(r.domain)
        c.logo_url = (r.logo_url or None) and r.logo_url[:500]
        c.popularity = int(r.popularity or 0)
        companies.append((c, r))
    await db.flush()

    company_ids = [c.id for c, _ in companies]
    await db.execute(delete(CompanySearchKey).where(CompanySearchKey.company_id.in_(company_ids)))
    db.add_all([CompanySearchKey(company_id=c.id, key=k, kind=kind)
                for c, r in companies for k, kind in build_keys(c.name, r.aliases, c.domain)])
    await db.commit()
    _cache.clear()
    return len(companies)


# ── companies users type that the directory doesn't have ─────────────────────────────────────────────────────

USER_SOURCE = "user"
USER_MAX_POPULARITY = 9      # user-added rows rank below every imported row (PDL starts at 10)
_PLACEHOLDERS = {"", "target company", "target tech", "company", "test", "na", "n a", "none", "unknown", "tbd",
                 "practice", "mock", "mock interview", "practice session"}
_LOOKS_PRIVATE = re.compile(r"@|https?://|\d{6,}")       # emails, links, phone/ID numbers: never stored


def user_company_name(raw: Optional[str]) -> Optional[str]:
    """The typed company name cleaned for the directory, or None if it isn't one we should store."""
    if not raw:
        return None
    name = " ".join(raw.split())[:100]
    n = normalize(name)
    if len(n.replace(" ", "")) < 2 or n in _PLACEHOLDERS or _LOOKS_PRIVATE.search(name):
        return None
    return name


async def record_user_company(db: AsyncSession, raw_name: Optional[str]) -> bool:
    """A company a user entered for a session: added to the directory when no company has that name or alias, so
    the next user is offered it. Entering a user-added company again raises it a little (capped below imported
    companies). Returns True when it added a company. Commits. The name is never logged."""
    name = user_company_name(raw_name)
    if not name:
        return False
    n = normalize(name)
    keys = {n, n.replace(" ", "")}
    hit = (await db.execute(
        select(Company).join(CompanySearchKey, CompanySearchKey.company_id == Company.id)
        .where(CompanySearchKey.key.in_(keys), CompanySearchKey.kind != "word")
        .order_by(Company.popularity.desc()).limit(1)
    )).scalars().first()
    if hit is not None:
        if hit.source == USER_SOURCE and hit.popularity < USER_MAX_POPULARITY:
            hit.popularity += 1
            await db.commit()
        return False
    added = await upsert_companies(db, [CompanyRecord(USER_SOURCE, n.replace(" ", "")[:64], name, popularity=1)])
    return added > 0


# Short queries ("a", "go") match many keys; their answers are cached briefly per instance.
_CACHE_TTL_S = 600.0
_CACHE_MAX = 2000
_cache: Dict[Tuple[str, int], Tuple[float, List[dict]]] = {}


def _row(c: Company) -> dict:
    return {"name": c.name, "domain": c.domain, "logo": c.logo_url}


async def search_companies(db: AsyncSession, query: str, limit: int = 8) -> List[dict]:
    """Best matches for what the user typed; an empty query returns the best-known companies."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    q = normalize(query)
    cache_key = (q, limit)
    if len(q) <= 3:
        hit = _cache.get(cache_key)
        if hit and time.monotonic() - hit[0] < _CACHE_TTL_S:
            return hit[1]

    if not q:
        rows = (await db.execute(select(Company).order_by(Company.popularity.desc(), Company.name).limit(limit))).scalars().all()
        result: List[dict] = [_row(c) for c in rows]
    else:
        # q is [0-9a-z ] only (normalize), so it has no LIKE wildcards to escape. "jp morgan" also matches the
        # space-free keys ("jpmorganchase").
        prefixes = [q] if " " not in q else [q, q.replace(" ", "")]
        conds = []
        for p in prefixes:
            if db.bind is not None and db.bind.dialect.name == "sqlite":
                # SQLite's LIKE is case-insensitive and can't use the index; a range on the key can.
                conds.append(and_(CompanySearchKey.key >= p, CompanySearchKey.key < p + "{"))
            else:
                conds.append(CompanySearchKey.key.like(p + "%"))   # varchar_pattern_ops index (Postgres)
        bonus = func.max(case(
            (and_(CompanySearchKey.key.in_(prefixes), CompanySearchKey.kind == "name"), EXACT_BONUS),
            (and_(CompanySearchKey.key.in_(prefixes), CompanySearchKey.kind == "alias"), ALIAS_EXACT_BONUS),
            (CompanySearchKey.kind == "word", -WORD_PENALTY),
            else_=0,
        ))
        matches = (
            select(CompanySearchKey.company_id.label("cid"), bonus.label("bonus"))
            .where(or_(*conds))
            .group_by(CompanySearchKey.company_id)
            .subquery()
        )
        score = Company.popularity + matches.c.bonus
        rows = (await db.execute(
            select(Company).join(matches, matches.c.cid == Company.id)
            .order_by(score.desc(), func.length(Company.name), Company.name)
            .limit(limit * 3)
        )).scalars().all()
        # One row per company: the same name, or the same website (a company listed by both sources, or its
        # country branches), shows once, the best-ranked row.
        seen: set = set()
        result = []
        for c in rows:
            idents = {"n:" + normalize(c.name)} | ({"d:" + c.domain} if c.domain else set())
            if idents & seen:
                continue
            seen |= idents
            result.append(_row(c))
            if len(result) >= limit:
                break

    if len(q) <= 3:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[cache_key] = (time.monotonic(), result)
    return result
