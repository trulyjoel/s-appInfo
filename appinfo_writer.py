#!/usr/bin/env python3
"""BitBucket AppInfo YAML Writer — commits appInfo.yaml to all repos missing it."""

import argparse
import concurrent.futures
import configparser
import csv
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

import requests

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CLI Argument Parsing
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Write appInfo.yaml to all BitBucket repos that are missing it."
    )
    parser.add_argument("--url", default=None, help="BitBucket base URL")
    parser.add_argument("--user", default=None, help="Service account username")
    parser.add_argument(
        "--token",
        default=None,
        help="Service account token/password. Avoid on shared systems; prefer BITBUCKET_TOKEN env var",
    )
    parser.add_argument(
        "--config", default="config.ini", help="Path to INI config file (default: config.ini)"
    )
    parser.add_argument("--input-csv", required=True, help="Path to input CSV with APM codes")
    parser.add_argument(
        "--tracking-csv",
        default="tracking.csv",
        help="Path to tracking state CSV (default: tracking.csv)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of concurrent threads (default: 5)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Seconds to sleep after each write API call (default: 0.5)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="HTTP request timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        dest="max_retries",
        help="Max retries for transient errors (default: 3)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Enumerate and build tracking CSV, but do not commit",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Reprocess only rows with status 'failed'",
    )
    parser.add_argument(
        "--skip-null",
        action="store_true",
        dest="skip_null",
        help="Skip repos that do not have a valid APM code (apmCode would be null)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )

    args = parser.parse_args()

    if args.dry_run and args.retry_failed:
        parser.error("--dry-run and --retry-failed are mutually exclusive")

    return args


# ---------------------------------------------------------------------------
# Config Loading
# ---------------------------------------------------------------------------

def load_config(args):
    """Load config with precedence: env vars < config file < CLI args."""
    config = {"workers": 5, "delay": 0.5, "timeout": 30, "max_retries": 3}

    # 1. Environment variables (lowest priority for credentials)
    for env_var, key in [
        ("BITBUCKET_URL", "url"),
        ("BITBUCKET_USER", "user"),
        ("BITBUCKET_TOKEN", "token"),
    ]:
        val = os.environ.get(env_var)
        if val:
            config[key] = val

    # 2. Config file overrides env vars
    if os.path.exists(args.config):
        cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
        cp.read(args.config)
        if cp.has_section("bitbucket"):
            for key in ("url", "user", "token"):
                if cp.has_option("bitbucket", key):
                    config[key] = cp.get("bitbucket", key)
        if cp.has_section("settings"):
            for ini_key, (cfg_key, cast) in {
                "workers": ("workers", int),
                "delay": ("delay", float),
                "timeout": ("timeout", int),
                "max_retries": ("max_retries", int),
            }.items():
                if cp.has_option("settings", ini_key):
                    config[cfg_key] = cast(cp.get("settings", ini_key))

    # 3. CLI args override everything
    if args.url is not None:
        config["url"] = args.url
    if args.user is not None:
        config["user"] = args.user
    if args.token is not None:
        config["token"] = args.token
    if args.workers is not None:
        config["workers"] = args.workers
    if args.delay is not None:
        config["delay"] = args.delay
    if args.timeout is not None:
        config["timeout"] = args.timeout
    if args.max_retries is not None:
        config["max_retries"] = args.max_retries

    # Validate required credentials
    for key in ("url", "user", "token"):
        if not config.get(key):
            sys.exit(
                f"Error: Missing required credential '{key}'. "
                f"Set via env var, config file, or --{key} CLI arg."
            )

    return config


# ---------------------------------------------------------------------------
# BitbucketClient
# ---------------------------------------------------------------------------

class BitbucketClient:
    def __init__(self, base_url, user, token, timeout=30, max_retries=3):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.auth = (user, token)
        self.session.headers.update({"Accept": "application/json"})

    def _request_with_retry(self, method, url, **kwargs):
        """Execute request with retry on 429 and 5xx. Returns response; does not raise on 4xx."""
        response = None
        for attempt in range(self.max_retries + 1):
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)

            if response.status_code == 429:
                if attempt < self.max_retries:
                    try:
                        wait = int(response.headers.get("Retry-After", 2 ** attempt))
                    except ValueError:
                        wait = 2 ** attempt
                    logger.warning(
                        "Retry %d/%d for %s %s after %d (status: 429)",
                        attempt + 1,
                        self.max_retries,
                        method,
                        url,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                # Exhausted retries on 429 — fall through to raise

            elif response.status_code >= 500:
                if attempt < self.max_retries:
                    wait = min(2 ** attempt, 60)
                    logger.warning(
                        "Retry %d/%d for %s %s after %s (status: %d)",
                        attempt + 1,
                        self.max_retries,
                        method,
                        url,
                        wait,
                        response.status_code,
                    )
                    time.sleep(wait)
                    continue
                # Exhausted retries on 5xx — fall through to raise

            else:
                # 2xx, 3xx, or non-429 4xx — return immediately; callers handle status
                return response

        # Retries exhausted for 429 or 5xx
        response.raise_for_status()
        return response  # unreachable; satisfies type checkers

    def _get_paginated(self, path, params=None):
        """Yield all items from a paginated BitBucket API endpoint."""
        start = 0
        while True:
            response = self._request_with_retry(
                "GET",
                f"{self.base_url}{path}",
                params={**(params or {}), "limit": 100, "start": start},
            )
            response.raise_for_status()
            data = response.json()
            for item in data["values"]:
                yield item
            if data["isLastPage"]:
                break
            start = data["nextPageStart"]

    def get_all_repos(self):
        """Yield (project_key, repo_slug) tuples for every repo in every project."""
        for project in self._get_paginated("/rest/api/1.0/projects"):
            key = project["key"]
            for repo in self._get_paginated(f"/rest/api/1.0/projects/{key}/repos"):
                yield (key, repo["slug"])

    def get_default_branch(self, project_key, repo_slug):
        """Return the default branch display name, or None if repo has no default branch."""
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/branches/default",
        )
        if response.status_code == 200:
            return response.json()["displayId"]
        elif response.status_code == 404:
            logger.debug(
                "404 on branches/default for %s/%s: %s",
                project_key,
                repo_slug,
                response.text[:200],
            )
            return None
        else:
            response.raise_for_status()

    def file_exists(self, project_key, repo_slug, branch):
        """Return True if appInfo.yaml exists on the given branch, False if not."""
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/raw/appInfo.yaml",
            params={"at": f"refs/heads/{branch}"},
        )
        if response.status_code == 200:
            return True
        elif response.status_code == 404:
            return False
        else:
            response.raise_for_status()

    def commit_file(self, project_key, repo_slug, branch, content):
        """Commit appInfo.yaml to the given branch via multipart PUT."""
        response = self._request_with_retry(
            "PUT",
            f"{self.base_url}/rest/api/1.0/projects/{project_key}/repos/{repo_slug}/browse/appInfo.yaml",
            files={
                "content": ("appInfo.yaml", content, "text/plain"),
                "message": (None, "chore: add appInfo.yaml [skip ci]"),
                "branch": (None, branch),
            },
        )
        response.raise_for_status()


# ---------------------------------------------------------------------------
# TrackingCSV
# ---------------------------------------------------------------------------

_TRACKING_FIELDS = ["project", "repo", "default_branch", "status", "timestamp", "error"]


class TrackingCSV:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._rows = {}

        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for line_num, row in enumerate(reader, start=2):
                    try:
                        key = (row["project"], row["repo"])
                    except KeyError as e:
                        logger.warning(
                            "Skipping malformed row %d in tracking CSV (missing field %s)",
                            line_num, e,
                        )
                        continue
                    self._rows[key] = dict(row)

    def _write_atomic(self):
        """Write all rows to a deterministic temp file then atomically replace the tracking file.

        Uses a fixed .tmp suffix so orphaned temp files are self-cleaning on the next run.
        MUST be called while holding self._lock.
        """
        tmp_path = self.path + ".tmp"
        try:
            with open(tmp_path, mode="w", newline="", encoding="utf-8") as tmp:
                writer = csv.DictWriter(tmp, fieldnames=_TRACKING_FIELDS)
                writer.writeheader()
                writer.writerows(self._rows.values())
            os.replace(tmp_path, self.path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def initialize(self, repos):
        """Add pending entries for any repos not already in the tracking CSV.

        The loop over repos runs outside the lock (initialize is always called
        single-threaded before workers start). The lock is held only for the
        dict merge and atomic write to avoid blocking workers if ever called
        concurrently in future.

        Returns the count of new rows added.
        """
        new_entries = {}
        for project, repo in repos:
            key = (project, repo)
            if key not in self._rows:
                new_entries[key] = {
                    "project": project,
                    "repo": repo,
                    "default_branch": "",
                    "status": "pending",
                    "timestamp": "",
                    "error": "",
                }
        with self._lock:
            self._rows.update(new_entries)
            self._write_atomic()
        return len(new_entries)

    def get_rows_to_process(self, retry_failed=False):
        """Return rows with status 'pending', plus 'failed' rows if retry_failed is True."""
        statuses = {"pending"}
        if retry_failed:
            statuses.add("failed")
        return [row for row in self._rows.values() if row["status"] in statuses]

    def update(self, project, repo, status, default_branch=None, error=""):
        """Update a row's status, timestamp, and optionally default_branch. Thread-safe."""
        self._lock.acquire()
        try:
            row = self._rows[(project, repo)]
            row["status"] = status
            row["timestamp"] = datetime.now(timezone.utc).isoformat()
            row["error"] = error
            if default_branch is not None:
                row["default_branch"] = default_branch
            self._write_atomic()
        finally:
            self._lock.release()

    def summary(self):
        """Return status counts across all tracked repos."""
        counts = {
            "pending": 0,
            "modified": 0,
            "skipped_existing": 0,
            "skipped_no_branch": 0,
            "skipped_null_apm": 0,
            "failed": 0,
        }
        for row in self._rows.values():
            status = row["status"]
            if status in counts:
                counts[status] += 1
        return counts


# ---------------------------------------------------------------------------
# Input CSV Loading
# ---------------------------------------------------------------------------

_APM_PATTERN = re.compile(r"^[A-Za-z0-9]{4}$")


def load_input_csv(path):
    """Load the APM code lookup table from the input CSV.

    Returns a dict keyed by (PROJECT_KEY_UPPER, repo_slug_lower) -> apm_code string.
    Repos not in the CSV should be looked up with .get(..., 'null').
    """
    lookup = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        # Normalize and validate headers
        if reader.fieldnames is None:
            sys.exit(f"Error: Input CSV '{path}' appears to be empty.")
        normalized = {h.strip().lower() for h in reader.fieldnames}
        required = {"project", "repo", "apm_code"}
        missing = required - normalized
        if missing:
            sys.exit(
                f"Error: Input CSV missing required columns: {', '.join(sorted(missing))}"
            )

        for row_num, row in enumerate(reader, start=2):
            norm_row = {k.strip().lower(): v for k, v in row.items()}
            project = norm_row.get("project", "").strip().upper()
            repo = norm_row.get("repo", "").strip().lower()
            apm_raw = norm_row.get("apm_code", "").strip()

            if not apm_raw:
                apm_code = "null"
            elif _APM_PATTERN.match(apm_raw):
                apm_code = apm_raw
            else:
                logger.warning(
                    "Row %d has invalid apm_code '%s' (must be 4 alphanumeric chars) — treating as null",
                    row_num,
                    apm_raw,
                )
                apm_code = "null"

            lookup[(project, repo)] = apm_code

    return lookup


# ---------------------------------------------------------------------------
# Per-Repo Worker
# ---------------------------------------------------------------------------

def process_repo(row, apm_lookup, client, tracking, delay, dry_run, skip_null=False):
    """Process a single repo: check existence, commit if needed, update tracking."""
    project = row["project"]
    repo = row["repo"]
    try:
        apm_code = apm_lookup.get((project.upper(), repo.lower()), "null")

        if skip_null and apm_code == "null":
            logger.info("Skipping %s/%s — no APM code (--skip-null)", project, repo)
            tracking.update(project, repo, "skipped_null_apm")
            return

        # Build YAML as a plain string to guarantee unquoted null
        content = f"appInfo:\n  apmCode: {apm_code}\n"

        if dry_run:
            logger.info("[DRY RUN] Would process %s/%s (apmCode: %s)", project, repo, apm_code)
            return  # Do NOT call tracking.update() — rows remain pending

        branch = client.get_default_branch(project, repo)
        if branch is None:
            tracking.update(
                project, repo, "skipped_no_branch",
                error="no default branch or repo not found (404)",
            )
            return

        if client.file_exists(project, repo, branch):
            tracking.update(
                project, repo, "skipped_existing",
                default_branch=branch,
                error="appInfo.yaml already exists",
            )
            return

        client.commit_file(project, repo, branch, content)
        tracking.update(project, repo, "modified", default_branch=branch)
        time.sleep(delay)

    except Exception as e:
        logger.error(
            "Error processing %s/%s: %s", project, repo, e, exc_info=True
        )
        tracking.update(project, repo, "failed", error=str(e))


# ---------------------------------------------------------------------------
# Main Orchestration
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(message)s"
    )

    config = load_config(args)
    apm_lookup = load_input_csv(args.input_csv)

    client = BitbucketClient(
        config["url"],
        config["user"],
        config["token"],
        timeout=config["timeout"],
        max_retries=config["max_retries"],
    )

    logger.info("Enumerating all repositories from %s...", config["url"])
    repos = []
    for project_key, repo_slug in client.get_all_repos():
        repos.append((project_key, repo_slug))
        if len(repos) % 1000 == 0:
            logger.info("Enumerated %d repos...", len(repos))
    logger.info("Found %d total repositories", len(repos))

    tracking = TrackingCSV(args.tracking_csv)
    new_count = tracking.initialize(repos)
    logger.info(
        "Tracking CSV: %d new repos added. State saved to %s", new_count, args.tracking_csv
    )

    rows_to_process = tracking.get_rows_to_process(retry_failed=args.retry_failed)

    if args.dry_run:
        logger.info(
            "[DRY RUN] Would process %d repos. No commits will be made.", len(rows_to_process)
        )
    else:
        logger.info(
            "Processing %d repos with %d workers...", len(rows_to_process), config["workers"]
        )

    if config["workers"] > 20:
        logger.warning("workers > 20 may cause TrackingCSV write contention")

    with concurrent.futures.ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        # Consume the map iterator to surface any unhandled worker exceptions.
        # process_repo catches all exceptions internally, so this is a safety net.
        for _ in executor.map(
            lambda row: process_repo(
                row, apm_lookup, client, tracking, config["delay"], args.dry_run, args.skip_null
            ),
            rows_to_process,
        ):
            pass

    summary = tracking.summary()
    logger.info("=== Run Summary ===")
    for status, count in summary.items():
        logger.info("  %s: %d", status, count)


if __name__ == "__main__":
    main()
