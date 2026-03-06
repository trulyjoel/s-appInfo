# s-appInfo

Bulk-creates `appInfo.yaml` at the root of every BitBucket Data Center repository that doesn't already have one. APM codes are sourced from an input CSV; repos not in the CSV get `apmCode: null`.

## What it does

1. Enumerates all projects and repos via the BitBucket DC REST API
2. Builds (or resumes from) a `tracking.csv` that records the status of every repo
3. For each pending repo: checks whether `appInfo.yaml` already exists, and if not, commits it to the default branch
4. Prints a summary of results when done

Each repo ends up in one of these states in the tracking CSV:

| Status | Meaning |
|---|---|
| `modified` | `appInfo.yaml` was committed successfully |
| `skipped_existing` | File already existed — no change made |
| `skipped_no_branch` | Repo has no default branch (empty or deleted) |
| `failed` | An error occurred — review the `error` column |
| `pending` | Not yet processed |

## Requirements

- Python 3.8+
- A BitBucket Data Center instance (not Bitbucket Cloud)
- A service account with **read** access to all projects and **write** access to all repos

## Setup

```bash
pip install -r requirements.txt
```

Copy the example config and fill in your credentials:

```bash
cp config.example.ini config.ini
chmod 600 config.ini   # credentials are in here
```

Edit `config.ini`:

```ini
[bitbucket]
url = https://bitbucket.example.com
user = svc-account
token = your-personal-access-token

[settings]
workers = 5
delay = 0.5
timeout = 30
max_retries = 3
```

## Input CSV format

The input CSV maps BitBucket repos to their APM codes. It must have a header row with (at minimum) these columns — case-insensitive:

| Column | Description |
|---|---|
| `project` | BitBucket **project key** (e.g. `MYPROJ`) — not the display name |
| `repo` | Repository slug |
| `apm_code` | Exactly 4 alphanumeric characters (e.g. `B123`). Leave blank for null. |

Example:

```csv
project,repo,apm_code
MYPROJ,my-service,B123
MYPROJ,another-repo,A4Z9
OTHERPROJ,some-repo,
```

- Repos not listed in the CSV will receive `apmCode: null`
- Invalid APM codes (non-empty but not matching `^[A-Za-z0-9]{4}$`) log a warning and are treated as null
- UTF-8 BOM (common in Excel exports) is handled automatically

## Running

### Dry run first (recommended)

Enumerates all repos and builds the tracking CSV without making any commits:

```bash
python appinfo_writer.py --input-csv apm-codes.csv --dry-run
```

Inspect `tracking.csv` to verify the repo list looks right before proceeding.

### Full run

```bash
python appinfo_writer.py --input-csv apm-codes.csv
```

### Resume an interrupted run

Re-run the same command. Repos already marked `modified`, `skipped_existing`, or `skipped_no_branch` are skipped automatically. Only `pending` rows are processed.

### Retry failed repos

```bash
python appinfo_writer.py --input-csv apm-codes.csv --retry-failed
```

Processes only rows with status `failed`. Use after investigating failures — protected branches and permission errors are the most common causes.

## All options

```
--url URL              BitBucket base URL
--user USER            Service account username
--token TOKEN          Service account token (avoid on shared systems; prefer BITBUCKET_TOKEN env var)
--config PATH          Path to INI config file (default: config.ini)
--input-csv PATH       Path to input CSV with APM codes (required)
--tracking-csv PATH    Path to tracking state CSV (default: tracking.csv)
--workers N            Concurrent threads (default: 5)
--delay SECS           Sleep after each write API call in seconds (default: 0.5)
--timeout SECS         HTTP request timeout in seconds (default: 30)
--max-retries N        Retries for 429/5xx responses (default: 3)
--dry-run              Build tracking CSV only — no commits
--retry-failed         Reprocess failed rows only
--log-level LEVEL      DEBUG / INFO / WARNING / ERROR (default: INFO)
```

## Credentials

Credentials are resolved in this order (later sources win):

1. Environment variables: `BITBUCKET_URL`, `BITBUCKET_USER`, `BITBUCKET_TOKEN`
2. Config file (`config.ini` by default)
3. CLI flags (`--url`, `--user`, `--token`)

**Security note:** Avoid passing `--token` on shared systems — it appears in `ps aux` and shell history. Prefer the `BITBUCKET_TOKEN` environment variable or a `chmod 600` config file.

## Rate limiting

The script sleeps `--delay` seconds after each successful commit. Combined with `--workers`, this gives predictable API load:

- Default: 5 workers × 0.5s delay ≈ 10 commits/second maximum
- For large instances, start conservatively: `--workers 3 --delay 1.0`

Transient errors (HTTP 429 and 5xx) are retried automatically with exponential backoff.

## Known limitations

- **Protected branches:** Repos with branch protection requiring PRs will receive a 4xx on commit and be marked `failed`. Process these manually after the bulk run.
- **Empty repos:** Repos with no commits have no default branch. They are marked `skipped_no_branch` and skipped.
- **Large instances:** The tracking CSV is fully rewritten on every status update. For 50k repos (~5MB file), writes are slightly slow but correct (atomic via temp file + `os.replace`).

## Running tests

```bash
pytest tests/ -v
```
