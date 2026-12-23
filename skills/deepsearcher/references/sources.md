# Sources: what works, and the fallback for each

Last checked by hand: 2026-12-23. Services change, so trust `doctor` over this page.

## No key needed

| Source | Gives | Know before you use it |
|---|---|---|
| openalex | papers, abstracts, citations, retraction flag | Anonymous users on one network share a small daily budget and are refused under load. A free `OPENALEX_API_KEY` fixes both. |
| crossref | DOI metadata for most publishers | Many records have no abstract. `DEEPSEARCHER_MAILTO` opts in to their politer pool (sends that address to Crossref). |
| ssrn | SSRN titles, abstracts, dates | Comes from Crossref (DOI prefix 10.2139). See below for full text. |
| arxiv | preprints; `fetch` reads the HTML version | One request per 3 seconds is enforced. |
| semanticscholar | papers, citations | Often answers 429 without `SEMANTIC_SCHOLAR_API_KEY`. |
| europepmc (alias pubmed) | PubMed plus life-science preprints, study type, retractions | `fetch` reads open-access full text. |
| wikipedia | background, terms | Date is the last edit. Follow its citations; do not rest a claim on it. |
| github, github_issues | projects; bug reports and complaints | Date on projects is the last push. Falls back to your `gh` login when the anonymous limit is hit. |
| stackexchange | questions; `fetch` adds top answers | 300 requests a day without a key. Choose with `--se-site`. |
| hackernews | stories; `fetch` adds comments | Matches all words, so keep queries short. |
| lemmy | Reddit-like communities | `LEMMY_INSTANCE` changes the server. Smaller and more technical than Reddit. |
| bluesky | posts | Ranked by engagement, so relevance is weak. |
| substack | posts across publications | Unofficial endpoint, may break. `--substack-pub` searches one archive. Paid posts give a preview only (`audience`). |
| youtube | videos; `fetch` stores the transcript and date | Needs yt-dlp, or `YOUTUBE_API_KEY` for search. YouTube's terms restrict automated access; the API key is the sanctioned route. |

## Reddit

Closed to almost every automatic route:

- WebSearch refuses `allowed_domains: ["reddit.com"]`, a `site:reddit.com` query returns other sites, and WebFetch cannot open it.
- Claude in Chrome refused reddit.com when tested. If a tool refuses, do not try another way in.
- Per press reports: RSS ended in November 2026, new API sign-ups closed after 2026-10-31, unregistered apps start losing access on 2027-01-12, and public API access ends in March 2027.

Routes, in order:

1. An app that Reddit already approved: set `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`, then `--sources reddit`, optionally `--subreddit NAME`. Until March 2027.
2. A Reddit connector (MCP) the user has set up. Store results with `add --access mcp`.
3. The user. Give them the search link the CLI prints and say which threads or subreddits would help. They paste or save the text; store it with `add --source reddit --tier community --access user-provided --text-file thread.txt`.
4. Neighbours: `hackernews`, `lemmy`, `stackexchange`, `github_issues`. Say in the report that Reddit itself was not seen.

## Google Scholar

No API, and it blocks scripts. Most of its papers are in OpenAlex, Crossref and Semantic Scholar; it is still better for theses, books and full-text matching.

1. `--sources openalex,crossref,semanticscholar`.
2. Claude in Chrome: open the printed link, read the page text, and look the papers up by title with `search` so they enter the store with proper metadata. If a CAPTCHA appears, stop and let the user decide.
3. `SERPAPI_API_KEY`: a paid third party that scrapes Google. The user should decide whether that is acceptable.

## SSRN full text

Search works. ssrn.com shows a bot check to scripts and to automated Chrome; do not try to pass it. Look for an open copy (`extra.pdf`, NBER, arXiv, the author's page), or ask the user to download the paper, then extract its text and `add --text-file`.

## Instagram

1. WebSearch with `allowed_domains: ["instagram.com"]` finds public profiles; WebFetch can read some of them. Store with `add --source instagram --tier social --access websearch`.
2. Claude in Chrome in the user's own signed-in session, if they agree and the tool allows it. Read what is on screen; no bulk collection. Never sign in for them.
3. `INSTAGRAM_ACCESS_TOKEN` and `INSTAGRAM_USER_ID` from an approved Meta app with a business account: hashtag search, at most 30 hashtags a week.

Expect little: posts are mostly images and promotion.

## X, TikTok, LinkedIn, news

No adapter. Use WebSearch, or a connector the user has, and store with `add`.

## Status words

`ok`, `empty` (worked, nothing matched), `partial` (some queries or items failed), `rate_limited`, `needs_setup`, `auth`, `blocked`, `timeout`, `unreachable`, `schema_drift` (the service changed its format; please open an issue), `error`.
