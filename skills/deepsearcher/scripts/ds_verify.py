"""Check a finished report against the evidence that was actually collected.

This catches mechanical failures: invented references, misquotes, dead links,
DOIs that do not exist or belong to another paper, retracted work. It cannot
tell whether a source supports a claim; a reader still has to do that.
"""
from __future__ import annotations

import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from ds_core import (TIERS, SourceError, canon_url, clean, norm_doi, norm_text)

START, END = "<!-- sources:start -->", "<!-- sources:end -->"
CITE = re.compile(r"\[(S\d+(?:\s*[-\u2013,;]\s*S?\d+)*)\](?!\()", re.I)
GROUP = re.compile(r"(?:\s*\[S\d[^\]]*\])+", re.I)


def refs_in(text):
    out = []
    for m in CITE.finditer(text):
        for part in re.split(r"[,;]", m.group(1)):
            nums = [int(n) for n in re.findall(r"\d+", part)]
            if len(nums) == 2 and nums[0] < nums[1] <= nums[0] + 50:
                nums = list(range(nums[0], nums[1] + 1))
            out += ["S%d" % n for n in nums]
    return list(dict.fromkeys(out))


def _blank(m):
    return re.sub(r"[^\n]", " ", m.group(0))


def body_of(report):
    """The prose: generated source list, code and comments blanked, line numbers kept."""
    report = re.sub(re.escape(START) + r".*?" + re.escape(END), _blank, report, flags=re.S)
    for pat in (r"^(```|~~~).*?^\1[^\n]*$", r"<!--.*?-->"):
        report = re.sub(pat, _blank, report, flags=re.S | re.M)
    return re.sub(r"`[^`\n]+`", _blank, report)


def paragraphs(text):
    pos = 0
    for block in re.split(r"(\n\s*\n)", text):
        if block.strip():
            lead = len(block) - len(block.lstrip())
            yield text.count("\n", 0, pos + lead) + 1, block.strip()
        pos += len(block)


def sentences(par):
    for line in par.split("\n") if re.match(r"\s*([-*|]|\d+\.)\s", par) else [par.replace("\n", " ")]:
        for m in re.finditer(r".+?(?:[.!?][\"\u201d')]*(?:\s*\[S\d[^\]]*\])*(?=\s+[A-Z0-9\"\u201c(]|\s*$)|$)", line):
            if m.group(0).strip():
                yield m.group(0).strip()


def quotes(par):
    """Yield (quote, citations nearest to it)."""
    if par.lstrip().startswith(">"):
        text = " ".join(re.sub(r"^\s*>\s?", "", ln) for ln in par.split("\n"))
        body = re.sub(r"\s+(?:\u2014|--|\u2013)\s+[^.]{0,100}$", "", GROUP.sub("", text).strip())
        yield body.strip(" \"\u201c\u201d"), refs_in(text)
        return
    flat = par.replace("\n", " ")
    for m in re.finditer(r"\u201c([^\u201d]{12,1200})\u201d|(?<![\w\"])\"([^\"]{12,1200})\"(?!\w)", flat):
        quote = m.group(1) or m.group(2)
        if len(quote.split()) < 4:
            continue
        after = GROUP.search(flat, m.end())
        before = list(GROUP.finditer(flat, 0, m.start()))
        near = after or (before[-1] if before else None)
        yield quote, refs_in(near.group(0)) if near else []


def quote_found(quote, text):
    """All parts around an ellipsis must appear, in order."""
    hay, pos = norm_text(text), 0
    for part in re.split(r"\s*(?:\[?(?:\.\.\.|\u2026)\]?)\s*", quote):
        part = norm_text(re.sub(r"\[S\d[^\]]*\]", "", part)).strip(" .,;:!?\"'")
        if not part:
            continue
        at = hay.find(part, pos)
        if at < 0:
            return False
        pos = at + len(part)
    return True


def _numbers(text):
    """Numbers worth checking: percentages, decimals, and anything with 2+ digits that is not a year."""
    out = set()
    for m in re.finditer(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", text):
        n = m.group(0).replace(",", "")
        pct = text[m.end():m.end() + 1] == "%"
        if pct or "." in n or (len(n) >= 2 and not re.fullmatch(r"(19|20)\d\d", n)):
            out.add(n)
    return out


def check(report, records, text_of):
    """Offline checks. Returns (errors, warnings, cited refs)."""
    errors, warnings = [], []
    by_ref = {r["ref"]: r for r in records}
    full = {r: " ".join([rec["title"], rec["snippet"], text_of(r)]) for r, rec in by_ref.items()}
    body = body_of(report)
    cited = refs_in(body)

    def add(bucket, kind, line, msg):
        bucket.append({"check": kind, "line": line, "message": msg})

    known_urls = {canon_url(u) for r in records for u in
                  [r["url"], r["extra"].get("link"), r["extra"].get("pdf")]
                  + [o["url"] for o in r.get("also_in", [])] if u}
    known_dois = {d for r in records for d in [r.get("doi")] + [o.get("doi") for o in r.get("also_in", [])] if d}
    if not cited:
        add(errors, "no-citations", 1, "the report has no [S#] citations")
    for line, par in paragraphs(body):
        for ref in refs_in(par):
            if ref not in by_ref:
                add(errors, "unknown-ref", line, "%s is not in the evidence store" % ref)
            elif "retracted" in by_ref[ref]["flags"] and not re.search(r"retract|withdrawn", par, re.I):
                add(errors, "retracted", line, "%s is retracted or withdrawn and the text does not say so" % ref)
        for m in re.finditer(r"\[(\d{1,3})\](?!\()|\[?(citation needed|TODO|TBD|source\?)\]?", par, re.I):
            add(errors, "placeholder", line, "unresolved citation marker: %s" % m.group(0))
        for m in re.finditer(r"https?://[^\s)>\]\"']+", par):
            url = m.group(0).rstrip(".,;")
            if canon_url(url) not in known_urls and norm_doi(url) not in known_dois:
                add(errors, "unknown-url", line, "URL was never collected as evidence: %s" % url)
        for quote, refs in quotes(par):
            refs = [r for r in refs if r in full]
            short = clean(quote, 80)
            if not refs:
                add(warnings, "uncited-quote", line, "quote has no citation: \"%s\"" % short)
            elif not any(quote_found(quote, full[r]) for r in refs):
                other = next((r for r in full if quote_found(quote, full[r])), None)
                if other:
                    add(errors, "misattributed-quote", line, "\"%s\" is in %s, not in %s" % (
                        short, other, ", ".join(refs)))
                else:
                    thin = [r for r in refs if not text_of(r)]
                    hint = "; only a snippet of %s is stored, run `fetch` on it" % ", ".join(thin) if thin else ""
                    add(errors, "quote-not-found", line, "\"%s\" is not in %s%s" % (short, ", ".join(refs), hint))
        if par.startswith("#"):
            continue
        for s in sentences(par):
            plain = CITE.sub("", re.sub(r"^\s*(?:[-*]|\d+\.)\s+", "", s))
            nums, refs = _numbers(plain), [r for r in refs_in(s) if r in full]
            if nums and not refs_in(s) and len(plain.split()) > 5 and not s.startswith("|"):
                add(warnings, "uncited-number", line, "number without a citation: %s" % clean(s, 110))
            elif nums and refs:
                pool = " ".join(full[r] for r in refs).replace(",", "") + " " + \
                    " ".join(str(v) for r in refs for v in by_ref[r]["engagement"].values())
                gone = sorted(n for n in nums if not re.search(r"(?<![\d.])%s(?!\d)" % re.escape(n), pool))
                if gone:
                    add(warnings, "number-not-in-evidence", line, "%s not found in the stored text of %s (derived, "
                        "rounded, or wrong?)" % (", ".join(gone), ", ".join(refs)))
    return errors, warnings, cited


def _titles_agree(a, b):
    wa, wb = (set(re.findall(r"\w{3,}", norm_text(x))) for x in (a, b))
    return not wa or not wb or len(wa & wb) / min(len(wa), len(wb)) >= 0.5


NO_SCRIPT = re.compile(r"(^|\.)(reddit\.com|redd\.it|ssrn\.com|scholar\.google\.com|instagram\.com)$")
FROM_API = {"api", "oauth", "graph-api"}


def check_online(records, http):
    """Resolve DOIs and URLs of the cited records. Returns (errors, warnings, counts)."""
    errors, warnings, counts = [], [], {"resolved": 0, "unverifiable": 0, "broken": 0}

    def one(rec):
        found = []
        http.start()
        if rec.get("doi"):
            try:
                code = http.json("https://doi.org/api/handles/" + urllib.parse.quote(rec["doi"], safe="/")
                                 ).get("responseCode")
                if code != 1:
                    raise SourceError("not_found", "")
                if rec["access_method"] not in FROM_API:
                    got = http.json("https://api.crossref.org/works/" + urllib.parse.quote(rec["doi"], safe=""))
                    title = ((got.get("message") or {}).get("title") or [""])[0]
                    if not _titles_agree(title, rec["title"]):
                        return [("broken", "doi-mismatch", "%s: DOI %s belongs to \"%s\"" % (
                            rec["ref"], rec["doi"], clean(title, 90)))]
                found.append(("resolved", "", ""))
            except SourceError as e:
                if e.status == "not_found" and "crossref" not in e.message:
                    return [("broken", "doi-missing", "%s: DOI %s does not exist" % (rec["ref"], rec["doi"]))]
                found.append(("unverifiable", "doi-unverified", "%s: could not check the DOI (%s)" % (
                    rec["ref"], e.status)))
        host = urllib.parse.urlsplit(rec["url"]).hostname or ""
        if found and found[0][0] == "resolved" and (norm_doi(rec["url"]) or NO_SCRIPT.search(host)):
            return found  # the DOI registry already vouches for this link
        if NO_SCRIPT.search(host):
            return found + [("unverifiable", "url-unverified", "%s: %s does not allow scripted checks; open it by hand"
                             % (rec["ref"], host))]
        http.start()
        try:
            http.request(rec["url"], public_only=True)
            found.append(("resolved", "", ""))
        except SourceError as e:
            if e.status in ("not_found", "dns"):
                found.append(("broken", "url-dead", "%s: %s (%s)" % (rec["ref"], rec["url"], e.message)))
            else:
                found.append(("unverifiable", "url-unverified", "%s: %s (%s)" % (rec["ref"], rec["url"], e.status)))
        return found

    with ThreadPoolExecutor(max_workers=6) as pool:
        for results in pool.map(one, records):
            for state, kind, msg in results:
                counts[state] += 1
                if state != "resolved":
                    (errors if state == "broken" else warnings).append({"check": kind, "line": None, "message": msg})
    return errors, warnings, counts


def _esc(text):
    return re.sub(r"([\[\]|<>*_`])", r"\\\1", text)


def bibliography(records, refs):
    """Markdown source list built from stored records, never from memory."""
    by_ref = {r["ref"]: r for r in records}
    lines = [START, "## Sources", ""]
    for ref in sorted(refs, key=lambda r: int(r[1:])):
        r = by_ref.get(ref)
        if not r:
            continue
        bits = [b for b in (_esc(clean(r["author"], 90)), r["date"] or "undated") if b]
        venue = clean(r["extra"].get("venue") or r["extra"].get("publication") or r["source"], 90)
        url = r["url"].replace(" ", "%20").replace(")", "%29").replace("(", "%28")
        line = "- **%s** [%s](%s). %s. %s. *%s*." % (ref, _esc(r["title"]), url, ", ".join(bits), _esc(venue),
                                                     TIERS.get(r["tier"], r["tier"]))
        if "retracted" in r["flags"]:
            line += " **RETRACTED.**"
        line += " Read: %s." % ("full text" if r.get("full_text") else "abstract or snippet only")
        others = [o["url"] for o in r.get("also_in", []) if o["tier"] != r["tier"]]
        if others:
            line += " Other version: <%s>." % others[0]
        lines.append(line)
    return "\n".join(lines + [END])


def insert_bibliography(report, bib):
    pat = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if pat.search(report):
        return pat.sub(lambda _: bib, report, count=1)
    return report.rstrip() + "\n\n" + bib + "\n"
