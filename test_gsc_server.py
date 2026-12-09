"""
Tests for gsc_server.py.

All Google API calls are mocked — no real credentials are needed to run these tests.
Run with: pytest test_gsc_server.py -v
"""
import asyncio
import importlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, PropertyMock


# ---------------------------------------------------------------------------
# Helpers to reload the module with a clean environment each test
# ---------------------------------------------------------------------------

# Keeps TOKEN_FILE out of the developer's real config dir, where a test that
# reaches reauthenticate() or a token write would touch a real login.
_TEST_CONFIG_DIR = tempfile.mkdtemp(prefix="mcp-gsc-test-")


def _load_module(env_overrides: dict | None = None):
    """Import gsc_server with a fresh environment."""
    env = {
        "GSC_SKIP_OAUTH": "true",          # prevent live OAuth attempts by default
        "GSC_DATA_STATE": "all",
        "GSC_ALLOW_DESTRUCTIVE": "false",
        "GSC_ALLOW_WRITE": "false",
        "GSC_CREDENTIALS": "",
        "GSC_CONFIG_DIR": _TEST_CONFIG_DIR,
        **(env_overrides or {}),
    }
    writes_log = os.path.join(_TEST_CONFIG_DIR, "writes.log")
    if os.path.exists(writes_log):
        os.remove(writes_log)
    with patch.dict(os.environ, env, clear=False):
        if "gsc_server" in sys.modules:
            del sys.modules["gsc_server"]
        import gsc_server as mod
    return mod


def _text(result) -> str:
    """Text of a tool result, whether it is a plain string or a failed CallToolResult."""
    if isinstance(result, str):
        return result
    return result.content[0].text


# ---------------------------------------------------------------------------
# TestAuth
# ---------------------------------------------------------------------------

class TestAuth(unittest.TestCase):

    def test_token_loaded_from_config_dir(self):
        """TOKEN_FILE must resolve inside the user config dir, not SCRIPT_DIR."""
        mod = _load_module()
        # By default, TOKEN_FILE should NOT equal os.path.join(SCRIPT_DIR, "token.json").
        self.assertNotEqual(mod.TOKEN_FILE, os.path.join(mod.SCRIPT_DIR, "token.json"))

    def test_old_token_migrated_silently(self):
        """On first run after upgrade, a token at the old SCRIPT_DIR location is moved.

        SCRIPT_DIR is derived from __file__ at module load time, so this test places a
        real token.json in the actual SCRIPT_DIR and re-imports with a fresh GSC_CONFIG_DIR.
        The test cleans up after itself regardless of outcome.
        """
        # Discover the real SCRIPT_DIR by importing once
        if "gsc_server" in sys.modules:
            del sys.modules["gsc_server"]
        with patch.dict(os.environ, {"GSC_SKIP_OAUTH": "true", "GSC_DATA_STATE": "all",
                                     "GSC_ALLOW_DESTRUCTIVE": "false"}, clear=False):
            import gsc_server as _tmp
        actual_script_dir = _tmp.SCRIPT_DIR
        del sys.modules["gsc_server"]

        old_token_path = os.path.join(actual_script_dir, "token.json")
        old_token_content = '{"test": "migration_test"}'
        preexisting_backup = None

        with tempfile.TemporaryDirectory() as new_config_dir:
            try:
                # Back up any real existing token so we don't destroy it
                if os.path.exists(old_token_path):
                    preexisting_backup = old_token_path + ".test_bak"
                    import shutil as _shutil
                    _shutil.copy2(old_token_path, preexisting_backup)

                # Place test token in old location
                with open(old_token_path, "w") as f:
                    f.write(old_token_content)

                # Re-import with new config dir (no token there yet → migration should fire)
                env = {
                    "GSC_SKIP_OAUTH": "true",
                    "GSC_DATA_STATE": "all",
                    "GSC_ALLOW_DESTRUCTIVE": "false",
                    "GSC_CONFIG_DIR": new_config_dir,
                }
                with patch.dict(os.environ, env, clear=False):
                    import gsc_server as mod

                new_token_path = os.path.join(new_config_dir, "token.json")
                self.assertTrue(os.path.exists(new_token_path), "Token was not migrated to new location")
                self.assertFalse(os.path.exists(old_token_path), "Old token was not removed after migration")
                with open(new_token_path) as f:
                    self.assertEqual(f.read(), old_token_content)

            finally:
                del sys.modules["gsc_server"]
                # Clean up any leftover test token in SCRIPT_DIR
                if os.path.exists(old_token_path):
                    os.remove(old_token_path)
                # Restore original token if it existed
                if preexisting_backup and os.path.exists(preexisting_backup):
                    import shutil as _shutil
                    _shutil.move(preexisting_backup, old_token_path)

    def test_expired_token_refresh_succeeds(self):
        """If refresh succeeds, get_gsc_service_oauth returns without error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"GSC_SKIP_OAUTH": "false", "GSC_DATA_STATE": "all",
                   "GSC_ALLOW_DESTRUCTIVE": "false", "GSC_CONFIG_DIR": tmpdir}
            with patch.dict(os.environ, env, clear=False):
                if "gsc_server" in sys.modules:
                    del sys.modules["gsc_server"]
                import gsc_server as mod

            mock_creds = MagicMock()
            mock_creds.valid = False
            mock_creds.expired = True
            mock_creds.refresh_token = "refresh_token"
            mock_creds.to_json.return_value = '{"token": "refreshed"}'

            def fake_refresh(request):
                mock_creds.valid = True

            mock_creds.refresh.side_effect = fake_refresh

            with patch("gsc_server.Credentials.from_authorized_user_file", return_value=mock_creds), \
                 patch("gsc_server.build", return_value=MagicMock()), \
                 patch.object(mod, "TOKEN_FILE", os.path.join(tmpdir, "token.json")):
                open(os.path.join(tmpdir, "token.json"), "w").write("{}")
                service = mod.get_gsc_service_oauth()
                self.assertIsNotNone(service)

    def test_expired_token_no_refresh_raises_runtime_error(self):
        """When refresh fails and no secrets file, get_gsc_service_oauth raises RuntimeError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"GSC_SKIP_OAUTH": "false", "GSC_DATA_STATE": "all",
                   "GSC_ALLOW_DESTRUCTIVE": "false", "GSC_CONFIG_DIR": tmpdir}
            with patch.dict(os.environ, env, clear=False):
                if "gsc_server" in sys.modules:
                    del sys.modules["gsc_server"]
                import gsc_server as mod

            mock_creds = MagicMock()
            mock_creds.valid = False
            mock_creds.expired = True
            mock_creds.refresh_token = None  # no refresh token available

            with patch("gsc_server.Credentials.from_authorized_user_file", return_value=mock_creds), \
                 patch.object(mod, "TOKEN_FILE", os.path.join(tmpdir, "token.json")), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", os.path.join(tmpdir, "no_secrets.json")):
                open(os.path.join(tmpdir, "token.json"), "w").write("{}")
                with self.assertRaises((RuntimeError, FileNotFoundError)):
                    mod.get_gsc_service_oauth()

    def test_no_token_no_secrets_raises_file_not_found(self):
        """With no token file and no secrets file, FileNotFoundError is raised."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"GSC_SKIP_OAUTH": "false", "GSC_DATA_STATE": "all",
                   "GSC_ALLOW_DESTRUCTIVE": "false", "GSC_CONFIG_DIR": tmpdir}
            with patch.dict(os.environ, env, clear=False):
                if "gsc_server" in sys.modules:
                    del sys.modules["gsc_server"]
                import gsc_server as mod

            with patch.object(mod, "TOKEN_FILE", os.path.join(tmpdir, "nonexistent_token.json")), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", os.path.join(tmpdir, "nonexistent_secrets.json")):
                with self.assertRaises(FileNotFoundError):
                    mod.get_gsc_service_oauth()

    def test_skip_oauth_env_var(self):
        """GSC_SKIP_OAUTH=true makes get_gsc_service skip OAuth."""
        mod = _load_module({"GSC_SKIP_OAUTH": "true"})
        self.assertTrue(mod.SKIP_OAUTH)

    def test_gsc_credentials_path_set_but_missing_fails_fast(self):
        """When GSC_CREDENTIALS_PATH is set but the file does not exist, get_gsc_service
        must raise FileNotFoundError immediately with a message that names the specific
        path AND mentions uvx — instead of silently falling through to SCRIPT_DIR/cwd
        fallbacks that uvx users cannot reach. Regression guard for issue #25.
        """
        missing_path = "/tmp/definitely-does-not-exist-issue-25.json"
        mod = _load_module({
            "GSC_CREDENTIALS_PATH": missing_path,
            "GSC_SKIP_OAUTH": "true",
        })
        with self.assertRaises(FileNotFoundError) as ctx:
            mod.get_gsc_service()
        msg = str(ctx.exception)
        self.assertIn("GSC_CREDENTIALS_PATH", msg)
        self.assertIn(missing_path, msg)
        self.assertIn("uvx", msg.lower())

    def test_credentials_error_redacts_long_values(self):
        """A mis-substituted credential (e.g. OpenCode's {file:...} inlining a whole
        service account JSON into GSC_CREDENTIALS_PATH) must not be echoed verbatim
        into the error, which clients log. Regression guard for the secret leak.
        """
        secret = '{"type": "service_account", "private_key": "' + "k" * 2000 + '"}'
        mod = _load_module({
            "GSC_CREDENTIALS_PATH": secret,
            "GSC_SKIP_OAUTH": "true",
        })
        with self.assertRaises(FileNotFoundError) as ctx:
            mod.get_gsc_service()
        msg = str(ctx.exception)
        self.assertNotIn(secret, msg)
        self.assertNotIn("k" * 500, msg)
        self.assertIn("GSC_CREDENTIALS_PATH", msg)
        self.assertIn("chars)", msg)

    def test_gsc_oauth_client_secrets_file_set_but_missing_fails_fast(self):
        """Same symmetry for OAuth: if GSC_OAUTH_CLIENT_SECRETS_FILE is set to a
        nonexistent file, get_gsc_service must fail fast with a clear message
        instead of silently falling through.
        """
        missing_path = "/tmp/definitely-does-not-exist-oauth-issue-25.json"
        mod = _load_module({
            "GSC_OAUTH_CLIENT_SECRETS_FILE": missing_path,
            "GSC_SKIP_OAUTH": "false",
        })
        with self.assertRaises(FileNotFoundError) as ctx:
            mod.get_gsc_service()
        msg = str(ctx.exception)
        self.assertIn("GSC_OAUTH_CLIENT_SECRETS_FILE", msg)
        self.assertIn(missing_path, msg)
        self.assertIn("uvx", msg.lower())

    def test_gsc_credentials_raw_json(self):
        """GSC_CREDENTIALS builds the service from inline JSON without touching disk."""
        mod = _load_module({
            "GSC_CREDENTIALS": '{"type": "service_account", "client_email": "a@b.c"}',
            "GSC_CREDENTIALS_PATH": "/tmp/definitely-does-not-exist-pr-65.json",
        })
        with patch.object(mod, "POSSIBLE_CREDENTIAL_PATHS", []), \
             patch("gsc_server.service_account.Credentials.from_service_account_info") as from_info, \
             patch("gsc_server.build") as build:
            self.assertIsNotNone(mod.get_gsc_service())
        from_info.assert_called_once_with(
            {"type": "service_account", "client_email": "a@b.c"}, scopes=mod.SCOPES
        )
        build.assert_called_once()

    def test_gsc_credentials_raw_json_invalid_fails_fast(self):
        """Malformed GSC_CREDENTIALS must raise a message naming the env var."""
        mod = _load_module({"GSC_CREDENTIALS": "not json"})
        with self.assertRaises(ValueError) as ctx:
            mod.get_gsc_service()
        self.assertIn("GSC_CREDENTIALS", str(ctx.exception))

    def test_gsc_credentials_path_expands_tilde(self):
        """GSC_CREDENTIALS_PATH must expand ~ so users can write ~/creds.json."""
        mod = _load_module({"GSC_CREDENTIALS_PATH": "~/this-should-be-expanded.json"})
        self.assertIsNotNone(mod.GSC_CREDENTIALS_PATH)
        self.assertNotIn("~", mod.GSC_CREDENTIALS_PATH)
        self.assertTrue(mod.GSC_CREDENTIALS_PATH.startswith(os.path.expanduser("~")))

    def test_unfilled_mcpb_placeholder_means_unset(self):
        """An MCPB host passes "${user_config.x}" through when an optional field is empty."""
        mod = _load_module({
            "GSC_CREDENTIALS_PATH": "${user_config.service_account_file}",
            "GSC_OAUTH_CLIENT_SECRETS_FILE": "${user_config.oauth_client_secrets_file}",
        })
        self.assertIsNone(mod.GSC_CREDENTIALS_PATH)
        self.assertFalse(mod.GSC_OAUTH_CLIENT_SECRETS_FILE_EXPLICIT)
        self.assertEqual(mod.OAUTH_CLIENT_SECRETS_FILE, os.path.join(mod.SCRIPT_DIR, "client_secrets.json"))

    def test_oauth_client_secrets_raw_json(self):
        """GSC_OAUTH_CLIENT_SECRETS must build the flow without touching the file path."""
        mod = _load_module({"GSC_OAUTH_CLIENT_SECRETS": '{"installed": {"client_id": "x"}}'})
        with patch.object(mod, "InstalledAppFlow") as mock_flow_cls:
            mod._make_oauth_flow()
        mock_flow_cls.from_client_config.assert_called_once_with(
            {"installed": {"client_id": "x"}}, mod.SCOPES
        )
        mock_flow_cls.from_client_secrets_file.assert_not_called()

    def test_oauth_client_secrets_raw_json_invalid_fails_fast(self):
        """Invalid inline JSON must name the variable, not fall through to the file."""
        mod = _load_module({"GSC_OAUTH_CLIENT_SECRETS": "not-json"})
        with self.assertRaisesRegex(ValueError, "GSC_OAUTH_CLIENT_SECRETS"):
            mod._make_oauth_flow()

# ---------------------------------------------------------------------------
# Shared fixture helper
# ---------------------------------------------------------------------------

def _make_service():
    """Return a MagicMock that mimics the Google Search Console service object."""
    return MagicMock()


def _is_freshness_query(body) -> bool:
    """The last-10-days date query _settled_through sends."""
    ten_days_ago = (datetime.now().date() - timedelta(days=10)).strftime("%Y-%m-%d")
    return body.get("dimensions") == ["date"] and body.get("startDate") == ten_days_ago


def _routed_service(route, freshness=None):
    """Service whose query responses come from ``route(body)``.

    Responses depend on the request body, not call order, because tools now run their
    queries concurrently. The freshness lookup gets ``freshness`` (default: no metadata
    and no final rows, so settled_through is None).
    """
    service = _make_service()

    def query(siteUrl, body):
        request = MagicMock()
        if _is_freshness_query(body):
            if callable(freshness):
                request.execute.return_value = freshness(body)
            else:
                request.execute.return_value = freshness or {}
        else:
            request.execute.return_value = route(body)
        return request

    service.searchanalytics().query.side_effect = query
    return service


def _analytics_service(rows, total):
    """Service whose dimensioned queries return ``rows`` and total queries return ``total``."""
    service = _make_service()

    def query(siteUrl, body):
        request = MagicMock()
        if _is_freshness_query(body):
            request.execute.return_value = {}
        else:
            request.execute.return_value = {"rows": rows} if body.get("dimensions") else {"rows": [total]}
        return request

    service.searchanalytics().query.side_effect = query
    return service


# ---------------------------------------------------------------------------
# TestListProperties
# ---------------------------------------------------------------------------

class TestListProperties(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_properties_list(self):
        mod = _load_module()
        service = _make_service()
        service.sites().list().execute.return_value = {
            "siteEntry": [
                {"siteUrl": "https://example.com/", "permissionLevel": "siteOwner"},
                {"siteUrl": "sc-domain:example.com", "permissionLevel": "siteFullUser"},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.list_properties()
        data = json.loads(result)
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["properties"][0]["site_url"], "https://example.com/")
        self.assertEqual(data["properties"][1]["permission_level"], "siteFullUser")

    async def test_returns_message_when_no_properties(self):
        mod = _load_module()
        service = _make_service()
        service.sites().list().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.list_properties()
        self.assertIsInstance(result, str)
        self.assertIn("No Search Console properties", result)

    async def test_handles_api_error(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", side_effect=Exception("API error")):
            result = await mod.list_properties()
        self.assertTrue(result.isError)
        self.assertIn("Error", _text(result))

    async def test_surfaces_real_auth_error_not_hardcoded_message(self):
        """When auth fails with a FileNotFoundError, list_properties must surface the
        actual exception text (e.g. the OAuth failure reason), NOT a hardcoded
        service-account-only message. Regression guard for issue #25 comment by
        platky: an OAuth user saw "Service account credentials file not found" even
        though they had never configured service accounts.
        """
        mod = _load_module()
        real_error = FileNotFoundError(
            "OAuth token is missing or expired and cannot be refreshed."
        )
        with patch("gsc_server.get_gsc_service", side_effect=real_error):
            result = await mod.list_properties()
        self.assertTrue(result.isError)
        self.assertIn("OAuth token is missing", _text(result))
        self.assertNotIn("1. Create a service account in Google Cloud Console", _text(result))


# ---------------------------------------------------------------------------
# TestGetSearchAnalytics
# ---------------------------------------------------------------------------

class TestGetSearchAnalytics(unittest.IsolatedAsyncioTestCase):

    def _make_rows(self):
        return {
            "rows": [
                {"keys": ["seo tool"], "clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 5.0},
                {"keys": ["mcp server"], "clicks": 50, "impressions": 500, "ctr": 0.1, "position": 8.2},
            ]
        }

    async def test_returns_json_with_rows(self):
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = self._make_rows()
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_search_analytics("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["row_count"], 2)
        self.assertEqual(data["rows"][0]["query"], "seo tool")
        self.assertEqual(data["rows"][0]["clicks"], 100)
        self.assertIn("ctr", data["rows"][0])

    async def test_no_data_returns_string_message(self):
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_search_analytics("https://example.com/")
        self.assertIsInstance(result, str)
        self.assertNotIn("{", result[:5])  # not JSON

    async def test_row_limit_capped_at_500(self):
        """Requesting more than 500 rows should be capped."""
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {"rows": []}
        with patch("gsc_server.get_gsc_service", return_value=service):
            await mod.get_search_analytics("https://example.com/", row_limit=9999)
        # Verify the request body capped at 500
        call_args = service.searchanalytics().query.call_args
        if call_args:
            body = call_args[1].get("body") or (call_args[0][0] if call_args[0] else None)
            if body and "rowLimit" in body:
                self.assertLessEqual(body["rowLimit"], 500)

    async def test_handles_404(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", side_effect=Exception("404")):
            result = await mod.get_search_analytics("https://example.com/")
        self.assertTrue(result.isError)
        self.assertIn("not found", _text(result).lower())


# ---------------------------------------------------------------------------
# TestGetSiteDetails
# ---------------------------------------------------------------------------

class TestGetSiteDetails(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_permission_and_verification(self):
        mod = _load_module()
        service = _make_service()
        service.sites().get().execute.return_value = {
            "permissionLevel": "siteOwner",
            "siteVerificationInfo": {"verificationState": "VERIFIED"},
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_site_details("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["permission_level"], "siteOwner")
        self.assertEqual(data["verification"]["state"], "VERIFIED")

    async def test_handles_404(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", side_effect=Exception("404")):
            result = await mod.get_site_details("https://example.com/")
        self.assertTrue(result.isError)
        self.assertIn("Error", _text(result))


# ---------------------------------------------------------------------------
# TestGetSitemaps
# ---------------------------------------------------------------------------

class TestGetSitemaps(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_sitemap_list(self):
        mod = _load_module()
        service = _make_service()
        service.sitemaps().list().execute.return_value = {
            "sitemap": [
                {"path": "https://example.com/sitemap.xml", "errors": "0", "warnings": "1",
                 "contents": [{"type": "web", "submitted": "1000"}]},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_sitemaps("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["sitemaps"][0]["warnings"], 1)
        self.assertEqual(data["sitemaps"][0]["status"], "Has warnings")
        # Issue #74: the API's "submitted" count is not an indexed count.
        self.assertEqual(data["sitemaps"][0]["submitted_urls"], "1000")
        self.assertNotIn("indexed_urls", data["sitemaps"][0])

    async def test_no_sitemaps_returns_message(self):
        mod = _load_module()
        service = _make_service()
        service.sitemaps().list().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_sitemaps("https://example.com/")
        self.assertIsInstance(result, str)
        self.assertIn("No sitemaps", result)


# ---------------------------------------------------------------------------
# TestInspectUrl
# ---------------------------------------------------------------------------

class TestInspectUrl(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_verdict(self):
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {
                "indexStatusResult": {
                    "verdict": "PASS",
                    "coverageState": "Submitted and indexed",
                    "pageFetchState": "SUCCESSFUL",
                    "robotsTxtState": "ALLOWED",
                    "lastCrawlTime": "2026-04-01T10:00:00Z",
                }
            }
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.inspect_url_enhanced("https://example.com/", "https://example.com/page/")
        data = json.loads(result)
        self.assertEqual(data["verdict"], "PASS")
        self.assertEqual(data["page_url"], "https://example.com/page/")
        self.assertIn("last_crawled", data)

    async def test_reports_rich_result_issues(self):
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {
                "indexStatusResult": {"verdict": "PASS"},
                "richResultsResult": {
                    "verdict": "PASS",
                    "detectedItems": [
                        {
                            "richResultType": "Merchant listings",
                            "items": [
                                {
                                    "name": "Example product",
                                    "issues": [
                                        {
                                            "issueMessage": "Missing field 'shippingDetails'",
                                            "severity": "WARNING",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            }
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.inspect_url_enhanced("https://example.com/", "https://example.com/page/")
        issues = json.loads(result)["rich_results"]["issues"]
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "WARNING")
        self.assertEqual(issues[0]["message"], "Missing field 'shippingDetails'")
        self.assertEqual(issues[0]["type"], "Merchant listings")
        self.assertEqual(issues[0]["item"], "Example product")


# ---------------------------------------------------------------------------
# TestBatchUrlInspection
# ---------------------------------------------------------------------------

class TestBatchUrlInspection(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_results(self):
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {
                "indexStatusResult": {
                    "verdict": "PASS",
                    "coverageState": "Submitted and indexed",
                    "lastCrawlTime": "2026-04-01T10:00:00Z",
                }
            }
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.batch_url_inspection(
                "https://example.com/",
                "https://example.com/a/\nhttps://example.com/b/"
            )
        data = json.loads(result)
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["results"][0]["index_verdict"], "PASS")

    async def test_reports_failing_rich_results(self):
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {
                "indexStatusResult": {
                    "verdict": "PASS",
                    "coverageState": "Submitted and indexed",
                },
                "richResultsResult": {
                    "verdict": "FAIL",
                    "detectedItems": [
                        {
                            "richResultType": "Merchant listings",
                            "items": [
                                {
                                    "name": "Example product",
                                    "issues": [
                                        {
                                            "issueMessage": "Missing field 'image'",
                                            "severity": "ERROR",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            }
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.batch_url_inspection(
                "https://example.com/", "https://example.com/page/"
            )
        row = json.loads(result)["results"][0]
        self.assertEqual(row["index_verdict"], "PASS")
        self.assertEqual(row["rich_results"]["verdict"], "FAIL")
        self.assertEqual(row["rich_results"]["detected_types"], ["Merchant listings"])
        self.assertEqual(len(row["rich_results"]["issues"]), 1)
        self.assertEqual(row["rich_results"]["issues"][0]["severity"], "ERROR")
        self.assertEqual(
            row["rich_results"]["issues"][0]["message"], "Missing field 'image'"
        )

    async def test_batch_limit_enforced_at_10_urls(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            urls = "\n".join([f"https://example.com/{i}/" for i in range(11)])
            result = await mod.batch_url_inspection("https://example.com/", urls)
        self.assertTrue(result.isError)
        self.assertIn("Too many URLs", _text(result))

    async def test_processes_all_urls_in_input_order(self):
        # URLs are inspected concurrently (#31); results must still come back in the
        # same order the caller supplied them.
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {"indexStatusResult": {"verdict": "PASS"}}
        }
        input_urls = [f"https://example.com/{i}/" for i in range(5)]
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.batch_url_inspection(
                "https://example.com/", "\n".join(input_urls)
            )
        data = json.loads(result)
        self.assertEqual(data["count"], 5)
        self.assertEqual([row["url"] for row in data["results"]], input_urls)


# ---------------------------------------------------------------------------
# TestCheckIndexingIssues
# ---------------------------------------------------------------------------

class TestCheckIndexingIssues(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_summary(self):
        mod = _load_module()
        service = _make_service()
        service.urlInspection().index().inspect().execute.return_value = {
            "inspectionResult": {
                "indexStatusResult": {
                    "verdict": "PASS",
                    "coverageState": "Submitted and indexed",
                }
            }
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.check_indexing_issues(
                "https://example.com/", "https://example.com/page/"
            )
        data = json.loads(result)
        self.assertIn("summary", data)
        self.assertEqual(data["summary"]["total_checked"], 1)
        self.assertEqual(data["summary"]["indexed"], 1)

    async def test_processes_all_urls_concurrently_and_aggregates(self):
        # Concurrency mirror of #31 applied to check_indexing_issues (#55): all URLs
        # are processed and correctly classified regardless of run order.
        mod = _load_module()
        service = _make_service()

        def _inspect(body=None):
            page = body["inspectionUrl"]
            call = MagicMock()
            if page.endswith("/blocked/"):
                call.execute.return_value = {"inspectionResult": {"indexStatusResult": {
                    "verdict": "FAIL", "coverageState": "Blocked by robots.txt",
                    "robotsTxtState": "BLOCKED"}}}
            else:
                call.execute.return_value = {"inspectionResult": {"indexStatusResult": {
                    "verdict": "PASS", "coverageState": "Submitted and indexed"}}}
            return call

        service.urlInspection().index().inspect.side_effect = _inspect
        input_urls = [
            "https://example.com/a/",
            "https://example.com/blocked/",
            "https://example.com/c/",
        ]
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.check_indexing_issues(
                "https://example.com/", "\n".join(input_urls)
            )
        data = json.loads(result)
        self.assertEqual(data["summary"]["total_checked"], 3)
        self.assertEqual(data["summary"]["indexed"], 2)
        self.assertEqual(data["summary"]["robots_blocked"], 1)
        self.assertEqual(data["issues"]["robots_blocked"], ["https://example.com/blocked/"])

    async def test_inspection_errors_are_not_counted_as_not_indexed(self):
        # Issue #77: a quota or permission error says nothing about indexing.
        mod = _load_module()
        service = _make_service()

        def _inspect(body=None):
            call = MagicMock()
            if body["inspectionUrl"].endswith("/err/"):
                call.execute.side_effect = Exception("429 Quota exceeded")
            elif body["inspectionUrl"].endswith("/empty/"):
                call.execute.return_value = {}
            else:
                call.execute.return_value = {"inspectionResult": {"indexStatusResult": {
                    "verdict": "NEUTRAL", "coverageState": "Crawled - currently not indexed",
                    "pageFetchState": "SUCCESSFUL"}}}
            return call

        service.urlInspection().index().inspect.side_effect = _inspect
        urls = ["https://example.com/err/", "https://example.com/empty/", "https://example.com/n/"]
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.check_indexing_issues("https://example.com/", "\n".join(urls)))
        self.assertEqual(data["summary"]["inspection_failed"], 2)
        self.assertEqual(data["summary"]["not_indexed"], 1)
        self.assertTrue(data["issues"]["inspection_failed"][0].startswith("https://example.com/err/ - Error: 429"))
        self.assertEqual(data["issues"]["not_indexed"], ["https://example.com/n/ - Crawled - currently not indexed"])


# ---------------------------------------------------------------------------
# TestGetPerformanceOverview
# ---------------------------------------------------------------------------

class TestGetPerformanceOverview(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_totals_and_trend(self):
        mod = _load_module()
        totals = {"rows": [{"keys": [], "clicks": 500, "impressions": 5000, "ctr": 0.1, "position": 12.0}]}
        trend = {"rows": [
            {"keys": ["2026-04-01"], "clicks": 250, "impressions": 2500, "ctr": 0.1, "position": 12.0},
            {"keys": ["2026-04-02"], "clicks": 250, "impressions": 2500, "ctr": 0.1, "position": 12.0},
        ]}
        service = _routed_service(lambda body: trend if body["dimensions"] else totals)
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_performance_overview("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["totals"]["clicks"], 500)
        self.assertEqual(len(data["daily_trend"]), 2)

    async def test_trend_requests_every_day_in_the_inclusive_range(self):
        # Issue #75: days=28 spans 29 dates, so rowLimit=28 silently dropped one.
        mod = _load_module()
        bodies = []
        totals = {"rows": [{"keys": [], "clicks": 1, "impressions": 1, "ctr": 1, "position": 1}]}

        def route(body):
            bodies.append(body)
            return {"rows": []} if body.get("dimensions") else totals

        with patch("gsc_server.get_gsc_service", return_value=_routed_service(route)):
            await mod.get_performance_overview("https://example.com/", days=28)
        trend = next(b for b in bodies if b.get("dimensions") == ["date"] and not _is_freshness_query(b))
        self.assertEqual(trend["rowLimit"], 29)


# ---------------------------------------------------------------------------
# TestGetAdvancedSearchAnalytics
# ---------------------------------------------------------------------------

class TestGetAdvancedSearchAnalytics(unittest.IsolatedAsyncioTestCase):

    async def test_pagination_uses_capped_request_limit(self):
        mod = _load_module()
        for returned_count in (25000, 24999):
            with self.subTest(returned_count=returned_count):
                service = _make_service()
                service.searchanalytics().query().execute.return_value = {
                    "rows": [{"keys": ["synthetic"], "clicks": 1}] * returned_count
                }
                with patch("gsc_server.get_gsc_service", return_value=service):
                    result = await mod.get_advanced_search_analytics(
                        "sc-domain:example.com", row_limit=30000, start_row=17
                    )
                body = next(
                    c.kwargs["body"] for c in service.searchanalytics().query.call_args_list
                    if "dimensions" in c.kwargs.get("body", {})
                )
                self.assertEqual(body["rowLimit"], 25000)
                pagination = json.loads(result)["pagination"]
                self.assertEqual(pagination["row_count"], returned_count)
                self.assertEqual(pagination["has_more"], returned_count == 25000)
                self.assertEqual(
                    pagination["next_start_row"],
                    25017 if returned_count == 25000 else None,
                )

    async def test_returns_json_with_rows(self):
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {
            "rows": [
                {"keys": ["seo"], "clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 5.0},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["rows"][0]["query"], "seo")
        self.assertIn("pagination", data)

    async def test_invalid_filters_json_returns_error_string(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", filters="not valid json"
            )
        self.assertTrue(result.isError)
        self.assertIn("Invalid filters", _text(result))

    async def test_pagination_info_included(self):
        mod = _load_module()
        service = _make_service()
        # Return exactly row_limit rows → has_more=True
        rows = [{"keys": [f"q{i}"], "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 5.0}
                for i in range(10)]
        service.searchanalytics().query().execute.return_value = {"rows": rows}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", row_limit=10
            )
        data = json.loads(result)
        self.assertTrue(data["pagination"]["has_more"])
        self.assertEqual(data["pagination"]["next_start_row"], 10)

    async def test_sort_by_impressions_reorders_rows(self):
        # Google returns rows clicks-descending; sort_by should reorder client-side (#54).
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {
            "rows": [
                {"keys": ["a"], "clicks": 100, "impressions": 10, "ctr": 0.1, "position": 3.0},
                {"keys": ["b"], "clicks": 50, "impressions": 900, "ctr": 0.2, "position": 8.0},
                {"keys": ["c"], "clicks": 10, "impressions": 500, "ctr": 0.3, "position": 1.5},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", sort_by="impressions", sort_direction="descending"
            )
        rows = json.loads(result)["rows"]
        self.assertEqual([r["query"] for r in rows], ["b", "c", "a"])

    async def test_sort_by_position_ascending_puts_best_rank_first(self):
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {
            "rows": [
                {"keys": ["a"], "clicks": 100, "impressions": 10, "ctr": 0.1, "position": 3.0},
                {"keys": ["b"], "clicks": 50, "impressions": 900, "ctr": 0.2, "position": 8.0},
                {"keys": ["c"], "clicks": 10, "impressions": 500, "ctr": 0.3, "position": 1.5},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", sort_by="position", sort_direction="ascending"
            )
        rows = json.loads(result)["rows"]
        self.assertEqual([r["query"] for r in rows], ["c", "a", "b"])


# ---------------------------------------------------------------------------
# TestCompareSearchPeriods
# ---------------------------------------------------------------------------

class TestCompareSearchPeriods(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_comparison(self):
        mod = _load_module()
        service = _routed_service(lambda body: {
            "2026-03-01": {"rows": [{"keys": ["seo"], "clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 5.0}]},
            "2026-04-01": {"rows": [{"keys": ["seo"], "clicks": 120, "impressions": 1100, "ctr": 0.11, "position": 4.5}]},
        }[body["startDate"]])
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/",
                "2026-03-01", "2026-03-28",
                "2026-04-01", "2026-04-07",
            )
        data = json.loads(result)
        self.assertIn("comparison", data)
        self.assertEqual(len(data["comparison"]), 1)
        self.assertEqual(data["comparison"][0]["key"], ["seo"])

    async def _compare(self, mod, p1_row, p2_row):
        service = _routed_service(lambda body: {
            "2026-04-01": {"rows": [p1_row]},
            "2026-03-01": {"rows": [p2_row]},
        }[body["startDate"]])
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/",
                "2026-04-01", "2026-04-28",  # period 1 / analyzed (current)
                "2026-03-01", "2026-03-28",  # period 2 / baseline (previous)
            )
        return json.loads(result)["comparison"][0]

    async def test_period1_growth_is_positive(self):
        # Period 1 (current) 78 clicks vs Period 2 (previous) 51 → +27 (+52.9%).
        mod = _load_module()
        item = await self._compare(
            mod,
            {"keys": ["seo"], "clicks": 78, "impressions": 800, "ctr": 0.1, "position": 10.6},
            {"keys": ["seo"], "clicks": 51, "impressions": 500, "ctr": 0.08, "position": 14.4},
        )
        self.assertEqual(item["click_diff"], 27)
        self.assertEqual(item["click_pct"], 52.9)
        # Position improved from 14.4 to 10.6 → positive delta.
        self.assertEqual(item["position_diff"], 3.8)

    async def test_period1_decline_is_negative(self):
        mod = _load_module()
        item = await self._compare(
            mod,
            {"keys": ["seo"], "clicks": 51, "impressions": 500, "ctr": 0.08, "position": 14.4},
            {"keys": ["seo"], "clicks": 78, "impressions": 800, "ctr": 0.1, "position": 10.6},
        )
        self.assertEqual(item["click_diff"], -27)
        self.assertEqual(item["click_pct"], -34.6)
        # Position worsened from 10.6 to 14.4 → negative delta.
        self.assertEqual(item["position_diff"], -3.8)

    async def test_zero_baseline_yields_null_percentage(self):
        # Key present only in Period 1 → Period 2 baseline is zero, so pct is null
        # rather than dividing by zero.
        mod = _load_module()
        service = _routed_service(lambda body: {
            "2026-04-01": {"rows": [{"keys": ["seo"], "clicks": 10, "impressions": 100, "ctr": 0.1, "position": 5.0}]},
            "2026-03-01": {"rows": []},
        }[body["startDate"]])
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/",
                "2026-04-01", "2026-04-28",
                "2026-03-01", "2026-03-28",
            )
        item = json.loads(result)["comparison"][0]
        self.assertEqual(item["click_diff"], 10)
        self.assertIsNone(item["click_pct"])
        self.assertIsNone(item["imp_pct"])

    async def _compare_all(self, mod, p1_rows, p2_rows):
        bodies = []

        def route(body):
            bodies.append(body)
            return {"2026-04-01": {"rows": p1_rows}, "2026-03-01": {"rows": p2_rows}}[body["startDate"]]

        with patch("gsc_server.get_gsc_service", return_value=_routed_service(route)):
            result = await mod.compare_search_periods(
                "https://example.com/", "2026-04-01", "2026-04-28", "2026-03-01", "2026-03-28",
            )
        return json.loads(result), bodies

    def _row(self, key, clicks, position=5.0):
        return {"keys": [key], "clicks": clicks, "impressions": clicks * 10, "ctr": 0.1, "position": position}

    async def test_missing_side_has_null_position_not_zero(self):
        # Issue #79: a placeholder position of 0 produced position_diff = -position.
        mod = _load_module()
        data, _ = await self._compare_all(
            mod, [self._row("new-q", 10, 7.0)], [self._row("lost-q", 30, 4.0)],
        )
        by_key = {item["key"][0]: item for item in data["comparison"]}
        self.assertEqual(by_key["new-q"]["status"], "new")
        self.assertEqual(by_key["new-q"]["p1_position"], 7.0)
        self.assertIsNone(by_key["new-q"]["p2_position"])
        self.assertIsNone(by_key["new-q"]["position_diff"])
        self.assertEqual(by_key["lost-q"]["status"], "lost")
        self.assertIsNone(by_key["lost-q"]["p1_position"])
        self.assertIsNone(by_key["lost-q"]["position_diff"])
        self.assertEqual(by_key["lost-q"]["click_diff"], -30)

    async def test_requests_full_row_limit(self):
        mod = _load_module()
        data, bodies = await self._compare_all(mod, [self._row("q", 1)], [self._row("q", 1)])
        period_bodies = [b for b in bodies if not _is_freshness_query(b)]
        self.assertEqual({b["rowLimit"] for b in period_bodies}, {25000})
        self.assertFalse(data["period1"]["rows_capped"])
        self.assertFalse(data["period2"]["rows_capped"])
        self.assertEqual(data["comparison"][0]["status"], "both")

    async def test_key_missing_from_capped_period_is_not_ranked(self):
        # Issue #76: with period 2 cut off at the row limit, "tail" has unknown period 2
        # traffic, so it must not be ranked as a +500 gain.
        mod = _load_module()
        p1 = [self._row("a", 100), self._row("tail", 500)]
        p2 = [self._row("a", 90), self._row("b", 80), self._row("c", 70)]
        with patch.object(mod, "COMPARE_ROW_LIMIT", 3):
            data, _ = await self._compare_all(mod, p1, p2)
        self.assertFalse(data["period1"]["rows_capped"])
        self.assertTrue(data["period2"]["rows_capped"])
        keys = [item["key"][0] for item in data["comparison"]]
        self.assertNotIn("tail", keys)
        # "b" and "c" are missing from period 1, which was not capped, so they are real losses.
        self.assertEqual(sorted(keys), ["a", "b", "c"])
        self.assertEqual(data["beyond_row_limit_items"], 1)
        self.assertTrue(any("row API limit" in w for w in data["warnings"]))


# ---------------------------------------------------------------------------
# TestGetSearchByPageQuery
# ---------------------------------------------------------------------------

class TestGetSearchByPageQuery(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_with_totals(self):
        mod = _load_module()
        service = _make_service()
        service.searchanalytics().query().execute.return_value = {
            "rows": [
                {"keys": ["best seo tool"], "clicks": 50, "impressions": 500, "ctr": 0.1, "position": 7.5},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_search_by_page_query(
                "https://example.com/", "https://example.com/blog/seo/"
            )
        data = json.loads(result)
        self.assertEqual(data["page_url"], "https://example.com/blog/seo/")
        self.assertEqual(data["totals"]["clicks"], 50)
        self.assertEqual(data["rows"][0]["query"], "best seo tool")

    async def _page_query(self, mod, query_rows, total_rows):
        service = _routed_service(lambda body: {"rows": query_rows} if body.get("dimensions") else {"rows": total_rows})
        with patch("gsc_server.get_gsc_service", return_value=service):
            return await mod.get_search_by_page_query("https://example.com/", "https://example.com/p/")

    async def test_page_with_only_anonymized_queries_returns_totals(self):
        # Issue #78: the page had 12 clicks, but every query was anonymized.
        mod = _load_module()
        result = await self._page_query(mod, [], [{"keys": [], "clicks": 12, "impressions": 340}])
        data = json.loads(result)
        self.assertEqual(data["totals"]["clicks"], 12)
        self.assertEqual(data["totals"]["impressions"], 340)
        self.assertEqual(data["rows"], [])
        self.assertIn("anonymized", data["note"])

    async def test_page_without_any_traffic_says_no_data(self):
        mod = _load_module()
        result = await self._page_query(mod, [], [])
        self.assertIn("No search data found", result)


# ---------------------------------------------------------------------------
# TestListSitemapsEnhanced
# ---------------------------------------------------------------------------

class TestListSitemapsEnhanced(unittest.IsolatedAsyncioTestCase):

    async def test_returns_json_sitemap_list(self):
        mod = _load_module()
        service = _make_service()
        service.sitemaps().list().execute.return_value = {
            "sitemap": [
                {"path": "https://example.com/sitemap.xml", "errors": "0", "warnings": "0",
                 "isSitemapsIndex": False, "isPending": False},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.list_sitemaps_enhanced("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["pending_count"], 0)

    async def test_warning_status_correctly_set(self):
        """Regression: status should be 'Has warnings' when warnings > 0."""
        mod = _load_module()
        service = _make_service()
        service.sitemaps().list().execute.return_value = {
            "sitemap": [
                {"path": "https://example.com/sitemap.xml", "errors": "0", "warnings": "3"},
            ]
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.list_sitemaps_enhanced("https://example.com/")
        # list_sitemaps_enhanced returns JSON without a status field (it's in get_sitemaps),
        # but warnings count must still be 3
        data = json.loads(result)
        self.assertEqual(data["sitemaps"][0]["warnings"], 3)


# ---------------------------------------------------------------------------
# TestGetSitemapDetails
# ---------------------------------------------------------------------------

class TestGetSitemapDetails(unittest.IsolatedAsyncioTestCase):

    async def test_get_details_returns_json(self):
        mod = _load_module()
        service = _make_service()
        service.sitemaps().get().execute.return_value = {
            "isSitemapsIndex": False,
            "isPending": False,
            "errors": "0",
            "warnings": "0",
            "contents": [{"type": "web", "submitted": 500, "indexed": 480}],
        }
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_sitemap_details("https://example.com/", "https://example.com/sitemap.xml")
        data = json.loads(result)
        self.assertEqual(data["type"], "Sitemap")
        self.assertEqual(data["status"], "processed")
        self.assertEqual(data["content_breakdown"][0]["submitted"], 500)


# ---------------------------------------------------------------------------
# TestSafetyGuards
# ---------------------------------------------------------------------------

class TestSafetyGuards(unittest.IsolatedAsyncioTestCase):

    async def test_add_site_blocked_by_default(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "false"})
        result = await mod.add_site("https://newsite.com/")
        self.assertTrue(result.isError)
        self.assertIn("Safety", _text(result))

    async def test_delete_site_blocked_by_default(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "false"})
        result = await mod.delete_site("https://newsite.com/")
        self.assertTrue(result.isError)
        self.assertIn("Safety", _text(result))

    async def test_delete_sitemap_blocked_by_default(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "false"})
        result = await mod.delete_sitemap("https://example.com/", "https://example.com/sitemap.xml")
        self.assertTrue(result.isError)
        self.assertIn("Safety", _text(result))

    async def test_add_site_allowed_when_flag_set(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "true"})
        service = _make_service()
        service.sites().add().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.add_site("https://newsite.com/")
        self.assertNotIn("Safety", result)

    async def test_delete_site_allowed_when_flag_set(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "true"})
        service = _make_service()
        service.sites().delete().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.delete_site("https://example.com/")
        self.assertNotIn("Safety", result)

    async def test_delete_sitemap_allowed_when_flag_set(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "true"})
        service = _make_service()
        service.sitemaps().delete().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.delete_sitemap("https://example.com/", "https://example.com/sitemap.xml")
        self.assertNotIn("Safety", result)


# ---------------------------------------------------------------------------
# TestFilePermissions (#70) and TestDnsRebinding (#68)
# ---------------------------------------------------------------------------

@unittest.skipIf(os.name == "nt", "POSIX permission bits")
class TestFilePermissions(unittest.TestCase):

    def _mode(self, path):
        return os.stat(path).st_mode & 0o777

    def test_write_token_is_private_and_replaces_loose_file(self):
        mod = _load_module()
        with open(mod.TOKEN_FILE, "w") as f:
            f.write("old")
        os.chmod(mod.TOKEN_FILE, 0o644)
        creds = MagicMock()
        creds.to_json.return_value = '{"token": "new"}'
        try:
            mod._write_token(creds)
            self.assertEqual(self._mode(mod.TOKEN_FILE), 0o600)
            with open(mod.TOKEN_FILE) as f:
                self.assertEqual(f.read(), '{"token": "new"}')
            self.assertFalse(os.path.exists(mod.TOKEN_FILE + ".tmp"))
        finally:
            os.remove(mod.TOKEN_FILE)

    def test_existing_loose_token_is_tightened_on_import(self):
        token = os.path.join(_TEST_CONFIG_DIR, "token.json")
        with open(token, "w") as f:
            f.write("{}")
        os.chmod(token, 0o644)
        try:
            _load_module()
            self.assertEqual(self._mode(token), 0o600)
        finally:
            os.remove(token)

    def test_writes_log_is_private(self):
        mod = _load_module()
        mod._log_write("submit_sitemap", {}, "dry_run")
        self.assertEqual(self._mode(mod.WRITES_LOG), 0o600)

    def test_new_config_dir_is_private(self):
        new_dir = os.path.join(tempfile.mkdtemp(prefix="mcp-gsc-test-"), "cfg")
        _load_module({"GSC_CONFIG_DIR": new_dir})
        self.assertEqual(self._mode(new_dir), 0o700)


class TestDnsRebinding(unittest.TestCase):

    def _run_main(self, host):
        mod = _load_module()
        with patch.dict(os.environ, {"MCP_TRANSPORT": "sse", "MCP_HOST": host}), \
             patch.object(mod.mcp, "run"):
            mod.main()
        return mod.mcp.settings.transport_security

    def test_protection_stays_on_for_loopback(self):
        for host in ("127.0.0.1", "localhost"):
            with self.subTest(host=host):
                self.assertTrue(self._run_main(host).enable_dns_rebinding_protection)

    def test_protection_off_for_remote_bind(self):
        with self.assertLogs(level="WARNING") as logs:
            security = self._run_main("0.0.0.0")
        self.assertFalse(security.enable_dns_rebinding_protection)
        self.assertIn("no authentication", "\n".join(logs.output))


# ---------------------------------------------------------------------------
# TestAllowWrite (GSC_ALLOW_WRITE, from PR #71)
# ---------------------------------------------------------------------------

class TestAllowWrite(unittest.IsolatedAsyncioTestCase):

    SITE = "https://example.com/"
    SITEMAP = "https://example.com/sitemap.xml"

    def test_readonly_scope_by_default(self):
        mod = _load_module()
        self.assertEqual(mod.SCOPES, mod.READONLY_SCOPES)

    def test_write_scope_with_allow_write(self):
        mod = _load_module({"GSC_ALLOW_WRITE": "true"})
        self.assertEqual(mod.SCOPES, mod.WRITE_SCOPES)
        self.assertFalse(mod.ALLOW_DESTRUCTIVE)

    def test_destructive_implies_write(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "true"})
        self.assertTrue(mod.ALLOW_WRITE)
        self.assertEqual(mod.SCOPES, mod.WRITE_SCOPES)

    async def test_submit_sitemap_blocked_by_default(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service") as get_service:
            result = await mod.submit_sitemap(self.SITE, self.SITEMAP)
        get_service.assert_not_called()
        self.assertTrue(result.isError)
        self.assertIn("GSC_ALLOW_WRITE", _text(result))
        self.assertEqual(_write_log(mod)[-1]["outcome"], "blocked")

    async def test_submit_allowed_but_delete_blocked_with_allow_write(self):
        mod = _load_module({"GSC_ALLOW_WRITE": "true"})
        service = _make_service()
        service.sitemaps().submit().execute.return_value = {}
        service.sitemaps().get().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            submitted = await mod.submit_sitemap(self.SITE, self.SITEMAP)
        self.assertIn("Successfully submitted", submitted)
        for result in (
            await mod.delete_sitemap(self.SITE, self.SITEMAP),
            await mod.delete_site(self.SITE),
            await mod.add_site(self.SITE),
        ):
            self.assertTrue(result.isError)
            self.assertIn("Safety", _text(result))

    async def test_dry_run_names_the_missing_flag(self):
        mod = _load_module()
        submit = json.loads(await mod.submit_sitemap(self.SITE, self.SITEMAP, dry_run=True))
        delete = json.loads(await mod.delete_sitemap(self.SITE, self.SITEMAP, dry_run=True))
        self.assertIn("GSC_ALLOW_WRITE=true", submit["note"])
        self.assertIn("GSC_ALLOW_DESTRUCTIVE=true", delete["note"])
        mod = _load_module({"GSC_ALLOW_WRITE": "true"})
        submit = json.loads(await mod.submit_sitemap(self.SITE, self.SITEMAP, dry_run=True))
        self.assertNotIn("requires", submit["note"])


# ---------------------------------------------------------------------------
# TestSafeWrites
# ---------------------------------------------------------------------------

def _write_log(mod) -> list:
    if not os.path.exists(mod.WRITES_LOG):
        return []
    with open(mod.WRITES_LOG) as f:
        return [json.loads(line) for line in f]


class TestSafeWrites(unittest.IsolatedAsyncioTestCase):

    SITE = "https://example.com/"
    SITEMAP = "https://example.com/sitemap.xml"

    async def test_dry_run_never_calls_the_api(self):
        for destructive in ("false", "true"):
            mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": destructive})
            with patch("gsc_server.get_gsc_service") as get_service:
                results = {
                    "add_site": await mod.add_site(self.SITE, dry_run=True),
                    "delete_site": await mod.delete_site(self.SITE, dry_run=True),
                    "submit_sitemap": await mod.submit_sitemap(self.SITE, self.SITEMAP, dry_run=True),
                    "delete_sitemap": await mod.delete_sitemap(self.SITE, self.SITEMAP, dry_run=True),
                }
            get_service.assert_not_called()
            for tool, result in results.items():
                data = json.loads(result)
                self.assertTrue(data["dry_run"], tool)
                self.assertEqual(data["tool"], tool)
            self.assertEqual(
                json.loads(results["delete_sitemap"])["request"],
                {
                    "method": "DELETE",
                    "url": "https://searchconsole.googleapis.com/webmasters/v3/sites/"
                           "https%3A%2F%2Fexample.com%2F/sitemaps/https%3A%2F%2Fexample.com%2Fsitemap.xml",
                },
            )
            self.assertEqual(json.loads(results["add_site"])["request"]["method"], "PUT")
            blocked_note = "GSC_ALLOW_DESTRUCTIVE" in json.loads(results["delete_site"])["note"]
            self.assertEqual(blocked_note, destructive == "false")
            self.assertNotIn("GSC_ALLOW_DESTRUCTIVE", json.loads(results["submit_sitemap"])["note"])
            self.assertEqual([e["outcome"] for e in _write_log(mod)], ["dry_run"] * 4)

    async def test_manage_sitemaps_passes_dry_run(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service") as get_service:
            result = await mod.manage_sitemaps(self.SITE, "delete", self.SITEMAP, dry_run=True)
        get_service.assert_not_called()
        self.assertTrue(json.loads(result)["dry_run"])

    async def test_writes_are_logged_with_outcome(self):
        mod = _load_module({"GSC_ALLOW_DESTRUCTIVE": "false", "GSC_ALLOW_WRITE": "true"})
        await mod.delete_site(self.SITE)
        service = _make_service()
        service.sitemaps().submit().execute.side_effect = Exception("quota")
        with patch("gsc_server.get_gsc_service", return_value=service):
            failed = await mod.submit_sitemap(self.SITE, self.SITEMAP)
        self.assertTrue(failed.isError)
        service.sitemaps().submit().execute.side_effect = None
        service.sitemaps().submit().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            await mod.submit_sitemap(self.SITE, self.SITEMAP)

        log = _write_log(mod)
        self.assertEqual([e["outcome"] for e in log], ["blocked", "error", "success"])
        self.assertEqual(log[0]["tool"], "delete_site")
        self.assertEqual(log[0]["args"], {"site_url": self.SITE})
        self.assertIn("quota", log[1]["detail"])
        self.assertEqual(
            log[2]["args"], {"site_url": self.SITE, "sitemap_url": self.SITEMAP, "force": False}
        )
        self.assertFalse(log[2]["dry_run"])
        self.assertIn("time", log[2])

    async def test_repeat_submit_within_24h_is_skipped(self):
        mod = _load_module({"GSC_ALLOW_WRITE": "true"})
        service = _make_service()
        service.sitemaps().submit().execute.return_value = {}
        submit = service.sitemaps().submit()
        with patch("gsc_server.get_gsc_service", return_value=service):
            await mod.submit_sitemap(self.SITE, self.SITEMAP)
            calls_after_first = submit.execute.call_count
            repeat = await mod.submit_sitemap(self.SITE, self.SITEMAP)
            self.assertEqual(submit.execute.call_count, calls_after_first)
            forced = await mod.submit_sitemap(self.SITE, self.SITEMAP, force=True)
            other = await mod.submit_sitemap(self.SITE, "https://example.com/other.xml")

        self.assertIsInstance(repeat, str)
        data = json.loads(repeat)
        self.assertTrue(data["skipped"])
        self.assertIn("force=true", data["note"])
        self.assertIn("Successfully submitted", forced)
        self.assertIn("Successfully submitted", other)
        self.assertEqual(submit.execute.call_count, calls_after_first + 2)
        self.assertEqual(
            [e["outcome"] for e in _write_log(mod)], ["success", "skipped", "success", "success"]
        )

    async def test_submit_older_than_24h_is_sent(self):
        mod = _load_module({"GSC_ALLOW_WRITE": "true"})
        old = (datetime.now(mod.timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
        with open(mod.WRITES_LOG, "w") as f:
            f.write(json.dumps({
                "time": old, "tool": "submit_sitemap", "outcome": "success", "dry_run": False,
                "args": {"site_url": self.SITE, "sitemap_url": self.SITEMAP, "force": False},
            }) + "\n")
        service = _make_service()
        service.sitemaps().submit().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.submit_sitemap(self.SITE, self.SITEMAP)
        self.assertIn("Successfully submitted", result)


# ---------------------------------------------------------------------------
# TestReauthenticate
# ---------------------------------------------------------------------------

class TestReauthenticate(unittest.IsolatedAsyncioTestCase):

    async def test_deletes_token_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            open(token_path, "w").write('{"old": "token"}')
            secrets_path = os.path.join(tmpdir, "secrets.json")
            open(secrets_path, "w").write("{}")

            mod = _load_module()

            mock_creds = MagicMock()
            mock_creds.to_json.return_value = '{"token": "new"}'

            with patch.object(mod, "TOKEN_FILE", token_path), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", secrets_path), \
                 patch("gsc_server.InstalledAppFlow") as mock_flow_cls:
                mock_flow = MagicMock()
                mock_flow.run_local_server.return_value = mock_creds
                mock_flow_cls.from_client_secrets_file.return_value = mock_flow
                result = await mod.reauthenticate()

            self.assertIn("Successfully authenticated", result)
            self.assertIn("Previous session deleted", result)
            self.assertTrue(os.path.exists(token_path))

    async def test_uses_inline_client_secrets_when_no_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            mod = _load_module()

            mock_creds = MagicMock()
            mock_creds.to_json.return_value = '{"token": "new"}'

            with patch.object(mod, "TOKEN_FILE", token_path), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", os.path.join(tmpdir, "missing.json")), \
                 patch.object(mod, "GSC_OAUTH_CLIENT_SECRETS_JSON", '{"installed": {"client_id": "x"}}'), \
                 patch("gsc_server.InstalledAppFlow") as mock_flow_cls:
                mock_flow = MagicMock()
                mock_flow.run_local_server.return_value = mock_creds
                mock_flow_cls.from_client_config.return_value = mock_flow
                result = await mod.reauthenticate()

            self.assertIn("Successfully authenticated", result)
            mock_flow_cls.from_client_secrets_file.assert_not_called()

    async def test_returns_error_when_no_secrets_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            with open(token_path, "w") as f:
                f.write('{"token": "keep-me"}')
            mod = _load_module()
            with patch.object(mod, "TOKEN_FILE", token_path), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", os.path.join(tmpdir, "no_secrets.json")):
                result = await mod.reauthenticate()
            self.assertTrue(result.isError)
            self.assertIn("Error", _text(result))
            self.assertTrue(os.path.exists(token_path), "A failed reauthenticate must keep the working token")

    async def test_abandoned_login_keeps_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = os.path.join(tmpdir, "token.json")
            secrets_path = os.path.join(tmpdir, "client_secrets.json")
            for path in (token_path, secrets_path):
                with open(path, "w") as f:
                    f.write("{}")
            mod = _load_module()
            with patch.object(mod, "TOKEN_FILE", token_path), \
                 patch.object(mod, "OAUTH_CLIENT_SECRETS_FILE", secrets_path), \
                 patch("gsc_server.InstalledAppFlow") as mock_flow_cls:
                mock_flow_cls.from_client_secrets_file.return_value.run_local_server.side_effect = (
                    RuntimeError("browser closed")
                )
                result = await mod.reauthenticate()
            self.assertTrue(result.isError)
            self.assertTrue(os.path.exists(token_path))


# ---------------------------------------------------------------------------
# TestStdoutClean
# ---------------------------------------------------------------------------

class TestStdoutClean(unittest.TestCase):

    def test_auth_fallback_does_not_write_to_stdout(self):
        """get_gsc_service must not print() to stdout on OAuth failure (prevents MCP corruption)."""
        mod = _load_module({"GSC_SKIP_OAUTH": "false"})

        captured = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured

        try:
            with patch("gsc_server.get_gsc_service_oauth", side_effect=RuntimeError("no token")), \
                 patch("gsc_server.service_account.Credentials.from_service_account_file",
                        side_effect=Exception("no file")):
                try:
                    mod.get_gsc_service()
                except Exception:
                    pass
        finally:
            sys.stdout = old_stdout

        stdout_output = captured.getvalue()
        self.assertEqual(stdout_output, "", f"Unexpected stdout: {stdout_output!r}")


# ---------------------------------------------------------------------------
# TestToolSchemas
# ---------------------------------------------------------------------------

class TestToolSchemas(unittest.IsolatedAsyncioTestCase):

    async def test_none_defaults_accept_null(self):
        """A parameter that defaults to None must allow null in its schema.

        Otherwise the schema advertises "default": null on a non-null type, and a
        client that sends that value explicitly is rejected before the tool runs.
        """
        mod = _load_module()
        bad = []
        for tool in await mod.mcp.list_tools():
            for name, prop in tool.inputSchema.get("properties", {}).items():
                if "default" in prop and prop["default"] is None:
                    types = [prop.get("type")] + [b.get("type") for b in prop.get("anyOf", [])]
                    if "null" not in types:
                        bad.append(f"{tool.name}.{name}")
        self.assertEqual(bad, [])


class TestEventLoopNotBlocked(unittest.IsolatedAsyncioTestCase):
    """The API client is synchronous; tools must not hold the event loop.

    google-api-python-client blocks for the whole HTTPS round trip. If a tool
    calls .execute() directly, every other in-flight tool call waits on it.
    Two concurrent calls to the same tool should therefore overlap, not
    serialise.
    """

    BLOCKING_SECONDS = 0.3

    async def test_concurrent_tool_calls_overlap(self):
        mod = _load_module()
        service = _make_service()

        def slow_execute():
            time.sleep(self.BLOCKING_SECONDS)
            return {"siteEntry": [
                {"siteUrl": "https://example.com/", "permissionLevel": "siteOwner"}
            ]}

        service.sites().list().execute.side_effect = slow_execute

        with patch("gsc_server.get_gsc_service", return_value=service):
            started = time.perf_counter()
            await asyncio.gather(mod.list_properties(), mod.list_properties())
            elapsed = time.perf_counter() - started

        serialised = self.BLOCKING_SECONDS * 2
        self.assertLess(
            elapsed,
            serialised * 0.75,
            f"two concurrent calls took {elapsed:.2f}s; serialised would be "
            f"~{serialised:.2f}s, so the event loop is being blocked",
        )


class TestCoverage(unittest.IsolatedAsyncioTestCase):
    """Dimensioned results report the share of the true total their rows carry."""

    ROWS = [
        {"keys": ["a"], "clicks": 30, "impressions": 300, "ctr": 0.1, "position": 3.0},
        {"keys": ["b"], "clicks": 10, "impressions": 200, "ctr": 0.05, "position": 6.0},
    ]
    TOTAL = {"clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 5.0}

    async def test_search_analytics_reports_share_of_total(self):
        mod = _load_module()
        service = _analytics_service(self.ROWS, self.TOTAL)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_search_analytics("sc-domain:example.com"))
        cov = data["coverage"]
        self.assertEqual(cov["total_clicks"], 100)
        self.assertEqual(cov["clicks_share"], 0.4)
        self.assertEqual(cov["impressions_share"], 0.5)
        total_body = next(
            c.kwargs["body"] for c in service.searchanalytics().query.call_args_list
            if "dimensions" not in c.kwargs["body"]
        )
        self.assertNotIn("rowLimit", total_body)

    async def test_date_only_query_has_no_coverage(self):
        mod = _load_module()
        service = _analytics_service(self.ROWS, self.TOTAL)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_search_analytics("sc-domain:example.com", dimensions="date"))
        self.assertNotIn("coverage", data)
        bodies = [c.kwargs["body"] for c in service.searchanalytics().query.call_args_list]
        self.assertFalse(any("dimensions" not in b for b in bodies), "no total query for date-only")

    async def test_advanced_analytics_total_keeps_filters(self):
        mod = _load_module()
        service = _analytics_service(self.ROWS, self.TOTAL)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_advanced_search_analytics(
                "sc-domain:example.com", dimensions="page",
                filter_dimension="country", filter_expression="usa",
            ))
        self.assertEqual(data["coverage"]["clicks_share"], 0.4)
        self.assertIn("per page", data["coverage"]["note"])
        total_body = next(
            c.kwargs["body"] for c in service.searchanalytics().query.call_args_list
            if "dimensions" not in c.kwargs["body"]
        )
        self.assertEqual(total_body["dimensionFilterGroups"][0]["filters"][0]["expression"], "usa")

    async def test_page_query_totals_are_true_totals(self):
        mod = _load_module()
        service = _analytics_service(self.ROWS, self.TOTAL)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_search_by_page_query(
                "sc-domain:example.com", "https://example.com/page/"
            ))
        self.assertEqual(data["totals"]["clicks"], 100)
        self.assertEqual(data["coverage"]["rows_clicks"], 40)


class TestFreshness(unittest.IsolatedAsyncioTestCase):
    """Results say which days Google has finished processing."""

    ROW = {"keys": ["seo"], "clicks": 10, "impressions": 100, "ctr": 0.1, "position": 5.0}
    TOTAL = {"rows": [{"clicks": 10, "impressions": 100, "ctr": 0.1, "position": 5.0}]}

    def _route(self, body):
        return {"rows": [self.ROW]} if body.get("dimensions") else self.TOTAL

    @staticmethod
    def _days_ago(n):
        return (datetime.now().date() - timedelta(days=n)).strftime("%Y-%m-%d")

    async def test_settled_through_from_first_incomplete_date(self):
        mod = _load_module()
        service = _routed_service(
            self._route, freshness={"rows": [], "metadata": {"firstIncompleteDate": self._days_ago(2)}}
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_search_analytics("sc-domain:example.com"))
        self.assertEqual(data["freshness"], {
            "data_state": "all",
            "settled_through": self._days_ago(3),
            "window_includes_unsettled_days": True,
        })

    async def test_fallback_uses_latest_final_date(self):
        mod = _load_module()
        seen = []

        def freshness(body):
            seen.append(body["dataState"])
            if body["dataState"] == "all":
                return {"rows": [{"keys": [self._days_ago(1)]}]}
            return {"rows": [{"keys": [self._days_ago(5)]}, {"keys": [self._days_ago(4)]}]}

        service = _routed_service(self._route, freshness=freshness)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_search_by_page_query("sc-domain:example.com", "https://example.com/p"))
        self.assertEqual(seen, ["all", "final"])
        self.assertEqual(data["freshness"]["settled_through"], self._days_ago(4))
        self.assertTrue(data["freshness"]["window_includes_unsettled_days"])

    async def test_final_data_state_has_no_unsettled_days(self):
        mod = _load_module()
        service = _routed_service(
            self._route, freshness={"metadata": {"firstIncompleteDate": self._days_ago(2)}}
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_advanced_search_analytics(
                "sc-domain:example.com", data_state="final"
            ))
        self.assertEqual(data["freshness"]["data_state"], "final")
        self.assertFalse(data["freshness"]["window_includes_unsettled_days"])

    async def test_lookup_failure_does_not_fail_the_tool(self):
        mod = _load_module()

        def freshness(body):
            raise RuntimeError("quota")

        service = _routed_service(self._route, freshness=freshness)
        with patch("gsc_server.get_gsc_service", return_value=service):
            data = json.loads(await mod.get_performance_overview("sc-domain:example.com"))
        self.assertIsNone(data["freshness"]["settled_through"])
        self.assertIsNone(data["freshness"]["window_includes_unsettled_days"])

    async def test_lookup_is_cached_per_property(self):
        mod = _load_module()
        service = _routed_service(
            self._route, freshness={"metadata": {"firstIncompleteDate": self._days_ago(2)}}
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            await mod.get_search_analytics("sc-domain:example.com")
            await mod.get_search_analytics("sc-domain:example.com")
        bodies = [c.kwargs["body"] for c in service.searchanalytics().query.call_args_list]
        self.assertEqual(sum(_is_freshness_query(b) for b in bodies), 1)

    async def _compare(self, mod, period1_end, period2_end):
        service = _routed_service(
            lambda body: {"rows": [self.ROW]},
            freshness={"metadata": {"firstIncompleteDate": "2026-04-21"}},
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            return json.loads(await mod.compare_search_periods(
                "sc-domain:example.com", "2026-04-01", period1_end, "2026-03-01", period2_end
            ))

    async def test_compare_warns_when_only_one_period_is_unsettled(self):
        mod = _load_module()
        data = await self._compare(mod, "2026-04-28", "2026-03-28")
        self.assertTrue(data["period1"]["freshness"]["window_includes_unsettled_days"])
        self.assertFalse(data["period2"]["freshness"]["window_includes_unsettled_days"])
        self.assertEqual(len(data["warnings"]), 1)
        self.assertIn("Period 1", data["warnings"][0])
        self.assertIn("2026-04-20", data["warnings"][0])

    async def test_compare_has_no_warning_when_both_periods_are_settled(self):
        mod = _load_module()
        data = await self._compare(mod, "2026-04-20", "2026-03-28")
        self.assertEqual(data["warnings"], [])


class TestDiagnoseTrafficDrop(unittest.IsolatedAsyncioTestCase):

    async def test_windows_end_on_settled_data_and_find_the_drop(self):
        mod = _load_module()
        today = datetime.now().date()
        settled = today - timedelta(days=3)
        cur_start = settled - timedelta(days=13)
        prev_start = cur_start - timedelta(days=14)
        fmt = lambda d: d.strftime("%Y-%m-%d")
        series = [
            {"keys": [fmt(prev_start + timedelta(days=i))], "clicks": 100 if i < 21 else 40, "impressions": 1000}
            for i in range(28)
        ]
        pages = {
            fmt(cur_start): [
                {"keys": ["https://example.com/a"], "clicks": 10, "impressions": 500, "position": 9.0},
                {"keys": ["https://example.com/b"], "clicks": 50, "impressions": 500, "position": 3.0},
            ],
            fmt(prev_start): [
                {"keys": ["https://example.com/a"], "clicks": 80, "impressions": 900, "position": 4.0},
                {"keys": ["https://example.com/b"], "clicks": 50, "impressions": 500, "position": 3.0},
                {"keys": ["https://example.com/c"], "clicks": 20, "impressions": 200, "position": 6.0},
            ],
        }
        totals = {fmt(cur_start): 100, fmt(prev_start): 200}

        def route(body):
            dims = body.get("dimensions")
            if not dims:
                return {"rows": [{"clicks": totals[body["startDate"]], "impressions": 5000, "ctr": 0.02, "position": 7.0}]}
            if dims == ["date"]:
                return {"rows": series}
            if dims == ["page"]:
                return {"rows": pages[body["startDate"]]}
            return {"rows": []}

        service = _routed_service(route, freshness={"metadata": {"firstIncompleteDate": fmt(today - timedelta(days=2))}})
        inspected = []

        def fake_inspect(site_url, url):
            inspected.append(url)
            return {"url": url, "index_verdict": "PASS"}

        with patch("gsc_server.get_gsc_service", return_value=service), \
             patch("gsc_server._inspect_single_url", side_effect=fake_inspect):
            data = json.loads(await mod.diagnose_traffic_drop("sc-domain:example.com", days=14))

        self.assertEqual(data["current"]["end"], fmt(settled))
        self.assertEqual(data["current"]["start"], fmt(cur_start))
        self.assertEqual(data["previous"]["start"], fmt(prev_start))
        self.assertFalse(data["freshness"]["window_includes_unsettled_days"])
        self.assertEqual(data["change"]["clicks"], -100)
        self.assertEqual(data["change"]["clicks_pct"], -50.0)
        self.assertEqual(data["step_down"]["date"], fmt(prev_start + timedelta(days=21)))
        self.assertEqual(data["step_down"]["change_pct"], -60.0)
        self.assertEqual(
            [p["key"] for p in data["top_losing_pages"]],
            ["https://example.com/a", "https://example.com/c"],
        )
        self.assertEqual(data["top_losing_pages"][0]["click_diff"], -70)
        self.assertEqual(inspected, ["https://example.com/a", "https://example.com/c"])
        self.assertEqual(len(data["index_check"]), 2)
        self.assertEqual(data["coverage"]["pages"]["total_clicks"], 100)

    async def test_failure_is_an_error(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", side_effect=Exception("boom")):
            result = await mod.diagnose_traffic_drop("sc-domain:example.com")
        self.assertTrue(result.isError)
        self.assertIn("boom", _text(result))


class TestToolErrorFlag(unittest.IsolatedAsyncioTestCase):
    """Failures must set isError and keep the hand-written message (#53)."""

    async def test_call_tool_marks_failure_without_sdk_prefix(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", side_effect=Exception("API error")):
            result = await mod.mcp.call_tool("list_properties", {})
        self.assertTrue(result.isError)
        text = result.content[0].text
        self.assertEqual(text, "Error retrieving properties: API error")
        self.assertNotIn("Error executing tool", text)
        self.assertEqual(result.structuredContent["result"], text)

    async def test_empty_property_list_stays_a_success(self):
        mod = _load_module()
        service = _make_service()
        service.sites().list().execute.return_value = {}
        with patch("gsc_server.get_gsc_service", return_value=service):
            direct = await mod.list_properties()
            via_mcp = await mod.mcp.call_tool("list_properties", {})
        self.assertIsInstance(direct, str)
        self.assertIn("No Search Console properties", direct)
        self.assertFalse(getattr(via_mcp, "isError", False))


class TestCredentialFileTypes(unittest.TestCase):

    def _write(self, tmpdir, payload):
        path = os.path.join(tmpdir, "creds.json")
        with open(path, "w") as f:
            json.dump(payload, f)
        return path

    def test_service_account_key_uses_service_account_loader(self):
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write(tmpdir, {"type": "service_account"})
            with patch.object(mod.service_account.Credentials, "from_service_account_file", return_value="sa") as sa, \
                 patch.object(mod.google.auth, "load_credentials_from_file") as generic:
                self.assertEqual(mod._load_credentials_file(path), "sa")
            sa.assert_called_once_with(path, scopes=mod.SCOPES)
            generic.assert_not_called()

    def test_impersonated_adc_file_uses_generic_loader(self):
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write(tmpdir, {"type": "impersonated_service_account"})
            with patch.object(mod.google.auth, "load_credentials_from_file", return_value=("imp", None)) as generic:
                self.assertEqual(mod._load_credentials_file(path), "imp")
            generic.assert_called_once_with(path, scopes=mod.SCOPES)


# ---------------------------------------------------------------------------
# Generative AI scope
# ---------------------------------------------------------------------------

def _scoped_route(ai, overall):
    """Route queries by scope and by whether they have dimensions.

    ``ai`` / ``overall`` are dicts with "rows" (dimensioned query) and "total" (no dimensions).
    """
    def route(body):
        side = ai if body.get("scope") == "generativeAi" else overall
        if body.get("dimensions"):
            return {"rows": side["rows"][: body.get("rowLimit", 1000)]}
        return {"rows": [side["total"]]} if side.get("total") else {}
    return route


def _query_bodies(service):
    return [
        c.kwargs["body"] for c in service.searchanalytics().query.call_args_list
        if "body" in c.kwargs and not _is_freshness_query(c.kwargs["body"])
    ]


class TestGenerativeAiPerformance(unittest.IsolatedAsyncioTestCase):

    async def test_totals_carry_overall_and_shares(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [], "total": {"clicks": 158, "impressions": 10860, "ctr": 0.014548}},
            {"rows": [], "total": {"clicks": 462, "impressions": 130602, "ctr": 0.003537, "position": 10.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/")
        data = json.loads(result)
        totals = data["totals"]
        self.assertEqual(totals["clicks"], 158)
        self.assertEqual(totals["overall_clicks"], 462)
        self.assertEqual(totals["ai_click_share"], round(158 / 462, 4))
        self.assertEqual(totals["ai_impression_share"], round(10860 / 130602, 4))
        self.assertEqual(totals["ai_ctr_vs_overall"], round(0.014548 / 0.003537, 2))
        self.assertNotIn("position", totals)
        self.assertNotIn("rows", data)
        bodies = _query_bodies(service)
        self.assertEqual({b["scope"] for b in bodies}, {"generativeAi", "overall"})
        self.assertTrue(all(b["type"] == "web" for b in bodies))

    async def test_page_rows_join_overall_by_key(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {
                "rows": [
                    {"keys": ["https://example.com/a"], "clicks": 10, "impressions": 100, "ctr": 0.1},
                    {"keys": ["https://example.com/b"], "clicks": 5, "impressions": 400, "ctr": 0.0125},
                ],
                "total": {"clicks": 15, "impressions": 500, "ctr": 0.03},
            },
            {
                "rows": [
                    {"keys": ["https://example.com/b"], "clicks": 50, "impressions": 4000, "ctr": 0.0125, "position": 4},
                    {"keys": ["https://example.com/a"], "clicks": 20, "impressions": 1000, "ctr": 0.02, "position": 6},
                ],
                "total": {"clicks": 70, "impressions": 5000, "ctr": 0.014, "position": 5},
            },
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="page")
        data = json.loads(result)
        rows = {r["page"]: r for r in data["rows"]}
        self.assertEqual(rows["https://example.com/a"]["overall_clicks"], 20)
        self.assertEqual(rows["https://example.com/a"]["ai_click_share"], 0.5)
        self.assertEqual(rows["https://example.com/b"]["ai_click_share"], 0.1)
        self.assertEqual(data["coverage"]["total_clicks"], 15)
        overall_dim_body = next(
            b for b in _query_bodies(service) if b["scope"] == "overall" and b.get("dimensions")
        )
        self.assertEqual(overall_dim_body["rowLimit"], 25000)

    async def test_sort_by_ai_click_share(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {
                "rows": [
                    {"keys": ["/a"], "clicks": 10, "impressions": 100, "ctr": 0.1},
                    {"keys": ["/b"], "clicks": 5, "impressions": 50, "ctr": 0.1},
                ],
                "total": {"clicks": 15, "impressions": 150, "ctr": 0.1},
            },
            {
                "rows": [
                    {"keys": ["/a"], "clicks": 100, "impressions": 1000, "ctr": 0.1},
                    {"keys": ["/b"], "clicks": 6, "impressions": 60, "ctr": 0.1},
                ],
                "total": {"clicks": 106, "impressions": 1060, "ctr": 0.1},
            },
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="page", sort_by="ai_click_share"
            )
        self.assertEqual([r["page"] for r in json.loads(result)["rows"]], ["/b", "/a"])

    async def test_compare_to_overall_false_skips_overall_query(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [], "total": {"clicks": 3, "impressions": 30, "ctr": 0.1}},
            {"rows": [], "total": {"clicks": 99, "impressions": 999, "ctr": 0.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", compare_to_overall=False
            )
        data = json.loads(result)
        self.assertNotIn("overall_clicks", data["totals"])
        self.assertEqual({b["scope"] for b in _query_bodies(service)}, {"generativeAi"})

    async def test_rejects_query_dimension(self):
        mod = _load_module()
        service = _make_service()
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="query")
        self.assertTrue(result.isError)
        self.assertIn("cannot group by query", _text(result))
        service.searchanalytics().query.assert_not_called()

    async def test_rejects_query_filter(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_generative_ai_performance(
                "https://example.com/",
                filters='[{"dimension":"query","operator":"contains","expression":"x"}]',
            )
        self.assertTrue(result.isError)
        self.assertIn("cannot filter by query", _text(result))

    async def test_rejects_image_search_type(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_generative_ai_performance("https://example.com/", search_type="image")
        self.assertTrue(result.isError)
        self.assertIn("webMultimodal", _text(result))

    async def test_web_multimodal_maps_to_api_value(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [], "total": {"clicks": 0, "impressions": 52, "ctr": 0}},
            {"rows": [], "total": {"clicks": 1, "impressions": 900, "ctr": 0.001}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", search_type="WEBMULTIMODAL"
            )
        self.assertEqual(json.loads(result)["search_type"], "webMultimodal")
        self.assertTrue(all(b["type"] == "webMultimodal" for b in _query_bodies(service)))

    async def test_no_ai_impressions_is_plain_message(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [], "total": {"clicks": 0, "impressions": 0, "ctr": 0}},
            {"rows": [], "total": {"clicks": 5, "impressions": 50, "ctr": 0.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", search_type="discover")
        self.assertIsInstance(result, str)
        self.assertIn("No generative AI data", result)

    async def test_window_before_data_start_says_so(self):
        mod = _load_module()
        service = _routed_service(_scoped_route({"rows": [], "total": None}, {"rows": [], "total": None}))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", start_date="2026-04-01", end_date="2026-05-01"
            )
        self.assertIn("starts on 2026-05-18", result)

    async def test_date_trend_is_complete_and_totals_ignore_row_limit(self):
        # Review finding: totals were summed from rows cut by row_limit (312 vs 841 clicks live).
        mod = _load_module()
        days = [f"2026-11-{d:02d}" for d in range(1, 31)]
        service = _routed_service(_scoped_route(
            {
                "rows": [{"keys": [d], "clicks": 2, "impressions": 20, "ctr": 0.1} for d in reversed(days)],
                "total": {"clicks": 60, "impressions": 600, "ctr": 0.1},
            },
            {
                "rows": [{"keys": [d], "clicks": 8, "impressions": 80, "ctr": 0.1} for d in days],
                "total": {"clicks": 240, "impressions": 2400, "ctr": 0.1},
            },
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", start_date="2026-11-01", end_date="2026-11-30",
                dimensions="date", row_limit=5,
            )
        data = json.loads(result)
        self.assertEqual([r["date"] for r in data["rows"]], days)
        self.assertEqual(data["totals"]["clicks"], 60)
        self.assertEqual(data["totals"]["overall_clicks"], 240)
        self.assertEqual(data["totals"]["ai_click_share"], 0.25)
        self.assertFalse(data["rows_capped"])

    async def test_hour_grouping_uses_hourly_data_state(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {
                "rows": [
                    {"keys": ["2026-11-30T01:00:00-08:00"], "clicks": 0, "impressions": 21, "ctr": 0},
                    {"keys": ["2026-11-30T00:00:00-08:00"], "clicks": 1, "impressions": 27, "ctr": 0.037},
                ],
                "total": {"clicks": 1, "impressions": 48, "ctr": 0.0208},
            },
            {"rows": [], "total": {"clicks": 9, "impressions": 900, "ctr": 0.01}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="Hour")
        data = json.loads(result)
        self.assertEqual(data["dimensions"], ["hour"])
        self.assertEqual(data["rows"][0]["hour"], "2026-11-30T00:00:00-08:00")
        bodies = _query_bodies(service)
        self.assertTrue(all(b["dataState"] == "hourly_all" for b in bodies if b.get("dimensions")))
        self.assertTrue(all(b["dataState"] == "all" for b in bodies if not b.get("dimensions")))
        self.assertTrue(data["overall_by_row"])

    async def test_hour_must_be_alone(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="hour,page")
        self.assertTrue(result.isError)

    async def test_dimension_names_are_case_insensitive(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [{"keys": ["/a"], "clicks": 1, "impressions": 10, "ctr": 0.1}],
             "total": {"clicks": 1, "impressions": 10, "ctr": 0.1}},
            {"rows": [{"keys": ["/a"], "clicks": 2, "impressions": 20, "ctr": 0.1}],
             "total": {"clicks": 2, "impressions": 20, "ctr": 0.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="Page")
        self.assertEqual(json.loads(result)["rows"][0]["page"], "/a")

    async def test_rejects_branded_classification(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            grouped = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="brandedClassification"
            )
            filtered = await mod.get_generative_ai_performance(
                "https://example.com/",
                filters='[{"dimension":"brandedClassification","operator":"equals","expression":"BRANDED"}]',
            )
        self.assertIn("cannot group by brandedClassification", _text(grouped))
        self.assertIn("cannot filter by brandedClassification", _text(filtered))

    async def test_overall_key_missing_gives_null_overall(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [{"keys": ["/a"], "clicks": 1, "impressions": 10, "ctr": 0.1},
                      {"keys": ["/new"], "clicks": 1, "impressions": 5, "ctr": 0.2}],
             "total": {"clicks": 2, "impressions": 15, "ctr": 0.133}},
            {"rows": [{"keys": ["/a"], "clicks": 50, "impressions": 500, "ctr": 0.1}],
             "total": {"clicks": 50, "impressions": 500, "ctr": 0.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="page")
        rows = {r["page"]: r for r in json.loads(result)["rows"]}
        self.assertEqual(rows["/a"]["ai_click_share"], 0.02)
        self.assertIsNone(rows["/new"]["overall_clicks"])
        self.assertIsNone(rows["/new"]["ai_click_share"])


class TestGenerativeAiIncompleteOverall(unittest.IsolatedAsyncioTestCase):

    BLOG_FILTER = '[{"dimension":"page","operator":"contains","expression":"/blog/"}]'

    def _blog_by_country_service(self):
        # Live numbers: with a /blog/ page filter, the overall country rows carried 62 of 232
        # overall clicks (query-level data), while the AI rows carried all 96 AI clicks.
        return _routed_service(_scoped_route(
            {
                "rows": [
                    {"keys": ["usa"], "clicks": 23, "impressions": 1184, "ctr": 0.0194},
                    {"keys": ["gbr"], "clicks": 14, "impressions": 178, "ctr": 0.0787},
                ],
                "total": {"clicks": 96, "impressions": 4718, "ctr": 0.0203},
            },
            {
                "rows": [
                    {"keys": ["usa"], "clicks": 38, "impressions": 1287, "ctr": 0.0295},
                    {"keys": ["gbr"], "clicks": 4, "impressions": 43, "ctr": 0.093},
                ],
                "total": {"clicks": 232, "impressions": 22875, "ctr": 0.0101},
            },
        ))

    async def test_page_combined_with_country_drops_every_row_comparison(self):
        mod = _load_module()
        service = self._blog_by_country_service()
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="country", filters=self.BLOG_FILTER
            )
        data = json.loads(result)
        self.assertFalse(data["overall_by_row"])
        for row in data["rows"]:  # usa included: 23/38 looked plausible but was wrong too
            self.assertNotIn("overall_clicks", row)
            self.assertNotIn("ai_click_share", row)
        self.assertTrue(any("query-level data" in n for n in data["notes"]))
        self.assertEqual(data["totals"]["ai_click_share"], round(96 / 232, 4))
        overall_dimensioned = [
            b for b in _query_bodies(service) if b["scope"] == "overall" and b.get("dimensions")
        ]
        self.assertEqual(overall_dimensioned, [])

    async def test_country_filter_with_page_grouping_is_also_split(self):
        mod = _load_module()
        service = self._blog_by_country_service()
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="page",
                filters='[{"dimension":"country","operator":"equals","expression":"usa"}]',
            )
        self.assertFalse(json.loads(result)["overall_by_row"])

    async def test_sort_by_ai_click_share_on_split_slice_is_an_error(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="page,device", sort_by="ai_click_share"
            )
        self.assertTrue(result.isError)
        self.assertIn("isn't available", _text(result))

    async def test_low_overall_coverage_drops_row_comparison(self):
        # Backstop for slices the page rule doesn't name.
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [{"keys": ["usa"], "clicks": 5, "impressions": 50, "ctr": 0.1}],
             "total": {"clicks": 5, "impressions": 50, "ctr": 0.1}},
            {"rows": [{"keys": ["usa"], "clicks": 10, "impressions": 100, "ctr": 0.1}],
             "total": {"clicks": 100, "impressions": 1000, "ctr": 0.1}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="country")
        data = json.loads(result)
        self.assertFalse(data["overall_by_row"])
        self.assertEqual(data["overall_rows_coverage"], 0.1)
        self.assertNotIn("overall_clicks", data["rows"][0])

    async def test_coverage_uses_impressions_when_overall_has_no_clicks(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [{"keys": ["/a"], "clicks": 0, "impressions": 52, "ctr": 0}],
             "total": {"clicks": 0, "impressions": 52, "ctr": 0}},
            {"rows": [{"keys": ["/a"], "clicks": 0, "impressions": 100, "ctr": 0}],
             "total": {"clicks": 0, "impressions": 400, "ctr": 0}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance(
                "https://example.com/", dimensions="page", search_type="webMultimodal"
            )
        data = json.loads(result)
        self.assertEqual(data["overall_rows_coverage"], 0.25)
        self.assertFalse(data["overall_by_row"])

    async def test_ai_above_overall_row_is_flagged(self):
        mod = _load_module()
        service = _routed_service(_scoped_route(
            {"rows": [{"keys": ["/a"], "clicks": 9, "impressions": 90, "ctr": 0.1},
                      {"keys": ["/b"], "clicks": 1, "impressions": 10, "ctr": 0.1}],
             "total": {"clicks": 10, "impressions": 100, "ctr": 0.1}},
            {"rows": [{"keys": ["/a"], "clicks": 5, "impressions": 900, "ctr": 0.0056},
                      {"keys": ["/b"], "clicks": 95, "impressions": 9100, "ctr": 0.0104}],
             "total": {"clicks": 100, "impressions": 10000, "ctr": 0.01}},
        ))
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_generative_ai_performance("https://example.com/", dimensions="page")
        rows = {r["page"]: r for r in json.loads(result)["rows"]}
        self.assertTrue(rows["/a"]["overall_incomplete"])
        self.assertIsNone(rows["/a"]["ai_click_share"])
        self.assertNotIn("overall_incomplete", rows["/b"])


class TestScopeOnExistingTools(unittest.IsolatedAsyncioTestCase):

    async def test_advanced_generative_ai_sends_scope_and_drops_position(self):
        mod = _load_module()
        service = _analytics_service(
            rows=[{"keys": ["https://example.com/a"], "clicks": 3, "impressions": 40, "ctr": 0.075}],
            total={"clicks": 3, "impressions": 40, "ctr": 0.075},
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", dimensions="page", scope="generativeAi"
            )
        data = json.loads(result)
        self.assertEqual(data["scope"], "generativeAi")
        self.assertNotIn("position", data["rows"][0])
        self.assertIn("notes", data)
        self.assertTrue(all(b.get("scope") == "generativeAi" for b in _query_bodies(service)))

    async def test_advanced_default_scope_is_unchanged(self):
        mod = _load_module()
        service = _analytics_service(
            rows=[{"keys": ["seo"], "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 3.0}],
            total={"clicks": 1, "impressions": 10, "ctr": 0.1, "position": 3.0},
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics("https://example.com/")
        data = json.loads(result)
        self.assertEqual(data["rows"][0]["position"], 3.0)
        self.assertTrue(all("scope" not in b for b in _query_bodies(service)))

    async def test_advanced_generative_ai_rejects_query_dimension(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", dimensions="query", scope="generativeAi"
            )
        self.assertTrue(result.isError)
        self.assertIn("cannot group by query", _text(result))

    async def test_advanced_generative_ai_rejects_position_sort(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_advanced_search_analytics(
                "https://example.com/", dimensions="page", scope="generativeAi", sort_by="position"
            )
        self.assertTrue(result.isError)
        self.assertIn("no position", _text(result))

    async def test_advanced_generative_ai_defaults_to_page(self):
        mod = _load_module()
        service = _analytics_service(
            rows=[{"keys": ["https://example.com/a"], "clicks": 3, "impressions": 40, "ctr": 0.075}],
            total={"clicks": 3, "impressions": 40, "ctr": 0.075},
        )
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.get_advanced_search_analytics("https://example.com/", scope="generativeAi")
        self.assertEqual(json.loads(result)["dimensions"], ["page"])

    async def test_scope_aliases_resolve(self):
        mod = _load_module()
        for alias in ("GENERATIVE_AI", "generative-ai", "GenerativeAI"):
            with self.subTest(alias=alias):
                self.assertEqual(mod._resolve_scope(alias), ("generativeAi", None))
        self.assertEqual(mod._resolve_scope(None), ("overall", None))

    async def test_compare_before_ai_data_start_mentions_it(self):
        mod = _load_module()
        service = _routed_service(lambda body: {})
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/", "2026-04-01", "2026-04-30", "2026-03-01", "2026-03-31",
                scope="generativeAi",
            )
        self.assertIn("starts on 2026-05-18", result)

    async def test_invalid_scope_is_an_error(self):
        mod = _load_module()
        with patch("gsc_server.get_gsc_service", return_value=_make_service()):
            result = await mod.get_advanced_search_analytics("https://example.com/", scope="ai-only")
        self.assertTrue(result.isError)
        self.assertIn("Invalid scope", _text(result))

    async def test_compare_generative_ai_defaults_to_page(self):
        mod = _load_module()
        service = _routed_service(lambda body: {
            "rows": [{"keys": ["https://example.com/a"], "clicks": 4, "impressions": 40, "ctr": 0.1}]
        })
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/", "2026-11-01", "2026-11-30", "2026-10-01", "2026-10-31",
                scope="generativeAi",
            )
        data = json.loads(result)
        self.assertEqual(data["scope"], "generativeAi")
        self.assertEqual(data["dimensions"], ["page"])
        self.assertIsNone(data["comparison"][0]["p1_position"])
        bodies = _query_bodies(service)
        self.assertTrue(all(b["scope"] == "generativeAi" and b["dimensions"] == ["page"] for b in bodies))

    async def test_compare_default_still_groups_by_query(self):
        mod = _load_module()
        service = _routed_service(lambda body: {
            "rows": [{"keys": ["seo"], "clicks": 4, "impressions": 40, "ctr": 0.1, "position": 2.0}]
        })
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/", "2026-11-01", "2026-11-30", "2026-10-01", "2026-10-31",
            )
        data = json.loads(result)
        self.assertEqual(data["dimensions"], ["query"])
        self.assertTrue(all("scope" not in b for b in _query_bodies(service)))

    async def test_compare_warns_when_period_predates_ai_data(self):
        mod = _load_module()
        service = _routed_service(lambda body: {
            "rows": [{"keys": ["/a"], "clicks": 4, "impressions": 40, "ctr": 0.1}]
        })
        with patch("gsc_server.get_gsc_service", return_value=service):
            result = await mod.compare_search_periods(
                "https://example.com/", "2026-06-01", "2026-06-30", "2026-04-01", "2026-04-30",
                scope="generativeAi",
            )
        self.assertTrue(any("2026-05-18" in w for w in json.loads(result)["warnings"]))


if __name__ == "__main__":
    unittest.main()
