"""Allowlisted public-source fetcher (R6). Not a crawler: it fetches one admin-approved URL at a time.

Rules (CLAUDE.md §8: permitted public sources only; never bypass logins, paywalls, CAPTCHAs or robots rules):
- https only; the host must be on PUBLIC_SOURCE_ALLOWLIST (exact host or a subdomain of an entry). Empty = disabled.
- Redirects are followed by hand (at most 3), and every hop must pass the same checks.
- The host must not resolve to a private, loopback or link-local address (no SSRF into Render's network).
- robots.txt is honoured for our user agent; if robots.txt can't be read (other than 404), nothing is fetched.
- One request per host per PUBLIC_FETCH_MIN_INTERVAL_S; size cap; text/html or text/plain only; no cookies or auth.
- A page that asks for a login, a subscription or a CAPTCHA is refused, not worked around.
Cleaning uses Python's built-in HTML parser (no BeautifulSoup/lxml dependency): drops script, style, nav, header,
footer, aside, form and similar; keeps headings as Markdown so the structured chunker sees the sections.
"""
import asyncio
import ipaddress
import socket
import time
import urllib.robotparser
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from app.schemas.ingestion import PublicPage

USER_AGENT = "RoundMateBot/1.0 (+allowlisted public sources only)"
MAX_BYTES = 2_000_000
MAX_REDIRECTS = 3
TIMEOUT_S = 10.0


class FetchRefused(Exception):
    """The URL is not allowed, or the page must not be used. `reason` is a short code, safe to log."""
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def allowlist() -> List[str]:
    from app.core.config import settings
    raw = getattr(settings, "PUBLIC_SOURCE_ALLOWLIST", "") or ""
    return [h.strip().lower().lstrip(".") for h in raw.split(",") if h.strip()]


def host_allowed(host: str, allowed: List[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allowed)


def check_url(url: str, allowed: List[str]) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise FetchRefused("not_https")
    if parts.username or parts.password:
        raise FetchRefused("credentials_in_url")
    if parts.port not in (None, 443):
        raise FetchRefused("port_not_allowed")
    host = parts.hostname or ""
    if not allowed:
        raise FetchRefused("allowlist_empty")
    if not host_allowed(host, allowed):
        raise FetchRefused("host_not_allowlisted")
    return host


async def _resolves_public(host: str) -> bool:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or \
                ip.is_unspecified:
            return False
    return bool(infos)


class _RateLimiter:
    def __init__(self) -> None:
        self._last: Dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, host: str, min_interval: float) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._last.get(host, 0.0) + min_interval - now
            self._last[host] = max(now, now + delay)
        if delay > 0:
            await asyncio.sleep(delay)


_rate = _RateLimiter()
_robots_cache: Dict[str, Tuple[float, urllib.robotparser.RobotFileParser]] = {}


async def _robots(client: httpx.AsyncClient, host: str, min_interval: float) -> urllib.robotparser.RobotFileParser:
    cached = _robots_cache.get(host)
    if cached and time.monotonic() - cached[0] < 3600:
        return cached[1]
    await _rate.wait(host, min_interval)
    rp = urllib.robotparser.RobotFileParser()
    resp = await client.get(f"https://{host}/robots.txt")
    if resp.status_code == 404 or resp.status_code == 410:
        rp.parse([])                                     # no robots.txt: everything allowed
    elif resp.status_code >= 400:
        raise FetchRefused("robots_unavailable")          # 401/403/5xx: assume disallowed
    else:
        rp.parse(resp.text[:500_000].splitlines())
    _robots_cache[host] = (time.monotonic(), rp)
    return rp


_SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "iframe", "button",
         "select", "template", "dialog", "menu"}
_BLOCK = {"p", "div", "section", "article", "main", "br", "li", "tr", "table", "ul", "ol", "pre", "blockquote",
          "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt"}
_VOID = {"br", "img", "hr", "meta", "link", "input", "source", "wbr", "area", "base", "col", "embed", "track"}
_GATE_MARKERS = ("captcha", "g-recaptcha", "h-captcha", "cf-challenge", "sign in to continue", "log in to continue",
                 "login to continue", "subscribe to continue", "subscribe to read", "create an account to read",
                 "this content is for subscribers", "paywall")


class _Cleaner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self.skip_depth = 0
        self.title = ""
        self._in_title = False
        self._heading: Optional[int] = None

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            if tag == "br" and not self.skip_depth:
                self.out.append("\n")
            return
        attr = {k: (v or "") for k, v in attrs}
        hidden = "hidden" in attr or attr.get("aria-hidden") == "true" or "display:none" in attr.get("style", "")
        role = attr.get("role", "")
        if self.skip_depth or tag in _SKIP or hidden or role in ("navigation", "banner", "contentinfo", "dialog"):
            self.skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading = int(tag[1])
            self.out.append("#" * min(self._heading, 3) + " ")
        if tag == "li":
            self.out.append("- ")

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK:
            self.out.append("\n")
        if tag.startswith("h") and tag[1:].isdigit():
            self._heading = None
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self.skip_depth:
            return
        self.out.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.out).split("\n")]
        kept: List[str] = []
        for line in lines:
            if not line or line in ("-", "#", "##", "###"):
                if kept and kept[-1] != "":
                    kept.append("")
                continue
            kept.append(line)
        return "\n".join(kept).strip()


def clean_html(html: str) -> Tuple[str, str]:
    """(title, text). Unclosed skipped tags don't swallow the page: depth only counts tags we opened."""
    c = _Cleaner()
    c.feed(html)
    c.close()
    return " ".join(c.title.split()), c.text()


def gated(html_or_text: str, text: str) -> bool:
    """True when the page is a login/paywall/CAPTCHA wall: we must not work around it."""
    low = html_or_text[:200_000].lower()
    if any(m in low for m in _GATE_MARKERS):
        return len(text) < 2000 or "captcha" in low
    return False


async def fetch(url: str, *, client: Optional[httpx.AsyncClient] = None,
                resolve_check: bool = True) -> PublicPage:
    from app.core.config import settings
    allowed = allowlist()
    min_interval = float(getattr(settings, "PUBLIC_FETCH_MIN_INTERVAL_S", 5.0))
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False,
                                         headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain"})
    try:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            host = check_url(current, allowed)
            if resolve_check and not await _resolves_public(host):
                raise FetchRefused("non_public_address")
            rp = await _robots(client, host, min_interval)
            if not rp.can_fetch(USER_AGENT, current):
                raise FetchRefused("robots_disallow")
            await _rate.wait(host, min_interval)
            async with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise FetchRefused("bad_redirect")
                    current = urljoin(current, loc)
                    continue
                if resp.status_code in (401, 402, 403, 407, 451):
                    raise FetchRefused("access_restricted")
                if resp.status_code >= 400:
                    raise FetchRefused(f"http_{resp.status_code}")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype not in ("text/html", "text/plain", "application/xhtml+xml"):
                    raise FetchRefused("unsupported_content_type")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise FetchRefused("too_large")
                raw = bytes(body).decode(resp.encoding or "utf-8", errors="replace")
            if ctype == "text/plain":
                title, text = "", raw.strip()
            else:
                title, text = clean_html(raw)
            if gated(raw, text):
                raise FetchRefused("login_or_paywall")
            if len(text) < 200:
                raise FetchRefused("too_little_text")
            return PublicPage(url=url, final_url=current, title=title[:300], text=text,
                              fetched_at=datetime.now(timezone.utc), content_type=ctype, bytes=len(body))
        raise FetchRefused("too_many_redirects")
    finally:
        if own:
            await client.aclose()
