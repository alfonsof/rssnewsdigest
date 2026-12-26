import argparse
import json
import os
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import feedparser
import requests
import trafilatura
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

DB_PATH = "rssnewsdigest.db"
FEEDS_PATH = Path("feeds.json")
MODELS_TO_TRY = ["gemini-3.6-flash", "gemini-3.5-flash-lite"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; RssNewsDigestBot/1.0; +https://example.local)"
}


class NewsSummary(BaseModel):
    """Structured summary of a single selected news article."""

    title: str = Field(description="Clear, concise headline")
    source: str = Field(description="Feed name or domain")
    url: str = Field(description="Exact URL taken from the candidate list")
    summary: str = Field(description="2-3 sentence summary explaining the impact")


class NewsDigest(BaseModel):
    """Collection of summarized news articles produced for a digest run."""

    articles: list[NewsSummary]


def load_feeds(feeds_path: Path = FEEDS_PATH) -> list[dict]:
    """Load and validate RSS/Atom feed definitions from a JSON file.

    Args:
        feeds_path: Path to the JSON configuration file containing feed entries.

    Returns:
        A normalized list of feed dictionaries with ``name`` and ``url`` keys.

    Raises:
        FileNotFoundError: If the configuration file does not exist.
        ValueError: If the JSON root is not a non-empty list or an entry lacks ``url``.
    """
    if not feeds_path.exists():
        raise FileNotFoundError(f"Feeds config file not found: {feeds_path}")

    data = json.loads(feeds_path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError(f"Invalid feeds file {feeds_path}: expected a non-empty JSON list")

    feeds: list[dict] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict) or not entry.get("url"):
            raise ValueError(f"Invalid feed entry at index {idx} in {feeds_path}: missing 'url'")
        url = str(entry["url"]).strip()
        name = str(entry.get("name") or url).strip()
        feeds.append({"name": name, "url": url})
    return feeds


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Open the SQLite database and create persistence tables if missing.

    Args:
        db_path: Filesystem path to the SQLite database file.

    Returns:
        An active SQLite connection with ``seen_articles`` and ``source_health`` initialized.
    """
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_articles (
            url TEXT PRIMARY KEY,
            seen_date TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_health (
            url TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_ok TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def record_source_result(
    conn: sqlite3.Connection,
    url: str,
    ok: bool,
    error: str | None = None,
) -> None:
    """Update health metrics for a feed after a fetch attempt.

    Args:
        conn: Active SQLite connection.
        url: Feed URL that was queried.
        ok: Whether at least one usable entry was extracted.
        error: Optional error message recorded when ``ok`` is False.
    """
    today = date.today().isoformat()
    current = conn.execute(
        "SELECT consecutive_failures, last_ok FROM source_health WHERE url = ?",
        (url,),
    ).fetchone()

    if ok:
        failures, last_ok, last_error = 0, today, None
    else:
        failures = (current[0] if current else 0) + 1
        last_ok = current[1] if current else None
        last_error = (error or "0 entries extracted")[:300]

    conn.execute(
        """
        INSERT INTO source_health (url, consecutive_failures, last_error, last_ok, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            consecutive_failures = excluded.consecutive_failures,
            last_error = excluded.last_error,
            last_ok = COALESCE(excluded.last_ok, source_health.last_ok),
            updated_at = excluded.updated_at
        """,
        (url, failures, last_error, last_ok, today),
    )
    conn.commit()


def filter_unseen_urls(conn: sqlite3.Connection, urls: list[str]) -> set[str]:
    """Return the subset of URLs not already present in ``seen_articles``.

    Args:
        conn: Active SQLite connection.
        urls: Candidate article URLs to check against persisted history.

    Returns:
        A set of URLs that have not been seen yet.
    """
    if not urls:
        return set()
    placeholders = ",".join("?" for _ in urls)
    rows = conn.execute(
        f"SELECT url FROM seen_articles WHERE url IN ({placeholders})",
        urls,
    ).fetchall()
    seen = {r[0] for r in rows}
    return {u for u in urls if u not in seen}


def mark_as_seen(conn: sqlite3.Connection, urls: list[str]) -> None:
    """Persist processed article URLs with today's ISO date.

    Args:
        conn: Active SQLite connection.
        urls: Article URLs to mark as seen.
    """
    if not urls:
        return
    today = date.today().isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO seen_articles (url, seen_date) VALUES (?, ?)",
        [(u, today) for u in urls],
    )
    conn.commit()


def prune_old_articles(conn: sqlite3.Connection, days: int = 30) -> None:
    """Delete persisted article URLs older than the retention window.

    Args:
        conn: Active SQLite connection.
        days: Number of days to retain entries in ``seen_articles``.
    """
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    conn.execute("DELETE FROM seen_articles WHERE seen_date < ?", (cutoff,))
    conn.commit()


def _strip_basic_text(raw: str) -> str:
    """Collapse consecutive whitespace characters in feed text.

    Args:
        raw: Raw string extracted from a feed title or summary.

    Returns:
        Whitespace-normalized string.
    """
    return " ".join(raw.split())


def fetch_feed_candidates(
    conn: sqlite3.Connection,
    feeds: list[dict],
    max_per_feed: int = 12,
) -> list[dict]:
    """Fetch RSS/Atom feeds, update health metrics, and collect candidate entries.

    Args:
        conn: Active SQLite connection for recording feed health.
        feeds: Normalized feed definitions loaded from ``feeds.json``.
        max_per_feed: Maximum number of candidate articles to keep per feed.

    Returns:
        List of candidate article dictionaries with ``source``, ``title``, ``url``,
        and ``excerpt`` fields.
    """
    candidates: list[dict] = []

    for feed_cfg in feeds:
        url = feed_cfg["url"]
        name = feed_cfg["name"]
        print(f"Fetching feed {name} ({url})", flush=True)

        try:
            resp = requests.get(url, headers=HEADERS, timeout=12)
            resp.raise_for_status()
        except requests.RequestException as exc:
            print(f"[WARN] Failed to fetch {url}: {exc}", flush=True)
            record_source_result(conn, url, ok=False, error=str(exc))
            continue

        parsed = feedparser.parse(resp.content)
        entries = parsed.entries or []
        if not entries:
            msg = "Feed parsed with 0 entries"
            if getattr(parsed, "bozo", False):
                msg = f"Invalid feed XML: {getattr(parsed, 'bozo_exception', 'bozo')}"
            print(f"[WARN] {msg} at {url}", flush=True)
            record_source_result(conn, url, ok=False, error=msg)
            continue

        count = 0
        for entry in entries:
            link = (entry.get("link") or "").strip()
            title = _strip_basic_text(entry.get("title") or "")
            if not link or not title:
                continue

            summary = _strip_basic_text(entry.get("summary") or entry.get("description") or "")
            candidates.append({
                "source": name,
                "title": title[:180],
                "url": link,
                "excerpt": summary[:450],
            })
            count += 1
            if count >= max_per_feed:
                break

        if count == 0:
            print(f"[WARN] 0 usable entries in {url}", flush=True)
            record_source_result(conn, url, ok=False, error="0 usable entries")
            continue

        record_source_result(conn, url, ok=True)
        time.sleep(0.5)

    return candidates


def diagnose_feed(feed_cfg: dict) -> tuple[str, str]:
    """Classify HTTP, XML parsing, or empty-feed issues for a single RSS/Atom URL.

    Args:
        feed_cfg: Feed dictionary containing at least a ``url`` key.

    Returns:
        A ``(category, detail)`` tuple describing the diagnostic outcome.
    """
    url = feed_cfg["url"]
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
    except requests.RequestException as exc:
        return "network", f"Network error/timeout: {exc}"

    if resp.status_code in (401, 403, 429):
        return "blocked_or_network", f"HTTP {resp.status_code} (feed access restricted)"
    if resp.status_code >= 400:
        return "check_url", f"HTTP {resp.status_code} (feed URL may have moved)"

    parsed = feedparser.parse(resp.content)
    entries = parsed.entries or []
    if getattr(parsed, "bozo", False) and not entries:
        return "invalid_xml", f"Parse error: {getattr(parsed, 'bozo_exception', 'unknown')}"
    if not entries:
        return "empty_feed", "HTTP 200 but feed contains 0 entries"

    version = parsed.version or "feed"
    return "ok", f"Valid {version} with {len(entries)} entry/entries"


def run_diagnostics(
    conn: sqlite3.Connection,
    feeds: list[dict],
    threshold: int = 1,
    check_all: bool = False,
) -> None:
    """Run health diagnostics for failing or requested feeds and print a report.

    Args:
        conn: Active SQLite connection containing ``source_health`` records.
        feeds: Feed configurations to inspect.
        threshold: Minimum consecutive failure count required when ``check_all`` is False.
        check_all: Whether to diagnose every configured feed regardless of failure count.
    """
    rows = conn.execute(
        "SELECT url, consecutive_failures, last_error, last_ok FROM source_health"
    ).fetchall()
    health_map = {r[0]: r for r in rows}

    targets = [
        f for f in feeds
        if check_all or health_map.get(f["url"], (f["url"], 0, None, None))[1] >= threshold
    ]
    if not targets:
        print(f"No feeds with consecutive_failures >= {threshold}.")
        return

    print(f"Diagnosing {len(targets)} feed(s)...\n", flush=True)
    for f in targets:
        url = f["url"]
        _, failures, last_error, last_ok = health_map.get(url, (url, 0, None, None))
        category, detail = diagnose_feed(f)
        print(f"- {url}")
        print(f"  DB state: failures={failures} | last_ok={last_ok or 'never'} | last_error={last_error or '-'}")
        print(f"  Diagnosis: [{category}] {detail}\n")


def enrich_excerpts(candidates: list[dict], max_articles: int = 25) -> list[dict]:
    """Ensure candidates have usable excerpts, falling back to Trafilatura when short.

    Args:
        candidates: Candidate article dictionaries containing ``url`` and optional ``excerpt``.
        max_articles: Maximum number of candidates to enrich.

    Returns:
        Copies of candidate dictionaries with populated ``excerpt`` strings.
    """
    enriched: list[dict] = []
    subset = candidates[:max_articles]
    total = len(subset)

    for idx, item in enumerate(subset, 1):
        excerpt = item.get("excerpt") or ""
        if len(excerpt) < 120:
            print(f"  [{idx}/{total}] Fallback extraction: {item['url']}", flush=True)
            try:
                downloaded = trafilatura.fetch_url(item["url"])
                if downloaded:
                    text = trafilatura.extract(downloaded, include_comments=False, include_tables=False)
                    if text:
                        excerpt = " ".join(text.split())[:450]
            except Exception:
                pass
            time.sleep(0.3)

        enriched.append({**item, "excerpt": excerpt})
    return enriched


def select_and_summarize(candidates: list[dict], top_n: int = 7) -> NewsDigest:
    """Select top stories and generate structured summaries using Gemini.

    Args:
        candidates: Enriched candidate article dictionaries.
        top_n: Maximum number of articles to include in the digest.

    Returns:
        A validated ``NewsDigest`` filtered to URLs present in ``candidates``.

    Raises:
        RuntimeError: If all configured Gemini models fail after retries.
    """
    if not candidates:
        return NewsDigest(articles=[])

    valid_urls = {c["url"] for c in candidates}
    payload = "\n".join(
        f"- Source: {c['source']} | Title: {c['title']} | URL: {c['url']} | Excerpt: {c['excerpt']}"
        for c in candidates
    )
    prompt = (
        f"Select the top {top_n} most relevant, non-duplicate tech news articles "
        "from the candidates below. Use only the exact URLs provided.\n\n"
        f"{payload}"
    )

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last_error: Exception | None = None

    for model_name in MODELS_TO_TRY:
        for attempt in range(3):
            print(f"  Trying model {model_name} (attempt {attempt + 1}/3)...", flush=True)
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.2,
                        response_mime_type="application/json",
                        response_schema=NewsDigest,
                    ),
                )
                digest = NewsDigest.model_validate_json(resp.text)
                digest.articles = [a for a in digest.articles if a.url in valid_urls]
                return digest
            except errors.ServerError as exc:
                last_error = exc
                wait = 2 ** (attempt + 1)
                print(
                    f"[WARN] {model_name} server error ({exc}). Retrying in {wait}s...",
                    flush=True,
                )
                time.sleep(wait)
            except errors.ClientError as exc:
                last_error = exc
                code = getattr(exc, "code", None)
                if code == 429:
                    wait = 2 ** (attempt + 1)
                    print(
                        f"[WARN] {model_name} rate limited (429). Retrying in {wait}s...",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                if code == 404:
                    print(f"[WARN] {model_name} not found (404); skipping model.", flush=True)
                    break
                raise

    raise RuntimeError(f"All models failed: {last_error}")


def _normalize_output_base(output_path: Path) -> Path:
    """Strip trailing ``.md`` or ``.json`` extension to prevent double extensions.

    Args:
        output_path: Requested output path from the CLI.

    Returns:
        Path without a trailing ``.md`` or ``.json`` suffix.
    """
    if output_path.suffix.lower() in (".md", ".json"):
        return output_path.with_suffix("")
    return output_path


def save_digest(digest: NewsDigest, output_path: Path, fmt: str = "md") -> list[Path]:
    """Write the digest to disk as Markdown, JSON, or both.

    Args:
        digest: Summarized digest payload to serialize.
        output_path: Target base file path.
        fmt: Output format selector (``"md"``, ``"json"``, or ``"all"``).

    Returns:
        List of filesystem paths written.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    base = _normalize_output_base(output_path)
    written: list[Path] = []

    if fmt in ("json", "all"):
        json_path = base.with_suffix(".json")
        payload = {
            "generated_at": date.today().isoformat(),
            "articles": [a.model_dump() for a in digest.articles],
        }
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        written.append(json_path)

    if fmt in ("md", "all"):
        md_path = base.with_suffix(".md")
        lines = [f"# RSS News Digest ({date.today().isoformat()})", ""]
        for i, article in enumerate(digest.articles, 1):
            lines.append(f"## {i}. {article.title} ({article.source})")
            lines.append("")
            lines.append(article.summary)
            lines.append("")
            lines.append(f"- Link: {article.url}")
            lines.append("")
        md_path.write_text("\n".join(lines), encoding="utf-8")
        written.append(md_path)

    return written


def run_digest(
    conn: sqlite3.Connection,
    feeds: list[dict],
    output_path: Path | None = None,
    output_format: str = "md",
) -> None:
    """Execute the end-to-end RSS digest pipeline: prune, fetch, enrich, summarize, and export.

    Args:
        conn: Active SQLite connection for deduplication and health tracking.
        feeds: Feed configurations to query.
        output_path: Optional base file path for exporting the digest.
        output_format: Export format (``"md"``, ``"json"``, or ``"all"``).
    """
    prune_old_articles(conn, days=30)
    raw = fetch_feed_candidates(conn, feeds, max_per_feed=12)
    unseen = filter_unseen_urls(conn, [c["url"] for c in raw])
    new_candidates = [c for c in raw if c["url"] in unseen]

    if not new_candidates:
        print("No new articles since the last run.")
        return

    limit = min(len(new_candidates), 25)
    print(
        f"Found {len(new_candidates)} new article(s) (out of {len(raw)} total). "
        f"Preparing up to {limit} excerpt(s)...",
        flush=True,
    )
    with_text = enrich_excerpts(new_candidates, max_articles=25)

    print(f"Summarizing {len(with_text)} article(s) with Gemini...", flush=True)
    digest = select_and_summarize(with_text, top_n=7)
    mark_as_seen(conn, [c["url"] for c in with_text])

    for i, article in enumerate(digest.articles, 1):
        print(f"{i}. {article.title} ({article.source})")
        print(f"   {article.summary}")
        print(f"   {article.url}\n")

    if output_path is not None:
        for saved in save_digest(digest, output_path, fmt=output_format):
            print(f"Saved digest to {saved}")


def reset_db(db_path: str = DB_PATH) -> None:
    """Delete all rows from SQLite persistence tables and reclaim space with VACUUM.

    Args:
        db_path: Path to the SQLite database file to reset.
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM seen_articles")
        conn.execute("DELETE FROM source_health")
        conn.commit()
    finally:
        conn.close()

    vacuum_conn = sqlite3.connect(db_path)
    try:
        vacuum_conn.execute("VACUUM")
    finally:
        vacuum_conn.close()


def parse_args() -> argparse.Namespace:
    """Parse CLI subcommands and options for the RSS news digest tool.

    Returns:
        Parsed argument namespace from ``argparse``.
    """
    parser = argparse.ArgumentParser(description="RSS/Atom news digest CLI")
    sub = parser.add_subparsers(dest="command")

    digest_cmd = sub.add_parser("digest", help="Fetch, deduplicate, and summarize RSS feeds")
    digest_cmd.add_argument("--output", type=Path, default=None)
    digest_cmd.add_argument("--format", choices=("md", "json", "all"), default="md")

    reset_cmd = sub.add_parser("reset-db", help="Clear all SQLite tables")
    reset_cmd.add_argument("--yes", action="store_true", required=True)

    diag_cmd = sub.add_parser("diagnose", help="Diagnose feeds or a single URL")
    diag_cmd.add_argument("--threshold", type=int, default=1)
    diag_cmd.add_argument("--all", action="store_true", dest="check_all")
    diag_cmd.add_argument("--url", type=str, default=None)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == "reset-db":
        reset_db(DB_PATH)
        print(f"Reset all tables in {DB_PATH}.")
    elif args.command == "diagnose" and args.url:
        target = args.url.strip()
        category, detail = diagnose_feed({"name": target, "url": target})
        print(f"- {target}\n  Diagnosis: [{category}] {detail}")
    else:
        feeds = load_feeds(FEEDS_PATH)
        conn = init_db()
        try:
            if args.command == "diagnose":
                run_diagnostics(conn, feeds, threshold=args.threshold, check_all=args.check_all)
            else:
                run_digest(
                    conn,
                    feeds=feeds,
                    output_path=getattr(args, "output", None),
                    output_format=getattr(args, "format", "md"),
                )
        finally:
            conn.close()
            