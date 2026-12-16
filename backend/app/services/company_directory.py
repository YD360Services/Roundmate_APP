"""Company directory: target-company suggestions served from our own database.

Search is a prefix match on normalized keys (lowercase, accents and punctuation removed, so "L&T" is found by
"l&t", "lt" or "l t"; "J.P. Morgan" by "jp morgan" or "jpmorgan"). Ranking is by popularity (how well known the
company is), with a bonus for an exact name/alias match and a penalty for a match at a later word only
("consultancy" finds Tata Consultancy Services); see EXACT_BONUS.

Rows come from scripts/import_companies.py (upsert by source + source id, so it is re-run to refresh).
"""
import logging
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
logger = logging.getLogger("roundmate.companies")

MAX_LIMIT = 20
# Ranking score = popularity + match bonus. Wikidata popularity is 100000 + 10 per Wikipedia/Wikimedia page, so
# an exact name match counts like 100 extra pages (CRED for "cred" beats Credit Suisse) without letting an obscure
# exact match beat a famous prefix match (Google for "goo", not a company called GOO); a match on a later word
# counts like 200 fewer pages.
EXACT_BONUS = 1000
ALIAS_EXACT_BONUS = 300      # aliases are often ambiguous acronyms ("HCL" is also a library's alias)
WORD_PENALTY = 2000
# Resolving a typed name or abbreviation to one directory company (canonical_company_name), same units as above.
CANON_NAME_BONUS = 300       # like 30 more Wikipedia pages
CANON_FIT_BONUS = 200        # the abbreviation is the company's initials or the start of its name
MAX_AMP_LETTERS = 3         # short '&' forms only ("M&M", "B&Q"); longer ones are not abbreviations people type
CANON_AMP_BONUS = 1000       # "P&G" typed with its '&' matches "Procter & Gamble" exactly (not "Project Gutenberg")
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
    ("L&T" -> "lt", "J.P. Morgan" -> "jp morgan", "Nestlé" -> "nestle"); a standalone '&' or a middle "and" is
    dropped ("Procter and Gamble" and "Procter & Gamble" -> "procter gamble")."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    # Punctuation inside a word joins it ("l&t", "j.p.", "e-bay"); whitespace separates words.
    words = [w for w in (_NON_ALNUM.sub("", w) for w in t.split()) if w]
    # "Procter and Gamble" = "Procter & Gamble" (the '&' is dropped above): a middle "and" goes too.
    words = [w for i, w in enumerate(words) if not (w == "and" and 0 < i < len(words) - 1)]
    return " ".join(words)[:MAX_KEY_LEN]


def company_core(name: Optional[str]) -> str:
    """The company's name without trailing legal-form words, normalized: "Infosys Limited", "INFOSYS LTD." and
    "Infosys" all give "infosys". Idempotent. Used for search keys and to group Interview Intelligence by company."""
    words = normalize(name or "").split(" ")
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return " ".join(w for w in words if w)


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
    add(company_core(name), "name")
    for alias in aliases:
        a = normalize(alias)
        add(a, "alias")
        add(a.replace(" ", ""), "alias")
    label = domain_label(domain)
    if len(label) >= MIN_WORD_KEY_LEN:
        add(label, "alias")
    amp = _ampersand_form(name)                   # "Mahindra & Mahindra" -> "M&M" (key "mm"), even without such an alias
    short = amp.replace("&", "")
    if 2 <= len(short) <= MAX_AMP_LETTERS:
        add(short, "alias")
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


def _alias_fits(alias_key: str, company_name: str) -> bool:
    """An abbreviation really stands for this company: its initials ("lt" for Larsen & Toubro, "tcs" for Tata
    Consultancy Services) or the start of its name ("hcl" for HCL Enterprise). Wikidata shares aliases between
    unrelated entries ("L&T" is also on Lithuanian National Radio and Television)."""
    a = alias_key.replace(" ", "")
    words = [w for w in normalize(company_name).split(" ") if w and w not in ("and", "of", "the")]
    initials = "".join(w[0] for w in words)
    compact = "".join(words)
    return bool(a) and (initials == a or initials.startswith(a) or compact.startswith(a))


def _ampersand_form(text: str) -> str:
    """'Procter & Gamble' -> 'p&g', 'Larsen and Toubro' -> 'l&t'; an abbreviation as typed ('P&G', 'p & g') ->
    'p&g'. Empty when there is no '&'. Tells P&G (Procter & Gamble) from PG (Project Gutenberg)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    words = re.findall(r"&|[0-9a-z]+", t.replace(".", ""))
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:              # "Mahindra & Mahindra Ltd" -> m&m
        words.pop()
    if "&" not in words and "and" not in words[1:-1]:
        return ""
    if len(words) > 1 and all(len(w) == 1 for w in words):          # typed abbreviation: p & g
        return "".join(words)
    return "".join("&" if w in ("&", "and") else w[0] for w in words if w not in ("of", "the"))


async def canonical_company_name(db: AsyncSession, raw_name: Optional[str]) -> Optional[str]:
    """The directory's name for what was typed, matching its full name or an alias: "TCS" -> "Tata Consultancy
    Services", "L&T" -> "Larsen & Toubro", "Infosys Limited" -> "Infosys limited". Score: how well known the company
    is, plus a bonus for a full-name match and for an alias that fits the company's name (initials or name start),
    so "PwC" stays PricewaterhouseCoopers rather than a smaller "Pratt & Whitney Canada". Abbreviations are
    ambiguous, so a rare one can still resolve to another company; it does so the same way when patterns are saved
    and looked up, so they still meet. None when the directory has no such name or alias."""
    n = normalize(raw_name or "")
    if not n:
        return None
    keys = {n, n.replace(" ", ""), company_core(raw_name)}
    rows = (await db.execute(
        select(Company.name, Company.popularity, CompanySearchKey.kind, CompanySearchKey.key)
        .join(CompanySearchKey, CompanySearchKey.company_id == Company.id)
        .where(CompanySearchKey.key.in_(keys), CompanySearchKey.kind.in_(("name", "alias")))
        .order_by(Company.popularity.desc(), Company.id).limit(50)
    )).all()
    if not rows:
        return None
    typed_amp = _ampersand_form(raw_name or "")
    best = max(rows, key=lambda r: (r.popularity + (CANON_NAME_BONUS if r.kind == "name" else 0)
                                    + (CANON_FIT_BONUS if r.kind == "alias" and _alias_fits(r.key, r.name) else 0)
                                    + (CANON_AMP_BONUS if typed_amp and _ampersand_form(r.name) == typed_amp else 0)))
    return best.name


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


async def remember_user_company(raw_name: Optional[str]) -> None:
    """record_user_company for a request that already saved its own data (live session create/edit, mock interview
    start): runs on its own DB session and never raises. Logs the error type only, never the name."""
    from app.db import database
    try:
        async with database.SessionLocal() as db:
            await record_user_company(db, raw_name)
    except Exception as exc:
        logger.warning("[Companies] could not record a typed company (%s)", type(exc).__name__)


# Short queries ("a", "go") match many keys; their answers are cached briefly per instance.
_CACHE_TTL_S = 600.0
_CACHE_MAX = 2000
_cache: Dict[Tuple[str, int, str], Tuple[float, List[dict]]] = {}


def _row(c: Company) -> dict:
    return {"name": c.name, "domain": c.domain, "logo": c.logo_url}


async def search_companies(db: AsyncSession, query: str, limit: int = 8) -> List[dict]:
    """Best matches for what the user typed; an empty query returns the best-known companies."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    q = normalize(query)
    typed_amp = _ampersand_form(query)            # "p&g" and "pg" normalize alike; '&' says Procter & Gamble
    cache_key = (q, limit, typed_amp)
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
        if typed_amp:                             # stable: '&' matches first, the rest keep their order
            rows = sorted(rows, key=lambda c: _ampersand_form(c.name) != typed_amp)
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
