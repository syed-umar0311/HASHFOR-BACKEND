"""
onpage_agent.py — 🟢 ON-PAGE OPTIMIZATION AGENT

Owns everything that improves the page and its content:
  - Title tag and meta description
  - Keywords / topics
  - Open Graph and Twitter/X tags
  - JSON-LD (WebPage + publisher Organization, BreadcrumbList, and FAQPage
    only when the questions are really on the page)
  - Alt-text flags for images missing it (Next.js), notes on headings,
    content clarity, answer-first summary and internal links (as comments)

Works on Next.js (writes the `metadata` export Next.js actually reads) and on
static HTML sites (edits <head> directly).

Does NOT touch: robots.txt, sitemap, canonical, noindex, redirects,
hreflang — that's technical_agent.py.

Everything the AI writes is grounded in the page's own text, fetched live.
If the AI call fails, the page is skipped — nothing generic is written.
"""
import html as htmllib
import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from common import (
    Row, Context, ask_openai, extract_json, get_site_name, safe_write, url_path,
    ONPAGE_START as START_MARKER, ONPAGE_END as END_MARKER, LDJSON_JSX_RE,
    apply_metadata_export, has_foreign_generate_metadata, git_last_modified,
)

PAGE_TEXT_LIMIT = 6000


# ---------------------------
# LLM: title / meta / schema content / keyword & heading suggestions
# ---------------------------
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def verify_faq(faq: List[Dict], page_text: str) -> List[Dict]:
    """FAQ schema must mirror questions shown on the page (search engines treat
    anything else as spam). Keep only questions whose text is on the page."""
    body = _norm(page_text)
    if not body:
        return []
    kept = []
    for q in faq or []:
        question, answer = (q or {}).get("question", ""), (q or {}).get("answer", "")
        if question and answer and _norm(question) and _norm(question) in body:
            kept.append({"question": question.strip(), "answer": answer.strip()})
    return kept


def generate_onpage_suggestions(row: Row, site_base: str, page_text: str = "") -> Dict[str, object]:
    """AI suggestions for one page. `_llm_ok` is False when the AI call failed;
    callers must then skip the page rather than write anything."""
    site_name = get_site_name(site_base)
    text = (page_text or "").strip()[:PAGE_TEXT_LIMIT]

    prompt = f"""
You are an SEO, GEO (Generative Engine Optimization) and AEO (Answer Engine
Optimization) expert doing on-page optimization only (no technical SEO).

Use ONLY facts stated in the page text below. Never invent products, prices,
dates, awards, locations, statistics or claims. If the page text is empty or
too thin to support a field, return an empty string or empty list for it.

PAGE:
- URL: {row.url}
- Current title: {row.title}
- Current meta description: {row.meta_description}
- Heading order: {row.heading_order} (H1 count: {row.h1_count})
- Word count: {row.word_count}
- Top keywords: {row.top_keywords}
- Audit notes: {row.seo_suggestions}

PAGE TEXT (what a visitor sees):
\"\"\"{text or "(not available)"}\"\"\"

Return ONLY valid JSON:
{{
  "new_title": "50-60 chars, primary keyword near the front, true to the page",
  "new_meta_description": "150-160 chars, summarises the page, ends with a call to action",
  "heading_fixes": "One short paragraph on how H1/H2/H3 should be restructured",
  "content_clarity_notes": "One short paragraph on making the copy clearer and better structured",
  "keywords": ["up to 8 keywords/topics the page is really about, most important first"],
  "answer_first_summary": "2-3 self-contained sentences answering the main question this page answers, using only facts from the page text",
  "extractability_notes": "One short paragraph on splitting the copy into short, self-contained, quotable chunks",
  "entity_type": "The schema.org type the page is about (Organization, Product, Service, Person, Article...) or empty if unclear",
  "entity_attributes": ["up to 6 defining facts stated in the page text"],
  "faq_schema": [
    {{"question": "a question that appears word-for-word on the page", "answer": "its answer as given on the page"}}
  ]
}}
Only include faq_schema items for questions that literally appear in the page text; otherwise return [].
"""
    data = extract_json(ask_openai(prompt, max_tokens=1200)) or {}
    ok = bool(data.get("new_title") and data.get("new_meta_description"))

    data.setdefault("new_title", row.title or "")
    data.setdefault("new_meta_description", row.meta_description or "")
    for key in ("heading_fixes", "content_clarity_notes", "answer_first_summary", "extractability_notes", "entity_type"):
        data[key] = str(data.get(key) or "").strip()
    data["entity_attributes"] = [str(a) for a in (data.get("entity_attributes") or []) if str(a).strip()][:6]
    if not data.get("keywords"):
        raw = re.sub(r":\d+(\.\d+)?%", "", row.top_keywords or "")
        data["keywords"] = [k.strip() for k in re.split(r"[,\|;]", raw) if k.strip()][:8]
    data["keywords"] = [str(k) for k in data["keywords"]][:8]
    data["faq_schema"] = verify_faq(data.get("faq_schema"), text)
    data["_llm_ok"] = ok
    data["_site_name"] = site_name
    return data


def generate_alt_text(row: Row, image_hint: str, site_base: str) -> str:
    prompt = (
        f"Write concise, descriptive, keyword-aware alt text (under 125 characters, no 'image of') "
        f"for an image on this page.\nPage URL: {row.url}\nPage topic keywords: {row.top_keywords}\n"
        f"Image context/filename: {image_hint}\nReturn ONLY the alt text, nothing else."
    )
    text = ask_openai(prompt, max_tokens=60)
    return text.strip().strip('"') or f"{get_site_name(site_base)} — {image_hint or 'page image'}"


# ---------------------------
# Internal links: simple keyword-overlap heuristic across all rows
# ---------------------------
def build_internal_link_suggestions(rows: List[Row]) -> Dict[str, List[str]]:
    def kw_set(r: Row):
        raw = re.sub(r":\d+(\.\d+)?%", "", r.top_keywords or "")
        return {k.strip().lower() for k in re.split(r"[,\|;]", raw) if k.strip()}

    kws = {r.url: kw_set(r) for r in rows}
    suggestions: Dict[str, List[str]] = {}
    for r in rows:
        overlaps = []
        for other in rows:
            if other.url == r.url:
                continue
            shared = kws[r.url] & kws[other.url]
            if shared:
                overlaps.append((len(shared), other.url))
        overlaps.sort(reverse=True)
        suggestions[r.url] = [url for _, url in overlaps[:3]]
    return suggestions


# ---------------------------
# Schema
# ---------------------------
def build_breadcrumb_schema(row: Row, site_base: str) -> Dict:
    """BreadcrumbList derived from the URL path segments (no extra data needed)."""
    site_name = get_site_name(site_base)
    segments = [seg for seg in url_path(row.url).strip("/").split("/") if seg]

    items = [{"@type": "ListItem", "position": 1, "name": site_name, "item": site_base}]
    accumulated = site_base.rstrip("/")
    for i, seg in enumerate(segments, start=2):
        accumulated += f"/{seg}"
        label = seg.replace("-", " ").replace("_", " ").title()
        items.append({"@type": "ListItem", "position": i, "name": label, "item": accumulated})

    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": items}


def build_schemas(row: Row, s: Dict, site_base: str, date_modified: Optional[str] = None) -> List[str]:
    """JSON-LD strings: WebPage (+ publisher Organization), BreadcrumbList, and
    FAQPage only for questions verified on the page. No HowTo: it must mirror
    visible step-by-step content, and Google no longer shows it."""
    site_name = get_site_name(site_base)
    webpage_schema = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "url": row.url,
        "name": s.get("new_title") or row.title,
        "description": s.get("new_meta_description") or row.meta_description,
        "publisher": {"@type": "Organization", "name": site_name, "url": site_base},
        "speakable": {
            "@type": "SpeakableSpecification",
            "xpath": ["/html/head/title", "/html/head/meta[@name='description']/@content"],
        },
    }
    if date_modified:
        # The file's last commit date — when the content itself last changed.
        webpage_schema["dateModified"] = date_modified
    if s.get("entity_type"):
        webpage_schema["about"] = {"@type": s["entity_type"], "name": site_name}
        if s.get("entity_attributes"):
            webpage_schema["about"]["description"] = "; ".join(s["entity_attributes"])

    schemas = [webpage_schema, build_breadcrumb_schema(row, site_base)]
    if s.get("faq_schema"):
        schemas.append({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {"@type": "Question", "name": q["question"],
                 "acceptedAnswer": {"@type": "Answer", "text": q["answer"]}}
                for q in s["faq_schema"]
            ],
        })
    return [json.dumps(sc, ensure_ascii=False, separators=(",", ":")) for sc in schemas]


def schema_type_names(row: Row, s: Dict, site_base: str) -> List[str]:
    return [json.loads(j)["@type"] for j in build_schemas(row, s, site_base)]


# ---------------------------
# Next.js: JSX injection
# ---------------------------
def _template_literal(text: str) -> str:
    """Make a JSON string safe inside a JS template literal AND inside <script>."""
    text = text.replace("</", "<\\/")        # can't close the <script> early
    text = text.replace("\\", "\\\\")        # keep JSON escapes like \" intact
    return text.replace("`", "\\`").replace("${", "\\${")


def build_script_jsx(row: Row, s: Dict, site_base: str, date_modified: Optional[str] = None) -> str:
    return "\n".join(
        f'<script type="application/ld+json" dangerouslySetInnerHTML={{{{ __html: `{_template_literal(j)}` }}}} />'
        for j in build_schemas(row, s, site_base, date_modified)
    )


def _find_balanced_return_span(content: str):
    """Find the return(...) whose JSX payload is the page's actual root render:
    the `return (` with the largest balanced-paren span.
    Returns (return_start, jsx_start, jsx_end) or None."""
    best = None
    for m in re.finditer(r"return\s*\(", content):
        jsx_start = m.end()
        depth = 1
        i = jsx_start
        while i < len(content) and depth > 0:
            if content[i] == "(":
                depth += 1
            elif content[i] == ")":
                depth -= 1
            i += 1
        if depth != 0:
            continue  # unbalanced — skip rather than risk corrupting the file
        jsx_end = i - 1
        span = jsx_end - jsx_start
        if best is None or span > best[3]:
            best = (m.start(), jsx_start, jsx_end, span)
    return None if best is None else best[:3]


def inject_scripts(content: str, script_jsx: str) -> Optional[str]:
    """Insert JSON-LD <script> tags as children of the page's JSX root, wrapped
    in one Fragment. Idempotent. Returns None if the return can't be found."""
    span = _find_balanced_return_span(content)
    if not span:
        return None
    return_start, jsx_start, jsx_end = span

    original_jsx = LDJSON_JSX_RE.sub("", content[jsx_start:jsx_end]).strip()
    if original_jsx.startswith("<>") and original_jsx.endswith("</>"):
        original_jsx = original_jsx[2:-3].strip()
    new_jsx = f"<>\n{script_jsx}\n{original_jsx}\n</>"
    return content[:return_start] + f"return (\n  {new_jsx}\n)" + content[jsx_end + 1:]


ALT_TODO = "/* TODO(onpage-agent): missing alt text */"


def annotate_missing_alt(content: str) -> str:
    """Flag simple <img> tags with no alt attribute. The comment goes before the
    closing `/>` or `>` so the JSX stays valid. Tags containing {expressions}
    are left alone: a `>` inside them would make the match unreliable."""
    def add_marker(m):
        tag = m.group(0)
        if "alt=" in tag or "{" in tag or ALT_TODO in tag:
            return tag
        if tag.endswith("/>"):
            return tag[:-2].rstrip() + f" {ALT_TODO} />"
        return tag[:-1].rstrip() + f" {ALT_TODO}>"
    return re.sub(r"<img\b[^>]*>", add_marker, content)


def build_onpage_block(s: Dict, row: Row, site_base: str, internal_links: List[str]) -> str:
    def esc(v: str) -> str:
        return (v or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()

    def comment(v: str) -> str:
        return (v or "").replace("\n", " ").replace("*/", "* /").strip()

    title, desc = esc(s["new_title"]), esc(s["new_meta_description"])
    keywords_js = ",\n    ".join(f'"{esc(k)}"' for k in s["keywords"])
    site_name = get_site_name(site_base)
    links_comment = ", ".join(internal_links) if internal_links else "none found"

    # No `images`: Next.js adds opengraph-image / twitter-image files from the
    # app folder automatically, and a made-up image URL would 404.
    # Not exported: Next.js only reads `export const metadata`, which
    # common.apply_metadata_export() builds from this object.
    return f"""{START_MARKER}
// 🟢 ON-PAGE: title, meta description, keywords, Open Graph, Twitter tags
// Suggested internal links for this page: {comment(links_comment)}
// Heading structure notes: {comment(s['heading_fixes'])}
// Content clarity notes: {comment(s['content_clarity_notes'])}
// Answer-first summary — lead the page/section with this: {comment(s.get('answer_first_summary', ''))}
// Extractability notes: {comment(s.get('extractability_notes', ''))}
const onPageMetadata = {{
  title: "{title}",
  description: "{desc}",
  keywords: [
    {keywords_js}
  ],
  openGraph: {{
    title: "{title}",
    description: "{desc}",
    url: "{esc(row.url)}",
    siteName: "{esc(site_name)}",
    type: "website"
  }},
  twitter: {{
    card: "summary_large_image",
    title: "{title}",
    description: "{desc}"
  }}
}};
{END_MARKER}
"""


def apply_next(file: Path, row: Row, s: Dict, ctx: Context, internal_links: List[str]) -> List[str]:
    """Returns what changed (empty list if nothing)."""
    original = file.read_text(encoding="utf-8")
    content = original
    done = []
    notes = []

    if has_foreign_generate_metadata(content):
        notes.append("page uses generateMetadata(); title/description not written — merge by hand")
    else:
        block = build_onpage_block(s, row, ctx.site_base, internal_links)
        pattern = re.compile(rf"{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}\n?", re.DOTALL)
        content = pattern.sub(lambda _m: block, content) if pattern.search(content) else block + "\n" + content
        content, problem = apply_metadata_export(content)
        if problem:
            notes.append(problem)
        else:
            done += ["title", "meta description", "keywords", "Open Graph", "Twitter card"]

    date_modified = git_last_modified(file, ctx.repo_dir)
    injected = inject_scripts(content, build_script_jsx(row, s, ctx.site_base, date_modified))
    if injected is None:
        notes.append("could not find the page's JSX return — JSON-LD not added")
    else:
        content = injected
        done.append("JSON-LD: " + ", ".join(schema_type_names(row, s, ctx.site_base)))

    content = annotate_missing_alt(content).replace("\r\n", "\n")
    if not safe_write(file, original, content):
        return []
    for n in notes:
        ctx.summary.warn(f"{row.url}: {n}")
    return done


# ---------------------------
# Static HTML: edit <head>
# ---------------------------
STATIC_START = "<!-- hashfor:onpage:start -->"
STATIC_END = "<!-- hashfor:onpage:end -->"
_STATIC_BLOCK_RE = re.compile(r"[ \t]*" + re.escape(STATIC_START) + r".*?" + re.escape(STATIC_END) + r"[ \t]*\n?", re.DOTALL)
# Tags our block replaces; existing copies are removed so there is one of each.
_REPLACED_META_RE = re.compile(
    r"[ \t]*<meta\s[^>]*(?:name\s*=\s*[\"'](?:description|twitter:[^\"']*)[\"']|property\s*=\s*[\"']og:[^\"']*[\"'])[^>]*>[ \t]*\n?",
    re.IGNORECASE,
)


def build_static_block(s: Dict, row: Row, site_base: str, date_modified: Optional[str]) -> str:
    a = lambda v: htmllib.escape(v or "", quote=True)
    title, desc = s["new_title"], s["new_meta_description"]
    lines = [
        STATIC_START,
        f'<meta name="description" content="{a(desc)}">',
        f'<meta property="og:type" content="website">',
        f'<meta property="og:title" content="{a(title)}">',
        f'<meta property="og:description" content="{a(desc)}">',
        f'<meta property="og:url" content="{a(row.url)}">',
        f'<meta property="og:site_name" content="{a(get_site_name(site_base))}">',
        f'<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{a(title)}">',
        f'<meta name="twitter:description" content="{a(desc)}">',
    ]
    for j in build_schemas(row, s, site_base, date_modified):
        safe = j.replace("</", "<\\/")  # never let the JSON close the <script> early
        lines.append('<script type="application/ld+json">' + safe + "</script>")
    lines.append(STATIC_END)
    return "\n".join("    " + l for l in lines) + "\n"


def apply_static(file: Path, row: Row, s: Dict, ctx: Context) -> List[str]:
    original = file.read_text(encoding="utf-8")
    if not re.search(r"</head\s*>", original, re.IGNORECASE):
        ctx.summary.warn(f"{row.url}: {file.name} has no </head> — not edited")
        return []
    # Keep our block where it is (so the agents don't keep swapping places);
    # a placeholder marks the spot while competing tags are removed.
    had_block = bool(_STATIC_BLOCK_RE.search(original))
    content = _STATIC_BLOCK_RE.sub(lambda _m: "\x00HASHFOR_ONPAGE\x00\n", original, count=1)
    content = _REPLACED_META_RE.sub("", content)
    title_html = htmllib.escape(s["new_title"], quote=False)
    if re.search(r"<title\b[^>]*>.*?</title>", content, re.IGNORECASE | re.DOTALL):
        content = re.sub(r"(<title\b[^>]*>).*?(</title>)", lambda m: m.group(1) + title_html + m.group(2),
                         content, count=1, flags=re.IGNORECASE | re.DOTALL)
    else:
        content = re.sub(r"</head\s*>", f"    <title>{title_html}</title>\n</head>", content, count=1, flags=re.IGNORECASE)
    block = build_static_block(s, row, ctx.site_base, git_last_modified(file, ctx.repo_dir))
    if had_block:
        content = content.replace("\x00HASHFOR_ONPAGE\x00\n", block, 1)
    else:
        content = re.sub(r"(\s*)</head\s*>", lambda m: "\n" + block + "</head>", content, count=1, flags=re.IGNORECASE)
    if not safe_write(file, original, content):
        return []
    return ["title", "meta description", "Open Graph", "Twitter card",
            "JSON-LD: " + ", ".join(schema_type_names(row, s, ctx.site_base))]


# ---------------------------
# Run
# ---------------------------
def apply(file: Path, row: Row, s: Dict, ctx: Context, internal_links: List[str]) -> List[str]:
    if ctx.stack == "next":
        return apply_next(file, row, s, ctx, internal_links)
    return apply_static(file, row, s, ctx)


def run_onpage_agent(rows: List[Row], ctx: Context):
    print("\n🟢 ON-PAGE AGENT — starting")
    summary = ctx.summary
    summary.agent("onpage")
    if ctx.private_reason:
        summary.agent("onpage")["ran"] = False
        summary.warn(f"On-page agent skipped: this looks like a private site ({ctx.private_reason}). "
                     "Set FORCE_PUBLIC=1 if it really should be visible to AI search.")
        return
    internal_link_map = build_internal_link_suggestions(rows)
    for i, row in enumerate(rows, 1):
        target = ctx.url_to_file.get(row.url)
        if not target:
            summary.page_skipped("onpage", row.url, ctx.unmapped.get(row.url, "no source file found for this URL"))
            continue
        print(f"[{i}/{len(rows)}] 🟢 On-page: {row.url}")
        live = ctx.live.get(row.url) or {}
        s = generate_onpage_suggestions(row, ctx.site_base, live.get("text", ""))
        if not s["_llm_ok"]:
            summary.page_skipped("onpage", row.url, "AI suggestions failed — nothing written for this page")
            continue
        changes = apply(target, row, s, ctx, internal_link_map.get(row.url, []))
        if changes:
            summary.page_changed("onpage", row.url, changes)
            summary.address("structured_data", "topical_semantic_entity")
        else:
            summary.page_skipped("onpage", row.url, "no change needed or the file could not be edited safely")
    print("🟢 ON-PAGE AGENT — done")
