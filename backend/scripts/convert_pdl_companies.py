"""Convert the People Data Labs Free Company Dataset to the CSV that scripts/import_companies.py loads.

    cd backend
    python -m scripts.convert_pdl_companies <pdl file> data/pdl_companies.csv.gz \
        [--skip-domains-from data/wikidata_companies.csv.gz] [--min-size 11-50]

The dataset is downloaded by hand from https://www.peopledatalabs.com/company-dataset (free; CC BY 4.0, so the
apps must credit People Data Labs). It comes as CSV, pipe-delimited or JSON (lines); any of them works, plain or
.gz. Fields used: id, name, website, size, linkedin_url.

It adds the long tail of smaller companies Wikidata lacks:
- only rows with a website (the domain is what makes a suggestion useful and dedupes it);
- only companies of at least --min-size employees (default 11-50; "1-10" keeps everyone; the full file is
  ~24M rows, too many for a small Postgres plan);
- rows whose domain Wikidata already has are skipped with --skip-domains-from (Wikidata's row is better known
  and has a logo).
Popularity is the size band (larger first), always below every Wikidata row.
"""
import argparse
import csv
import gzip
import json
import sys
from typing import Dict, Iterator, Optional, Set

from app.services.company_directory import clean_domain

SOURCE = "pdl"
SIZES = ["1-10", "11-50", "51-200", "201-500", "501-1000", "1001-5000", "5001-10000", "10001+"]
FIELDS = ["source", "source_id", "name", "domain", "logo_url", "popularity", "aliases"]

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))


def _open(path: str):
    return gzip.open(path, "rt", encoding="utf-8", newline="") if path.endswith(".gz") \
        else open(path, "r", encoding="utf-8", newline="")


def read_pdl(path: str) -> Iterator[Dict[str, str]]:
    """Rows of the PDL file as dicts with lowercase keys, whatever its format."""
    with _open(path) as fh:
        first = fh.readline()
        fh.seek(0)
        if first.lstrip().startswith(("{", "[")):
            if first.lstrip().startswith("["):
                for obj in json.load(fh):
                    yield {str(k).lower(): ("" if v is None else str(v)) for k, v in obj.items()}
                return
            for line in fh:
                line = line.strip().rstrip(",")
                if line.startswith("{"):
                    obj = json.loads(line)
                    yield {str(k).lower(): ("" if v is None else str(v)) for k, v in obj.items()}
            return
        delimiter = "|" if first.count("|") > first.count(",") else ","
        for row in csv.DictReader(fh, delimiter=delimiter):
            yield {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}


def display_name(name: str) -> str:
    """PDL names are lowercase ("people data labs"): capitalize words, keep names that already have capitals."""
    name = " ".join(name.split())
    if name != name.lower():
        return name
    return " ".join(w[:1].upper() + w[1:] if w.isalpha() or w[:1].isalpha() else w for w in name.split(" "))


def size_rank(size: str) -> int:
    s = (size or "").strip().lower()
    return SIZES.index(s) + 1 if s in SIZES else 0


def load_domains(path: Optional[str]) -> Set[str]:
    if not path:
        return set()
    with _open(path) as fh:
        return {r["domain"] for r in csv.DictReader(fh) if r.get("domain")}


def convert(in_path: str, out_path: str, skip_domains: Set[str], min_size: str) -> Dict[str, int]:
    min_rank = size_rank(min_size) or 1
    stats = {"written": 0, "no_website": 0, "too_small": 0, "in_wikidata": 0, "duplicate": 0}
    seen: Set[str] = set()
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as out:
        w = csv.DictWriter(out, fieldnames=FIELDS)
        w.writeheader()
        for r in read_pdl(in_path):
            name = display_name(r.get("name", ""))
            pid = r.get("id", "").strip()
            domain = clean_domain(r.get("website") or r.get("domain"))
            if not name or not pid or not domain:
                stats["no_website"] += 1
                continue
            rank = size_rank(r.get("size", ""))
            if rank < min_rank:
                stats["too_small"] += 1
                continue
            if domain in skip_domains:
                stats["in_wikidata"] += 1
                continue
            if domain in seen:
                stats["duplicate"] += 1
                continue
            seen.add(domain)
            w.writerow({"source": SOURCE, "source_id": pid[:64], "name": name[:200], "domain": domain,
                        "logo_url": "", "popularity": str(rank * 10 + (1 if r.get("linkedin_url") else 0)),
                        "aliases": ""})
            stats["written"] += 1
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdl_file")
    ap.add_argument("out_csv_gz")
    ap.add_argument("--skip-domains-from", default=None)
    ap.add_argument("--min-size", default="11-50", choices=SIZES)
    a = ap.parse_args()
    print(convert(a.pdl_file, a.out_csv_gz, load_domains(a.skip_domains_from), a.min_size))
