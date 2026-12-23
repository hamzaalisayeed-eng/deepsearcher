"""Source adapters. Each turns one query into normalized records.

An adapter is `search_x(ctx) -> list[record]`. It loops over raw items with
`ctx.each`, so one malformed item is skipped and counted instead of killing the
source. Failures raise SourceError with a status the CLI reports verbatim.
"""
from __future__ import annotations

import base64
import html
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from ds_core import (SourceError, arxiv_id, clean, date_parts, html_to_text, iso_date, keywords, record, tidy)


def env(*names):
    for n in names:
        if os.environ.get(n, "").strip():
            return os.environ[n].strip()
    return None


def as_dict(v):
    return v if isinstance(v, dict) else {}


def as_list(v):
    return v if isinstance(v, list) else []


class Ctx:
    def __init__(self, http, query, limit=10, since=None, opts=None):
        self.http, self.query, self.limit, self.since = http, query, limit, since
        self.opts = opts or {}
        self.skipped, self.notes = 0, []

    def each(self, items, build):
        if not isinstance(items, list):
            raise SourceError("schema_drift", "result list missing; the service may have changed its format")
        out, tried = [], 0
        for it in items:
            tried += 1
            try:
                rec = build(it)
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                self.skipped += 1
                continue
            if rec:
                out.append(rec)
        if tried and self.skipped == tried:
            raise SourceError("schema_drift", "none of %d results could be parsed; the format has changed" % tried)
        return out[: self.limit]


def names(items, key="name", limit=6):
    got = [clean(as_dict(a).get(key)) for a in as_list(items)]
    got = list(dict.fromkeys(g for g in got if g))
    return ", ".join(got[:limit]) + (" et al." if len(got) > limit else "")


# ------------------------------------------------------------------ scholarly

def search_openalex(ctx):
    key = env("OPENALEX_API_KEY")
    headers = {"Authorization": "Bearer " + key} if key else {}
    data = ctx.http.json("https://api.openalex.org/works", {
        "search": ctx.query, "per-page": min(ctx.limit, 100),
        "filter": "from_publication_date:" + ctx.since if ctx.since else None,
        "select": "id,doi,title,authorships,publication_date,type,cited_by_count,"
                  "is_retracted,primary_location,open_access,abstract_inverted_index",
    }, headers=headers)

    def build(w):
        venue = as_dict(as_dict(w.get("primary_location")).get("source"))
        kind, vt = w.get("type"), venue.get("type")
        tier = "preprint" if kind == "preprint" or vt == "repository" else \
            "journal" if vt in ("journal", "conference") else "scholarly"
        inv = as_dict(w.get("abstract_inverted_index"))
        words = sorted((pos, word) for word, where in inv.items() for pos in where)
        return record("openalex", w["id"].rsplit("/", 1)[-1], w.get("title"), w.get("doi") or w["id"],
                      names([as_dict(a).get("author") for a in as_list(w.get("authorships"))], "display_name"),
                      w.get("publication_date"), {"citations": w.get("cited_by_count")},
                      " ".join(x for _, x in words), tier=tier, doi=w.get("doi"),
                      venue=venue.get("display_name"), pdf=as_dict(w.get("open_access")).get("oa_url"),
                      retracted=bool(w.get("is_retracted")))
    return ctx.each(data.get("results"), build)


def _crossref(ctx, source, prefix=None):
    filters = [f for f in ("prefix:" + prefix if prefix else None,
                           "from-pub-date:" + ctx.since if ctx.since else None) if f]
    data = ctx.http.json("https://api.crossref.org/works", {
        "query.bibliographic": ctx.query, "rows": min(ctx.limit, 100), "filter": ",".join(filters) or None,
        "select": "DOI,title,author,issued,type,abstract,container-title,is-referenced-by-count",
        "mailto": env("DEEPSEARCHER_MAILTO"),
    })

    def build(w):
        kind = w.get("type")
        tier = "preprint" if kind in ("posted-content", "report") or prefix else \
            "journal" if kind in ("journal-article", "proceedings-article") else "scholarly"
        people = [" ".join(p for p in (a.get("given"), a.get("family")) if p) or a.get("name")
                  for a in map(as_dict, as_list(w.get("author")))]
        doi, title = w["DOI"], (as_list(w.get("title")) or [None])[0]
        if not title or kind in ("component", "journal", "journal-issue", "peer-review"):
            return None
        m = re.fullmatch(r"10\.2139/ssrn\.(\d+)", doi, re.I)
        return record(source, m.group(1) if m else doi, title,
                      "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=" + m.group(1) if m
                      else "https://doi.org/" + doi,
                      names([{"name": p} for p in people]), date_parts(as_dict(w.get("issued")).get("date-parts")),
                      {"citations": w.get("is-referenced-by-count")}, w.get("abstract"),
                      tier=tier, doi=doi, venue=(as_list(w.get("container-title")) or [None])[0], type=kind)
    return ctx.each(as_dict(data.get("message")).get("items"), build)


def search_crossref(ctx):
    return _crossref(ctx, "crossref")


def search_ssrn(ctx):
    ctx.notes.append("metadata and abstracts via Crossref; ssrn.com itself blocks scripts")
    return _crossref(ctx, "ssrn", "10.2139")


ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}


def parse_xml(body, who):
    if b"<!ENTITY" in body[:4096]:
        raise SourceError("schema_drift", "%s sent XML with entity declarations; refused" % who)
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        raise SourceError("schema_drift", "%s sent something that is not XML" % who)


def search_arxiv(ctx):
    q = " AND ".join("all:" + re.sub(r"[^\w.\-+]", "", k) for k in keywords(ctx.query)[:8])
    if ctx.since:
        q += " AND submittedDate:[%s0000 TO 299912312359]" % ctx.since.replace("-", "")
    root = parse_xml(ctx.http.request("https://export.arxiv.org/api/query", {
        "search_query": q, "max_results": min(ctx.limit, 50), "sortBy": "relevance"}), "arXiv")

    def build(e):
        def text(tag):
            return e.findtext(tag, "", ATOM)
        aid = arxiv_id(text("a:id"))
        if not aid:
            if "/api/errors" in text("a:id"):
                raise SourceError("error", "arXiv rejected the query: " + clean(text("a:summary"), 120))
            raise ValueError("no arXiv id")
        journal = text("x:journal_ref")
        return record("arxiv", aid, text("a:title"), "https://arxiv.org/abs/" + aid,
                      names([{"name": a.findtext("a:name", "", ATOM)} for a in e.findall("a:author", ATOM)]),
                      text("a:published"), {}, text("a:summary"), tier="preprint",
                      doi=text("x:doi") or "10.48550/arxiv." + aid, arxiv=aid,
                      journal_ref=clean(journal), pdf="https://arxiv.org/pdf/" + aid)
    return ctx.each(root.findall("a:entry", ATOM), build)


def search_semanticscholar(ctx):
    key = env("SEMANTIC_SCHOLAR_API_KEY", "S2_API_KEY")
    data = ctx.http.json("https://api.semanticscholar.org/graph/v1/paper/search", {
        "query": ctx.query.replace("-", " "), "limit": min(ctx.limit, 100),
        "publicationDateOrYear": ctx.since + ":" if ctx.since else None,
        "fields": "title,url,abstract,authors,year,publicationDate,citationCount,"
                  "externalIds,publicationTypes,venue,openAccessPdf",
    }, headers={"x-api-key": key} if key else {})

    def build(p):
        ids, kinds = as_dict(p.get("externalIds")), as_list(p.get("publicationTypes"))
        venue = p.get("venue") or ""
        tier = "preprint" if "arxiv" in venue.lower() or "ssrn" in venue.lower() else \
            "journal" if venue and {"JournalArticle", "Conference"} & set(kinds) else "scholarly"
        return record("semanticscholar", p["paperId"], p.get("title"),
                      p.get("url") or "https://www.semanticscholar.org/paper/" + p["paperId"],
                      names(p.get("authors")), p.get("publicationDate") or p.get("year") and str(p["year"]),
                      {"citations": p.get("citationCount")}, p.get("abstract"), tier=tier,
                      doi=ids.get("DOI"), arxiv=(ids.get("ArXiv") or "").lower(), venue=venue,
                      pdf=as_dict(p.get("openAccessPdf")).get("url"))
    if data.get("total") == 0:
        return []
    return ctx.each(data.get("data"), build)


def search_europepmc(ctx):
    q = ctx.query + (" AND FIRST_PDATE:[%s TO 3000-01-01]" % ctx.since if ctx.since else "")
    data = ctx.http.json("https://www.ebi.ac.uk/europepmc/webservices/rest/search", {
        "query": q, "format": "json", "resultType": "core", "pageSize": min(ctx.limit, 100)})

    def build(r):
        kinds = [str(k).lower() for k in as_list(as_dict(r.get("pubTypeList")).get("pubType"))]
        src = r["source"]
        journal = as_dict(as_dict(r.get("journalInfo")).get("journal")).get("title")
        return record("europepmc", r["id"], r.get("title"), "https://europepmc.org/article/%s/%s" % (src, r["id"]),
                      r.get("authorString"), r.get("firstPublicationDate") or r.get("pubYear"),
                      {"citations": r.get("citedByCount")}, r.get("abstractText"),
                      tier="preprint" if src == "PPR" else "journal" if journal else "scholarly",
                      doi=r.get("doi"), pmid=r.get("pmid"), venue=journal,
                      pmcid=r.get("pmcid") if r.get("isOpenAccess") == "Y" else None,
                      study_type=[k for k in kinds if k not in ("journal article", "research-article")],
                      retracted="retracted publication" in kinds)
    return ctx.each(as_dict(data.get("resultList")).get("result"), build)


def search_scholar(ctx):
    key = env("SERPAPI_API_KEY", "SERPAPI_KEY")
    if not key:
        raise SourceError("needs_setup", "Google Scholar has no public API and blocks scripts",
                          "OpenAlex, Crossref and Semantic Scholar cover the same papers. For Scholar itself: "
                          "open the link in the user's Chrome, or set SERPAPI_API_KEY.")
    data = ctx.http.json("https://serpapi.com/search.json", {
        "engine": "google_scholar", "q": ctx.query, "num": min(ctx.limit, 20), "api_key": key,
        "as_ylo": ctx.since[:4] if ctx.since else None})
    if data.get("error"):
        if "any results" in data["error"]:
            return []
        raise SourceError("error", "SerpAPI: " + clean(data["error"], 160))

    def build(r):
        summary = clean(as_dict(r.get("publication_info")).get("summary"))
        year = re.findall(r"\b(?:19|20)\d{2}\b", summary)
        return record("scholar", r["result_id"], r.get("title"), r["link"], summary.split(" - ")[0],
                      year[-1] if year else None,
                      {"citations": as_dict(as_dict(r.get("inline_links")).get("cited_by")).get("total")},
                      r.get("snippet"), access="serpapi", tier="scholarly", venue=summary)
    return ctx.each(data.get("organic_results"), build)


def search_wikipedia(ctx):
    data = ctx.http.json("https://en.wikipedia.org/w/api.php", {
        "action": "query", "list": "search", "srsearch": ctx.query, "format": "json", "srlimit": min(ctx.limit, 50)})

    def build(r):
        return record("wikipedia", r["pageid"], r["title"],
                      "https://en.wikipedia.org/wiki/" + urllib.parse.quote(r["title"].replace(" ", "_")),
                      "Wikipedia contributors", r.get("timestamp"), {}, r.get("snippet"), tier="reference",
                      date_meaning="last edited")
    return ctx.each(as_dict(data.get("query")).get("search"), build)


# ------------------------------------------------------------------ code

def github_get(ctx, path, params=None):
    token = env("GITHUB_TOKEN", "GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        return ctx.http.json("https://api.github.com/" + path, params, headers=headers)
    except SourceError as e:
        if e.status not in ("rate_limited", "blocked") or token or not shutil.which("gh"):
            if e.status == "rate_limited" and not token:
                e.fix = "Run `gh auth login` or set GITHUB_TOKEN for a higher limit."
            raise
        query = "?" + urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        out = run_tool(["gh", "api", path + query], max(3, ctx.http.remaining))
        ctx.notes.append("anonymous limit reached; used the gh login instead")
        try:
            return json.loads(out)
        except ValueError:
            raise e


def _repo_name(api_url):
    return "/".join(str(api_url or "").rstrip("/").split("/")[-2:])


def search_github(ctx):
    q = " ".join(keywords(ctx.query)) + (" pushed:>=" + ctx.since if ctx.since else "")
    data = github_get(ctx, "search/repositories", {"q": q, "per_page": min(ctx.limit, 100)})

    def build(r):
        return record("github", r["full_name"], r["full_name"], r["html_url"], as_dict(r.get("owner")).get("login"),
                      r.get("pushed_at"), {"stars": r.get("stargazers_count"), "forks": r.get("forks_count"),
                                           "open_issues": r.get("open_issues_count")},
                      r.get("description"), tier="software", language=r.get("language"),
                      license=as_dict(r.get("license")).get("spdx_id"), archived=r.get("archived") or None,
                      created=iso_date(r.get("created_at")), date_meaning="last push")
    return ctx.each(data.get("items"), build)


def search_github_issues(ctx):
    q = " ".join(keywords(ctx.query)) + " is:issue" + (" created:>=" + ctx.since if ctx.since else "")
    data = github_get(ctx, "search/issues", {"q": q, "per_page": min(ctx.limit, 100)})

    def build(r):
        repo = _repo_name(r.get("repository_url"))
        return record("github_issues", "%s#%s" % (repo, r["number"]), r["title"], r["html_url"],
                      as_dict(r.get("user")).get("login"), r.get("created_at"),
                      {"comments": r.get("comments"), "reactions": as_dict(r.get("reactions")).get("total_count")},
                      r.get("body"), tier="community", repo=repo, state=r.get("state"))
    return ctx.each(data.get("items"), build)


# ------------------------------------------------------------------ community

def search_hackernews(ctx):
    params = {"query": " ".join(keywords(ctx.query)), "tags": "story", "hitsPerPage": min(ctx.limit, 100)}
    if ctx.since:
        import calendar
        import time
        params["numericFilters"] = "created_at_i>=%d" % calendar.timegm(time.strptime(ctx.since, "%Y-%m-%d"))
    data = ctx.http.json("https://hn.algolia.com/api/v1/search", params)

    def build(h):
        return record("hackernews", h["objectID"], h["title"],
                      "https://news.ycombinator.com/item?id=" + h["objectID"], h.get("author"), h.get("created_at"),
                      {"points": h.get("points"), "comments": h.get("num_comments")},
                      h.get("story_text"), tier="community", link=h.get("url"))
    return ctx.each(data.get("hits"), build)


def _se(ctx, path, params):
    params = dict(params, site=ctx.opts.get("se_site") or "stackoverflow", key=env("STACKEXCHANGE_KEY"))
    data = ctx.http.json("https://api.stackexchange.com/2.3/" + path, params)
    if data.get("backoff"):
        ctx.http.hold("api.stackexchange.com", data["backoff"])
    if data.get("quota_remaining", 999) < 20:
        ctx.notes.append("only %s Stack Exchange requests left today" % data["quota_remaining"])
    return data


def search_stackexchange(ctx):
    params = {"q": " ".join(keywords(ctx.query)), "order": "desc", "sort": "relevance", "filter": "withbody",
              "pagesize": min(ctx.limit, 100)}
    if ctx.since:
        import calendar
        import time
        params["fromdate"] = calendar.timegm(time.strptime(ctx.since, "%Y-%m-%d"))
    data = _se(ctx, "search/advanced", params)
    site = ctx.opts.get("se_site") or "stackoverflow"

    def build(q):
        return record("stackexchange", "%s:%s" % (site, q["question_id"]), q["title"], q["link"],
                      as_dict(q.get("owner")).get("display_name"), q.get("creation_date"),
                      {"score": q.get("score"), "answers": q.get("answer_count"), "views": q.get("view_count")},
                      q.get("body"), tier="community", tags=q.get("tags"), accepted=q.get("accepted_answer_id"))
    return ctx.each(data.get("items"), build)


def search_bluesky(ctx):
    data = ctx.http.json("https://api.bsky.app/xrpc/app.bsky.feed.searchPosts", {
        "q": " ".join(keywords(ctx.query)), "limit": min(ctx.limit, 100), "sort": "top",
        "since": ctx.since + "T00:00:00Z" if ctx.since else None})

    def build(p):
        rec, who = as_dict(p["record"]), p["author"]["handle"]
        return record("bluesky", p["uri"], clean(rec["text"], 100),
                      "https://bsky.app/profile/%s/post/%s" % (who, p["uri"].rsplit("/", 1)[-1]), "@" + who,
                      rec.get("createdAt"), {"likes": p.get("likeCount"), "reposts": p.get("repostCount"),
                                             "replies": p.get("replyCount")}, rec["text"], tier="social")
    return ctx.each(data.get("posts"), build)


def search_lemmy(ctx):
    base = (env("LEMMY_INSTANCE") or "https://lemmy.world").rstrip("/")
    data = ctx.http.json(base + "/api/v3/search", {
        "q": " ".join(keywords(ctx.query)), "type_": "Posts", "sort": "TopAll", "limit": min(ctx.limit, 50)})

    def build(v):
        p, n = v["post"], as_dict(v.get("counts"))
        if p.get("deleted") or p.get("removed") or p.get("nsfw"):
            return None
        return record("lemmy", p["ap_id"], p["name"], p["ap_id"], as_dict(v.get("creator")).get("name"),
                      p.get("published"), {"score": n.get("score"), "comments": n.get("comments")},
                      p.get("body"), tier="community", community=as_dict(v.get("community")).get("name"),
                      link=p.get("url"))
    return ctx.each(data.get("posts"), build)


def _substack_post(p, publication=None):
    by = as_list(p.get("publishedBylines"))
    return record("substack", p["id"], p["title"], p["canonical_url"], names(by) or publication, p.get("post_date"),
                  {"likes": sum(v for v in as_dict(p.get("reactions")).values() if isinstance(v, int)),
                   "comments": p.get("comment_count"), "restacks": p.get("restacks")},
                  " ".join(clean(x) for x in (p.get("subtitle") or p.get("description"),
                                              p.get("truncated_body_text")) if x),
                  tier="blog", publication=publication,
                  audience=p.get("audience") if p.get("audience") != "everyone" else None)


def search_substack(ctx):
    """Global search, or one publication's archive with --substack-pub."""
    pub = ctx.opts.get("substack_pub")
    if pub:
        host = re.sub(r"^https?://", "", pub).strip("/")
        host = host if "." in host else host + ".substack.com"
        if not re.fullmatch(r"[A-Za-z0-9.\-]+", host):
            raise SourceError("error", "--substack-pub should be a name or host, e.g. astralcodexten.com")
        params = {"sort": "new", "search": " ".join(keywords(ctx.query)), "limit": min(ctx.limit, 50)}
        try:
            data = ctx.http.json("https://%s/api/v1/archive" % host, params, public_only=True)
        except SourceError as e:
            if e.status != "not_found" or host.startswith("www."):
                raise
            host = "www." + host  # some custom domains serve the API only here
            data = ctx.http.json("https://%s/api/v1/archive" % host, params, public_only=True)
        return ctx.each(data if isinstance(data, list) else data.get("posts"), lambda p: _substack_post(p, host))
    data = ctx.http.json("https://substack.com/api/v1/top/search", {"query": ctx.query})
    items = [i for i in as_list(data.get("items")) if as_dict(i).get("type") == "post"]
    if not items and "items" not in data:
        raise SourceError("schema_drift", "Substack search changed its format",
                          "Use --substack-pub NAME for a known publication, or WebSearch limited to substack.com.")
    return ctx.each(items, lambda i: _substack_post(i["post"], as_dict(i.get("publication")).get("name")))


# ------------------------------------------------------------------ sources that need setup

def _kill_tree(p):
    """yt-dlp's Windows launcher and its helpers are child processes that would hold the pipes open."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            os.killpg(p.pid, signal.SIGKILL)  # the child leads its own session, so this is only its group
    except (OSError, subprocess.SubprocessError):
        p.kill()
    try:
        p.communicate(timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def run_tool(cmd, timeout):
    """Run a helper program and return its output. On timeout its children go too."""
    group = {} if os.name == "nt" else {"start_new_session": True}
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                             env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"), **group)
    except OSError as e:
        raise SourceError("error", "cannot run %s: %s" % (cmd[0], e))
    try:
        stdout, stderr = p.communicate(timeout=timeout)
    except BaseException as e:
        _kill_tree(p)
        if isinstance(e, subprocess.TimeoutExpired):
            raise SourceError("timeout", "%s did not finish within %ds" % (os.path.basename(cmd[0]), timeout))
        raise
    if p.returncode and not stdout.strip():
        err = clean(stderr.decode("utf-8", "replace")[-400:], 240)
        limited = re.search(r"429|not a bot|rate.?limit", err, re.I)
        raise SourceError("rate_limited" if limited else "error", "%s: %s" % (os.path.basename(cmd[0]), err))
    return stdout.decode("utf-8", "replace")


def install_cmd(package):
    """An install command that can work here: it only names an installer that is present."""
    if sys.platform == "win32" and shutil.which("winget"):
        ids = {"yt-dlp": "yt-dlp.yt-dlp", "gh": "GitHub.cli", "poppler": "oschwartz10612.Poppler"}
        return "`winget install --id %s`, then open a new terminal" % ids[package]
    if sys.platform == "darwin" and shutil.which("brew"):
        return "`brew install %s`" % package
    if package == "gh":
        return "see https://cli.github.com"
    if package == "poppler":
        return "`sudo apt install poppler-utils` or your distribution's package" if sys.platform.startswith("linux") \
            else "see https://poppler.freedesktop.org"
    if shutil.which("pipx"):
        return "`pipx install yt-dlp`"
    if sys.platform.startswith("linux"):  # most distributions block plain pip installs
        return "install pipx with your package manager, then `pipx install yt-dlp`"
    # ytdlp_cmd() finds the module in this same Python, so PATH does not matter.
    return "`%s -m pip install yt-dlp`" % ("python" if os.name == "nt" else "python3")


def ytdlp_cmd():
    if env("YTDLP_PATH"):
        return [os.path.expanduser(env("YTDLP_PATH"))]
    if shutil.which("yt-dlp"):
        return [shutil.which("yt-dlp")]
    if importlib.util.find_spec("yt_dlp"):
        return [sys.executable, "-m", "yt_dlp"]
    return None


def search_youtube(ctx):
    key = env("YOUTUBE_API_KEY")
    if key:
        head = {"X-Goog-Api-Key": key}
        found = ctx.http.json("https://www.googleapis.com/youtube/v3/search", {
            "part": "snippet", "type": "video", "q": ctx.query, "maxResults": min(ctx.limit, 50),
            "publishedAfter": ctx.since + "T00:00:00Z" if ctx.since else None}, headers=head)
        ids = [as_dict(as_dict(i).get("id")).get("videoId") for i in as_list(found.get("items"))]
        ids = [i for i in ids if i]
        if not ids:
            return []
        data = ctx.http.json("https://www.googleapis.com/youtube/v3/videos", {
            "part": "snippet,statistics", "id": ",".join(ids)}, headers=head)

        def build(v):
            s, n = v["snippet"], as_dict(v.get("statistics"))
            count = {k: int(n[f]) for k, f in (("views", "viewCount"), ("likes", "likeCount"),
                                               ("comments", "commentCount")) if f in n}
            return record("youtube", v["id"], s["title"], "https://www.youtube.com/watch?v=" + v["id"],
                          s.get("channelTitle"), s.get("publishedAt"), count, s.get("description"), tier="video")
        return ctx.each(data.get("items"), build)
    cmd = ytdlp_cmd()
    if not cmd:
        raise SourceError("needs_setup", "needs yt-dlp or a YouTube Data API key",
                          "Install yt-dlp: %s. Or set YOUTUBE_API_KEY." % install_cmd("yt-dlp"))
    out = run_tool(cmd + ["--ignore-config", "--no-warnings", "--flat-playlist", "-J",
                          "ytsearch%d:%s" % (min(ctx.limit, 30), ctx.query)], max(3, ctx.http.remaining))
    try:
        data = json.loads(out)
    except ValueError:
        raise SourceError("schema_drift", "yt-dlp printed no JSON", "Update it: `yt-dlp -U`.")
    ctx.notes.append("yt-dlp search has no upload dates; `fetch` a video to get its date")

    def build(v):
        return record("youtube", v["id"], v["title"], "https://www.youtube.com/watch?v=" + v["id"],
                      v.get("channel") or v.get("uploader"), v.get("timestamp"), {"views": v.get("view_count")},
                      v.get("description"), access="yt-dlp", tier="video", seconds=v.get("duration"))
    return ctx.each(data.get("entries"), build)


REDDIT_FIX = ("Reddit closed new API sign-ups on 2026-10-31 and ends public API access in March 2027. If you already "
              "have an approved app, set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET. Otherwise open the search link "
              "yourself, copy the useful threads, and save them with `add --source reddit --access user-provided`.")


def search_reddit(ctx):
    cid, secret = env("REDDIT_CLIENT_ID"), env("REDDIT_CLIENT_SECRET")
    if not (cid and secret):
        raise SourceError("needs_setup", "Reddit blocks scripts, WebSearch and WebFetch", REDDIT_FIX)
    basic = base64.b64encode((cid + ":" + secret).encode()).decode()
    try:
        tok = ctx.http.json("https://www.reddit.com/api/v1/access_token", data=b"grant_type=client_credentials",
                            headers={"Authorization": "Basic " + basic,
                                     "Content-Type": "application/x-www-form-urlencoded"}).get("access_token")
    except SourceError as e:
        e.fix = e.fix or REDDIT_FIX
        raise
    if not tok:
        raise SourceError("auth", "Reddit did not accept the app credentials", REDDIT_FIX)
    sub = ctx.opts.get("subreddit")
    if sub and not re.fullmatch(r"\w{2,30}", sub):
        raise SourceError("error", "--subreddit takes a bare name such as algotrading")
    # Not cached: Reddit requires deleted posts to disappear from copies.
    data = ctx.http.json("https://oauth.reddit.com/%ssearch" % ("r/%s/" % sub if sub else ""), {
        "q": ctx.query, "limit": min(ctx.limit, 100), "sort": "relevance", "type": "link", "raw_json": 1,
        "restrict_sr": 1 if sub else None}, headers={"Authorization": "Bearer " + tok}, cache=False)

    def build(c):
        p = c["data"]
        if p.get("over_18") or p.get("removed_by_category"):
            return None
        return record("reddit", p["id"], p["title"], "https://www.reddit.com" + p["permalink"],
                      "u/" + str(p.get("author")), p.get("created_utc"),
                      {"score": p.get("score"), "comments": p.get("num_comments")}, p.get("selftext"),
                      access="oauth", tier="community", subreddit=p.get("subreddit"))
    return ctx.each(as_dict(data.get("data")).get("children"), build)


def search_instagram(ctx):
    token, user = env("INSTAGRAM_ACCESS_TOKEN"), env("INSTAGRAM_USER_ID")
    if not (token and user):
        raise SourceError("needs_setup", "Instagram requires login or an approved Graph API app",
                          "Use WebSearch with allowed_domains ['instagram.com'], then WebFetch public profiles; or "
                          "set INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_USER_ID (business account, hashtag search).")
    base = "https://graph.facebook.com/%s/" % (env("INSTAGRAM_GRAPH_VERSION") or "v23.0")
    head = {"Authorization": "Bearer " + token}
    tag = "".join(re.sub(r"\W", "", k) for k in keywords(ctx.query)[:3]).lower()
    found = ctx.http.json(base + "ig_hashtag_search", {"user_id": user, "q": tag}, headers=head, cache=False)
    ctx.notes.append("searched the hashtag #%s (Meta allows 30 different hashtags per 7 days)" % tag)
    ids = as_list(found.get("data"))
    if not ids:
        return []
    data = ctx.http.json(base + str(ids[0]["id"]) + "/top_media", {
        "user_id": user, "limit": min(ctx.limit, 50),
        "fields": "id,caption,permalink,like_count,comments_count,timestamp"}, headers=head, cache=False)

    def build(m):
        return record("instagram", m["id"], clean(m.get("caption"), 100) or "Instagram post", m["permalink"], "",
                      m.get("timestamp"), {"likes": m.get("like_count"), "comments": m.get("comments_count")},
                      m.get("caption"), access="graph-api", tier="social")
    return ctx.each(data.get("data"), build)


# ------------------------------------------------------------------ registry

def _u(template):
    return lambda q: template % urllib.parse.quote_plus(q)


# name: (adapter, needs AND-style relaxation when empty, page a person can open)
SOURCES = {
    "openalex": (search_openalex, False, _u("https://openalex.org/works?search=%s")),
    "crossref": (search_crossref, False, _u("https://search.crossref.org/search/works?q=%s")),
    "ssrn": (search_ssrn, False, _u("https://papers.ssrn.com/searchresults.cfm?term=%s")),
    "arxiv": (search_arxiv, True, _u("https://arxiv.org/search/?query=%s&searchtype=all")),
    "semanticscholar": (search_semanticscholar, True, _u("https://www.semanticscholar.org/search?q=%s")),
    "europepmc": (search_europepmc, True, _u("https://europepmc.org/search?query=%s")),
    "scholar": (search_scholar, False, _u("https://scholar.google.com/scholar?q=%s")),
    "wikipedia": (search_wikipedia, True, _u("https://en.wikipedia.org/w/index.php?search=%s")),
    "github": (search_github, True, _u("https://github.com/search?type=repositories&q=%s")),
    "github_issues": (search_github_issues, True, _u("https://github.com/search?type=issues&q=%s")),
    "stackexchange": (search_stackexchange, True, _u("https://stackexchange.com/search?q=%s")),
    "hackernews": (search_hackernews, True, _u("https://hn.algolia.com/?q=%s")),
    "lemmy": (search_lemmy, True, _u("https://lemmy.world/search?q=%s")),
    "bluesky": (search_bluesky, True, _u("https://bsky.app/search?q=%s")),
    "substack": (search_substack, True, _u("https://substack.com/search/%s")),
    "youtube": (search_youtube, False, _u("https://www.youtube.com/results?search_query=%s")),
    "reddit": (search_reddit, False, _u("https://www.reddit.com/search/?q=%s")),
    "instagram": (search_instagram, False, _u("https://www.instagram.com/explore/search/keyword/?q=%s")),
}
ALIASES = {"pubmed": "europepmc", "hn": "hackernews", "stackoverflow": "stackexchange", "s2": "semanticscholar",
           "issues": "github_issues", "yt": "youtube", "googlescholar": "scholar", "google_scholar": "scholar"}
PROFILES = {
    "all": list(SOURCES),
    "academic": ["openalex", "crossref", "arxiv", "semanticscholar", "europepmc", "ssrn", "scholar"],
    "finance": ["ssrn", "openalex", "arxiv", "crossref", "substack", "hackernews", "youtube", "reddit"],
    "code": ["github", "github_issues", "stackexchange", "hackernews", "arxiv"],
    "community": ["hackernews", "stackexchange", "reddit", "lemmy", "bluesky", "substack", "youtube", "instagram"],
    "quick": ["openalex", "crossref", "wikipedia", "github", "hackernews", "substack"],
}


# ------------------------------------------------------------------ full text

def _vtt_text(vtt):
    out = []
    for line in vtt.splitlines():
        line = clean(re.sub(r"<[^>]+>", "", line))
        if line and "-->" not in line and not re.match(r"^(WEBVTT|Kind:|Language:|NOTE|\d+$)", line) \
                and (not out or out[-1] != line):
            out.append(line)
    return " ".join(out)


def fetch_youtube(http, rec):
    cmd = ytdlp_cmd()
    if not cmd:
        raise SourceError("needs_setup", "transcripts need yt-dlp", "Install it: " + install_cmd("yt-dlp"))
    vid = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", rec["url"])
    if not vid:
        raise SourceError("error", "no video id in " + rec["url"])
    with tempfile.TemporaryDirectory(prefix="deepsearcher-") as tmp:
        out = run_tool(cmd + ["--ignore-config", "--no-warnings", "--skip-download", "--write-subs",
                              "--write-auto-subs", "--sub-langs", "en,en-orig", "--sub-format", "vtt",
                              "--no-simulate", "--print", "%(upload_date)s", "-o", os.path.join(tmp, "v.%(ext)s"),
                              "https://www.youtube.com/watch?v=" + vid.group(1)], max(3, http.remaining))
        subs = sorted(Path(tmp).glob("*.vtt"))
        text = _vtt_text(subs[0].read_text("utf-8", "replace")) if subs else ""
    m = re.search(r"^(\d{4})(\d\d)(\d\d)$", out, re.M)
    if not text:
        raise SourceError("empty", "this video has no English captions")
    return text, "yt-dlp captions (may be auto-generated)", "-".join(m.groups()) if m else None


def _hn_comments(node, out, depth=0):
    if len(out) >= 200 or depth > 6:
        return
    for c in as_list(node.get("children")):
        if as_dict(c).get("text"):
            out.append("%s%s: %s" % ("  " * depth, clean(c.get("author")), clean(c["text"])))
        _hn_comments(as_dict(c), out, depth + 1)


def fetch_text(http, rec):
    """Like _fetch_main, but falls back to a known open-access copy."""
    try:
        return _fetch_main(http, rec)
    except SourceError as first:
        copy = rec["extra"].get("pdf")
        if not copy or copy == rec["url"] or rec["source"] in ("arxiv", "reddit"):
            raise
        http.start()
        try:
            text, method, date = _web_text(http, copy)
        except SourceError:
            raise first
        return text, method + " (open copy: %s)" % copy, date


def _fetch_main(http, rec):
    """Return (text, method, date or None) for a record, by the best route for its source."""
    src, url = rec["source"], rec["url"]
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    ctx = Ctx(http, "")
    if src == "reddit" or re.search(r"(^|\.)(reddit\.com|redd\.it)$", host):
        raise SourceError("blocked", "Reddit does not allow scripted page access",
                          "Ask the user to paste the thread, then `add --source reddit --text-file FILE`.")
    if re.search(r"(^|\.)(youtube\.com|youtu\.be)$", host):
        return fetch_youtube(http, rec)
    if src == "hackernews" and rec["id"].isdigit():
        node = http.json("https://hn.algolia.com/api/v1/items/" + rec["id"])
        lines = [clean(node.get("title")), clean(node.get("text"))]
        _hn_comments(node, lines)
        return "\n\n".join(x for x in lines if x.strip()), "Hacker News API, with comments", None
    if src == "stackexchange":
        site, _, qid = rec["id"].rpartition(":")
        ctx.opts["se_site"] = site
        data = _se(ctx, "questions/%s/answers" % qid, {"order": "desc", "sort": "votes", "filter": "withbody",
                                                       "pagesize": 10})
        parts = [rec["title"], rec["snippet"]]
        for a in as_list(data.get("items")):
            parts.append("ANSWER (score %s%s, %s): %s" % (
                a.get("score"), ", accepted" if a.get("is_accepted") else "",
                iso_date(a.get("creation_date")), tidy(html_to_text(a.get("body") or "")[1])))
        return "\n\n".join(parts), "Stack Exchange API, top answers", None
    if src == "github_issues":
        repo, _, num = rec["id"].partition("#")
        issue = github_get(ctx, "repos/%s/issues/%s" % (repo, num))
        parts = [clean(issue.get("title")), tidy(issue.get("body") or "")]
        for c in as_list(github_get(ctx, "repos/%s/issues/%s/comments" % (repo, num), {"per_page": 50})):
            parts.append("%s: %s" % (as_dict(c.get("user")).get("login"), tidy(c.get("body") or "")))
        return "\n\n".join(parts), "GitHub API, with comments", None
    if src == "github" and re.fullmatch(r"[\w.\-]+/[\w.\-]+", rec["id"]):
        data = github_get(ctx, "repos/%s/readme" % rec["id"])
        return tidy(base64.b64decode(data.get("content") or "").decode("utf-8", "replace")), "GitHub README", None
    if rec["extra"].get("pmcid"):
        text, how = _pmc_text(http, rec["extra"]["pmcid"])
        if text:
            return "\n\n".join([rec["title"], rec["snippet"], text]), how, None
    if host == "europepmc.org":
        raise SourceError("empty", "no open-access full text in Europe PMC",
                          "The stored abstract is citable. For more, open the page or its DOI in the browser.")
    if host == "papers.ssrn.com" or host == "www.ssrn.com":
        raise SourceError("blocked", "ssrn.com blocks scripts with a bot check",
                          "The stored abstract is citable. For the paper itself, look for an open copy (`extra.pdf`, "
                          "author's site) or have the user download it and `add --text-file`.")
    if arxiv_id(url):
        try:
            return _web_text(http, "https://arxiv.org/html/" + arxiv_id(url))[:2] + (None,)
        except SourceError as e:
            if e.status != "not_found":
                raise
            raise SourceError("empty", "arXiv has no HTML version of this paper",
                              "Read https://arxiv.org/pdf/%s and store it with `add --text-file`." % arxiv_id(url))
    return _web_text(http, url)


def _pmc_text(http, pmcid):
    """Open-access full text from NCBI, or from Europe PMC if NCBI has none."""
    routes = [("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&retmode=xml&id="
               + re.sub(r"\D", "", pmcid), "PubMed Central open-access full text"),
              ("https://www.ebi.ac.uk/europepmc/webservices/rest/%s/fullTextXML" % pmcid,
               "Europe PMC open-access full text")]
    failure = None
    for url, how in routes:
        http.start()
        try:
            body = parse_xml(http.request(url), "PubMed Central").find(".//body")
        except SourceError as e:
            failure = e
            continue
        paras = [clean("".join(p.itertext())) for p in (body.iter("p") if body is not None else [])]
        if any(paras):
            return "\n\n".join(paras), how
    if failure:
        raise failure
    return "", ""


def _robots_allow(http, url):
    import urllib.robotparser
    p = urllib.parse.urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    try:
        body = http.request("%s://%s/robots.txt" % (p.scheme, p.netloc), public_only=True)
    except SourceError as e:
        if e.status in ("timeout", "unreachable", "dns"):
            raise
        return True  # no readable robots.txt means no stated restriction
    rp.parse(body.decode("utf-8", "replace").splitlines())
    return rp.can_fetch("deepsearcher", url)


def _web_text(http, url):
    if not _robots_allow(http, url):
        raise SourceError("blocked", "robots.txt asks scripts not to fetch this page",
                          "Read it in the user's browser and store what you use with `add --text-file`.")
    try:
        headers, body, final = http.request(url, public_only=True, raw=True)
    except SourceError as e:
        if e.status in ("blocked", "auth"):
            e.fix = "The site refuses scripts. Try WebFetch, or the user's own browser; do not work around the block."
        raise
    kind = headers.get("content-type", "").lower()
    if "pdf" in kind or body[:5] == b"%PDF-":
        return _pdf_text(body), "PDF text", None
    if kind and not re.search(r"text|html|xml|json", kind):
        raise SourceError("error", "not a text page (%s)" % clean(kind, 60))
    m = re.search(r"charset=[\"']?([\w-]+)", kind) or re.search(r"charset=[\"']?([\w-]+)",
                                                                body[:2048].decode("ascii", "ignore"))
    try:
        text = body.decode(m.group(1) if m else "utf-8", "replace")
    except LookupError:
        text = body.decode("utf-8", "replace")
    if "html" in kind or "<html" in text[:2000].lower():
        title, text = html_to_text(text)
        text = (html.unescape(title) + "\n\n" + text) if title else text
    text = tidy(text)
    if re.search(r"just a moment|verify(ing)? you are (a )?human|security verification|enable javascript", text[:600],
                 re.I) and len(text) < 1500:
        raise SourceError("blocked", "the site answered with a bot check or a script-only page",
                          "Open it in the user's browser; do not work around the check.")
    if len(text) < 200:
        raise SourceError("empty", "almost no text; the page probably needs JavaScript",
                          "Try WebFetch or the user's browser, then `add --text-file`.")
    return text, "web page", None


def _pdf_text(body):
    tool = shutil.which("pdftotext")
    if not tool:
        raise SourceError("needs_setup", "this is a PDF and pdftotext is not installed",
                          "Install poppler: " + install_cmd("poppler") + ". Or read the PDF with Claude's own tools and `add --text-file`.")
    with tempfile.TemporaryDirectory(prefix="deepsearcher-") as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(body)
        out = run_tool([tool, "-q", "-enc", "UTF-8", str(src), "-"], 60)
    text = tidy(out)
    if len(text) < 200:
        raise SourceError("empty", "the PDF has no text layer (scanned?)")
    return text
