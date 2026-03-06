---
title: 'BitBucket AppInfo YAML Writer'
slug: 'bitbucket-appinfo-yaml-writer'
created: '2026-03-06'
status: 'completed'
stepsCompleted: [1, 2, 3, 4, 5]
tech_stack: ['Python 3.8+', 'requests', 'concurrent.futures', 'argparse', 'csv', 'logging', 'configparser', 'threading']
files_to_modify: ['appinfo_writer.py', 'config.example.ini', 'requirements.txt', 'tests/test_appinfo_writer.py']
code_patterns: ['BitbucketClient class', 'TrackingCSV class with Lock', 'ThreadPoolExecutor worker pattern', 'paginated API loop', 'atomic CSV writes', 'exponential backoff retry']
test_patterns: ['pytest', 'unittest.mock for requests']
---

# Tech-Spec: BitBucket AppInfo YAML Writer

**Created:** 2026-03-06

## Overview

### Problem Statement

Tens of thousands of repositories in BitBucket Data Center are missing a standard `appInfo.yaml` file at the root. These files need to be created and committed with the correct `apmCode` per repo, sourced from a CSV lookup. Repos not in the CSV still need the file, with a `null` placeholder.

### Solution

A Python script that first enumerates all repos from the BitBucket Data Center REST API, builds a progress-tracking CSV, then processes each repo — looking up the `apmCode` from the input CSV (or using `null` if absent), committing `appInfo.yaml` to the default branch if it doesn't exist, and updating the tracking file. Configurable rate limiting, structured failure logging, `--dry-run` mode, resume support, and optional `--retry-failed` mode are included.

### Scope

**In Scope:**
- Enumerate all repos from BitBucket API (all projects)
- Read input CSV (Project, Repo, APM code) as a lookup table
- Build and maintain a state-tracking CSV: project, repo, status (`pending` / `modified` / `skipped_existing` / `skipped_no_branch` / `failed`), timestamp, error message
- On resume: skip `modified`, `skipped_existing`, and `skipped_no_branch`; skip `failed` (leave for manual review), continue `pending`
- `--retry-failed` flag: reprocess only rows with status `failed`
- Authenticate via service account — precedence: CLI args > config file > env vars
- Check if `appInfo.yaml` already exists — mark `skipped_existing` if so
- Write and commit `appInfo.yaml` to default branch with correct `apmCode` (or `null`)
- Configurable rate limiting (max concurrent workers + inter-request delay)
- `--dry-run` flag: enumerate, build tracking file, report — no commits
- Automatic retry with exponential backoff for transient HTTP errors (429, 5xx)

**Out of Scope:**
- Updating existing `appInfo.yaml` files
- Retrying `failed` repos automatically (manual review required, unless `--retry-failed` used)
- Non-BitBucket Data Center platforms (GitHub, GitLab, Bitbucket Cloud)
- Creating branches or pull requests

## Context for Development

### Codebase Patterns

**Confirmed Clean Slate** — greenfield Python script, no legacy constraints.

- Single-file CLI script (`appinfo_writer.py`) using `argparse` for CLI interface
- `BitbucketClient` class encapsulates all API calls; uses `requests.Session` with basic auth set once
- All paginated API calls go through a single `_get_paginated()` method that loops on `isLastPage` / `nextPageStart`
- `TrackingCSV` class wraps the progress CSV with a `threading.Lock` for thread-safe row updates from concurrent workers; all file writes are atomic (write to temp file, then `os.replace()`)
- `process_repo()` is the per-repo worker function passed to `ThreadPoolExecutor`
- `time.sleep(delay)` called inside each worker after each API write to enforce rate limiting
- **Config loading order (lowest to highest priority):** environment variables → config file (INI) → CLI args. CLI args always win.

### Files to Reference

| File | Purpose |
| ---- | ------- |
| `appinfo_writer.py` | Main script — all logic |
| `config.example.ini` | Example config file showing all options |
| `requirements.txt` | Single dependency: `requests` |

### Technical Decisions

- **Auth precedence (unambiguous):** Environment variables are read first, then overridden by config file values if present, then overridden by CLI args if provided. CLI args have the highest priority.
- **Env var names:** `BITBUCKET_URL`, `BITBUCKET_USER`, `BITBUCKET_TOKEN`
- **Config file format:** INI (`configparser` stdlib); section `[bitbucket]` with keys `url`, `user`, `token`; section `[settings]` with keys `workers`, `delay`, `timeout`, `max_retries`
- **Rate limiting:** `--workers` (default: 5 threads) + `--delay` float seconds between API write calls (default: 0.5)
- **Request timeout:** `--timeout` int seconds applied to all API calls (default: 30). Prevents hung connections from blocking worker threads indefinitely.
- **Transient error retry:** `--max-retries` (default: 3). On HTTP 429 or 5xx response, retry with exponential backoff: `2^attempt` seconds (capped at 60s). On 429, respect `Retry-After` header if present. Errors that exhaust retries mark the repo as `failed`.
- **Mutually exclusive flags:** `--dry-run` and `--retry-failed` cannot be used together. Script exits with error if both are passed.
- **appInfo.yaml content:**
  ```yaml
  appInfo:
    apmCode: B123
  ```
  Repos not in input CSV get `apmCode: null` (unquoted — valid YAML null, NOT the string `"null"`)
- **Tracking CSV columns:** `project`, `repo`, `default_branch`, `status`, `timestamp`, `error`
- **Status values:** `pending` / `modified` / `skipped_existing` / `skipped_no_branch` / `failed`
- **Resume behaviour:** skip `modified`, `skipped_existing`, and `skipped_no_branch`; skip `failed` unless `--retry-failed` passed
- **Resume re-enumeration:** On every run (including resume), all repos are re-enumerated from the BitBucket API upfront. `tracking.initialize()` only adds rows — it never removes existing rows. Repos deleted from BitBucket since the last run will remain in the tracking CSV as `pending`; they will naturally receive a 404 on `get_default_branch` and be marked `skipped_no_branch` with an appropriate error message. New repos added to BitBucket between runs will be added to the tracking CSV as `pending` and processed.
- **Input CSV format:**
  - Must have a header row
  - Comma-delimited
  - Open with `encoding='utf-8-sig'` to handle UTF-8 BOM (common in Excel exports)
  - Required columns (case-insensitive): `project`, `repo`, `apm_code`
  - `project` is the Bitbucket **project key** (e.g., `MYPROJ`), NOT the display name
  - `apm_code` validation: must match regex `^[A-Za-z0-9]{4}$` (exactly 4 alphanumeric chars, no hyphens or underscores). Empty/missing values are treated as `null`. Invalid values (non-empty but not matching regex) log a WARNING and are loaded as `null`.
  - Sample input CSV:
    ```
    project,repo,apm_code
    MYPROJ,my-service,B123
    MYPROJ,another-repo,A4Z9
    OTHERPROJ,some-repo,
    ```
- **BitBucket DC REST API v1 endpoints:**
  - `GET /rest/api/1.0/projects` — list all projects (paginated)
  - `GET /rest/api/1.0/projects/{key}/repos` — list repos (paginated)
  - `GET /rest/api/1.0/projects/{key}/repos/{slug}/branches/default` — get default branch
  - `GET /rest/api/1.0/projects/{key}/repos/{slug}/raw/appInfo.yaml?at=refs/heads/{branch}` — check file existence (200 = exists, 404 = not present)
  - `PUT /rest/api/1.0/projects/{key}/repos/{slug}/browse/appInfo.yaml` — commit file (multipart, using `requests` `files=` parameter — see Task 5)
- **Commit message:** `chore: add appInfo.yaml [skip ci]`
- **Dry-run behaviour:** `main()` enumerates repos and calls `tracking.initialize()` to build the tracking CSV with all repos as `pending`. Workers are then invoked but each returns immediately after logging `[DRY RUN] Would process {project}/{repo}` — no API write calls and no `tracking.update()` calls are made. After dry run, all rows remain `pending` with blank `default_branch`.
- **Timestamps:** Use `datetime.now(timezone.utc).isoformat()` (NOT `datetime.utcnow()` which is deprecated in Python 3.12+)
- **Security note:** Passing `--token` as a CLI argument exposes the credential in the system process list (`ps aux`) and shell history. In production, prefer the env var (`BITBUCKET_TOKEN`) or config file approach. The config file should be chmod 600.

## Implementation Plan

### Tasks

- [x] Task 1: Create `requirements.txt`
  - File: `requirements.txt`
  - Action: Create file with single dependency
  - Content:
    ```
    requests>=2.28.0
    ```

- [x] Task 2: Create `config.example.ini`
  - File: `config.example.ini`
  - Action: Create example config file documenting all options
  - Content:
    ```ini
    [bitbucket]
    url = https://bitbucket.example.com
    user = svc-account
    # Prefer env var BITBUCKET_TOKEN over putting token here.
    # If stored here, chmod this file to 600.
    token = your-personal-access-token

    [settings]
    workers = 5
    delay = 0.5
    timeout = 30
    max_retries = 3
    ```
  - Notes: All keys are optional — any value omitted here falls back to env var or CLI arg

- [x] Task 3: Implement script skeleton and CLI argument parsing
  - File: `appinfo_writer.py`
  - Action: Create file with all imports, constants, and `argparse` setup in `parse_args()`
  - Imports needed: `argparse`, `csv`, `configparser`, `concurrent.futures`, `logging`, `os`, `sys`, `tempfile`, `threading`, `time`, `re`, `datetime.datetime`, `datetime.timezone`, `requests`
  - CLI arguments to define:
    - `--url` — BitBucket base URL
    - `--user` — service account username
    - `--token` — service account token/password (**security warning in help text:** "Avoid on shared systems; prefer BITBUCKET_TOKEN env var")
    - `--config` — path to INI config file (default: `config.ini`)
    - `--input-csv` — path to input CSV with APM codes (required)
    - `--tracking-csv` — path to tracking state CSV (default: `tracking.csv`)
    - `--workers` — number of concurrent threads (default: 5, type: int)
    - `--delay` — seconds to sleep after each write API call (default: 0.5, type: float)
    - `--timeout` — HTTP request timeout in seconds (default: 30, type: int)
    - `--max-retries` — max retries for transient errors (default: 3, type: int)
    - `--dry-run` — flag: enumerate and build tracking CSV, but do not commit
    - `--retry-failed` — flag: reprocess only rows with status `failed`
    - `--log-level` — logging level (default: `INFO`, choices: DEBUG/INFO/WARNING/ERROR)
  - After `parse_args()`, immediately validate mutually exclusive flags:
    ```python
    if args.dry_run and args.retry_failed:
        parser.error("--dry-run and --retry-failed are mutually exclusive")
    ```
  - Notes: Add `if __name__ == '__main__': main()` at bottom

- [x] Task 4: Implement config loading with precedence (env vars → config file → CLI args)
  - File: `appinfo_writer.py`
  - Action: Implement `load_config(args)` function that returns a unified config dict
  - Logic (in order — later steps override earlier):
    1. Start with defaults dict: `{'workers': 5, 'delay': 0.5, 'timeout': 30, 'max_retries': 3}`
    2. Read env vars: `BITBUCKET_URL`, `BITBUCKET_USER`, `BITBUCKET_TOKEN` — set in config dict if present
    3. If `args.config` file exists, read with `configparser`; values in `[bitbucket]` and `[settings]` override existing config dict values
    4. If CLI args (`args.url`, `args.user`, `args.token`, `args.workers`, `args.delay`, `args.timeout`, `args.max_retries`) are not `None`, they override all
    5. Raise `SystemExit` with clear message if `url`, `user`, or `token` is still unset, identifying the specific missing key
  - Notes: `args.url/user/token` default to `None` in argparse (not set = not provided); check `if args.url is not None` before overriding

- [x] Task 5: Implement `BitbucketClient` class
  - File: `appinfo_writer.py`
  - Action: Implement class with the following methods:

  **`__init__(self, base_url, user, token, timeout=30, max_retries=3)`**
  - Create `requests.Session`
  - Set session auth: `session.auth = (user, token)`
  - Set session headers: `{'Accept': 'application/json'}`
  - Store `base_url` (strip trailing slash), `timeout`, `max_retries`

  **`_request_with_retry(self, method, url, **kwargs)`**
  - Executes `self.session.request(method, url, timeout=self.timeout, **kwargs)`
  - On HTTP 429 or 5xx response: retry up to `self.max_retries` times
    - On 429: sleep `int(response.headers.get('Retry-After', 2 ** attempt))` seconds
    - On 5xx: sleep `min(2 ** attempt, 60)` seconds
    - Log WARNING on each retry: `Retry {attempt}/{max_retries} for {method} {url} after {status}`
  - After exhausting retries, call `response.raise_for_status()` to propagate the error
  - On non-retryable 4xx (except 429): call `response.raise_for_status()` immediately
  - Returns the final successful response object

  **`_get_paginated(self, path, params=None)`**
  - `start = 0`
  - Loop:
    - Call `_request_with_retry('GET', f'{self.base_url}{path}', params={**(params or {}), 'limit': 100, 'start': start})`
    - Call `response.raise_for_status()`
    - Parse `data = response.json()`
    - Yield each item from `data['values']`
    - If `data['isLastPage']` is True: break
    - Set `start = data['nextPageStart']`

  **`get_all_repos(self)`**
  - Call `_get_paginated('/rest/api/1.0/projects')`
  - For each project (extract `key` field), call `_get_paginated(f'/rest/api/1.0/projects/{key}/repos')`
  - Yield `(project_key, repo['slug'])` tuples

  **`get_default_branch(self, project_key, repo_slug)`**
  - Call `_request_with_retry('GET', f'{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/branches/default', params=None)`
  - If status 200: return `response.json()['displayId']`
  - If status 404: log at DEBUG level: `404 on branches/default for {project_key}/{repo_slug}: {response.text[:200]}` (could be empty repo or deleted repo); return `None`
  - For any other status: call `response.raise_for_status()`

  **`file_exists(self, project_key, repo_slug, branch)`**
  - Call `_request_with_retry('GET', f'{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/raw/appInfo.yaml', params={'at': f'refs/heads/{branch}'})`
  - If status 200: return `True`
  - If status 404: return `False`
  - For any other status: call `response.raise_for_status()`

  **`commit_file(self, project_key, repo_slug, branch, content)`**
  - PUT `/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/browse/appInfo.yaml`
  - Use `files=` parameter (NOT `data=`) so `requests` sends `multipart/form-data`:
    ```python
    self._request_with_retry(
        'PUT',
        f'{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/browse/appInfo.yaml',
        files={
            'content': ('appInfo.yaml', content, 'text/plain'),
            'message': (None, 'chore: add appInfo.yaml [skip ci]'),
            'branch': (None, branch),
        }
    )
    ```
  - Call `response.raise_for_status()`
  - Note: `files=` with `(None, value)` tuples sends non-file fields as multipart parts without a filename, which is correct for Bitbucket DC's browse API

- [x] Task 6: Implement `TrackingCSV` class
  - File: `appinfo_writer.py`
  - Action: Implement class with thread-safe, crash-safe row management
  - CSV columns: `project`, `repo`, `default_branch`, `status`, `timestamp`, `error`

  **`__init__(self, path)`**
  - Store `path`; init `self._lock = threading.Lock()`
  - If file exists: load all rows into `self._rows` dict keyed by `(project, repo)`, preserving all field values
  - If file does not exist: init `self._rows = {}`

  **`_write_atomic(self)`**
  - **MUST be called while holding `self._lock`**
  - Write all rows to a temp file in the same directory as `self.path` using `tempfile.NamedTemporaryFile(delete=False, dir=os.path.dirname(self.path) or '.')`
  - On success: call `os.replace(tmp_path, self.path)` (atomic on POSIX; best-effort on Windows)
  - On failure: delete the temp file and re-raise the exception

  **`initialize(self, repos)`**
  - `repos` is a list of `(project_key, repo_slug)` tuples
  - For each repo NOT already in `self._rows`, add entry: `{'project': key, 'repo': slug, 'default_branch': '', 'status': 'pending', 'timestamp': '', 'error': ''}`
  - Existing rows (any status) are left untouched
  - Call `_write_atomic()` (acquire lock first)
  - Returns count of new rows added

  **`get_rows_to_process(self, retry_failed=False)`**
  - Return list of row dicts where `status == 'pending'`
  - If `retry_failed=True`, also include rows where `status == 'failed'`
  - No lock needed (read-only, called before workers start)

  **`update(self, project, repo, status, default_branch=None, error='')`**
  - Acquire `self._lock` with `try/finally` to guarantee release:
    ```python
    self._lock.acquire()
    try:
        row = self._rows[(project, repo)]
        row['status'] = status
        row['timestamp'] = datetime.now(timezone.utc).isoformat()
        row['error'] = error
        if default_branch is not None:
            row['default_branch'] = default_branch
        self._write_atomic()
    finally:
        self._lock.release()
    ```
  - Note: `default_branch=None` (not empty string) as sentinel so caller can explicitly set it without accidentally overwriting an existing value with blank

  **`summary(self)`**
  - Return dict: `{'pending': n, 'modified': n, 'skipped_existing': n, 'skipped_no_branch': n, 'failed': n}`
  - No lock needed (called after all workers complete)

- [x] Task 7: Implement `load_input_csv()` function
  - File: `appinfo_writer.py`
  - Action: Implement `load_input_csv(path)` that reads the input APM CSV
  - Open file with `encoding='utf-8-sig'` (handles UTF-8 BOM from Excel exports)
  - Use `csv.DictReader` for header-based parsing; normalize header names to lowercase and strip whitespace
  - Required columns: `project`, `repo`, `apm_code` — exit with clear error if any are missing
  - For each row:
    - `apm_code` value: strip whitespace
    - If empty/missing: store as string `'null'`
    - If matches `^[A-Za-z0-9]{4}$`: store as-is
    - Else: log `WARNING: Row {n} has invalid apm_code '{value}' (must be 4 alphanumeric chars) — treating as null`; store as `'null'`
  - Key: `(row['project'].strip().upper(), row['repo'].strip().lower())`
  - Return the populated dict
  - Note: `project` is the Bitbucket project key (uppercase), not the display name

- [x] Task 8: Implement `process_repo()` worker function
  - File: `appinfo_writer.py`
  - Action: Implement `process_repo(row, apm_lookup, client, tracking, delay, dry_run)` function
  - Wrap entire function body in `try/except Exception` — on any unhandled exception: log ERROR with traceback; call `tracking.update(project, repo, 'failed', error=str(e))`; return
  - Logic:
    1. Extract `project`, `repo` from `row`
    2. Look up `apm_code = apm_lookup.get((project.upper(), repo.lower()), 'null')`
    3. Build YAML content string as a plain Python string (do NOT use PyYAML — guarantees unquoted null):
       ```python
       content = f"appInfo:\n  apmCode: {apm_code}\n"
       ```
       When `apm_code == 'null'`, this produces `apmCode: null` (valid YAML null, not a string)
    4. If `dry_run`: log `[DRY RUN] Would process {project}/{repo} (apmCode: {apm_code})`; return immediately. **Do NOT call `tracking.update()`** — rows remain `pending` as initialized.
    5. Get default branch: `branch = client.get_default_branch(project, repo)`
    6. If `branch` is `None`: call `tracking.update(project, repo, 'skipped_no_branch', error='no default branch or repo not found (404)')` and return
    7. Call `tracking.update(project, repo, 'pending', default_branch=branch)` to persist the branch name
    8. Check `client.file_exists(project, repo, branch)`: if `True`, call `tracking.update(project, repo, 'skipped_existing', default_branch=branch, error='appInfo.yaml already exists')` and return
    9. Call `client.commit_file(project, repo, branch, content)`
    10. Call `tracking.update(project, repo, 'modified', default_branch=branch)`
    11. Call `time.sleep(delay)`

- [x] Task 9: Implement `main()` orchestration function
  - File: `appinfo_writer.py`
  - Action: Implement `main()` tying all components together
  - Logic:
    1. `args = parse_args()` (mutual exclusion check happens inside `parse_args`)
    2. Configure `logging.basicConfig(level=args.log_level, format='%(asctime)s %(levelname)s %(message)s')`
    3. `config = load_config(args)`
    4. `apm_lookup = load_input_csv(args.input_csv)`
    5. `client = BitbucketClient(config['url'], config['user'], config['token'], timeout=config['timeout'], max_retries=config['max_retries'])`
    6. Log: `Enumerating all repositories from {config['url']}...`
    7. Enumerate repos with progress logging: collect `(project_key, repo_slug)` tuples; log `Enumerated {n} repos...` every 1000
    8. Log: `Found {len(repos)} total repositories`
    9. `tracking = TrackingCSV(args.tracking_csv)`
    10. `new_count = tracking.initialize(repos)`
    11. Log: `Tracking CSV: {new_count} new repos added. State saved to {args.tracking_csv}`
    12. `rows_to_process = tracking.get_rows_to_process(retry_failed=args.retry_failed)`
    13. If `args.dry_run`: log `[DRY RUN] Would process {len(rows_to_process)} repos. No commits will be made.`
    14. Else: log `Processing {len(rows_to_process)} repos with {config['workers']} workers...`
    15. If `config['workers'] > 20`: log `WARNING: workers > 20 may cause TrackingCSV write contention`
    16. Use `with ThreadPoolExecutor(max_workers=config['workers']) as executor:` and `executor.map()` to call `process_repo` for each row
    17. After pool completes: retrieve and print `tracking.summary()` as a formatted report

- [x] Task 10: Create unit tests
  - File: `tests/test_appinfo_writer.py`
  - Action: Create test file with `pytest` and `unittest.mock`
  - Tests to implement:
    - `test_load_config_env_vars` — env vars are picked up when no config file or CLI args
    - `test_load_config_cli_overrides_env` — CLI args win over env vars
    - `test_load_config_ini_overrides_env` — config file values override env vars; CLI still wins over config file
    - `test_load_config_missing_credentials_exits` — missing url/user/token causes SystemExit with informative message
    - `test_get_paginated_single_page` — mock response with `isLastPage: true`, assert yields correct items
    - `test_get_paginated_multi_page` — mock two pages, assert all items yielded and `nextPageStart` used correctly
    - `test_file_exists_true` — mock 200 response, assert returns True
    - `test_file_exists_false` — mock 404 response, assert returns False
    - `test_commit_file_uses_files_param` — assert `requests` `files=` kwarg is used (not `data=`) and contains `content`, `message`, `branch` keys
    - `test_retry_on_429` — mock first call returns 429 with `Retry-After: 1`, second returns 200; assert request made twice
    - `test_retry_on_503` — mock first two calls return 503, third returns 200; assert request made three times
    - `test_retry_exhausted_raises` — mock all calls return 503; assert `HTTPError` raised after `max_retries`
    - `test_process_repo_skips_existing_file` — mock file_exists=True, assert tracking updated to `skipped_existing`
    - `test_process_repo_commits_new_file` — mock file_exists=False, assert commit_file called with `files=` and tracking=`modified`
    - `test_process_repo_dry_run` — assert no API write calls made and tracking.update NOT called when dry_run=True
    - `test_process_repo_handles_exception` — mock commit_file raises, assert tracking=`failed` with error message
    - `test_process_repo_null_apm_code` — repo not in lookup, assert YAML content is `"appInfo:\n  apmCode: null\n"` (not `"null"`)
    - `test_process_repo_empty_repo` — mock get_default_branch returns None, assert tracking=`skipped_no_branch`
    - `test_tracking_csv_atomic_write` — mock `os.replace`; assert temp file written then replaced (not direct write)
    - `test_tracking_csv_lock_released_on_exception` — mock `_write_atomic` raises; assert lock is released after exception
    - `test_tracking_csv_resume` — existing CSV loaded, only pending rows returned by `get_rows_to_process`
    - `test_tracking_csv_retry_failed` — `retry_failed=True` returns both pending and failed rows
    - `test_load_input_csv_valid` — valid CSV loaded correctly; keys uppercased project, lowercased repo
    - `test_load_input_csv_bom` — CSV with UTF-8 BOM parsed correctly
    - `test_load_input_csv_invalid_apm_code` — non-matching apm_code logs WARNING and is stored as `'null'`
    - `test_load_input_csv_empty_apm_code` — empty apm_code stored as `'null'` without warning
    - `test_parse_args_dry_run_and_retry_failed_mutually_exclusive` — passing both flags causes SystemExit

### Acceptance Criteria

- [x] AC 1: Given a repo exists in BitBucket and is present in the input CSV, when the script runs, then `appInfo.yaml` is committed to the default branch containing the correct 4-character `apmCode` value from the CSV.

- [x] AC 2: Given a repo exists in BitBucket and is NOT present in the input CSV, when the script runs, then `appInfo.yaml` is committed containing `apmCode: null` (unquoted YAML null, not the string `"null"`).

- [x] AC 3: Given a repo already has `appInfo.yaml` at the root of its default branch, when the script runs, then no commit is made and the repo is marked `skipped_existing` in the tracking CSV.

- [x] AC 4: Given a repo has no default branch (empty repo or deleted repo returning 404), when the script processes it, then it is marked `skipped_no_branch` with error message `no default branch or repo not found (404)`, the 404 response body is logged at DEBUG level, and the script continues to the next repo.

- [x] AC 5: Given `--dry-run` is passed, when the script runs, then no `PUT` API calls are made, the tracking CSV is built/updated with all repos remaining as `pending` (with blank `default_branch`), and a summary report is printed.

- [x] AC 6: Given `--dry-run` and `--retry-failed` are both passed, when the script is invoked, then it exits immediately with a clear error message stating the flags are mutually exclusive.

- [x] AC 7: Given a tracking CSV from a previous run exists with some repos marked `modified`, `skipped_existing`, or `skipped_no_branch`, when the script resumes, then those repos are not reprocessed and only `pending` rows are attempted.

- [x] AC 8: Given a tracking CSV from a previous run has rows marked `failed`, when the script runs without `--retry-failed`, then failed rows are skipped; when run with `--retry-failed`, then failed rows are reprocessed.

- [x] AC 9: Given credentials are set in env vars, config file, and CLI args simultaneously, when the script loads config, then CLI arg values take precedence over config file, which takes precedence over env vars.

- [x] AC 10: Given `--delay 1.0` and `--workers 3` are passed, when the script processes repos, then each worker sleeps 1.0 seconds after each successful write API call, and no more than 3 concurrent threads are active.

- [x] AC 11: Given a BitBucket instance with repos spread across multiple paginated API responses, when `get_all_repos()` runs, then all repos across all pages of all projects are enumerated.

- [x] AC 12: Given a commit API call returns HTTP 503 twice then 200, when the script processes that repo, then it retries automatically (up to `--max-retries` times) with exponential backoff and succeeds on the third attempt.

- [x] AC 13: Given a commit API call returns HTTP 503 on every attempt including all retries, when the script processes that repo, then the error is logged, the repo is marked `failed` in the tracking CSV, and the script continues processing remaining repos.

- [x] AC 14: Given the script is run with no `url`, `user`, or `token` resolvable from any source, when the script starts, then it exits immediately with a clear error message identifying the specific missing credential(s).

- [x] AC 15: Given the tracking CSV write is interrupted mid-write (simulated), when the script resumes, then the tracking file is not corrupted (atomic write via temp file + `os.replace()` ensures this).

## Review Notes

- Adversarial review completed
- Findings: 12 total, 11 fixed (F1–F10, F12), 1 skipped noise (F11)
- Resolution approach: auto-fix
- Key fixes applied: executor.map iterator consumed; configparser inline comment stripping; Retry-After ValueError guard; TrackingCSV.initialize lock scope narrowed; deterministic temp file name; redundant CSV write removed from process_repo; TrackingCSV malformed row protection; get_default_branch test coverage added; commit_file field value assertions added; summary output via logger

## Additional Context

### Dependencies

- **External libraries:** `requests>=2.28.0` (only non-stdlib dependency)
- **Runtime:** Python 3.8+
- **BitBucket DC REST API v1** — must be enabled and accessible from the machine running the script
- **Service account permissions:** needs repository read access (to enumerate and check file existence) and write access (to commit files) across all target projects
- **Filesystem:** script must have write permission to the directory containing the tracking CSV (for atomic temp file creation)

### Testing Strategy

**Unit tests** (`tests/test_appinfo_writer.py`):
- Use `pytest` + `unittest.mock.patch` to mock `requests.Session` responses
- Test each class/function in isolation
- Mock `time.sleep` to avoid slow tests
- Run with: `pytest tests/ -v`

**Manual integration testing steps:**
1. Create a test BitBucket project with 2-3 repos (one with `appInfo.yaml` already present, one empty/no-branch repo)
2. Create a small input CSV covering some repos, omitting others; include one row with an invalid apm_code to verify warning
3. Run with `--dry-run` — verify tracking CSV built correctly with all rows `pending`, no commits made
4. Run without `--dry-run` — verify commits appear in BitBucket, tracking CSV updated correctly
5. Re-run — verify already-processed repos are skipped (status `skipped_existing` or `skipped_no_branch` as appropriate)
6. Manually mark one row as `failed` in tracking CSV; run with `--retry-failed` — verify it is reprocessed
7. Run with both `--dry-run` and `--retry-failed` — verify script exits with error

### Notes

**High-risk items:**
- **Protected branches:** Repos with protected default branches requiring PRs will receive a non-retryable 4xx error on commit and be marked `failed`. Document this in the README.
- **Token permissions:** A service account token with read-only access will silently fail on commits with a 4xx. Validate write access against a test repo before bulk run.
- **`apmCode: null` formatting:** Built as a plain string — do NOT use PyYAML, to guarantee unquoted output.
- **Pagination completeness:** Log enumeration progress every 1000 repos to give operators visibility during long runs.

**Known limitations:**
- The script rewrites the full tracking CSV on every status update using atomic writes. For 50k repos (~5MB file), each write is slightly slow but correctness is guaranteed.
- On Windows, `os.replace()` may fail if the destination file is locked. This is acceptable given the target environment is Linux/macOS CI runners.
- Re-enumeration on every run is intentional (ensures tracking stays in sync with BitBucket state) but adds API load. For very large instances, the enumeration alone may take several minutes.

**Security reminders:**
- Do not pass `--token` on shared systems — it appears in `ps aux` and shell history
- Recommended credential delivery: env var `BITBUCKET_TOKEN` or `chmod 600` config file
- The tracking CSV contains project/repo names but no credentials; it is safe to store in version control if needed for audit purposes

**Future considerations (out of scope):**
- A `--update` mode to overwrite existing `appInfo.yaml` files with corrected `apmCode` values
- Progress bar (e.g., `tqdm`) for interactive use
- Output a separate `failed-repos.csv` report filtered from the tracking CSV
- `--skip-projects` / `--only-projects` filter flags for targeted runs
