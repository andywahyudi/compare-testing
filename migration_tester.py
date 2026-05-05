#!/usr/bin/env python3
"""
Website Migration Tester
Compares source vs destination sites: content, links, images.
Outputs a detailed HTML report.

Usage:
    python migration_tester.py --source https://old-site.com --dest https://new-site.com
    python migration_tester.py --source https://old-site.com --dest https://new-site.com --max-pages 500
    python migration_tester.py --urls urls.txt --dest https://new-site.com   # from a file list
"""

import asyncio
import argparse
import json
import re
import time
import csv
from datetime import datetime
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse
from collections import deque
from typing import Optional

try:
    from playwright.async_api import async_playwright, Page, Browser
except ImportError:
    print("ERROR: playwright not installed. Run: pip install playwright && playwright install chromium")
    exit(1)

# ──────────────────────────────────────────────────────────────────────────────
# Data models
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class LinkResult:
    url: str
    status: int
    ok: bool
    type: str  # 'link' | 'image'

@dataclass
class PageResult:
    source_url: str
    dest_url: str
    status: str          # 'pass' | 'warn' | 'fail' | 'error'
    load_time_ms: int = 0

    # Content comparison
    title_match: bool = True
    title_source: str = ""
    title_dest: str = ""

    h1_match: bool = True
    h1_source: list = field(default_factory=list)
    h1_dest: list = field(default_factory=list)

    meta_desc_match: bool = True
    meta_desc_source: str = ""
    meta_desc_dest: str = ""

    word_count_source: int = 0
    word_count_dest: int = 0
    word_count_diff_pct: float = 0.0

    # Link/image checks
    broken_links: list = field(default_factory=list)
    broken_images: list = field(default_factory=list)

    issues: list = field(default_factory=list)
    error_msg: str = ""


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def normalize_url(url: str) -> str:
    """Remove trailing slash and fragment."""
    p = urlparse(url)
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme, p.netloc, path, "", "", ""))


def same_domain(url: str, base: str) -> bool:
    return urlparse(url).netloc == urlparse(base).netloc


def swap_domain(url: str, source_base: str, dest_base: str) -> str:
    """Replace source domain with dest domain in a URL."""
    sp = urlparse(source_base)
    dp = urlparse(dest_base)
    p = urlparse(url)
    if p.netloc == sp.netloc:
        return urlunparse((dp.scheme, dp.netloc, p.path, p.params, p.query, ""))
    return url


async def get_page_data(page: Page, url: str) -> dict:
    """Extract content signals from a page."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        return {"error": str(e)}

    data = {}

    # Title
    data["title"] = await page.title()

    # Meta description
    meta = await page.query_selector('meta[name="description"]')
    data["meta_desc"] = (await meta.get_attribute("content") or "").strip() if meta else ""

    # H1s
    h1_els = await page.query_selector_all("h1")
    data["h1s"] = [((await el.inner_text()) or "").strip() for el in h1_els]

    # Word count (body text)
    body_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    words = re.findall(r"\w+", body_text)
    data["word_count"] = len(words)

    # All links
    link_els = await page.query_selector_all("a[href]")
    links = []
    for el in link_els:
        href = await el.get_attribute("href")
        if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
            abs_url = urljoin(url, href)
            links.append(abs_url)
    data["links"] = list(set(links))

    # All images
    img_els = await page.query_selector_all("img[src]")
    images = []
    for el in img_els:
        src = await el.get_attribute("src")
        if src and not src.startswith("data:"):
            images.append(urljoin(url, src))
    data["images"] = list(set(images))

    return data


async def check_url_status(page: Page, url: str) -> int:
    """Return HTTP status code for a URL."""
    try:
        resp = await page.request.head(url, timeout=10000)
        return resp.status
    except Exception:
        try:
            resp = await page.request.get(url, timeout=10000)
            return resp.status
        except Exception:
            return 0


# ──────────────────────────────────────────────────────────────────────────────
# Core tester
# ──────────────────────────────────────────────────────────────────────────────

class MigrationTester:
    def __init__(
        self,
        source_base: str,
        dest_base: str,
        max_pages: int = 200,
        concurrency: int = 4,
        content_diff_threshold: float = 20.0,  # % word count difference to warn
        check_external_links: bool = False,
        output_dir: str = "reports",
    ):
        self.source_base = source_base.rstrip("/")
        self.dest_base = dest_base.rstrip("/")
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.content_diff_threshold = content_diff_threshold
        self.check_external_links = check_external_links
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(exist_ok=True)

        self.results: list[PageResult] = []
        self._visited: set[str] = set()
        self._queue: deque[str] = deque()
        self._semaphore: Optional[asyncio.Semaphore] = None

    # ── Crawl ──────────────────────────────────────────────────────────────────

    async def crawl_source(self, browser: Browser) -> list[str]:
        """BFS crawl of source site, collect all page URLs."""
        print(f"\n🔍 Crawling source: {self.source_base}")
        visited = set()
        queue = deque([self.source_base])
        found = []

        ctx = await browser.new_context()
        page = await ctx.new_page()

        while queue and len(found) < self.max_pages:
            url = normalize_url(queue.popleft())
            if url in visited:
                continue
            visited.add(url)

            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if resp and resp.status >= 400:
                    continue

                found.append(url)
                print(f"  [{len(found)}/{self.max_pages}] {url}")

                # Find internal links
                link_els = await page.query_selector_all("a[href]")
                for el in link_els:
                    href = await el.get_attribute("href")
                    if not href:
                        continue
                    abs_url = normalize_url(urljoin(url, href))
                    if (
                        same_domain(abs_url, self.source_base)
                        and abs_url not in visited
                        and not any(abs_url.endswith(ext) for ext in [
                            ".pdf", ".zip", ".jpg", ".png", ".gif", ".mp4",
                            ".docx", ".xlsx", ".csv", ".xml", ".json"
                        ])
                    ):
                        queue.append(abs_url)

            except Exception as e:
                print(f"  ⚠ Skip {url}: {e}")
                continue

        await ctx.close()
        print(f"✅ Crawled {len(found)} pages\n")
        return found

    # ── Test one page ──────────────────────────────────────────────────────────

    async def test_page(self, source_url: str, browser: Browser) -> PageResult:
        dest_url = swap_domain(source_url, self.source_base, self.dest_base)
        result = PageResult(source_url=source_url, dest_url=dest_url, status="pass")

        ctx = await browser.new_context()
        page = await ctx.new_page()

        try:
            t0 = time.monotonic()
            src_data = await get_page_data(page, source_url)
            dst_data = await get_page_data(page, dest_url)
            result.load_time_ms = int((time.monotonic() - t0) * 1000)

            if "error" in src_data:
                result.status = "error"
                result.error_msg = f"Source error: {src_data['error']}"
                return result

            if "error" in dst_data:
                result.status = "fail"
                result.error_msg = f"Dest error: {dst_data['error']}"
                result.issues.append(f"❌ Destination page failed to load: {dst_data['error']}")
                return result

            # ── Title ──
            result.title_source = src_data.get("title", "")
            result.title_dest = dst_data.get("title", "")
            if result.title_source.strip().lower() != result.title_dest.strip().lower():
                result.title_match = False
                result.issues.append(
                    f"⚠ Title mismatch — source: '{result.title_source}' | dest: '{result.title_dest}'"
                )

            # ── H1 ──
            result.h1_source = src_data.get("h1s", [])
            result.h1_dest = dst_data.get("h1s", [])
            if set(result.h1_source) != set(result.h1_dest):
                result.h1_match = False
                result.issues.append(
                    f"⚠ H1 mismatch — source: {result.h1_source} | dest: {result.h1_dest}"
                )

            # ── Meta description ──
            result.meta_desc_source = src_data.get("meta_desc", "")
            result.meta_desc_dest = dst_data.get("meta_desc", "")
            if result.meta_desc_source != result.meta_desc_dest:
                result.meta_desc_match = False
                result.issues.append("⚠ Meta description mismatch")

            # ── Word count ──
            result.word_count_source = src_data.get("word_count", 0)
            result.word_count_dest = dst_data.get("word_count", 0)
            if result.word_count_source > 0:
                diff = abs(result.word_count_source - result.word_count_dest)
                result.word_count_diff_pct = round(diff / result.word_count_source * 100, 1)
                if result.word_count_diff_pct > self.content_diff_threshold:
                    result.issues.append(
                        f"⚠ Content size differs by {result.word_count_diff_pct}% "
                        f"(source: {result.word_count_source} words, dest: {result.word_count_dest} words)"
                    )

            # ── Broken links ──
            dest_links = dst_data.get("links", [])
            for link_url in dest_links:
                parsed = urlparse(link_url)
                if not parsed.scheme.startswith("http"):
                    continue
                is_internal = same_domain(link_url, self.dest_base)
                if not is_internal and not self.check_external_links:
                    continue
                status = await check_url_status(page, link_url)
                if status == 0 or status >= 400:
                    result.broken_links.append(
                        asdict(LinkResult(url=link_url, status=status, ok=False, type="link"))
                    )
                    result.issues.append(f"❌ Broken link [{status}]: {link_url}")

            # ── Broken images ──
            dest_images = dst_data.get("images", [])
            for img_url in dest_images:
                status = await check_url_status(page, img_url)
                if status == 0 or status >= 400:
                    result.broken_images.append(
                        asdict(LinkResult(url=img_url, status=status, ok=False, type="image"))
                    )
                    result.issues.append(f"❌ Broken image [{status}]: {img_url}")

            # ── Final status ──
            if result.broken_links or result.broken_images or not result.title_match:
                result.status = "fail" if (result.broken_links or result.broken_images) else "warn"
            elif result.issues:
                result.status = "warn"
            else:
                result.status = "pass"

        except Exception as e:
            result.status = "error"
            result.error_msg = str(e)
        finally:
            await ctx.close()

        icon = {"pass": "✅", "warn": "⚠️ ", "fail": "❌", "error": "💥"}.get(result.status, "?")
        print(f"  {icon} {source_url}")
        return result

    # ── Run all ────────────────────────────────────────────────────────────────

    async def run(self, urls: Optional[list[str]] = None):
        print("=" * 60)
        print("  Website Migration Tester")
        print(f"  Source : {self.source_base}")
        print(f"  Dest   : {self.dest_base}")
        print("=" * 60)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)

            # Discover pages
            if urls:
                pages_to_test = [normalize_url(u) for u in urls]
                print(f"📋 Using {len(pages_to_test)} URLs from provided list")
            else:
                pages_to_test = await self.crawl_source(browser)

            pages_to_test = pages_to_test[: self.max_pages]

            # Test pages with concurrency
            print(f"\n🧪 Testing {len(pages_to_test)} pages (concurrency={self.concurrency})...\n")
            self._semaphore = asyncio.Semaphore(self.concurrency)

            async def sem_test(url):
                async with self._semaphore:
                    return await self.test_page(url, browser)

            self.results = await asyncio.gather(*[sem_test(u) for u in pages_to_test])
            await browser.close()

        self._save_reports()

    # ── Reports ────────────────────────────────────────────────────────────────

    def _save_reports(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        html_path = self.output_dir / f"report_{ts}.html"
        csv_path = self.output_dir / f"report_{ts}.csv"

        # CSV
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "source_url", "dest_url", "status", "load_time_ms",
                "title_match", "h1_match", "meta_desc_match",
                "word_count_source", "word_count_dest", "word_count_diff_pct",
                "broken_links_count", "broken_images_count", "issues"
            ])
            for r in self.results:
                writer.writerow([
                    r.source_url, r.dest_url, r.status, r.load_time_ms,
                    r.title_match, r.h1_match, r.meta_desc_match,
                    r.word_count_source, r.word_count_dest, r.word_count_diff_pct,
                    len(r.broken_links), len(r.broken_images),
                    " | ".join(r.issues) if r.issues else ""
                ])

        # HTML
        html_content = self._build_html_report(ts)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)

        # Summary
        total = len(self.results)
        passed = sum(1 for r in self.results if r.status == "pass")
        warned = sum(1 for r in self.results if r.status == "warn")
        failed = sum(1 for r in self.results if r.status == "fail")
        errored = sum(1 for r in self.results if r.status == "error")

        print("\n" + "=" * 60)
        print("  RESULTS SUMMARY")
        print("=" * 60)
        print(f"  Total pages  : {total}")
        print(f"  ✅ Passed    : {passed}")
        print(f"  ⚠️  Warnings  : {warned}")
        print(f"  ❌ Failed    : {failed}")
        print(f"  💥 Errors    : {errored}")
        print(f"\n  📄 HTML Report : {html_path}")
        print(f"  📊 CSV Report  : {csv_path}")
        print("=" * 60)

    def _build_html_report(self, ts: str) -> str:
        total = len(self.results)
        passed = sum(1 for r in self.results if r.status == "pass")
        warned = sum(1 for r in self.results if r.status == "warn")
        failed = sum(1 for r in self.results if r.status == "fail")
        errored = sum(1 for r in self.results if r.status == "error")

        rows_html = ""
        for r in self.results:
            status_badge = {
                "pass":  '<span class="badge pass">PASS</span>',
                "warn":  '<span class="badge warn">WARN</span>',
                "fail":  '<span class="badge fail">FAIL</span>',
                "error": '<span class="badge error">ERROR</span>',
            }.get(r.status, r.status)

            issues_html = ""
            if r.issues:
                issues_html = "<ul class='issues'>" + "".join(
                    f"<li>{i}</li>" for i in r.issues
                ) + "</ul>"
            elif r.error_msg:
                issues_html = f"<p class='error-msg'>{r.error_msg}</p>"

            rows_html += f"""
            <tr class="row-{r.status}" onclick="this.classList.toggle('expanded')">
                <td>{status_badge}</td>
                <td class="url-cell">
                    <a href="{r.source_url}" target="_blank">{r.source_url}</a>
                    <span class="arrow">→</span>
                    <a href="{r.dest_url}" target="_blank">{r.dest_url}</a>
                </td>
                <td class="num">{r.load_time_ms}ms</td>
                <td class="num">{"✅" if r.title_match else "❌"}</td>
                <td class="num">{"✅" if r.h1_match else "❌"}</td>
                <td class="num">{r.word_count_diff_pct}%</td>
                <td class="num">{len(r.broken_links)}</td>
                <td class="num">{len(r.broken_images)}</td>
                <td class="issues-cell">{issues_html}</td>
            </tr>"""

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Migration Test Report — {ts}</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Syne:wght@400;700;800&display=swap');

  :root {{
    --bg: #0b0e17;
    --surface: #12161f;
    --surface2: #1a1f2e;
    --border: #2a2f42;
    --text: #e2e8f0;
    --muted: #64748b;
    --pass: #22c55e;
    --warn: #f59e0b;
    --fail: #ef4444;
    --error: #a855f7;
    --accent: #38bdf8;
  }}

  * {{ box-sizing: border-box; margin: 0; padding: 0; }}

  body {{
    font-family: 'Syne', sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
  }}

  header {{
    background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
    border-bottom: 1px solid var(--border);
    padding: 2rem 3rem;
  }}

  header h1 {{
    font-size: 2rem;
    font-weight: 800;
    letter-spacing: -0.5px;
    color: #fff;
  }}

  header .subtitle {{
    color: var(--muted);
    font-size: 0.85rem;
    margin-top: 0.4rem;
    font-family: 'JetBrains Mono', monospace;
  }}

  .stats {{
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 1rem;
    padding: 2rem 3rem;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
  }}

  .stat-card {{
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 1.2rem 1.5rem;
    text-align: center;
  }}

  .stat-card .num {{
    font-size: 2.2rem;
    font-weight: 800;
    line-height: 1;
  }}

  .stat-card .label {{
    font-size: 0.75rem;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 1px;
    margin-top: 0.4rem;
  }}

  .stat-card.total .num {{ color: var(--accent); }}
  .stat-card.pass  .num {{ color: var(--pass); }}
  .stat-card.warn  .num {{ color: var(--warn); }}
  .stat-card.fail  .num {{ color: var(--fail); }}
  .stat-card.error .num {{ color: var(--error); }}

  .controls {{
    display: flex;
    gap: 0.75rem;
    padding: 1.5rem 3rem;
    flex-wrap: wrap;
    align-items: center;
  }}

  .filter-btn {{
    padding: 0.4rem 1.2rem;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--surface2);
    color: var(--text);
    font-family: 'Syne', sans-serif;
    font-size: 0.82rem;
    cursor: pointer;
    transition: all 0.15s;
  }}

  .filter-btn:hover, .filter-btn.active {{
    background: var(--accent);
    border-color: var(--accent);
    color: #000;
    font-weight: 700;
  }}

  .search-box {{
    margin-left: auto;
    padding: 0.4rem 1rem;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface2);
    color: var(--text);
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.82rem;
    width: 280px;
  }}

  .search-box:focus {{ outline: none; border-color: var(--accent); }}

  .table-wrap {{
    padding: 0 3rem 3rem;
    overflow-x: auto;
  }}

  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.82rem;
  }}

  thead th {{
    background: var(--surface2);
    padding: 0.75rem 1rem;
    text-align: left;
    font-size: 0.72rem;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--muted);
    border-bottom: 2px solid var(--border);
    white-space: nowrap;
  }}

  tbody tr {{
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.1s;
  }}

  tbody tr:hover {{ background: var(--surface2); }}

  tbody tr.row-fail {{ border-left: 3px solid var(--fail); }}
  tbody tr.row-warn {{ border-left: 3px solid var(--warn); }}
  tbody tr.row-pass {{ border-left: 3px solid transparent; }}
  tbody tr.row-error {{ border-left: 3px solid var(--error); }}

  td {{
    padding: 0.75rem 1rem;
    vertical-align: top;
  }}

  td.num {{
    text-align: center;
    font-family: 'JetBrains Mono', monospace;
    white-space: nowrap;
  }}

  td.url-cell {{
    max-width: 400px;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.75rem;
    word-break: break-all;
  }}

  td.url-cell a {{ color: var(--accent); text-decoration: none; }}
  td.url-cell a:hover {{ text-decoration: underline; }}
  td.url-cell .arrow {{ color: var(--muted); margin: 0 0.3em; }}

  .badge {{
    display: inline-block;
    padding: 0.2rem 0.6rem;
    border-radius: 4px;
    font-size: 0.7rem;
    font-weight: 700;
    letter-spacing: 0.5px;
    white-space: nowrap;
  }}
  .badge.pass  {{ background: rgba(34,197,94,0.15);  color: var(--pass); }}
  .badge.warn  {{ background: rgba(245,158,11,0.15); color: var(--warn); }}
  .badge.fail  {{ background: rgba(239,68,68,0.15);  color: var(--fail); }}
  .badge.error {{ background: rgba(168,85,247,0.15); color: var(--error); }}

  .issues {{ list-style: none; padding: 0; }}
  .issues li {{
    padding: 0.2rem 0;
    font-size: 0.78rem;
    color: var(--muted);
    line-height: 1.5;
  }}
  .issues-cell {{ max-width: 350px; }}
  .error-msg {{ color: var(--error); font-size: 0.78rem; font-family: 'JetBrains Mono', monospace; }}

  .hidden {{ display: none !important; }}

  .progress-bar {{
    height: 6px;
    background: var(--surface2);
    border-radius: 3px;
    overflow: hidden;
    margin-top: 0.5rem;
  }}

  .progress-bar div {{
    height: 100%;
    border-radius: 3px;
  }}
</style>
</head>
<body>

<header>
  <h1>🔍 Migration Test Report</h1>
  <div class="subtitle">
    Source: {self.source_base} → Dest: {self.dest_base} &nbsp;|&nbsp; Generated: {ts}
  </div>
  <div class="progress-bar" style="margin-top:1rem; max-width:400px;">
    <div style="width:{round(passed/total*100) if total else 0}%; background: var(--pass);"></div>
  </div>
</header>

<div class="stats">
  <div class="stat-card total">
    <div class="num">{total}</div>
    <div class="label">Total Pages</div>
  </div>
  <div class="stat-card pass">
    <div class="num">{passed}</div>
    <div class="label">Passed</div>
  </div>
  <div class="stat-card warn">
    <div class="num">{warned}</div>
    <div class="label">Warnings</div>
  </div>
  <div class="stat-card fail">
    <div class="num">{failed}</div>
    <div class="label">Failed</div>
  </div>
  <div class="stat-card error">
    <div class="num">{errored}</div>
    <div class="label">Errors</div>
  </div>
</div>

<div class="controls">
  <button class="filter-btn active" onclick="filter('all', this)">All ({total})</button>
  <button class="filter-btn" onclick="filter('fail', this)">❌ Failed ({failed})</button>
  <button class="filter-btn" onclick="filter('warn', this)">⚠️ Warnings ({warned})</button>
  <button class="filter-btn" onclick="filter('pass', this)">✅ Passed ({passed})</button>
  <button class="filter-btn" onclick="filter('error', this)">💥 Errors ({errored})</button>
  <input class="search-box" type="text" placeholder="Search URLs..." oninput="searchRows(this.value)">
</div>

<div class="table-wrap">
  <table id="main-table">
    <thead>
      <tr>
        <th>Status</th>
        <th>Source → Destination URL</th>
        <th>Load Time</th>
        <th>Title</th>
        <th>H1</th>
        <th>Content Δ</th>
        <th>Broken Links</th>
        <th>Broken Images</th>
        <th>Issues</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
</div>

<script>
  let currentFilter = 'all';

  function filter(status, btn) {{
    currentFilter = status;
    document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    applyFilters();
  }}

  function searchRows(query) {{
    applyFilters(query);
  }}

  function applyFilters(query) {{
    const q = (query || document.querySelector('.search-box').value).toLowerCase();
    document.querySelectorAll('#main-table tbody tr').forEach(row => {{
      const matchStatus = currentFilter === 'all' || row.classList.contains('row-' + currentFilter);
      const matchSearch = !q || row.textContent.toLowerCase().includes(q);
      row.classList.toggle('hidden', !(matchStatus && matchSearch));
    }});
  }}
</script>

</body>
</html>"""


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Website Migration Tester")
    parser.add_argument("--source", required=True, help="Source site base URL")
    parser.add_argument("--dest", required=True, help="Destination site base URL")
    parser.add_argument("--max-pages", type=int, default=200, help="Max pages to test (default: 200)")
    parser.add_argument("--concurrency", type=int, default=3, help="Parallel browser tabs (default: 3)")
    parser.add_argument("--diff-threshold", type=float, default=20.0,
                        help="Word count diff %% to warn (default: 20)")
    parser.add_argument("--check-external", action="store_true",
                        help="Also check external links (slower)")
    parser.add_argument("--urls", help="Path to text file with source URLs (one per line) — skips crawl")
    parser.add_argument("--output-dir", default="reports", help="Output directory (default: reports)")
    args = parser.parse_args()

    urls = None
    if args.urls:
        with open(args.urls) as f:
            urls = [line.strip() for line in f if line.strip() and line.strip().startswith("http")]

    tester = MigrationTester(
        source_base=args.source,
        dest_base=args.dest,
        max_pages=args.max_pages,
        concurrency=args.concurrency,
        content_diff_threshold=args.diff_threshold,
        check_external_links=args.check_external,
        output_dir=args.output_dir,
    )

    asyncio.run(tester.run(urls=urls))


if __name__ == "__main__":
    main()
