#!/usr/bin/env python3
"""
orchestrator.py — runs the optimization agents end-to-end and pushes.

Each agent is committed separately, with a message that lists what it
actually changed. Nothing is committed when an agent changed nothing.
The last stdout line is a JSON run summary (common.SUMMARY_PREFIX) that
api.py returns to the dashboard.

Usage (env vars):
  OPENAI_API_KEY, OPENAI_MODEL, GITHUB_TOKEN, REPO_URL, BRANCH, SITE_BASE, CSV_PATH
  GIT_USERNAME, GIT_EMAIL
  AGENTS=onpage,technical   (default: both)
  LOCALES=en,fr             (optional, first is the default locale, for hreflang)
  FORCE_PUBLIC=1            (optional, run even if the site looks private)
"""
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor

from common import (
    Context, RunSummary, require_env, clone_repo, detect_stack, map_urls_to_files,
    parse_csv, commit_and_push, new_workdir, fetch_live, detect_private_site,
    ensure_server_page, url_path, mask_secrets, CSV_PATH, SITE_BASE,
)
from onpage_agent import run_onpage_agent
from technical_agent import run_technical_agent, undo_on_private_site

MAX_PAGES = 50


def commit_message(agent: str, data: dict) -> str:
    title = {"onpage": "on-page optimization", "technical": "technical optimization"}[agent]
    changes = sorted({c for p in data["pages_changed"] for c in p["changes"]})
    head = [f["file"] for f in data["site_files"]]
    parts = []
    if head:
        parts.append(", ".join(head))
    if changes:
        n = len(data["pages_changed"])
        parts.append(f"{', '.join(c.split(':')[0] for c in changes)} on {n} page{'s' if n != 1 else ''}")
    lines = [f"chore(seo): {title} ({'; '.join(parts) or 'see body'})", ""]
    lines += [f"- {f['file']}: {f['change']}" for f in data["site_files"]]
    lines += [f"- {p['url']}: {', '.join(p['changes'])}" for p in data["pages_changed"]]
    if data["pages_skipped"]:
        lines += ["", "Skipped:"] + [f"- {p['url']}: {p['reason']}" for p in data["pages_skipped"]]
    return "\n".join(lines)


def prepare_next_pages(ctx: Context, summary: RunSummary):
    """Client pages can't export metadata: give each one a server wrapper."""
    for url, file in list(ctx.url_to_file.items()):
        target, note = ensure_server_page(file, ctx)
        if target is None:
            del ctx.url_to_file[url]
            ctx.unmapped[url] = f"{file.name} {note}"
        elif note:
            ctx.url_to_file[url] = target
            summary.warn(f"{url}: {note}")


def main():
    print("🚀 Autonomous Website Optimizer")
    print("=" * 50)
    summary = RunSummary()
    try:
        require_env()
        agents = [a.strip().lower() for a in os.getenv("AGENTS", "onpage,technical").split(",") if a.strip()]
        locales = [l.strip() for l in os.getenv("LOCALES", "").split(",") if l.strip()]

        workdir = new_workdir()
        print("📥 Cloning repo...")
        clone_repo(workdir)

        print("🔎 Detecting stack...")
        stack, is_app_router = detect_stack(workdir)
        summary.data.update({"stack": stack, "app_router": is_app_router})
        print(f"✅ Stack: {stack}, App Router: {is_app_router}")

        print("📄 Parsing CSV...")
        rows = parse_csv(CSV_PATH)
        if not rows:
            summary.warn("No rows found in the CSV — nothing to optimize.")
            return 0
        if len(rows) > MAX_PAGES:
            summary.warn(f"CSV has {len(rows)} URLs; only the first {MAX_PAGES} are processed.")
            rows = rows[:MAX_PAGES]
        print(f"✅ Found {len(rows)} URLs")

        ctx = Context(site_base=SITE_BASE, repo_dir=workdir, stack=stack, is_app_router=is_app_router, summary=summary)

        print("🌐 Fetching pages without JavaScript (what AI crawlers see)...")
        with ThreadPoolExecutor(max_workers=5) as pool:
            ctx.live = dict(zip([r.url for r in rows], pool.map(lambda r: fetch_live(r.url), rows)))
        home = next((r for r in rows if url_path(r.url) == "/"), rows[0])
        ctx.private_reason = detect_private_site(rows, SITE_BASE, ctx.live.get(home.url))
        if ctx.private_reason:
            summary.data.update({"private_site": True, "private_reason": ctx.private_reason})
            summary.warn(f"This looks like a private site: {ctx.private_reason}. "
                         "It was not opened to AI crawlers (set FORCE_PUBLIC=1 to override).")

        ctx.url_to_file = map_urls_to_files(rows, ctx)
        for r in rows:
            if r.url not in ctx.url_to_file and r.url not in ctx.unmapped:
                ctx.unmapped[r.url] = ("no matching page file in the repo" if stack == "next"
                                       else "no matching .html file in the repo (built or server-rendered sites "
                                            "need a framework-specific fixer)")
        if stack not in ("next", "static"):
            summary.warn(f"Stack '{stack}' has no page fixer yet — only site-level files are written.")
            ctx.url_to_file = {}
        if stack == "next" and not ctx.private_reason:
            prepare_next_pages(ctx, summary)

        if "onpage" in agents:
            run_onpage_agent(rows, ctx)
            data = summary.agent("onpage")
            msg = commit_message("onpage", data)
            data["committed"] = commit_and_push(ctx, msg)
            data["commit_message"] = msg.splitlines()[0] if data["committed"] else ""

        if "technical" in agents:
            if ctx.private_reason:
                undo_on_private_site(ctx)
            run_technical_agent(rows, ctx, locales=locales)
            data = summary.agent("technical")
            msg = commit_message("technical", data)
            data["committed"] = commit_and_push(ctx, msg)
            data["commit_message"] = msg.splitlines()[0] if data["committed"] else ""

        print("\n" + "=" * 50)
        if not any(a.get("committed") for a in summary.data["agents"].values()):
            print("ℹ️  Run complete — no changes were needed or possible, nothing was pushed.")
        else:
            print("✅ Autonomous optimization run complete.")
        return 0
    except SystemExit as e:
        summary.warn(str(e))
        return 1
    except Exception as e:
        print(mask_secrets(traceback.format_exc()))
        summary.warn(f"Run failed: {mask_secrets(e)}")
        return 1
    finally:
        summary.emit()


if __name__ == "__main__":
    sys.exit(main())
