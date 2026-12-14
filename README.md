# Autonomous Website Optimizer — On-page + Technical Agents

Your original single script is split into two independent agents that share
common plumbing (`common.py`). Off-page is **not** built yet, per your call —
`orchestrator.py` has a clear slot to plug it in later.

## Files

| File | What it owns |
|---|---|
| `common.py` | Git clone/push (token masked in all output), stack detection, URL→file mapping (route groups, dynamic routes), CSV parsing, OpenAI call (`OPENAI_MODEL`), live no-JavaScript page fetch, safe file writes that keep line endings, the Next.js `metadata` export, and the run summary. |
| `onpage_agent.py` | 🟢 Title, meta description, keywords, Open Graph, Twitter, JSON-LD (WebPage + publisher Organization, BreadcrumbList, FAQPage only for questions that are on the page), alt-text flags, notes on headings/clarity/answer-first summary/internal links. Next.js: writes the `metadata` export Next.js reads (client pages get a server wrapper). Static HTML: edits `<head>`. |
| `technical_agent.py` | 🔵 `robots.txt` merged with your rules (AI crawlers get a group that keeps your Disallow rules), one sitemap (`app/sitemap.js` on App Router, else `sitemap.xml`), `llms.txt` written from the site's own text, canonical + hreflang, and `TECHNICAL_SEO_REPORT.md` built from a live no-JavaScript fetch. |
| `orchestrator.py` | Clones once, fetches each page live, detects private sites, runs the agents, commits each agent separately with a message listing what changed (nothing is committed when nothing changed), pushes, and prints a JSON summary as the last line. |
| `api.py` | FastAPI wrapper. `POST /run` returns `success`, `changed`, `partial`, `addressed_metrics` and the `summary`, with the GitHub token masked. |

## Safety rules

- **Grounded in the page.** The AI only sees the page's own text and is told not to invent facts. If the AI call fails, the page is skipped; nothing generic is written.
- **No fake schema.** FAQPage is kept only for questions that appear on the page. No HowTo. `dateModified` is the file's last commit date.
- **Never overwrites your files.** An existing sitemap, `llms.txt` or `app/robots.js` that the agent didn't create is left alone and reported.
- **Private sites stay private.** If the site looks like an admin panel or login-only app (homepage title, domain, `noindex`, or HTTP 401/403), the agents don't open it to AI crawlers, and remove AI-crawler rules and `llms.txt` that an earlier run added. Set `FORCE_PUBLIC=1` (or `force_public=1` on `/run`) to override.
- **Dynamic routes** (`blog/[slug]/page.js`) serve many URLs, so per-URL metadata isn't written there; the summary says to use `generateMetadata()`.
- **Reruns are idempotent**: a second run with the same input pushes nothing.

## Honest limitation

Page speed, Core Web Vitals, HTTPS validity, real 404/5xx codes and
client-side rendering **cannot be fixed by editing metadata files**. If a page
builds its content with JavaScript, AI crawlers see little of it; the report
shows the word count without JavaScript for each page so you can see that.
robots.txt, sitemap, llms.txt and canonical feed crawlability and
discoverability, roughly 5–10% of the AI readiness score each, so expect a
small score change from the technical agent alone.

## Run it

```bash
export OPENAI_API_KEY=...
export OPENAI_MODEL=gpt-4o-mini   # any chat model; newer models are supported
export GITHUB_TOKEN=...
export REPO_URL=https://github.com/you/yoursite
export SITE_BASE=https://yoursite.com
export CSV_PATH=seo_report.csv
export AGENTS=onpage,technical   # or just "onpage" / "technical"
python orchestrator.py
```

Or run the API and use the form:

```bash
pip install -r requirements.txt
python api.py   # http://localhost:7860
```

## Next: off-page agent (not built yet)

When you're ready, `off_page_agent.py` would own: backlink profile checks,
citation/NAP consistency, social profile linking, brand-mention monitoring —
none of which are fixed by editing the repo, so it'll mostly be a
research + outreach-recommendation agent rather than a file-writer.
