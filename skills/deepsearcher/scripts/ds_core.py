"""Core plumbing for deepsearcher: HTTP, cache, records, dedupe, evidence store.

Standard library only. Everything that touches the network goes through `Http`,
so tests can swap the transport and run offline.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import email.utils
import gzip
import hashlib
import html
import importlib
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from pathlib import Path

VERSION = "1.0.0"
USER_AGENT = "deepsearcher/" + VERSION
MAX_BYTES = 8 * 1024 * 1024

# What kind of evidence a record is. This describes the venue, not the truth of it.
TIERS = {
    "journal": "journal / proceedings (normally peer-reviewed)",
    "preprint": "preprint or working paper (not peer-reviewed)",
    "scholarly": "scholarly, review status unknown",
    "reference": "reference work",
    "software": "software project",
    "web": "web page",
    "blog": "newsletter or blog (author's own claims)",
    "video": "video (creator's own claims)",
    "community": "community discussion (anecdote)",
    "social": "social post (anecdote)",
}
SCHOLARLY = {"journal", "preprint", "scholarly"}


class SourceError(Exception):
    """A source failed in a way the user should hear about."""

    def __init__(self, status, message, fix="", retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.fix = fix
        self.retry_after = retry_after


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utf8_console():
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------- text

_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad\U000e0000-\U000e007f]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def sanitize(text):
    """Drop terminal escapes, control and invisible characters (used to hide text)."""
    return _CONTROL.sub("", _INVISIBLE.sub("", _ANSI.sub("", text)))


def clean(value, limit=None):
    """Untrusted value -> one safe line of plain text. None stays empty, not 'None'."""
    if value is None:
        return ""
    text = str(value)
    if "<" in text:
        text = re.sub(r"<(?:/?[A-Za-z][^<>]*|!--.*?--)>", " ", text)
    text = re.sub(r"\s+", " ", sanitize(html.unescape(text))).strip()
    if limit and len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


_INJECTION = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+|your\s+)*(previous|prior|above|earlier|system)\s+(instruction|prompt|rule|message)"
    r"|you are (now )?(an?|the) (ai|assistant|language model|agent)\b.{0,60}\b(must|should|will)\b"
    r"|(ai|llm|assistant|agent)s?\s+(reading|processing|summari[sz]ing|crawling)\s+this"
    r"|</?(system|assistant|instructions?)>"
    r"|do not (tell|inform|mention (this )?to) the user",
    re.I,
)


def looks_like_injection(text):
    return bool(_INJECTION.search(text or ""))


def norm_text(text):
    """Normalise for quote matching: typography, case, whitespace, hyphenation."""
    text = unicodedata.normalize("NFKC", text or "")
    text = _INVISIBLE.sub("", text)
    text = text.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"',
                           0x2013: "-", 0x2014: "-", 0x2212: "-", 0x2010: "-", 0x2011: "-"})
    return re.sub(r"\s+", " ", text).strip().casefold()


STOPWORDS = set(
    "a an and are as at be best but by can do does for from how in into is it its of on or "
    "that the their there they this to was what when where which who why will with vs versus "
    "should would could about than then these those use using we you your my i".split()
)


def keywords(query):
    words = re.findall(r"[^\W_][\w+#.\-]*", query, re.U)
    kept = [w.strip(".-") for w in words if w.lower() not in STOPWORDS]
    return [w for w in kept if w] or [w for w in words if w]


def relevance(query, rec):
    terms = {k.casefold() for k in keywords(query)}
    if not terms:
        return 0.0
    title = norm_text(rec.get("title"))
    body = norm_text(rec.get("snippet"))
    score = 0.0
    for t in terms:
        stem = t[:-1] if len(t) > 4 and t.endswith("s") else t
        score += 1.0 if stem in title else 0.6 if stem in body else 0.0
    return round(score / len(terms), 3)


# --------------------------------------------------------------------------- dates

def iso_date(value):
    """Return YYYY-MM-DD, YYYY-MM or YYYY; None when unknown. Never guesses."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"^\s*(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?(?=$|[T\s])", str(value))
    if not m or not 1000 <= int(m.group(1)) <= 2200:
        return None
    try:
        y, mo, d = int(m.group(1)), int(m.group(2) or 1), int(m.group(3) or 1)
        dt.date(y, mo, d)
    except ValueError:
        return m.group(1)
    if m.group(3):
        return "%04d-%02d-%02d" % (y, mo, d)
    return "%04d-%02d" % (y, mo) if m.group(2) else "%04d" % y


def date_parts(parts):
    """Crossref-style [[2017, 6, 28]] -> ISO."""
    try:
        return iso_date("-".join("%02d" % int(p) for p in parts[0] if p))
    except (TypeError, IndexError, ValueError):
        return None


def in_window(date, since):
    """Unknown dates stay in. The caller reports them instead of hiding them."""
    if not since or not date:
        return True
    return (date + "-12-31"[len(date) - 4:] if len(date) < 10 else date) >= since


# --------------------------------------------------------------------------- identity

def norm_doi(value):
    if not value:
        return None
    m = re.search(r"10\.\d{4,9}/[^\s\"<>]+", urllib.parse.unquote(str(value)))
    return m.group(0).rstrip(".,;)").lower() if m else None


def arxiv_id(value):
    m = re.search(r"(?:arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.|arxiv:)"
                  r"([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})", str(value or ""), re.I)
    return m.group(1).lower() if m else None


_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|igsh|igshid|si|ref|ref_src|feature|mc_[ce]id)$", re.I)


def canon_url(url):
    if not url:
        return ""
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = re.sub(r"^(www|m|mobile|old|np)\.", "", (p.hostname or "").lower())
    path, query = p.path, urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    if host == "youtu.be":
        host, query, path = "youtube.com", [("v", path.strip("/"))], "/watch"
    if host.endswith("arxiv.org") and arxiv_id(url):
        return "arxiv.org/abs/" + arxiv_id(url)
    if host in ("doi.org", "dx.doi.org"):
        return "doi.org/" + (norm_doi(path) or path.strip("/"))
    query = sorted((k, v) for k, v in query if not _TRACKING.match(k))
    return host + path.rstrip("/") + ("?" + urllib.parse.urlencode(query) if query else "")


def record(source, id, title, url, author="", date=None, engagement=None, snippet="",
           access="api", tier="web", doi=None, **extra):
    url = str(url or "").strip()
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("record has no usable URL")
    rec = {
        "source": source, "id": str(id), "title": clean(title, 400) or "(untitled)",
        "url": url, "author": clean(author, 200), "date": iso_date(date),
        "engagement": {k: v for k, v in (engagement or {}).items() if v is not None},
        "snippet": clean(snippet, 2000), "access_method": access, "retrieved_at": None,
        "tier": tier, "doi": norm_doi(doi), "flags": [],
        "extra": {k: v for k, v in extra.items() if v not in (None, "", [], {})},
    }
    if re.match(r"^\W*(retracted|withdrawn)\b", rec["title"], re.I) or rec["extra"].pop("retracted", False):
        rec["flags"].append("retracted")
    if looks_like_injection(rec["title"] + " " + rec["snippet"]):
        rec["flags"].append("agent-directed-text")
    return rec


def _title_key(rec):
    t = re.sub(r"^\W*(retracted|withdrawn)( article)?\W*", "", norm_text(rec["title"]))
    return re.sub(r"[\W_]+", " ", t).strip()


def _surnames(rec):
    names = [n for n in re.split(r"[,;]| and | et al", rec.get("author") or "") if n.strip()]
    return {w for n in names for w in norm_text(n).split() if len(w) > 2}


def _keys(rec):
    keys = {"url:" + canon_url(rec["url"]), "id:%s:%s" % (rec["source"], rec["id"])}
    if rec.get("doi"):
        keys.add("doi:" + rec["doi"])
    ax = arxiv_id(rec["url"]) or arxiv_id(rec.get("doi")) or rec["extra"].get("arxiv")
    if ax:
        keys.add("arxiv:" + ax)
    for other in rec.get("also_in", []):
        keys.add("url:" + canon_url(other["url"]))
        if other.get("doi"):
            keys.add("doi:" + other["doi"])
    return keys


def _same_work(a, b):
    """Same title among scholarly records, with nothing contradicting it."""
    if a["tier"] not in SCHOLARLY or b["tier"] not in SCHOLARLY:
        return False
    sa, sb = _surnames(a), _surnames(b)
    if sa and sb and not sa & sb:
        return False
    if " " not in _title_key(a):
        return False  # "Introduction", "Editorial"
    if len(_title_key(a)) < 20 and len(sa & sb) < max(2, 0.6 * min(len(sa), len(sb))):
        return False  # short titles collide, so the authors must match as well
    if a["date"] and b["date"] and abs(int(a["date"][:4]) - int(b["date"][:4])) > 6:
        return False
    return True


_TIER_RANK = {"journal": 0, "preprint": 1, "scholarly": 2}


def _absorb(keep, other):
    """Merge `other` into `keep`, keeping provenance of both."""
    if _TIER_RANK.get(other["tier"], 9) < _TIER_RANK.get(keep["tier"], 9):
        # The journal version becomes primary; the preprint stays listed under also_in.
        swap = ("source", "id", "title", "url", "author", "date", "tier", "doi", "access_method", "retrieved_at")
        for k in swap:
            keep[k], other[k] = other[k], keep[k]
    also = keep.setdefault("also_in", [])
    seen = {(o["source"], canon_url(o["url"])) for o in also} | {(keep["source"], canon_url(keep["url"]))}
    for o in [other] + other.get("also_in", []):
        if (o["source"], canon_url(o["url"])) not in seen:
            seen.add((o["source"], canon_url(o["url"])))
            also.append({k: o.get(k) for k in ("source", "url", "doi", "tier", "date")})
    if len(other["snippet"]) > len(keep["snippet"]):
        keep["snippet"] = other["snippet"]
    for k in ("author", "date", "doi"):
        keep[k] = keep[k] or other[k]
    for k, v in other["engagement"].items():
        mine = keep["engagement"].get(k)
        keep["engagement"][k] = v if mine is None else max(mine, v)
    for k, v in other["extra"].items():
        keep["extra"].setdefault(k, v)
    for f in other["flags"]:
        if f not in keep["flags"]:
            keep["flags"].append(f)
    if not also:
        keep.pop("also_in")
    return keep


def dedupe(records, existing=()):
    """Merge records into `existing` (mutated) by DOI, arXiv id, URL, then title.

    Returns (all_records, touched) where touched are the records these inputs map to.
    """
    out, index, titles, touched = [], {}, {}, []

    def register(rec):
        for k in _keys(rec):
            index[k] = rec
        t = _title_key(rec)
        if len(t) >= 8 and rec["tier"] in SCHOLARLY:
            titles.setdefault(t, []).append(rec)

    for rec in existing:
        out.append(rec)
        register(rec)
    for rec in records:
        hit = next((index[k] for k in sorted(_keys(rec)) if k in index), None)
        if hit is None and rec["tier"] in SCHOLARLY:
            hit = next((r for r in titles.get(_title_key(rec), []) if _same_work(r, rec)), None)
        if hit is None:
            out.append(rec)
            hit = rec
        elif hit is not rec:
            _absorb(hit, rec)
        register(hit)
        if not any(hit is t for t in touched):
            touched.append(hit)
    return out, touched


# --------------------------------------------------------------------------- HTTP

def cache_dir():
    if os.environ.get("DEEPSEARCHER_CACHE"):
        return Path(os.environ["DEEPSEARCHER_CACHE"])
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "deepsearcher" / "cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "deepsearcher"


_SECRET = re.compile(r"((?:api_?key|access_token|client_secret|token|key)=)[^&\s\"']+", re.I)


def redact(text):
    return _SECRET.sub(r"\1***", str(text))


def _error_text(body):
    """The human part of an error body, without the JSON around it."""
    text = body[:4000].decode("utf-8", "replace")
    with contextlib.suppress(ValueError):
        found = json.loads(text)
        while isinstance(found, (dict, list)) and found:
            found = found[0] if isinstance(found, list) else \
                next((found[k] for k in ("message", "error_message", "error", "detail") if found.get(k)), "")
        text = found if isinstance(found, str) and found else text
    return "" if re.match(r"\s*<", text) else redact(clean(text, 150))


def extra_ca_file():
    """Mozilla's root list, if this Python has a copy.

    Python on Windows sees only the roots Windows has already downloaded, and
    python.org builds on macOS may have none, so valid sites can fail. pip ships
    the list, so it is nearly always here. Verification stays on.
    """
    for name in ("certifi", "pip._vendor.certifi"):
        with contextlib.suppress(Exception):
            return importlib.import_module(name).where()
    return None


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Never forward credentials to another host, and re-check public-only targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if getattr(req, "public_only", False):
            assert_public(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.public_only = getattr(req, "public_only", False)
            a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
            if (a.scheme, a.netloc) != (b.scheme, b.netloc):
                for h in list(new.headers):
                    if h.lower() in ("authorization", "x-api-key", "x-goog-api-key", "cookie"):
                        del new.headers[h]
        return new


def assert_public(url):
    """Refuse non-web schemes and private addresses: result URLs are untrusted."""
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise SourceError("blocked", "refusing non-web URL")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise SourceError("dns", "host does not resolve: %s" % p.hostname)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        # ::ffff:127.0.0.1 reaches loopback on macOS and Linux, and older Pythons call it global.
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise SourceError("blocked", "refusing private or local address: %s" % p.hostname)


def _parse_retry_after(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        with contextlib.suppress(Exception):
            return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    return None


class Http:
    """GET/POST with caching, retry/backoff, per-host pacing and a hard deadline."""

    MIN_INTERVAL = {"export.arxiv.org": 3.0, "api.crossref.org": 1.0}  # their published limits

    def __init__(self, timeout=25, use_cache=True, ttl=86400, retries=2, transport=None, sleep=time.sleep):
        self.timeout, self.use_cache, self.ttl, self.retries = timeout, use_cache, ttl, retries
        self.sleep = sleep
        self.transport = transport or self._urllib
        self._local = threading.local()
        self._tls = None
        self._locks, self._lock = {}, threading.Lock()

    def start(self):
        """Begin a per-thread deadline and provenance window."""
        self._local.deadline = time.monotonic() + self.timeout
        self._local.retrieved = None
        self._local.cached = False

    @property
    def remaining(self):
        return getattr(self._local, "deadline", time.monotonic() + self.timeout) - time.monotonic()

    @property
    def retrieved_at(self):
        return getattr(self._local, "retrieved", None) or now_iso()

    @property
    def from_cache(self):
        return getattr(self._local, "cached", False)

    # transport returns (status, headers dict lower-cased, bytes, final_url)
    def _urllib(self, method, url, headers, data, timeout, public_only=False, max_bytes=MAX_BYTES):
        if public_only:
            assert_public(url)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        req.public_only = public_only
        end = time.monotonic() + timeout
        try:
            resp = self._open(req, max(1, timeout))
        except urllib.error.HTTPError as e:
            resp = e
        with resp:
            chunks, size = [], 0
            while method != "HEAD":
                if time.monotonic() > end:
                    raise TimeoutError("response too slow")
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise SourceError("error", "response larger than %d MB" % (max_bytes >> 20))
                chunks.append(chunk)
            body = b"".join(chunks)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            enc = hdrs.get("content-encoding", "").lower()
            if body and enc in ("gzip", "deflate"):
                d = zlib.decompressobj(47)  # auto-detect gzip or zlib, bounded output
                body = d.decompress(body, max_bytes)
            return resp.status if hasattr(resp, "status") else resp.code, hdrs, body, resp.geturl()

    def _open(self, req, timeout):
        handlers = [_Redirects()]
        if self._tls:
            handlers.append(urllib.request.HTTPSHandler(context=self._tls))
        try:
            return urllib.request.build_opener(*handlers).open(req, timeout=timeout)
        except urllib.error.URLError as e:
            if self._tls or not isinstance(e.reason, ssl.SSLCertVerificationError):
                raise
            bundle = extra_ca_file()
            if not bundle:
                raise
            context = ssl.create_default_context()
            context.load_verify_locations(bundle)
            self._tls = context
            return self._open(req, timeout)

    def _state_file(self, host):
        return cache_dir() / ("host-" + re.sub(r"[^a-z0-9.\-]", "_", host.lower()))

    def _not_before(self, host):
        try:
            return float(self._state_file(host).read_text())
        except (OSError, ValueError):
            return 0.0

    def hold(self, host, seconds):
        """Remember across processes that this host asked us to wait."""
        with contextlib.suppress(OSError):
            f = self._state_file(host)
            f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            f.write_text(str(time.time() + min(seconds, 86400)))

    def _wait_turn(self, host):
        with self._lock:
            turn = self._locks.setdefault(host, threading.Lock())
        with turn:
            wait = self._not_before(host) - time.time()
            if wait > max(0, min(self.remaining - 2, 15)):
                raise SourceError("rate_limited", "%s asked us to wait; try again in %ds" % (host, wait + 1),
                                  retry_after=wait)
            if wait > 0:
                self.sleep(wait)
            if host in self.MIN_INTERVAL:
                self.hold(host, self.MIN_INTERVAL[host])

    def request(self, url, params=None, headers=None, data=None, cache=True, public_only=False, raw=False):
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
            url += ("&" if "?" in url else "?") + query
        host = urllib.parse.urlsplit(url).hostname or ""
        hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "gzip"}
        hdrs.update(headers or {})
        method = "POST" if data is not None else "GET"
        path = None
        if cache and self.use_cache and method == "GET":
            path = cache_dir() / (hashlib.sha256(redact(url).encode()).hexdigest()[:40] + ".gz")
            hit = self._read_cache(path)
            if hit:
                self._local.retrieved, self._local.cached = hit["at"], True
                body = hit["body"].encode("utf-8", "surrogateescape")
                return (hit["headers"], body, hit["url"]) if raw else body
        attempt = 0
        while True:
            self._wait_turn(host)
            if self.remaining <= 0.5:
                raise SourceError("timeout", "no answer from %s within %ds" % (host, self.timeout))
            wait = None
            try:
                status, rh, body, final = self.transport(method, url, hdrs, data, self.remaining,
                                                         public_only=public_only)
            except SourceError:
                raise
            except (TimeoutError, socket.timeout):
                raise SourceError("timeout", "no answer from %s within %ds" % (host, self.timeout))
            except (urllib.error.URLError, OSError, ValueError) as e:
                reason = getattr(e, "reason", e)
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    raise SourceError("timeout", "no answer from %s within %ds" % (host, self.timeout))
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise SourceError("error", "TLS certificate check failed for %s" % host,
                                      "Install certifi with pip for the Python you run this with. Behind a corporate proxy, set "
                                      "SSL_CERT_FILE to its CA bundle.")
                if attempt >= self.retries:
                    raise SourceError("unreachable", "cannot reach %s: %s" % (host, redact(reason)),
                                      "Check the connection, firewall or HTTPS_PROXY.")
                wait = 1.5 * 2 ** attempt
            else:
                if 200 <= status < 300:
                    self._local.retrieved, self._local.cached = now_iso(), False
                    if path:
                        self._write_cache(path, final, rh, body)
                    return (rh, body, final) if raw else body
                detail = _error_text(body)
                said = "HTTP %d from %s%s" % (status, host, ": " + detail if detail else "")
                if status == 429 or status >= 500 or (status == 403 and rh.get("x-ratelimit-remaining") == "0"):
                    after = _parse_retry_after(rh.get("retry-after"))
                    if after is None and rh.get("x-ratelimit-reset", "").isdigit() and status != 429:
                        after = max(0, int(rh["x-ratelimit-reset"]) - time.time())
                    wait = after if after is not None else 1.5 * 2 ** attempt
                    if attempt >= self.retries or wait > min(self.remaining - 2, 15):
                        limited = status in (403, 429)
                        if limited:
                            self.hold(host, max(wait, 5))
                        raise SourceError("rate_limited" if limited else "error",
                                          said, retry_after=wait)
                elif status in (401, 403):
                    raise SourceError("auth" if status == 401 else "blocked", said)
                else:
                    raise SourceError("not_found" if status in (404, 410) else "error", said)
            attempt += 1
            self.sleep(max(0, min(wait, self.remaining - 1)))

    def json(self, url, params=None, **kw):
        body = self.request(url, params, **kw)
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            raise SourceError("schema_drift", "expected JSON from %s but got something else"
                              % urllib.parse.urlsplit(url).hostname)

    def _read_cache(self, path):
        try:
            if time.time() - path.stat().st_mtime > self.ttl:
                return None
            return json.loads(gzip.decompress(path.read_bytes()).decode("utf-8", "surrogateescape"))
        except (OSError, ValueError, EOFError, zlib.error):
            return None

    def _write_cache(self, path, url, headers, body):
        with contextlib.suppress(OSError):
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            doc = json.dumps({"at": now_iso(), "url": redact(url),
                              "headers": {"content-type": headers.get("content-type", "")},
                              "body": body.decode("utf-8", "surrogateescape")}, ensure_ascii=False)
            tmp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
            tmp.write_bytes(gzip.compress(doc.encode("utf-8", "surrogateescape"), 5))
            os.replace(tmp, path)


# --------------------------------------------------------------------------- HTML to text

class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "footer", "aside", "form", "button", "iframe"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
             "blockquote", "pre", "table", "ul", "ol", "main"}
    VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "area", "base", "col", "embed", "track"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.focus, self.title, self.hidden = [], [], "", 0
        self.stack, self.skip, self.main = [], 0, 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in self.VOID:
            if tag == "br":
                self._emit("\n")
            return
        style = a.get("style", "").replace(" ", "").lower()
        hidden = "hidden" in a or a.get("aria-hidden") == "true" or "display:none" in style \
            or "visibility:hidden" in style or "font-size:0" in style
        skip, main = tag in self.SKIP or hidden, tag in ("article", "main")
        self.stack.append((tag, skip, main))
        self.skip += skip
        self.main += main
        if tag in self.BLOCK:
            self._emit("\n")

    def handle_endtag(self, tag):
        if not any(t == tag for t, _, _ in self.stack):
            return
        while self.stack:
            t, skip, main = self.stack.pop()
            self.skip -= skip
            self.main -= main
            if t == tag:
                break
        if tag in self.BLOCK:
            self._emit("\n")

    def handle_data(self, data):
        if self.stack and self.stack[-1][0] == "title" and not self.title:
            self.title = data.strip()
        else:
            self._emit(data)

    def _emit(self, s):
        if self.skip:
            return
        self.out.append(s)
        if self.main:
            self.focus.append(s)


def tidy(text):
    text = sanitize(text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r" ?\n ?", "\n", text)).strip()


def html_to_text(markup):
    p = _Text()
    p.feed(markup)
    p.close()
    main, full = tidy("".join(p.focus)), tidy("".join(p.out))
    return p.title, main if len(main) > 500 else full


# --------------------------------------------------------------------------- evidence store

class Store:
    """A run directory: evidence.jsonl, searches.jsonl and texts/S<n>.txt."""

    def __init__(self, path):
        self.dir = Path(path)
        self.evidence, self.searches, self.texts = (
            self.dir / "evidence.jsonl", self.dir / "searches.jsonl", self.dir / "texts")

    @contextlib.contextmanager
    def lock(self, wait=20):
        """Parallel subagents may share one run directory."""
        self.dir.mkdir(parents=True, exist_ok=True)
        lock, end = self.dir / ".lock", time.monotonic() + wait
        while True:
            try:
                os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except (FileExistsError, PermissionError) as e:
                if isinstance(e, PermissionError) and os.name != "nt":
                    raise  # only Windows reports a lock being deleted this way
                with contextlib.suppress(OSError):
                    if time.time() - lock.stat().st_mtime > 60:
                        lock.unlink()
                        continue
                if time.monotonic() > end:
                    raise SystemExit("error: %s is locked or not writable. If no other search is running, "
                                     "delete the .lock file there." % self.dir)
                time.sleep(0.05)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                lock.unlink()

    @staticmethod
    def _lines(path):
        if not path.exists():
            return []
        out = []
        for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    raise SystemExit("error: %s line %d is not valid JSON" % (path, n))
        return out

    def load(self):
        return self._lines(self.evidence)

    def load_searches(self):
        return self._lines(self.searches)

    def _save(self, records):
        tmp = self.evidence.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), "utf-8")
        for i in range(10):  # Windows: antivirus or a reader may hold the file briefly
            try:
                os.replace(tmp, self.evidence)
                return
            except PermissionError:
                time.sleep(0.05 * (i + 1))
        os.replace(tmp, self.evidence)

    def add(self, records, search=None):
        """Merge records in, assign stable refs, return the stored versions."""
        with self.lock():
            everything, touched = dedupe(records, self.load())
            top = max([int(r["ref"][1:]) for r in everything if r.get("ref")] or [0])
            for r in everything:
                if not r.get("ref"):
                    top += 1
                    r["ref"] = "S%d" % top
                    r["added_at"] = now_iso()
            self._save(everything)
            if search:
                with self.searches.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(search, ensure_ascii=False) + "\n")
        return touched

    def get(self, ref):
        return next((r for r in self.load() if r["ref"].lower() == ref.lower()), None)

    def save_text(self, ref, text, method):
        with self.lock():
            self.texts.mkdir(parents=True, exist_ok=True)
            path = self.texts / (ref + ".txt")
            path.write_text(text, "utf-8")
            records = self.load()
            for r in records:
                if r["ref"] == ref:
                    r["full_text"] = {"file": "texts/%s.txt" % ref, "chars": len(text),
                                      "method": method, "retrieved_at": now_iso()}
                    if looks_like_injection(text) and "agent-directed-text" not in r["flags"]:
                        r["flags"].append("agent-directed-text")
            self._save(records)
        return path

    def text(self, ref):
        path = self.texts / (ref + ".txt")
        return path.read_text("utf-8") if path.exists() else ""
