"""Export companies from Wikidata (CC0) to a CSV that scripts/import_companies.py loads.

    cd backend
    python -m scripts.fetch_wikidata_companies data/wikidata_companies.csv.gz
    python -m scripts.import_companies data/wikidata_companies.csv.gz

Every item Wikidata classes under business (Q4830453), company (Q783794) or enterprise (Q6881511) (they are
separate trees there), or any organization with an industry (Deloitte is a "professional services network"),
that is not dissolved (or is a well-known company dissolved or renamed since 2020) and has an
official website or some Wikipedia coverage: English (or multilingual) name, website domain, Commons logo,
English aliases. Popularity is the number of Wikipedia/Wikimedia pages about it (well-known companies have many),
offset so Wikidata companies rank above the long-tail People Data Labs rows (see scripts/convert_pdl_companies.py).

The query runs on QLever's public Wikidata endpoint (the official query service times out on a query this size).
No key. Re-run any time for a current list; the import upserts on the Wikidata id.
"""
import csv
import gzip
import sys
import time
from typing import Dict, Iterator, List, Optional

import httpx

ENDPOINT = "https://qlever.dev/api/wikidata"
TIMEOUT_S = 600.0
ATTEMPTS = 5
SOURCE = "wikidata"
POPULARITY_BASE = 100_000          # above every People Data Labs row
MAX_ALIASES = 8
LOGO_WIDTH = 64

QUERY = """
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX wikibase: <http://wikiba.se/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT ?item (SAMPLE(?en) AS ?name_en) (SAMPLE(?mul) AS ?name_mul)
       (GROUP_CONCAT(DISTINCT STR(?site); SEPARATOR=" ") AS ?sites)
       (SAMPLE(?logo) AS ?logo_file) (MAX(?links) AS ?sitelinks)
       (GROUP_CONCAT(DISTINCT STR(?alias); SEPARATOR="|") AS ?aliases)
WHERE {
  { VALUES ?root { wd:Q4830453 wd:Q783794 wd:Q6881511 } ?item wdt:P31/wdt:P279* ?root . }
  UNION
  { ?item wdt:P31/wdt:P279* wd:Q43229 . FILTER EXISTS { ?item wdt:P452 ?industry } }
  ?item wikibase:sitelinks ?links .
  OPTIONAL { ?item wdt:P856 ?site }
  FILTER(BOUND(?site) || ?links >= 3)
  OPTIONAL { ?item rdfs:label ?en . FILTER(LANG(?en) = "en") }
  OPTIONAL { ?item rdfs:label ?mul . FILTER(LANG(?mul) = "mul") }
  FILTER(BOUND(?en) || BOUND(?mul))
  OPTIONAL { ?item wdt:P154 ?logo }
  OPTIONAL { ?item skos:altLabel ?alias . FILTER(LANG(?alias) = "en") }
  # Current companies only, except well-known ones dissolved or renamed since 2020 (General Electric became
  # GE Aerospace in 2024 and Wikidata marks it dissolved; people still type "GE").
  OPTIONAL { ?item wdt:P576 ?dissolved }
  FILTER(!BOUND(?dissolved) || (YEAR(?dissolved) >= 2020 && ?links >= 20))
  # Cities and municipalities are organizations with an industry in Wikidata; they are not employers people type.
  FILTER NOT EXISTS { ?item wdt:P31/wdt:P279* ?place . VALUES ?place { wd:Q56061 wd:Q486972 } }
}
GROUP BY ?item
"""

FIELDS = ["source", "source_id", "name", "domain", "logo_url", "popularity", "aliases"]


def _term(value: str) -> str:
    """A TSV result cell -> plain text ('"Google"@en' -> Google, '<http://...Q95>' -> http://...Q95)."""
    v = value.strip()
    if v.startswith("<") and v.endswith(">"):
        return v[1:-1]
    if v.startswith('"'):
        end = v.rfind('"')
        body = v[1:end] if end > 0 else v[1:]
        return body.replace('\\"', '"').replace("\\n", " ").replace("\\\\", "\\")
    return v


def pick_domain(sites: List[str]) -> Optional[str]:
    """The company's main domain: the shortest host among its official websites ('apple.com', not 'apple.com.cn')."""
    hosts = []
    for s in sites:
        s = s.strip()
        if "://" not in s:
            continue
        host = s.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0].lower()
        if host.startswith("www."):
            host = host[4:]
        if "." in host:
            hosts.append(host)
    return min(hosts, key=lambda h: (len(h), h)) if hosts else None


def logo_url(file_uri: str) -> Optional[str]:
    """Commons Special:FilePath URI -> a small PNG/SVG thumbnail URL the apps can show."""
    if not file_uri or "Special:FilePath/" not in file_uri:
        return None
    name = file_uri.split("Special:FilePath/", 1)[1]
    return f"https://commons.wikimedia.org/wiki/Special:FilePath/{name}?width={LOGO_WIDTH}"[:500]


def rows_from_tsv(lines: Iterator[str]) -> Iterator[Dict[str, str]]:
    header: Optional[List[str]] = None
    for line in lines:
        if not line.strip():
            continue
        values = line.rstrip("\n").split("\t")
        if header is None:
            header = [c.lstrip("?") for c in values]
            continue
        if len(values) != len(header):
            continue
        r = dict(zip(header, values))
        qid = _term(r.get("item", "")).rsplit("/", 1)[-1]
        name = _term(r.get("name_en", "")) or _term(r.get("name_mul", ""))
        if not qid.startswith("Q") or not name:
            continue
        try:
            links = int(_term(r.get("sitelinks", "")).split("^^")[0].strip('"') or 0)
        except ValueError:
            links = 0
        sites = [s for s in _term(r.get("sites", "")).split(" ") if s]
        logo = logo_url(_term(r.get("logo_file", ""))) if r.get("logo_file") else None
        aliases = [a.strip() for a in _term(r.get("aliases", "")).split("|")]
        aliases = [a for a in aliases if a and len(a) <= 60 and a.lower() != name.lower()][:MAX_ALIASES]
        yield {
            "source": SOURCE,
            "source_id": qid,
            "name": name[:200],
            "domain": pick_domain(sites) or "",
            "logo_url": logo or "",
            "popularity": str(POPULARITY_BASE + links * 10 + (5 if logo else 0)),
            "aliases": "|".join(aliases),
        }


def main(out_path: str) -> int:
    """Writes the CSV; retries a busy endpoint (429 / 5xx) a few times, waiting as it asks."""
    for attempt in range(1, ATTEMPTS + 1):
        count = 0
        with httpx.Client(timeout=TIMEOUT_S, follow_redirects=True) as client:
            with client.stream("POST", ENDPOINT, data={"query": QUERY},
                               headers={"Accept": "text/tab-separated-values"}) as resp:
                busy = resp.status_code == 429 or resp.status_code >= 500
                if not busy and resp.status_code == 400:
                    resp.read()
                    busy = "budget" in resp.text        # QLever's per-client query-time budget is used up
                if busy and attempt < ATTEMPTS:
                    retry_after = resp.headers.get("retry-after", "")
                    wait = int(retry_after) if retry_after.isdigit() else 60 * attempt
                    print(f"endpoint busy ({resp.status_code}); retrying in {wait}s", flush=True)
                    time.sleep(min(wait, 600))
                    continue
                resp.raise_for_status()
                with gzip.open(out_path, "wt", encoding="utf-8", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=FIELDS)
                    w.writeheader()
                    for row in rows_from_tsv(resp.iter_lines()):
                        w.writerow(row)
                        count += 1
        print(f"wrote {count} companies")
        return count
    raise RuntimeError("unreachable")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    main(sys.argv[1])
