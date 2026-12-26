import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

import rssnewsdigest as rnd


def _make_response(content: bytes | str, status_code: int = 200, raise_exc: Exception | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content.encode("utf-8") if isinstance(content, str) else content
    if raise_exc is not None:
        resp.raise_for_status.side_effect = raise_exc
    else:
        resp.raise_for_status.return_value = None
    return resp


SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example Feed</title>
    <item>
      <title>  First Story  </title>
      <link>https://example.com/1</link>
      <description>Short summary</description>
    </item>
    <item>
      <title>Second Story</title>
      <link>https://example.com/2</link>
      <description>Longer summary for testing excerpts.</description>
    </item>
    <item>
      <title>Missing Link</title>
      <description>Should be skipped</description>
    </item>
  </channel>
</rss>
"""


def test_load_feeds_valid_and_defaults(tmp_path: Path):
    cfg = tmp_path / "feeds.json"
    cfg.write_text(
        json.dumps([
            {"name": "HN", "url": "https://hnrss.org/frontpage"},
            {"url": "https://example.com/feed.xml"},
        ]),
        encoding="utf-8",
    )
    feeds = rnd.load_feeds(cfg)
    assert feeds == [
        {"name": "HN", "url": "https://hnrss.org/frontpage"},
        {"name": "https://example.com/feed.xml", "url": "https://example.com/feed.xml"},
    ]


@pytest.mark.parametrize(
    "payload,exc_type",
    [
        ("[]", ValueError),
        ("{}", ValueError),
        ('[{"name": "No URL"}]', ValueError),
    ],
)
def test_load_feeds_invalid(tmp_path: Path, payload: str, exc_type: type[Exception]):
    cfg = tmp_path / "feeds.json"
    cfg.write_text(payload, encoding="utf-8")
    with pytest.raises(exc_type):
        rnd.load_feeds(cfg)


def test_load_feeds_missing_file(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        rnd.load_feeds(tmp_path / "missing.json")


def test_db_lifecycle_seen_and_prune():
    conn = rnd.init_db(":memory:")
    try:
        urls = ["https://a.test/1", "https://a.test/2"]
        assert rnd.filter_unseen_urls(conn, urls) == set(urls)

        rnd.mark_as_seen(conn, ["https://a.test/1"])
        assert rnd.filter_unseen_urls(conn, urls) == {"https://a.test/2"}

        old_date = (date.today() - timedelta(days=45)).isoformat()
        conn.execute(
            "INSERT INTO seen_articles (url, seen_date) VALUES (?, ?)",
            ("https://a.test/old", old_date),
        )
        conn.commit()

        rnd.prune_old_articles(conn, days=30)
        remaining = {r[0] for r in conn.execute("SELECT url FROM seen_articles").fetchall()}
        assert remaining == {"https://a.test/1"}
    finally:
        conn.close()


def test_record_source_result_streaks():
    conn = rnd.init_db(":memory:")
    try:
        url = "https://example.com/rss.xml"
        rnd.record_source_result(conn, url, ok=False, error="timeout")
        rnd.record_source_result(conn, url, ok=False, error="503")
        row = conn.execute(
            "SELECT consecutive_failures, last_error, last_ok FROM source_health WHERE url = ?",
            (url,),
        ).fetchone()
        assert row[0] == 2
        assert row[1] == "503"
        assert row[2] is None

        rnd.record_source_result(conn, url, ok=True)
        row = conn.execute(
            "SELECT consecutive_failures, last_error, last_ok FROM source_health WHERE url = ?",
            (url,),
        ).fetchone()
        assert row[0] == 0
        assert row[1] is None
        assert row[2] == date.today().isoformat()
    finally:
        conn.close()


def test_fetch_feed_candidates_success_and_error():
    conn = rnd.init_db(":memory:")
    feeds = [
        {"name": "Good", "url": "https://good.test/rss"},
        {"name": "Bad", "url": "https://bad.test/rss"},
    ]

    def fake_get(url, headers=None, timeout=12):
        if "good.test" in url:
            return _make_response(SAMPLE_RSS)
        raise requests.ConnectionError("reset by peer")

    try:
        with patch("rssnewsdigest.requests.get", side_effect=fake_get), patch("rssnewsdigest.time.sleep"):
            items = rnd.fetch_feed_candidates(conn, feeds, max_per_feed=1)

        assert len(items) == 1
        assert items[0]["source"] == "Good"
        assert items[0]["title"] == "First Story"
        assert items[0]["url"] == "https://example.com/1"

        good_f = conn.execute("SELECT consecutive_failures FROM source_health WHERE url = ?", ("https://good.test/rss",)).fetchone()[0]
        bad_f = conn.execute("SELECT consecutive_failures FROM source_health WHERE url = ?", ("https://bad.test/rss",)).fetchone()[0]
        assert good_f == 0
        assert bad_f == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    "side_effect,status,content,expected_cat",
    [
        (requests.Timeout("boom"), 200, "", "network"),
        (None, 403, "", "blocked_or_network"),
        (None, 404, "", "check_url"),
        (None, 200, "<rss><channel></channel></rss>", "empty_feed"),
        (None, 200, SAMPLE_RSS, "ok"),
    ],
)
def test_diagnose_feed_categories(side_effect, status, content, expected_cat):
    with patch("rssnewsdigest.requests.get") as mock_get:
        if side_effect is not None:
            mock_get.side_effect = side_effect
        else:
            mock_get.return_value = _make_response(content, status_code=status)
        cat, _ = rnd.diagnose_feed({"name": "Test", "url": "https://test.local/feed"})
    assert cat == expected_cat


def test_enrich_excerpts_uses_fallback_when_short():
    candidates = [
        {"source": "S", "title": "T1", "url": "https://example.com/1", "excerpt": "Short"},
        {"source": "S", "title": "T2", "url": "https://example.com/2", "excerpt": "x" * 150},
    ]
    with (
        patch("rssnewsdigest.trafilatura.fetch_url", return_value="<html/>") as mock_fetch,
        patch("rssnewsdigest.trafilatura.extract", return_value="Extracted full article text."),
        patch("rssnewsdigest.time.sleep"),
    ):
        out = rnd.enrich_excerpts(candidates, max_articles=25)

    assert mock_fetch.call_count == 1
    assert out[0]["excerpt"] == "Extracted full article text."
    assert out[1]["excerpt"] == "x" * 150


def test_select_and_summarize_skips_404_and_filters_urls(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(rnd, "MODELS_TO_TRY", ["gemini-missing", "gemini-ok"])

    response_payload = json.dumps({
        "articles": [
            {
                "title": "Valid",
                "source": "Feed",
                "url": "https://example.com/1",
                "summary": "Valid summary.",
            },
            {
                "title": "Hallucinated",
                "source": "Feed",
                "url": "https://evil.example/999",
                "summary": "Should be dropped.",
            },
        ]
    })

    fake_client = MagicMock()

    def generate_side_effect(model, contents, config):
        if model == "gemini-missing":
            err = rnd.errors.ClientError(404, {"error": {"message": "not found"}})
            err.code = 404
            raise err
        return SimpleNamespace(text=response_payload)

    fake_client.models.generate_content.side_effect = generate_side_effect

    with patch("rssnewsdigest.genai.Client", return_value=fake_client):
        digest = rnd.select_and_summarize(
            [{"source": "Feed", "title": "Valid", "url": "https://example.com/1", "excerpt": "body"}],
            top_n=1,
        )

    assert [a.url for a in digest.articles] == ["https://example.com/1"]


def test_save_digest_formats_and_extension_normalization(tmp_path: Path):
    digest = rnd.NewsDigest(
        articles=[
            rnd.NewsSummary(
                title="Headline",
                source="Source",
                url="https://example.com/1",
                summary="Impact summary.",
            )
        ]
    )
    out = tmp_path / "out" / "2026-12-26.md"
    written = rnd.save_digest(digest, out, fmt="all")

    paths = {p.name for p in written}
    assert paths == {"2026-12-26.json", "2026-12-26.md"}
    assert (tmp_path / "out" / "2026-12-26.md").read_text(encoding="utf-8").startswith("# RSS News Digest")
    data = json.loads((tmp_path / "out" / "2026-12-26.json").read_text(encoding="utf-8"))
    assert len(data["articles"]) == 1


def test_reset_db_clears_tables(tmp_path: Path):
    db_file = tmp_path / "test.db"
    conn = rnd.init_db(str(db_file))
    rnd.mark_as_seen(conn, ["https://example.com/1"])
    rnd.record_source_result(conn, "https://example.com/rss", ok=False, error="err")
    conn.close()

    rnd.reset_db(str(db_file))

    conn = sqlite3.connect(str(db_file))
    try:
        assert conn.execute("SELECT COUNT(*) FROM seen_articles").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0] == 0
    finally:
        conn.close()


def test_run_digest_no_new_articles(capsys):
    conn = rnd.init_db(":memory:")
    try:
        rnd.mark_as_seen(conn, ["https://example.com/1", "https://example.com/2"])
        feeds = [{"name": "Example", "url": "https://example.com/rss.xml"}]

        with (
            patch("rssnewsdigest.requests.get", return_value=_make_response(SAMPLE_RSS)),
            patch("rssnewsdigest.time.sleep"),
            patch("rssnewsdigest.select_and_summarize") as mock_summarize,
        ):
            rnd.run_digest(conn, feeds=feeds)

        mock_summarize.assert_not_called()
        captured = capsys.readouterr().out
        assert "No new articles since the last run." in captured
    finally:
        conn.close()


def test_run_digest_end_to_end_marks_seen_and_exports(tmp_path: Path, capsys):
    conn = rnd.init_db(":memory:")
    try:
        old_date = (date.today() - timedelta(days=40)).isoformat()
        conn.execute(
            "INSERT INTO seen_articles (url, seen_date) VALUES (?, ?)",
            ("https://example.com/expired", old_date),
        )
        conn.commit()

        feeds = [{"name": "Example", "url": "https://example.com/rss.xml"}]
        summarized = rnd.NewsDigest(
            articles=[
                rnd.NewsSummary(
                    title="First Story",
                    source="Example",
                    url="https://example.com/1",
                    summary="Summary of first story.",
                )
            ]
        )
        out_base = tmp_path / "digests" / "2026-12-26"

        with (
            patch("rssnewsdigest.requests.get", return_value=_make_response(SAMPLE_RSS)),
            patch("rssnewsdigest.time.sleep"),
            patch("rssnewsdigest.enrich_excerpts", side_effect=lambda items, max_articles=25: items),
            patch("rssnewsdigest.select_and_summarize", return_value=summarized) as mock_summarize,
        ):
            rnd.run_digest(conn, feeds=feeds, output_path=out_base, output_format="all")

        mock_summarize.assert_called_once()
        seen_urls = {r[0] for r in conn.execute("SELECT url FROM seen_articles").fetchall()}
        assert "https://example.com/expired" not in seen_urls
        assert {"https://example.com/1", "https://example.com/2"}.issubset(seen_urls)

        assert (tmp_path / "digests" / "2026-12-26.md").exists()
        assert (tmp_path / "digests" / "2026-12-26.json").exists()
        out = capsys.readouterr().out
        assert "1. First Story (Example)" in out
        assert "Saved digest to" in out
    finally:
        conn.close()
