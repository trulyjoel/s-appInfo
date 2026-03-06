"""Unit tests for appinfo_writer.py"""

import csv
import logging
import os
import sys
from unittest import mock
from unittest.mock import MagicMock, patch, call

import pytest
import requests
import requests.exceptions

# Make the root package importable
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import appinfo_writer as aw


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_args(**kwargs):
    """Return a minimal argparse-like namespace for load_config tests."""
    defaults = dict(
        config="nonexistent_config_file.ini",
        url=None,
        user=None,
        token=None,
        workers=None,
        delay=None,
        timeout=None,
        max_retries=None,
    )
    defaults.update(kwargs)
    return MagicMock(**defaults)


def _make_client(max_retries=3):
    return aw.BitbucketClient("http://bb.example.com", "user", "token", max_retries=max_retries)


def _mock_response(status_code, json_data=None, headers=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.headers = headers or {}
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    if not resp.ok:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f"HTTP {status_code}"
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


# ---------------------------------------------------------------------------
# load_config tests
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_load_config_env_vars(self):
        args = _make_args()
        with patch.dict(
            os.environ,
            {"BITBUCKET_URL": "http://env.example.com", "BITBUCKET_USER": "env_user", "BITBUCKET_TOKEN": "env_tok"},
            clear=False,
        ):
            config = aw.load_config(args)
        assert config["url"] == "http://env.example.com"
        assert config["user"] == "env_user"
        assert config["token"] == "env_tok"
        assert config["workers"] == 5  # default
        assert config["delay"] == 0.5

    def test_load_config_cli_overrides_env(self):
        args = _make_args(url="http://cli.example.com", user="cli_user", token="cli_tok")
        with patch.dict(
            os.environ,
            {"BITBUCKET_URL": "http://env.example.com", "BITBUCKET_USER": "env_user", "BITBUCKET_TOKEN": "env_tok"},
            clear=False,
        ):
            config = aw.load_config(args)
        assert config["url"] == "http://cli.example.com"
        assert config["user"] == "cli_user"
        assert config["token"] == "cli_tok"

    def test_load_config_ini_overrides_env(self, tmp_path):
        ini_file = tmp_path / "config.ini"
        ini_file.write_text(
            "[bitbucket]\nurl = http://ini.example.com\nuser = ini_user\ntoken = ini_tok\n"
            "[settings]\nworkers = 10\n"
        )
        args = _make_args(config=str(ini_file))
        with patch.dict(
            os.environ,
            {"BITBUCKET_URL": "http://env.example.com", "BITBUCKET_USER": "env_user", "BITBUCKET_TOKEN": "env_tok"},
            clear=False,
        ):
            config = aw.load_config(args)
        # INI wins over env
        assert config["url"] == "http://ini.example.com"
        assert config["user"] == "ini_user"
        assert config["token"] == "ini_tok"
        assert config["workers"] == 10
        # CLI (None) does NOT override INI
        assert config["url"] == "http://ini.example.com"

    def test_load_config_cli_overrides_ini(self, tmp_path):
        ini_file = tmp_path / "config.ini"
        ini_file.write_text("[bitbucket]\nurl = http://ini.example.com\nuser = ini_user\ntoken = ini_tok\n")
        args = _make_args(config=str(ini_file), url="http://cli.example.com")
        env = {k: v for k, v in os.environ.items() if k not in ("BITBUCKET_URL", "BITBUCKET_USER", "BITBUCKET_TOKEN")}
        with patch.dict(os.environ, env, clear=True):
            config = aw.load_config(args)
        assert config["url"] == "http://cli.example.com"
        assert config["user"] == "ini_user"  # from INI

    def test_load_config_missing_credentials_exits(self):
        args = _make_args()
        env = {k: v for k, v in os.environ.items() if k not in ("BITBUCKET_URL", "BITBUCKET_USER", "BITBUCKET_TOKEN")}
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(SystemExit) as exc_info:
                aw.load_config(args)
        assert any(key in str(exc_info.value) for key in ("url", "user", "token"))


# ---------------------------------------------------------------------------
# BitbucketClient._get_paginated tests
# ---------------------------------------------------------------------------

class TestGetPaginated:
    def test_get_paginated_single_page(self):
        client = _make_client()
        resp = _mock_response(200, json_data={"values": [{"key": "P1"}, {"key": "P2"}], "isLastPage": True})
        with patch.object(client, "_request_with_retry", return_value=resp):
            result = list(client._get_paginated("/rest/api/1.0/projects"))
        assert result == [{"key": "P1"}, {"key": "P2"}]

    def test_get_paginated_multi_page(self):
        client = _make_client()
        page1 = _mock_response(200, json_data={"values": [{"id": 1}], "isLastPage": False, "nextPageStart": 100})
        page2 = _mock_response(200, json_data={"values": [{"id": 2}], "isLastPage": True})
        with patch.object(client, "_request_with_retry", side_effect=[page1, page2]) as mock_req:
            result = list(client._get_paginated("/rest/api/1.0/projects"))
        assert result == [{"id": 1}, {"id": 2}]
        # Second call must use nextPageStart=100
        second_call_params = mock_req.call_args_list[1][1]["params"]
        assert second_call_params["start"] == 100


# ---------------------------------------------------------------------------
# BitbucketClient.file_exists tests
# ---------------------------------------------------------------------------

class TestFileExists:
    def test_file_exists_true(self):
        client = _make_client()
        resp = _mock_response(200)
        with patch.object(client, "_request_with_retry", return_value=resp):
            assert client.file_exists("PROJ", "repo", "main") is True

    def test_file_exists_false(self):
        client = _make_client()
        resp = _mock_response(404)
        with patch.object(client, "_request_with_retry", return_value=resp):
            assert client.file_exists("PROJ", "repo", "main") is False


# ---------------------------------------------------------------------------
# BitbucketClient.commit_file tests
# ---------------------------------------------------------------------------

class TestGetDefaultBranch:
    def test_get_default_branch_returns_display_id(self):
        client = _make_client()
        resp = _mock_response(200, json_data={"displayId": "main", "id": "refs/heads/main"})
        with patch.object(client, "_request_with_retry", return_value=resp):
            result = client.get_default_branch("PROJ", "repo")
        assert result == "main"

    def test_get_default_branch_returns_none_on_404(self):
        client = _make_client()
        resp = _mock_response(404, text="Not found")
        with patch.object(client, "_request_with_retry", return_value=resp):
            result = client.get_default_branch("PROJ", "repo")
        assert result is None

    def test_get_default_branch_raises_on_unexpected_status(self):
        client = _make_client()
        resp = _mock_response(403)
        with patch.object(client, "_request_with_retry", return_value=resp):
            with pytest.raises(requests.exceptions.HTTPError):
                client.get_default_branch("PROJ", "repo")


class TestCommitFile:
    def test_commit_file_uses_files_param(self):
        client = _make_client()
        resp = _mock_response(200)
        with patch.object(client, "_request_with_retry", return_value=resp) as mock_req:
            client.commit_file("PROJ", "repo", "main", "appInfo:\n  apmCode: B123\n")
        call_kwargs = mock_req.call_args[1]
        assert "files" in call_kwargs
        files = call_kwargs["files"]
        assert "content" in files
        assert "message" in files
        assert "branch" in files
        # Verify field values, not just key presence
        assert files["message"] == (None, "chore: add appInfo.yaml [skip ci]")
        assert files["branch"] == (None, "main")
        assert files["content"][0] == "appInfo.yaml"
        assert files["content"][2] == "text/plain"


# ---------------------------------------------------------------------------
# BitbucketClient._request_with_retry tests
# ---------------------------------------------------------------------------

class TestRequestWithRetry:
    def test_retry_on_429(self):
        client = _make_client(max_retries=3)
        resp_429 = _mock_response(429, headers={"Retry-After": "1"})
        resp_200 = _mock_response(200)

        with patch.object(client.session, "request", side_effect=[resp_429, resp_200]) as mock_req:
            with patch("time.sleep"):
                response = client._request_with_retry("GET", "http://bb.example.com/test")

        assert mock_req.call_count == 2
        assert response.status_code == 200

    def test_retry_on_503(self):
        client = _make_client(max_retries=3)
        resp_503 = _mock_response(503)
        resp_200 = _mock_response(200)

        with patch.object(client.session, "request", side_effect=[resp_503, resp_503, resp_200]) as mock_req:
            with patch("time.sleep"):
                response = client._request_with_retry("GET", "http://bb.example.com/test")

        assert mock_req.call_count == 3
        assert response.status_code == 200

    def test_retry_exhausted_raises(self):
        client = _make_client(max_retries=2)
        resp_503 = _mock_response(503)

        with patch.object(client.session, "request", return_value=resp_503) as mock_req:
            with patch("time.sleep"):
                with pytest.raises(requests.exceptions.HTTPError):
                    client._request_with_retry("GET", "http://bb.example.com/test")

        # max_retries=2 → attempts 0, 1, 2 → 3 total requests
        assert mock_req.call_count == 3


# ---------------------------------------------------------------------------
# process_repo tests
# ---------------------------------------------------------------------------

class TestProcessRepo:
    def _make_row(self, project="PROJ", repo="repo"):
        return {"project": project, "repo": repo, "status": "pending", "default_branch": ""}

    def test_process_repo_skips_existing_file(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = True

        aw.process_repo(self._make_row(), {}, client, tracking, 0.0, False)

        tracking.update.assert_any_call(
            "PROJ", "repo", "skipped_existing",
            default_branch="main",
            error="appInfo.yaml already exists",
        )
        client.commit_file.assert_not_called()

    def test_process_repo_commits_new_file(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = False
        apm_lookup = {("PROJ", "repo"): "B123"}

        with patch("time.sleep"):
            aw.process_repo(self._make_row(), apm_lookup, client, tracking, 0.1, False)

        client.commit_file.assert_called_once()
        _, _, _, content = client.commit_file.call_args[0]
        assert content == "appInfo:\n  apmCode: B123\n"
        tracking.update.assert_any_call("PROJ", "repo", "modified", default_branch="main")

    def test_process_repo_dry_run(self):
        tracking = MagicMock()
        client = MagicMock()

        aw.process_repo(self._make_row(), {}, client, tracking, 0.1, True)

        client.get_default_branch.assert_not_called()
        client.commit_file.assert_not_called()
        tracking.update.assert_not_called()

    def test_process_repo_handles_exception(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = False
        client.commit_file.side_effect = Exception("API error")

        aw.process_repo(self._make_row(), {("PROJ", "repo"): "B123"}, client, tracking, 0.0, False)

        tracking.update.assert_any_call("PROJ", "repo", "failed", error="API error")

    def test_process_repo_null_apm_code(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = False

        # Repo not in lookup → should get null
        with patch("time.sleep"):
            aw.process_repo(self._make_row(), {}, client, tracking, 0.0, False)

        _, _, _, content = client.commit_file.call_args[0]
        assert content == "appInfo:\n  apmCode: null\n"

    def test_process_repo_empty_repo(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = None

        aw.process_repo(self._make_row(), {}, client, tracking, 0.0, False)

        tracking.update.assert_any_call(
            "PROJ", "repo", "skipped_no_branch",
            error="no default branch or repo not found (404)",
        )
        client.commit_file.assert_not_called()

    def test_process_repo_skip_null_skips_when_no_apm(self):
        tracking = MagicMock()
        client = MagicMock()

        # Repo not in lookup → apm_code = "null", skip_null=True → should skip
        aw.process_repo(self._make_row(), {}, client, tracking, 0.0, False, skip_null=True)

        tracking.update.assert_called_once_with("PROJ", "repo", "skipped_null_apm")
        client.get_default_branch.assert_not_called()
        client.commit_file.assert_not_called()

    def test_process_repo_skip_null_does_not_skip_when_apm_present(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = False
        apm_lookup = {("PROJ", "repo"): "B123"}

        with patch("time.sleep"):
            aw.process_repo(self._make_row(), apm_lookup, client, tracking, 0.0, False, skip_null=True)

        client.commit_file.assert_called_once()
        tracking.update.assert_any_call("PROJ", "repo", "modified", default_branch="main")

    def test_process_repo_no_skip_null_commits_null_apm(self):
        tracking = MagicMock()
        client = MagicMock()
        client.get_default_branch.return_value = "main"
        client.file_exists.return_value = False

        # skip_null=False (default) → still commits even with null apm
        with patch("time.sleep"):
            aw.process_repo(self._make_row(), {}, client, tracking, 0.0, False, skip_null=False)

        _, _, _, content = client.commit_file.call_args[0]
        assert content == "appInfo:\n  apmCode: null\n"


# ---------------------------------------------------------------------------
# TrackingCSV tests
# ---------------------------------------------------------------------------

class TestTrackingCSV:
    def _write_csv(self, path, rows):
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=aw._TRACKING_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def test_tracking_csv_atomic_write(self, tmp_path):
        csv_path = str(tmp_path / "tracking.csv")
        tracking = aw.TrackingCSV(csv_path)
        tracking._rows[("PROJ", "repo")] = {
            "project": "PROJ", "repo": "repo", "default_branch": "",
            "status": "pending", "timestamp": "", "error": "",
        }

        replaced = []
        original_replace = os.replace

        def capture_replace(src, dst):
            replaced.append((src, dst))
            return original_replace(src, dst)

        with patch("os.replace", side_effect=capture_replace):
            with tracking._lock:
                tracking._write_atomic()

        assert len(replaced) == 1
        src, dst = replaced[0]
        assert dst == csv_path
        assert src == csv_path + ".tmp"  # deterministic temp file name

    def test_tracking_csv_lock_released_on_exception(self, tmp_path):
        csv_path = str(tmp_path / "tracking.csv")
        tracking = aw.TrackingCSV(csv_path)
        tracking._rows[("PROJ", "repo")] = {
            "project": "PROJ", "repo": "repo", "default_branch": "",
            "status": "pending", "timestamp": "", "error": "",
        }

        with patch.object(tracking, "_write_atomic", side_effect=Exception("write failed")):
            with pytest.raises(Exception, match="write failed"):
                tracking.update("PROJ", "repo", "modified")

        # Lock must be released — non-blocking acquire should succeed
        acquired = tracking._lock.acquire(blocking=False)
        assert acquired, "Lock was not released after exception in update()"
        tracking._lock.release()

    def test_tracking_csv_resume(self, tmp_path):
        csv_path = str(tmp_path / "tracking.csv")
        self._write_csv(csv_path, [
            {"project": "PROJ", "repo": "repo1", "default_branch": "main",
             "status": "modified", "timestamp": "2026-01-01T00:00:00+00:00", "error": ""},
            {"project": "PROJ", "repo": "repo2", "default_branch": "",
             "status": "pending", "timestamp": "", "error": ""},
        ])

        tracking = aw.TrackingCSV(csv_path)
        rows = tracking.get_rows_to_process()

        assert len(rows) == 1
        assert rows[0]["repo"] == "repo2"

    def test_tracking_csv_retry_failed(self, tmp_path):
        csv_path = str(tmp_path / "tracking.csv")
        self._write_csv(csv_path, [
            {"project": "PROJ", "repo": "repo1", "default_branch": "",
             "status": "failed", "timestamp": "", "error": "err"},
            {"project": "PROJ", "repo": "repo2", "default_branch": "",
             "status": "pending", "timestamp": "", "error": ""},
        ])

        tracking = aw.TrackingCSV(csv_path)
        assert len(tracking.get_rows_to_process(retry_failed=False)) == 1
        assert len(tracking.get_rows_to_process(retry_failed=True)) == 2


# ---------------------------------------------------------------------------
# load_input_csv tests
# ---------------------------------------------------------------------------

class TestLoadInputCSV:
    def test_load_input_csv_valid(self, tmp_path):
        f = tmp_path / "input.csv"
        f.write_text("project,repo,apm_code\nMYPROJ,my-service,B123\n")

        lookup = aw.load_input_csv(str(f))

        assert lookup[("MYPROJ", "my-service")] == "B123"

    def test_load_input_csv_bom(self, tmp_path):
        f = tmp_path / "input.csv"
        f.write_bytes(b"\xef\xbb\xbfproject,repo,apm_code\nMYPROJ,repo1,B123\n")

        lookup = aw.load_input_csv(str(f))

        assert ("MYPROJ", "repo1") in lookup
        assert lookup[("MYPROJ", "repo1")] == "B123"

    def test_load_input_csv_invalid_apm_code(self, tmp_path, caplog):
        f = tmp_path / "input.csv"
        f.write_text("project,repo,apm_code\nMYPROJ,repo1,INVALID-CODE\n")

        with caplog.at_level(logging.WARNING, logger="appinfo_writer"):
            lookup = aw.load_input_csv(str(f))

        assert lookup[("MYPROJ", "repo1")] == "null"
        assert "invalid apm_code" in caplog.text.lower()

    def test_load_input_csv_empty_apm_code(self, tmp_path, caplog):
        f = tmp_path / "input.csv"
        f.write_text("project,repo,apm_code\nMYPROJ,repo1,\n")

        with caplog.at_level(logging.WARNING, logger="appinfo_writer"):
            lookup = aw.load_input_csv(str(f))

        assert lookup[("MYPROJ", "repo1")] == "null"
        assert "invalid apm_code" not in caplog.text.lower()


# ---------------------------------------------------------------------------
# parse_args tests
# ---------------------------------------------------------------------------

class TestParseArgs:
    def test_parse_args_dry_run_and_retry_failed_mutually_exclusive(self):
        with patch("sys.argv", ["appinfo_writer.py", "--input-csv", "test.csv", "--dry-run", "--retry-failed"]):
            with pytest.raises(SystemExit):
                aw.parse_args()
