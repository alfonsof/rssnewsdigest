# rssnewsdigest

Standalone Python CLI utility to fetch news articles from **RSS/Atom feeds**, deduplicate items in SQLite, track feed health, diagnose broken feeds, and generate a structured digest using Gemini.

## Features

- **RSS/Atom ingestion**: Parses feeds with `feedparser` and extracts titles, links, and summaries without needing HTML CSS selectors.
- **Fallback content extraction**: Uses `trafilatura` only when a feed entry lacks a usable summary/excerpt.
- **Persistent deduplication**: Tracks seen URLs in SQLite (`seen_articles`) using ISO 8601 dates (`YYYY-MM-DD`) and automatically prunes entries older than 30 days.
- **Feed health & diagnostics**: Records consecutive failures in SQLite (`source_health`) and includes a `diagnose` subcommand to classify issues (`network`, `blocked_or_network`, `check_url`, `invalid_xml`, `empty_feed`).
- **Structured output & URL guardrail**: Uses `pydantic` schemas with Gemini (`response_schema`) and filters out any URL not present in the fetched candidate list.

## Project Structure

```text
rssnewsdigest/
├── rssnewsdigest.py    # Main CLI script (digest, diagnose, and reset-db subcommands)
├── feeds.json          # Target RSS/Atom feeds configuration
├── rssnewsdigest.db    # Local SQLite database (generated at runtime)
├── requirements.txt    # Runtime dependencies
├── README.md           # Project overview, setup, SQLite schema, CLI reference, and test guide
├── LICENSE             # Repository license (standard GitHub spelling)
├── .gitignore          # Ignores .venv, SQLite DBs, digests/, and caches
└── tests/
    ├── __init__.py     # Marks tests as a Python package
    └── test_webnewsdigest.py  # Unit and pipeline tests for rssnewsdigest.py
```

## Requirements

- **Python**: 3.10 or higher.
- **Gemini API key**: A valid `GEMINI_API_KEY` environment variable is required to run `digest`.
- **Packages** (in `requirements.txt`): `requests`, `feedparser`, `trafilatura`, `google-genai`, `pydantic`.

## Setup with a `.venv` Virtual Environment

A Python environment is a self-contained directory that includes a specific version of Python and a set of installed packages. It is recommended using Python virtual environments for each project.

Before running the digest commands, set the `GEMINI_API_KEY` environment variable with your Gemini API key (the shell snippets below set it for the current session only, so you can also persist it in your OS environment variables or a local `.env` file).

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export GEMINI_API_KEY="your_api_key_here"
```

### Windows (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:GEMINI_API_KEY="your_api_key_here"
```

### Windows (CMD)

```bat
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
set GEMINI_API_KEY=your_api_key_here
```

## Configuration

Edit `feeds.json` to add your RSS/Atom feeds (standard JSON does not support comments or trailing commas):

```json
[
  {
    "name": "Hacker News",
    "url": "https://hnrss.org/frontpage"
  },
  {
    "name": "Ars Technica",
    "url": "https://feeds.arstechnica.com/arstechnica/technology-lab"
  }
]
```

## CLI Reference

```text
python rssnewsdigest.py [command] [options]
```

### `digest` (default)

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--output` | `PATH` | `None` | Optional base file path for exporting the digest (`.md` or `.json` suffixes are stripped to avoid double extensions). |
| `--format` | `md`, `json`, `all` | `md` | Export format when `--output` is set. |

### `diagnose`

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--threshold` | `INT` | `1` | Minimum consecutive failures required to include a feed from `feeds.json`. |
| `--all` | flag | `False` | Diagnose all feeds in `feeds.json` regardless of failure count. |
| `--url` | `STR` | `None` | Diagnose a single RSS/Atom feed URL without reading `feeds.json` or touching SQLite. |

### `reset-db`

| Parameter | Type / Values | Default | Description |
| --- | --- | --- | --- |
| `--yes` | flag | **Required** | Confirms deletion of all rows in `seen_articles` and `source_health`, then runs `VACUUM`. |

## Usage Examples

```bash
# Generate the digest (both commands are equivalent)
python rssnewsdigest.py
python rssnewsdigest.py digest

# Export to Markdown, JSON, or both
python rssnewsdigest.py digest --format md --output digests/2026-12-25
python rssnewsdigest.py digest --format json --output digests/2026-12-25
python rssnewsdigest.py digest --format all --output digests/2026-12-25

# Diagnose failing or all configured feeds
python rssnewsdigest.py diagnose
python rssnewsdigest.py diagnose --threshold 3
python rssnewsdigest.py diagnose --all

# Diagnose a single feed URL
python rssnewsdigest.py diagnose --url "https://hnrss.org/frontpage"

# Reset local SQLite database
python rssnewsdigest.py reset-db --yes
```

## SQLite Schema

`rssnewsdigest.db` is created automatically on first run with two tables:

- `seen_articles (url PRIMARY KEY, seen_date)` — prevents re-processing already evaluated URLs.
- `source_health (url PRIMARY KEY, consecutive_failures, last_error, last_ok, updated_at)` — tracks feed reliability over time.


## Tests

Install `pytest` in your virtual environment (`pip install pytest`).

Run the unit test suite from the repository root with `python -m pytest -v` (or `pytest -v`), which discovers tests under `tests/` and verifies feed loading, SQLite persistence, feed diagnostics, Gemini fallback handling, digest export, and `run_digest`.

## Notes

- Respect feed rate limits and keep polite delays between requests.
- Never commit your `GEMINI_API_KEY` or local `.db` files to the repository.

## License

This code is released under the MIT License. See LICENSE file.
