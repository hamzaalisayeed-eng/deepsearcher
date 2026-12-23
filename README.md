# deepsearcher

A Claude Code skill for research you can check. It searches papers, code, forums, newsletters and video at once, keeps everything it finds in one evidence file, and checks the finished report against that file by script.

```
FAIL: 7 errors, 3 warnings
ERROR quote-not-found line 8: "designing profitable and reliable trading strategies is easy" is not in S12
ERROR unknown-ref line 8: S99 is not in the evidence store
ERROR doi-mismatch: S39: DOI 10.1016/j.jfineco.2015.12.003 belongs to "Socially responsible firms"
warn  number-not-in-evidence line 6: 47.3 not found in the stored text of S1 (derived, rounded, or wrong?)
```

(Excerpt of real output, from a report with planted mistakes.)

## What you get

- **18 sources.** OpenAlex, Crossref, SSRN (metadata), arXiv, Semantic Scholar, PubMed/Europe PMC, Google Scholar (with a key), Wikipedia, GitHub projects and issues, Stack Exchange, Hacker News, Lemmy, Bluesky, Substack, YouTube, Reddit and Instagram (with credentials). Claude adds web pages and news through its own search.
- **No silent gaps.** Every source reports `ok`, `empty`, `rate_limited`, `needs_setup` and so on, with a fix and a link you can open yourself.
- **One paper, one source.** Preprint, SSRN and journal versions are merged by DOI, arXiv id, URL or title and authors.
- **Evidence tiers.** Journal, preprint, blog, video and forum posts are labelled in the results and in the source list. Retracted papers are flagged.
- **A checker.** Invented references, misquotes, quotes pinned to the wrong source, dead links, missing DOIs, DOIs that belong to another paper, uncited numbers.
- **A generated source list.** Built from stored records, so it cannot contain an invented entry.
- **Safe with hostile pages.** Fetched text is treated as data, hidden text is stripped, prompt-injection attempts are flagged, and private network addresses are refused.
- **Plain Python 3.9+.** No packages, no telemetry. Works on Windows, macOS and Linux (tested on Windows; see Limitations).

## Install

```
npx skills add hamzaalisayeed-eng/deepsearcher
```

or as a plugin, inside Claude Code:

```
/plugin marketplace add hamzaalisayeed-eng/deepsearcher
/plugin install deepsearcher@deepsearcher
```

or copy `skills/deepsearcher` into `~/.claude/skills/` (all projects) or `.claude/skills/` (one project).

## Quick start

Ask Claude:

> Do momentum strategies still work after costs? Check papers and what practitioners say.

Or run the tool yourself:

```
cd skills/deepsearcher/scripts
python deepsearcher.py doctor          # python3 on macOS and Linux
python deepsearcher.py search "momentum crashes" --profile finance --run research/momentum
python deepsearcher.py fetch S1 S4 --run research/momentum
python deepsearcher.py bib research/momentum/report.md
python deepsearcher.py verify research/momentum/report.md
```

## Best practices

### When to use it

Good for questions where sources differ in quality or disagree: literature reviews, comparing tools or approaches, checking a claim, due diligence. For one fact, or a bug in your code, just ask Claude; this would be slower and cost more.

### Prompts that work well

Say what you want to decide, how much effort to spend, and which sources matter.

> Quick: what are the main criticisms of the Kelly criterion?

> Standard research: do momentum strategies survive trading costs? Use SSRN, arXiv and Substack, and separate papers from opinions.

> Deep research, I'm about to pick one: DuckDB or Polars for 200 GB of local data. Check GitHub issues and Hacker News for real complaints, and look for evidence against your answer.

> What do YouTube creators claim about cold plunges, and what do the studies in PubMed say?

**Quick** is a short answer in chat. **Standard** is the default: several searches, key sources read in full, a short report. **Deep** adds a search for contrary evidence and checks numbers at the source. It costs noticeably more, so save it for decisions that matter.

### Two things worth setting up first

**1. yt-dlp, for YouTube.** Without it (or a YouTube API key) there is no YouTube search and no transcripts. With it, Claude can read what is said in talks, lectures and interviews and quote it, which often covers ground that papers and posts do not. YouTube's terms restrict automated access, so this is your choice; `YOUTUBE_API_KEY` is the official route for search, but it does not provide transcripts.

| System | Command |
|---|---|
| Windows | `winget install --id yt-dlp.yt-dlp`, or `python -m pip install yt-dlp` if winget is missing |
| macOS | `brew install yt-dlp` |
| Linux | `pipx install yt-dlp` |

**2. A free OpenAlex key, for papers.** OpenAlex is the broadest paper source here. Without a key you share a small daily budget with everyone on your network and get refused at busy times. [Create a key](https://openalex.org/settings/api), then store it as an environment variable:

| System | Command |
|---|---|
| Windows | `setx OPENALEX_API_KEY "your-key"` |
| macOS | `echo 'export OPENALEX_API_KEY="your-key"' >> ~/.zshrc` |
| Linux (bash) | `echo 'export OPENALEX_API_KEY="your-key"' >> ~/.bashrc` |

Every other key works the same way. Afterwards open a new terminal and restart Claude Code, then run `doctor` to confirm. Run these yourself; do not paste keys into the chat.

### Bringing in Reddit

Reddit cannot be searched automatically ([why](#reddit-google-scholar-ssrn-instagram)). You can still use it:

1. Open the search link the skill gives you.
2. Copy a useful thread, comments included, into a text file. Pasting it into the chat works too.
3. Tell Claude: "Add thread.txt as Reddit evidence, from this link: ..."

Claude can then cite and quote it, and the checker covers it.

### Habits that pay off

- **Read the Coverage section before trusting the answer.** It lists what was searched and what failed. "No evidence found" means little if the main database was down.
- **Look at the evidence type, not the number of links.** One good paper outweighs ten posts repeating it.
- **Ask for full text on the claims you care about.** The source list says whether each source was read in full or only as an abstract.
- **Continue instead of starting over.** "Add to the research in research/momentum" reuses everything already found.

### Common mistakes

- Treating a `PASS` from the checker as proof. It means the citations are real and the quotes match, not that the conclusion is right.
- Asking for "everything about X". A narrower question gives a better report for less.
- Taking stars, likes or views as a sign that something is true.

`python deepsearcher.py tips` lists what is still worth setting up on your machine.

## Setup (all optional)

It works with nothing configured. `doctor` shows what each of these would add. Put keys in environment variables, never in chat.

| Variable or tool | Why |
|---|---|
| `OPENALEX_API_KEY` | **Recommended, free.** See [Best practices](#best-practices) |
| `SEMANTIC_SCHOLAR_API_KEY` | Free on request. Anonymous calls are often refused. [Request](https://www.semanticscholar.org/product/api#api-key-form) |
| yt-dlp | **Recommended.** YouTube search and transcripts. See [Best practices](#best-practices) |
| `YOUTUBE_API_KEY` | Official YouTube search, with dates and likes |
| `gh auth login` or `GITHUB_TOKEN` | Higher GitHub limits |
| `STACKEXCHANGE_KEY` | 10,000 requests a day instead of 300 |
| pdftotext | Lets `fetch` read PDFs. Windows: `winget install --id oschwartz10612.Poppler`; macOS: `brew install poppler`; Debian/Ubuntu: `sudo apt install poppler-utils` |
| `SERPAPI_API_KEY` | Google Scholar through a paid third party |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | Only for apps Reddit has already approved |
| `INSTAGRAM_ACCESS_TOKEN`, `INSTAGRAM_USER_ID` | Hashtag search with an approved Meta app |
| `DEEPSEARCHER_MAILTO` | Sends your email to Crossref for its faster pool |
| `DEEPSEARCHER_CACHE` | Move the 24-hour cache |

### Reddit, Google Scholar, SSRN, Instagram

These four block automation, and any tool that promises otherwise deserves a second look. As checked on 2026-12-23:

- **Reddit** refuses scripts, Claude's WebSearch and WebFetch, and Claude in Chrome. According to press reports, it stopped taking new API sign-ups after 31 October 2026, starts removing unregistered apps on 12 January 2027 and ends public API access in March 2027. The skill prints a search link; you paste the threads that matter and they become checkable evidence like everything else.
- **Google Scholar** opens in Claude in Chrome. The same papers are mostly in OpenAlex, Crossref and Semantic Scholar.
- **SSRN** abstracts come from Crossref. The site itself shows a bot check.
- **Instagram** public profiles can be found with WebSearch.

The full list of fallbacks is in [sources.md](skills/deepsearcher/references/sources.md).

## Compared with other research skills

Based on their skill files and issue trackers in December 2026; they may have changed since.

| | Strong at | Different here |
|---|---|---|
| [last30days](https://github.com/mvanhorn/last30days-skill) | What people are saying right now. Far more social sources, including X and TikTok. **Choose it for trends.** | More scholarly databases, no default time window, never reads browser cookies, a much shorter prompt, report checking |
| [claude-deep-research-skill](https://github.com/199-biotechnologies/claude-deep-research-skill) | Structured pipeline, HTML and PDF reports, evidence files and validators | Its own source adapters, quote and number checks against stored text, no fixed section or word counts, a licence |
| [firecrawl-workflows](https://github.com/firecrawl/firecrawl-workflows) | Scraping hard web pages | No paid service required |
| [ECC deep-research](https://github.com/affaan-m/ECC) | Simple flow, good rules on untrusted pages | No MCP server required, scripted checks |

No benchmark was run between them.

## Troubleshooting

| You see | Do this |
|---|---|
| `openalex rate_limited` | Set the free `OPENALEX_API_KEY`, or wait a few minutes |
| `semanticscholar rate_limited` | Normal without a key; the other databases cover most of it |
| `TLS certificate check failed` | `python -m pip install certifi` (`python3` on macOS and Linux); behind a company proxy set `SSL_CERT_FILE` |
| `python` not found | Use `python3` on macOS and Linux, `py -3` on Windows |
| A tool you just installed is not found | Open a new terminal and restart Claude Code |
| `schema_drift` | The service changed its format. Please open an issue with the `doctor` output |
| `yt-dlp` errors | Update it: `yt-dlp -U` |
| `quote-not-found ... only a snippet is stored` | Run `fetch` on that ref, or `add --text-file` with the text you read |
| `.lock` message | A search was killed. Delete `.lock` in the run folder |
| Few results | Shorten the query; several sources match every word |

## Limitations

- The checker does bookkeeping. It cannot tell whether a source supports a sentence, and it says so.
- A quote is found only if the text was stored. Paywalled papers are often limited to the abstract.
- "Journal" means published in a journal or proceedings. It is not a quality score.
- Injection flags are pattern matching and will miss things.
- Substack search uses an unofficial endpoint. YouTube's terms restrict automated access; yt-dlp is your choice.
- Developed and tested on Windows 11 with Python 3.14. macOS, Linux and older Python versions are supported by design but not yet tested.
- The Google Scholar (SerpAPI), Reddit, Instagram and YouTube Data API adapters are tested against sample data only, not live accounts.

## Privacy

Your queries go to the sources you search. Results stay in your run folder, plus a 24-hour cache that never contains keys and never holds Reddit or Instagram results.

## Tests

```
python -m unittest discover -s tests    # offline
python tests/live_smoke.py              # one live request per keyless source
```

Use `python3` on macOS and Linux.

## Uninstall

`npx skills remove deepsearcher`, or `/plugin uninstall deepsearcher@deepsearcher`, or delete the folder. The cache is in `%LOCALAPPDATA%\deepsearcher` or `~/.cache/deepsearcher`.

## Credits

Ideas, not code, from the four projects above: per-source outcome reporting (last30days), evidence files and citation validation (199-biotechnologies), effort tiers (Firecrawl), untrusted-source rules (ECC). Thanks to the open services that make this possible.

MIT licensed.
