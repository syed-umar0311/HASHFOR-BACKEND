"""
common.py — shared plumbing for all optimization agents.

Nothing in here does any "optimizing" itself. It's the stuff every
agent needs: repo cloning, stack detection, URL->file mapping,
CSV parsing, an OpenAI call wrapper, live-page fetching, safe file
writes, the Next.js metadata export, and the run summary.
"""
import csv
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import openai
import requests

# ---------------------------
# Environment Configuration
# ---------------------------
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL") or "gpt-4o-mini"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
REPO_URL = os.getenv("REPO_URL")
BRANCH = os.getenv("BRANCH", "main")
SITE_BASE = os.getenv("SITE_BASE", "")
CSV_PATH = os.getenv("CSV_PATH", "seo_report.csv")
GIT_USERNAME = os.getenv("GIT_USERNAME", "SEO-Auto-Fix-Bot")
GIT_EMAIL = os.getenv("GIT_EMAIL", "seo-bot@example.com")
# Set to 1 to run the agents even on a site that looks private (admin panel, login-only app).
FORCE_PUBLIC = os.getenv("FORCE_PUBLIC", "").strip().lower() in ("1", "true", "yes")

# Printed on the last line of the orchestrator's stdout; api.py parses it.
SUMMARY_PREFIX = "HASHFOR_SUMMARY:"

# Markers the agents use inside Next.js page files.
ONPAGE_START = "// ONPAGE-AUTO-FIX-START"
ONPAGE_END = "// ONPAGE-AUTO-FIX-END"
TECH_START = "// TECHNICAL-CANONICAL-START"
TECH_END = "// TECHNICAL-CANONICAL-END"
EXPORT_START = "// HASHFOR-METADATA-EXPORT-START"
EXPORT_END = "// HASHFOR-METADATA-EXPORT-END"
BASE_METADATA_CONST = "__hashforBaseMetadata"

# Our generated JSON-LD tags in JSX:  dangerouslySetInnerHTML={{ __html: `...` }}
LDJSON_JSX_RE = re.compile(
    r'\s*<script\s+type="application/ld\+json"\s+dangerouslySetInnerHTML=\{\{\s*__html:\s*`.*?`\s*\}\}\s*/>',
    re.DOTALL | re.IGNORECASE,
)


def require_env():
    if not OPENAI_API_KEY:
        raise SystemExit("❌ OPENAI_API_KEY environment variable is required")
    if not GITHUB_TOKEN or not REPO_URL:
        raise SystemExit("❌ GITHUB_TOKEN and REPO_URL environment variables are required")
    openai.api_key = OPENAI_API_KEY


def authed_repo_url() -> str:
    url = REPO_URL
    if url.startswith("https://") and "@" not in url and GITHUB_TOKEN:
        url = url.replace("https://", f"https://{GITHUB_TOKEN}:x-oauth-basic@")
    return url


def mask_secrets(text) -> str:
    """Remove the GitHub token from anything that gets printed or returned to the browser."""
    s = str(text or "")
    if GITHUB_TOKEN:
        s = s.replace(GITHUB_TOKEN, "***")
    # Any other credentials embedded in a URL (https://user:secret@host)
    return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1***@", s)


# ---------------------------
# Small helpers
# ---------------------------
def get_site_name(site_base: str) -> str:
    try:
        parsed = urlparse(site_base)
        domain = parsed.netloc or parsed.path
        domain = domain.replace("www.", "")
        site_name = domain.split(".")[0]
        return site_name.title() if site_name else "Website"
    except Exception:
        return "Website"


def get_domain_from_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        domain = parsed.netloc or parsed.path
        return domain.replace("www.", "")
    except Exception:
        return "website.com"


def url_path(url: str) -> str:
    """'/about' for https://site.com/about/ ; '/' for the homepage."""
    p = urlparse(url if "://" in url else "https://" + url).path.strip("/")
    return "/" + p if p else "/"


def run(cmd: List[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    print("$", mask_secrets(" ".join(cmd)))
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.stdout.strip():
        print(mask_secrets(result.stdout))
    if result.stderr.strip():
        print(mask_secrets(result.stderr))
    if result.returncode != 0:
        # The masked command, so a traceback can't leak the token either.
        raise subprocess.CalledProcessError(result.returncode, mask_secrets(" ".join(cmd)))
    return result


def write_text_keep_newlines(file: Path, text: str):
    """Write with the file's existing line endings (CRLF or LF), so an edit
    never turns into a whole-file line-ending diff. New files get LF."""
    newline = "\n"
    if file.exists() and b"\r\n" in file.read_bytes()[:65536]:
        newline = "\r\n"
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file, "w", encoding="utf-8", newline=newline) as f:
        f.write(text.replace("\r\n", "\n"))


def remove_block(content: str, start: str, end: str) -> str:
    """Remove a marker block and the blank lines around it, so repeated runs
    don't accumulate empty lines."""
    return re.sub(rf"\n*{re.escape(start)}.*?{re.escape(end)}\n*", "\n\n", content, flags=re.DOTALL)


def safe_write(file: Path, original: str, updated: Optional[str]) -> bool:
    """Write `updated` if it is a real, non-truncated change. Returns True if the file changed."""
    if not updated:
        print(f"⚠️  Fix failed, keeping original: {file}")
        return False
    if original and len(updated.splitlines()) < len(original.splitlines()) * 0.5:
        print(f"⚠️  Suspiciously short output for {file}, keeping original")
        return False
    if updated == original:
        return False
    write_text_keep_newlines(file, updated)
    print(f"✅ File written: {file}")
    return True


def ask_openai(prompt: str, system: str = "You are an SEO, GEO, and AEO expert.", max_tokens: int = 800) -> str:
    """One chat completion with the model from OPENAI_MODEL.

    Uses max_completion_tokens and no temperature, which newer (reasoning)
    models require. Reasoning models spend part of the budget on thinking,
    so the budget is raised well above the visible output we need."""
    try:
        resp = openai.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            max_completion_tokens=max(max_tokens * 4, 2000),
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print("OpenAI error:", e)
        return ""


def extract_json(text: str) -> Optional[dict]:
    """Best-effort JSON extraction from an LLM response."""
    if not text:
        return None
    cleaned = re.sub(r"```json\s*", "", text)
    cleaned = re.sub(r"\s*```", "", cleaned)
    m = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if m:
        cleaned = m.group(0)
    cleaned = re.sub(r",\s*}", "}", cleaned)
    cleaned = re.sub(r",\s*]", "]", cleaned)
    try:
        return json.loads(cleaned)
    except Exception as e:
        print(f"❌ JSON parsing failed: {e}")
        return None


# ---------------------------
# Live page fetch: what a crawler that does NOT run JavaScript sees
# ---------------------------
# Text a crawler reads from the HTML: everything except code and markup-only
# elements. Hidden elements (collapsed FAQ accordions) and <noscript> content
# are still in the HTML, and crawlers read them, so they count.
_SKIP_TAGS = {"script", "style", "template", "svg", "head"}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip_depth = 0
        self.stack: List[str] = []  # open elements

    def handle_starttag(self, tag, attrs):
        if tag in _VOID_TAGS:
            return
        self.stack.append(tag)
        if tag in _SKIP_TAGS:
            self.skip_depth += 1

    def handle_endtag(self, tag):
        # Pop up to the matching open tag, so unclosed tags (<p>, <li>) can't
        # leave the skip depth wrong. Stray end tags are ignored.
        if tag in _VOID_TAGS or tag not in self.stack:
            return
        while self.stack:
            t = self.stack.pop()
            if t in _SKIP_TAGS:
                self.skip_depth -= 1
            if t == tag:
                break

    def handle_data(self, data):
        if self.skip_depth == 0 and data.strip():
            self.parts.append(data.strip())


def visible_text(html: str) -> str:
    """Text a crawler reads from the HTML: no script/style/template/svg/head content."""
    p = _VisibleText()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        pass
    return re.sub(r"\s+", " ", " ".join(p.parts)).strip()


def _is_public_host(url: str) -> bool:
    host = urlparse(url).hostname or ""
    if not host:
        return False
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except Exception:
        return False
    return True


def fetch_live(url: str, timeout: int = 15) -> Dict:
    """Plain HTTP GET, no JavaScript. Returns {status, content_type, html, text, words}.
    status is None when the page could not be fetched at all."""
    out = {"status": None, "content_type": "", "html": "", "text": "", "words": 0}
    if not url.startswith(("http://", "https://")) or not _is_public_host(url):
        return out
    try:
        r = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0 (compatible; HashforAgent/1.0)"})
        out["status"] = r.status_code
        out["content_type"] = r.headers.get("Content-Type", "")
        if r.ok and "html" in out["content_type"].lower():
            out["html"] = r.text[:3_000_000]
            out["text"] = visible_text(out["html"])
            out["words"] = len(out["text"].split())
    except Exception as e:
        print(f"   ⚠️  Could not fetch {url}: {e}")
    return out


PRIVATE_TITLE_RE = re.compile(r"\b(admin|dashboard|log ?in|sign ?in|back ?office|internal|portal)\b", re.I)


def detect_private_site(rows: List["Row"], site_base: str, homepage: Optional[Dict] = None) -> Optional[str]:
    """Returns a reason string if the site looks like a private app (admin panel,
    login-only tool) that should NOT be opened to AI crawlers, else None."""
    if FORCE_PUBLIC:
        return None
    home = next((r for r in rows if url_path(r.url) == "/"), rows[0] if rows else None)
    if homepage and homepage.get("status") in (401, 403):
        return f"the homepage returns HTTP {homepage['status']} (login or deployment protection)"
    if home and "noindex" in (home.robots_meta or "").lower():
        return "the homepage is marked noindex"
    if home and PRIVATE_TITLE_RE.search(home.title or ""):
        return f"the homepage title (\"{home.title}\") looks like a private admin/app screen"
    if PRIVATE_TITLE_RE.search(urlparse(site_base).netloc or ""):
        return "the domain name looks like a private admin/app"
    return None


# ---------------------------
# Data structures
# ---------------------------
@dataclass
class Row:
    url: str
    title: str = ""
    meta_description: str = ""
    h1_count: int = 0
    heading_order: str = ""
    missing_alt_tags: int = 0
    total_images: int = 0
    canonical_tag: str = ""
    robots_meta: str = ""
    viewport_present: str = ""
    schema_types: str = ""
    opengraph_tags: int = 0
    twitter_tags: int = 0
    word_count: int = 0
    readability_score: float = 0.0
    grammar_errors: int = 0
    text_to_html_ratio: float = 0.0
    top_keywords: str = ""
    seo_score: int = 0
    seo_suggestions: str = ""
    internal_links: int = 0   # used for orphan-page detection (AI Discoverability)
    external_links: int = 0


@dataclass
class Context:
    site_base: str
    repo_dir: Path
    stack: str
    url_to_file: Dict[str, Path] = field(default_factory=dict)
    is_app_router: bool = False
    # url -> fetch_live() result, filled once by the orchestrator
    live: Dict[str, Dict] = field(default_factory=dict)
    # url -> why it has no editable source file (shown in the run summary)
    unmapped: Dict[str, str] = field(default_factory=dict)
    private_reason: Optional[str] = None
    summary: "RunSummary" = None


class RunSummary:
    """What actually happened in this run. Printed as JSON for api.py / the dashboard."""

    def __init__(self):
        self.data = {
            "stack": "",
            "app_router": False,
            "private_site": False,
            "private_reason": "",
            "agents": {},
            "rendering": [],
            "warnings": [],
            "addressed_metrics": [],
            "changed": False,
        }

    def agent(self, name: str) -> Dict:
        return self.data["agents"].setdefault(name, {
            "ran": True, "pages_changed": [], "pages_skipped": [], "site_files": [],
            "committed": False, "commit_message": "",
        })

    def page_changed(self, agent: str, url: str, what: List[str]):
        self.agent(agent)["pages_changed"].append({"url": url, "changes": what})

    def page_skipped(self, agent: str, url: str, reason: str):
        print(f"   ⏭️  [{agent}] {url}: {reason}")
        self.agent(agent)["pages_skipped"].append({"url": url, "reason": reason})

    def site_file(self, agent: str, path: str, what: str):
        self.agent(agent)["site_files"].append({"file": path, "change": what})

    def warn(self, msg: str):
        print(f"⚠️  {msg}")
        if msg not in self.data["warnings"]:
            self.data["warnings"].append(msg)

    def address(self, *metrics: str):
        for m in metrics:
            if m not in self.data["addressed_metrics"]:
                self.data["addressed_metrics"].append(m)

    def emit(self):
        self.data["changed"] = any(a.get("committed") for a in self.data["agents"].values())
        print(SUMMARY_PREFIX + json.dumps(self.data, ensure_ascii=False))


# ---------------------------
# CSV parsing
# ---------------------------
def parse_csv(path: str) -> List[Row]:
    rows: List[Row] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            rows.append(
                Row(
                    url=r["url"],
                    title=r.get("title", ""),
                    meta_description=r.get("meta_description", ""),
                    h1_count=int(r.get("h1_count", 0) or 0),
                    heading_order=r.get("heading_order", ""),
                    missing_alt_tags=int(r.get("missing_alt_tags", 0) or 0),
                    total_images=int(r.get("total_images", 0) or 0),
                    canonical_tag=r.get("canonical_tag", ""),
                    robots_meta=r.get("robots_meta", ""),
                    viewport_present=r.get("viewport_present", ""),
                    schema_types=r.get("schema_types", ""),
                    opengraph_tags=int(r.get("opengraph_tags", 0) or 0),
                    twitter_tags=int(r.get("twitter_tags", 0) or 0),
                    word_count=int(r.get("word_count", 0) or 0),
                    readability_score=float(r.get("readability_score", 0) or 0.0),
                    grammar_errors=int(r.get("grammar_errors", 0) or 0),
                    text_to_html_ratio=float(r.get("text_to_html_ratio", 0) or 0.0),
                    top_keywords=r.get("top_keywords", ""),
                    seo_score=int(r.get("seo_score", 0) or 0),
                    seo_suggestions=r.get("seo_suggestions", ""),
                    internal_links=int(r.get("internal_links", 0) or 0),
                    external_links=int(r.get("external_links", 0) or 0),
                )
            )
    return rows


# ---------------------------
# Repo + stack detection
# ---------------------------
def clone_repo(workdir: Path):
    if workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
    run(["git", "clone", "-b", BRANCH, authed_repo_url(), str(workdir)])


def detect_stack(repo_dir: Path) -> Tuple[str, bool]:
    pkg = repo_dir / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        if "next" in deps:
            if (repo_dir / "app").exists() or (repo_dir / "src/app").exists():
                return "next", True
            return "next", False
    if (repo_dir / "_config.yml").exists():
        return "jekyll", False
    return "static", False


def base_dir_for(ctx: Context) -> str:
    if ctx.is_app_router:
        return "src/app" if (ctx.repo_dir / "src/app").exists() else "app"
    return "src/pages" if (ctx.repo_dir / "src/pages").exists() else "pages"


PAGE_FILES = ["page.tsx", "page.jsx", "page.js", "index.tsx", "index.jsx", "index.js"]


def resolve_page_path(base_dir: str, url: str, repo_dir: Path, site_base: str) -> Optional[Path]:
    """The file that renders `url`, or None. Understands App Router route
    groups, e.g. app/(marketing)/about/page.js serves /about."""
    path = url_path(url).strip("/")
    root = repo_dir / base_dir
    if not root.exists():
        return None
    direct = root / path if path else root
    for name in PAGE_FILES:
        if (direct / name).exists():
            return direct / name
    # Route groups "(group)" are not part of the URL; dynamic segments
    # "[slug]", "[...slug]" and "[[...slug]]" match any value. Static routes win.
    wanted = [s for s in path.split("/") if s]
    best = None
    for name in PAGE_FILES:
        for candidate in root.rglob(name):
            if "node_modules" in candidate.parts:
                continue
            rel = candidate.parent.relative_to(root).parts
            segs = [s for s in rel if not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
            score = _route_match(segs, wanted)
            if score is not None and (best is None or score > best[0]):
                best = (score, candidate)
    return best[1] if best else None


def _route_match(segs: List[str], wanted: List[str]) -> Optional[int]:
    """Score how well route folders match URL segments (higher = more
    specific), or None if they don't match."""
    score, i = 0, 0
    for k, seg in enumerate(segs):
        if seg.startswith("[[...") or seg.startswith("[..."):
            if k != len(segs) - 1:
                return None
            rest = len(wanted) - i
            if rest < (0 if seg.startswith("[[") else 1):
                return None
            return score
        if i >= len(wanted):
            return None
        if seg.startswith("[") and seg.endswith("]"):
            score += 1
        elif seg == wanted[i]:
            score += 2
        else:
            return None
        i += 1
    return score if i == len(wanted) else None


STATIC_ROOTS = ["", "public", "docs", "site", "www"]


def resolve_static_path(url: str, repo_dir: Path) -> Optional[Path]:
    path = url_path(url).strip("/")
    for root in STATIC_ROOTS:
        base = repo_dir / root if root else repo_dir
        candidates = [base / "index.html"] if not path else [
            base / path if path.endswith(".html") else base / f"{path}.html",
            base / path / "index.html",
        ]
        for c in candidates:
            if c.exists() and c.is_file():
                return c
    return None


def map_urls_to_files(rows: List[Row], ctx: Context) -> Dict[str, Path]:
    """URL -> the file to edit. A dynamic route (blog/[slug]/page.js) serves
    many URLs, so one URL's title/canonical must not be written into it: those
    are left out and explained in ctx.unmapped."""
    mapping = {}
    for row in rows:
        if ctx.stack == "next":
            target = resolve_page_path(base_dir_for(ctx), row.url, ctx.repo_dir, ctx.site_base)
            if target and any(p.startswith("[") for p in target.relative_to(ctx.repo_dir).parts):
                ctx.unmapped[row.url] = (f"served by the dynamic route {target.relative_to(ctx.repo_dir).as_posix()}, "
                                         "which renders many URLs — set per-URL metadata with generateMetadata() there")
                continue
        else:
            target = resolve_static_path(row.url, ctx.repo_dir)
        if target:
            mapping[row.url] = target
    return mapping


def git_last_modified(file: Path, repo_dir: Path) -> Optional[str]:
    """ISO date of the last commit that touched `file` (the content's real age)."""
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", str(file.relative_to(repo_dir))],
            cwd=repo_dir, capture_output=True, text=True,
        ).stdout.strip()
        return out[:10] or None
    except Exception:
        return None


# ---------------------------
# Next.js: client pages and the metadata export
# ---------------------------
def is_client_component(content: str) -> bool:
    head = re.sub(r"^(\s|//[^\n]*\n|/\*.*?\*/)*", "", content, flags=re.DOTALL)
    return head.startswith(('"use client"', "'use client'"))


def _default_export_takes_no_props(content: str) -> Optional[bool]:
    """True if the page's default export is a component with no parameters,
    False if it takes props, None if we can't tell."""
    m = re.search(r"export\s+default\s+(?:async\s+)?function\s*\w*\s*\(([^)]*)\)", content)
    if m:
        return not m.group(1).strip()
    m = re.search(r"export\s+default\s+(?:async\s+)?\(([^)]*)\)\s*=>", content)
    if m:
        return not m.group(1).strip()
    m = re.search(r"export\s+default\s+(\w+)\s*;?\s*$", content, re.MULTILINE)
    if m:
        name = re.escape(m.group(1))
        f = re.search(rf"function\s+{name}\s*\(([^)]*)\)", content) or \
            re.search(rf"(?:const|let)\s+{name}\s*=\s*(?:async\s*)?\(([^)]*)\)\s*=>", content) or \
            re.search(rf"(?:const|let)\s+{name}\s*=\s*(?:async\s*)?function\s*\(([^)]*)\)", content)
        if f:
            return not f.group(1).strip()
    return None


def strip_generated(content: str) -> str:
    """Remove every block/tag a previous agent run added."""
    for start, end in ((ONPAGE_START, ONPAGE_END), (TECH_START, TECH_END), (EXPORT_START, EXPORT_END)):
        content = remove_block(content, start, end)
    return LDJSON_JSX_RE.sub("", content).strip("\n") + "\n"


def ensure_server_page(file: Path, ctx: Context) -> Tuple[Optional[Path], str]:
    """A "use client" page can't export `metadata`, so Next.js would ignore
    anything we add to it. Move the client UI to ./PageClient.<ext> and put a
    small server page in its place that renders it and can carry metadata.
    Returns (file to edit, note) — file is None if this can't be done safely."""
    content = file.read_text(encoding="utf-8")
    if not is_client_component(content):
        return file, ""
    no_props = _default_export_takes_no_props(content)
    if no_props is not True:
        return None, ("is a client component whose default export takes props (or could not be read), "
                      "so metadata can't be added automatically — move the page's metadata to a server "
                      "component by hand")
    client_file = file.with_name("PageClient" + file.suffix)
    if client_file.exists():
        return None, f"is a client component and {client_file.name} already exists — not renaming"
    run(["git", "mv", str(file.relative_to(ctx.repo_dir)), str(client_file.relative_to(ctx.repo_dir))], cwd=ctx.repo_dir)
    write_text_keep_newlines(client_file, strip_generated(content))
    write_text_keep_newlines(file, 
        "// Server wrapper added by the Hashfor agent so this route can export metadata\n"
        "// (a \"use client\" page can't). The page's UI is unchanged, in ./PageClient.\n"
        "import PageClient from \"./PageClient\";\n\n"
        "export default function Page() {\n"
        "  return (\n"
        "    <PageClient />\n"
        "  );\n"
        "}\n",
    )
    return file, f"client page moved to {client_file.name}; {file.name} is now a server wrapper"


def has_foreign_generate_metadata(content: str) -> bool:
    return bool(re.search(r"export\s+(async\s+)?function\s+generateMetadata|export\s+const\s+generateMetadata", content))


def apply_metadata_export(content: str) -> Tuple[str, str]:
    """(Re)write the one `export const metadata` Next.js reads, combining the
    page's own metadata (if any) with the on-page and technical blocks.
    Returns (content, problem) — problem is non-empty if it couldn't be done."""
    content = remove_block(content, EXPORT_START, EXPORT_END)
    if has_foreign_generate_metadata(content):
        return content, "the page uses generateMetadata(); merge the generated values into it by hand"
    # The page's own `export const metadata` becomes the base we spread first.
    content = re.sub(r"export\s+const\s+metadata(\s*[:=])", rf"const {BASE_METADATA_CONST}\1", content, count=1)
    parts = []
    if re.search(rf"\bconst\s+{BASE_METADATA_CONST}\b", content):
        parts.append(f"...{BASE_METADATA_CONST}")
    if ONPAGE_START in content:
        parts.append("...onPageMetadata")
    if TECH_START in content:
        parts.append("...technicalMetadata")
    if not parts or parts == [f"...{BASE_METADATA_CONST}"]:
        # Nothing of ours to add: restore the page's export untouched.
        content = re.sub(rf"\bconst\s+{BASE_METADATA_CONST}(\s*[:=])", r"export const metadata\1", content, count=1)
        return content, ""
    block = f"{EXPORT_START}\nexport const metadata = {{ {', '.join(parts)} }};\n{EXPORT_END}\n"
    return content.rstrip("\n") + "\n\n" + block, ""


# ---------------------------
# Git
# ---------------------------
def staged_files(ctx: Context) -> List[str]:
    out = run(["git", "diff", "--cached", "--name-only"], cwd=ctx.repo_dir).stdout
    return [l.strip() for l in out.splitlines() if l.strip()]


REPORT_ONLY_FILES = {"TECHNICAL_SEO_REPORT.md"}


def commit_and_push(ctx: Context, message: str) -> bool:
    """Commit and push whatever is in the work tree. Skips the commit when
    nothing changed, or when the only change is the report file. Returns True
    if a commit was pushed."""
    run(["git", "config", "user.name", GIT_USERNAME], cwd=ctx.repo_dir)
    run(["git", "config", "user.email", GIT_EMAIL], cwd=ctx.repo_dir)
    run(["git", "add", "-A"], cwd=ctx.repo_dir)
    files = staged_files(ctx)
    if not files or set(files) <= REPORT_ONLY_FILES:
        run(["git", "reset", "-q"], cwd=ctx.repo_dir)
        print("ℹ️  No site changes for this step — nothing committed.")
        return False
    run(["git", "commit", "-m", message], cwd=ctx.repo_dir)
    print(f"✅ Committed: {message.splitlines()[0]}")
    run(["git", "push", "origin", BRANCH], cwd=ctx.repo_dir)
    return True


def new_workdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="seo-agent-"))
