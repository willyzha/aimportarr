import unittest
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

try:
    import pydantic
except ImportError:
    import types
    pyd = types.ModuleType("pydantic")
    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)
        def dict(self, *args, **kwargs):
            return self.__dict__
        def model_dump(self, *args, **kwargs):
            return self.__dict__
    def Field(*args, **kwargs):
        if "default_factory" in kwargs:
            return kwargs["default_factory"]()
        if "default" in kwargs:
            return kwargs["default"]
        return args[0] if args else None
    pyd.BaseModel = BaseModel
    pyd.Field = Field
    sys.modules["pydantic"] = pyd

try:
    import httpx
except ImportError:
    class MockHTTPStatusError(Exception):
        def __init__(self, message="", response=None):
            super().__init__(message)
            self.response = response

    class MockRequestError(Exception):
        pass

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, json=None, **kwargs):
            pass
        async def get(self, url, **kwargs):
            pass

    mock_httpx = MagicMock()
    mock_httpx.HTTPStatusError = MockHTTPStatusError
    mock_httpx.RequestError = MockRequestError
    mock_httpx.AsyncClient = MockAsyncClient
    sys.modules["httpx"] = mock_httpx

class ContainerSmokeTests(unittest.TestCase):
    """
    Smoke tests designed to run inside the Docker container (or local test environment)
    to verify all modules, models, configuration parsing, and binaries work without errors.
    """

    def test_imports(self):
        """Verify all application modules import without NameError, SyntaxError, or ImportError."""
        try:
            from src.config import (
                load_config,
                save_config,
                config_to_dict,
                update_config_from_dict,
                AppConfig,
                PathMapping,
                GeneralConfig,
                AIConfig,
                ExtractionConfig,
                WebConfig,
                DatabaseConfig,
            )
            from src.database import DatabaseManager
            from src.extractor import inspect_archive, extract_archive, find_archive_file, resolve_local_path
            from src.classifier import classify_issue, ErrorCategory
            from src.sonarr import SonarrClient
            from src.radarr import RadarrClient
            from src.main import main
            from src.metrics import MetricsTracker, metrics
            from src.web import WebServerRunner, DASHBOARD_HTML
            from src.ai.base import (
                BaseAIProvider,
                Stage1TriageResult,
                ApprovedFileItem,
                Stage2DecisionResult,
            )
            from src.ai.gemini import GeminiProvider
            from src.ai.ollama import OllamaProvider
            from src.ai.fallback import FallbackProvider
        except Exception as e:
            self.fail(f"Module import failed: {e}")

    def test_example_config_loading(self):
        """Verify that config.example.yml parses and passes all Pydantic validations."""
        from src.config import load_config
        example_path = Path("config.example.yml")
        if not example_path.exists():
            example_path = Path("/app/config.example.yml")

        if example_path.exists():
            config = load_config(str(example_path))
            self.assertIsNotNone(config)
            self.assertFalse(config.general.dry_run)
            self.assertFalse(config.general.reject_on_low_confidence)
            self.assertTrue(config.extraction.enabled)
            self.assertTrue(config.web.enabled)
            self.assertEqual(config.web.port, 9890)
            self.assertEqual(config.database.retention_days, 30)
            self.assertEqual(config.database.path, "/config/aimportarr.db")

    def test_pydantic_model_definitions(self):
        """Verify all Pydantic models instantiate properly with default factories."""
        from src.config import AppConfig, PathMapping, WebConfig, DatabaseConfig
        config = AppConfig()
        self.assertIsNotNone(config.general)
        self.assertIsNotNone(config.ai)
        self.assertIsNotNone(config.sonarr)
        self.assertIsNotNone(config.radarr)
        self.assertIsNotNone(config.extraction)
        self.assertIsNotNone(config.web)
        self.assertIsNotNone(config.database)
        self.assertFalse(config.general.dry_run)
        self.assertFalse(config.general.reject_on_low_confidence)
        self.assertEqual(config.web.port, 9890)
        self.assertTrue(config.web.enabled)
        self.assertEqual(config.database.retention_days, 30)
        self.assertEqual(config.database.path, "/config/aimportarr.db")
        self.assertIsInstance(config.path_mappings, list)

        mapping = PathMapping(**{"from": "/remote/path", "to": "/local/path"})
        self.assertEqual(mapping.from_path, "/remote/path")
        self.assertEqual(mapping.to_path, "/local/path")

    def test_7z_binary_present(self):
        """Verify 7z or 7za is available and responds to --help."""
        seven_z = shutil.which("7z") or shutil.which("7za")
        self.assertIsNotNone(seven_z, "7z or 7za utility must be installed in container PATH")
        proc = subprocess.run([seven_z, "--help"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("7-Zip", proc.stdout)

    def test_archive_inspection_logic(self):
        """Create a temporary mock archive and verify that inspect_archive parses it accurately."""
        import asyncio
        from src.extractor import inspect_archive

        seven_z = shutil.which("7z") or shutil.which("7za")
        if not seven_z:
            self.skipTest("7z not installed")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            fake_exe = p / "vlc-win64_crypted.exe"
            fake_exe.write_text("dummy binary content")
            readme = p / "readme.txt"
            readme.write_text("instructions")
            arch = p / "test.7z"

            subprocess.run([seven_z, "a", str(arch), str(fake_exe), str(readme)], capture_output=True, check=True)

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(inspect_archive(arch))
            loop.close()

            self.assertIsNotNone(result)
            self.assertTrue(result.has_suspicious_files)
            self.assertFalse(result.has_video_files)
            self.assertEqual(len(result.suspicious_files), 1)
            self.assertIn("vlc-win64_crypted.exe", result.suspicious_files[0].path)

    def test_path_mappings_and_autodiscovery(self):
        """Verify resolve_local_path handles path_mappings and returns original path if not found."""
        from src.extractor import resolve_local_path

        with tempfile.TemporaryDirectory() as td:
            local_target = Path(td) / "local_downloads"
            local_target.mkdir()
            sample_file = local_target / "release.mkv"
            sample_file.touch()

            # Test path mapping translation
            mappings = [{"from": "/remote/downloads", "to": str(local_target)}]
            resolved = resolve_local_path(f"/remote/downloads/release.mkv", mappings)
            self.assertEqual(resolved, sample_file)

            # Test non-existent path fallback
            non_existent = resolve_local_path("/non/existent/path/nowhere.mkv")
            self.assertEqual(non_existent, Path("/non/existent/path/nowhere.mkv"))

    def test_metrics_tracker(self):
        """Verify MetricsTracker correctly aggregates counters, breakdowns, and bounded histories."""
        from src.metrics import MetricsTracker
        tracker = MetricsTracker(max_history=5)

        # Scans & archive extractions
        tracker.record_scan()
        tracker.record_scan()
        tracker.record_archive_extracted()

        # Processed items
        tracker.record_processed_item(
            app="Sonarr",
            title="Show.S01E01",
            category="id_match",
            status="imported",
            confidence=0.98,
            model="gemini-flash",
            reasoning="Matched official title",
            details="Imported 1 file"
        )
        tracker.record_processed_item(
            app="Radarr",
            title="Movie.2024",
            category="fake_or_malware",
            status="rejected",
            confidence=0.99,
            model="gemini-flash",
            reasoning="Executable disguised as movie",
            details="Deleted and blocklisted"
        )

        # AI token usage
        tracker.record_token_usage(
            operation="evaluate_import_decision",
            model="gemini-flash",
            prompt_tokens=450,
            thinking_tokens=300,
            completion_tokens=50,
            total_tokens=800,
            duration_ms=320,
            item_title="Show.S01E01",
            success=True,
            prompt_text="Evaluate Show.S01E01",
            response_text='{"decision": "IMPORT"}',
        )

        summary = tracker.get_summary()
        self.assertEqual(summary["total_scans"], 2)
        self.assertEqual(summary["total_archives_extracted"], 1)
        self.assertEqual(summary["total_items_processed"], 2)
        self.assertEqual(summary["total_imported"], 1)
        self.assertEqual(summary["total_rejected"], 1)
        self.assertEqual(summary["total_ai_calls"], 1)
        self.assertEqual(summary["total_prompt_tokens"], 450)
        self.assertEqual(summary["total_thinking_tokens"], 300)
        self.assertEqual(summary["total_completion_tokens"], 50)
        self.assertEqual(summary["total_tokens"], 800)
        self.assertIn("gemini-flash", summary["tokens_by_model"])
        self.assertEqual(summary["tokens_by_model"]["gemini-flash"]["thinking_tokens"], 300)

        history = tracker.get_processed_history()
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["title"], "Movie.2024") # Newest first

        tokens = tracker.get_token_history()
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["total_tokens"], 800)
        self.assertEqual(tokens[0]["thinking_tokens"], 300)
        self.assertEqual(tokens[0]["prompt_text"], "Evaluate Show.S01E01")
        self.assertEqual(tokens[0]["response_text"], '{"decision": "IMPORT"}')

    def test_web_server_endpoints(self):
        """Verify WebServerRunner serves dashboard HTML, metrics API, history API, and health API."""
        import time
        import urllib.request
        import json
        from src.metrics import MetricsTracker
        from src.web import WebServerRunner

        test_tracker = MetricsTracker()
        test_tracker.record_scan()
        test_tracker.record_processed_item(
            app="Sonarr",
            title="Test.Release.S01E01",
            category="id_match",
            status="imported",
            confidence=0.95
        )

        # Choose a high test port to avoid conflict
        with tempfile.TemporaryDirectory() as td:
            test_cfg_path = str(Path(td) / "test_config.yml")
            port = 18992
            triggered_sources = []
            server = WebServerRunner(
                host="127.0.0.1",
                port=port,
                metrics_instance=test_tracker,
                on_trigger_scan=lambda src: triggered_sources.append(src),
                config_path=test_cfg_path,
            )
            server.start()

            try:
                time.sleep(0.1) # Wait for server to bind

                # 1. Dashboard UI
                req = urllib.request.Request(f"http://127.0.0.1:{port}/")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                    html = resp.read().decode("utf-8")
                    self.assertIn("AImportarr", html)
                    self.assertIn("Processed History", html)
                    self.assertIn("Token Usage History", html)
                    self.assertIn("Settings", html)
                    # Theme switching & preferences verification
                    self.assertIn('data-theme', html)
                    self.assertIn('theme-toggle-btn', html)
                    self.assertIn('#theme-toggle-btn', html)
                    self.assertIn('#theme-toggle-icon', html)
                    self.assertIn('#theme-toggle-label', html)
                    self.assertIn('cfg-theme-select', html)
                    self.assertIn('cycleTheme()', html)
                    self.assertIn('setTheme(', html)
                    self.assertIn('prefers-color-scheme: light', html)
                    self.assertIn('html[data-theme="light"]', html)

                # 2. REST API: Summary / Metrics
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/metrics")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["total_scans"], 1)
                    self.assertEqual(data["total_imported"], 1)

                # 3. REST API: Processed History
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/history")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    items = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["title"], "Test.Release.S01E01")

                # 4. REST API: Health
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                # 5. REST API: GET & POST /api/config
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/config")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    cfg_data = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("general", cfg_data)
                    self.assertIn("reject_on_low_confidence", cfg_data["general"])

                cfg_update = {
                    "general": {
                        "dry_run": True,
                        "reject_on_low_confidence": True,
                        "min_confidence": 0.9,
                    }
                }
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps(cfg_update).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res_cfg = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res_cfg["status"], "ok")
                    self.assertTrue(res_cfg["config"]["general"]["dry_run"])
                    self.assertTrue(res_cfg["config"]["general"]["reject_on_low_confidence"])
                    self.assertEqual(res_cfg["config"]["general"]["min_confidence"], 0.9)

                # 6. REST API: POST /api/retry for single retryable item (skipped/failed/dry_run)
                test_tracker.record_processed_item(
                    app="Radarr",
                    title="Skipped.Movie.2024",
                    category="low_confidence",
                    status="skipped",
                    details="Left in queue"
                )
                hist = test_tracker.get_processed_history()
                skipped_id = hist[0]["id"]

                post_data = json.dumps({"id": skipped_id}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retry",
                    data=post_data,
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res["status"], "ok")
                    self.assertTrue(res["success"])

                # Verify that a rejected (deleted) item CANNOT be retried
                test_tracker.record_processed_item(
                    app="Radarr",
                    title="Deleted.Malware.2024",
                    category="malware_or_corrupt",
                    status="rejected",
                    details="Deleted from client & blocklisted"
                )
                rejected_id = test_tracker.get_processed_history()[0]["id"]
                self.assertFalse(test_tracker.mark_item_for_retry(rejected_id))

                # Verify that an imported item CANNOT be retried via REST API
                test_tracker.record_processed_item(
                    app="Sonarr",
                    title="Imported.Show.S01E01",
                    category="id_match",
                    status="imported",
                    details="Imported cleanly"
                )
                imported_id = test_tracker.get_processed_history()[0]["id"]
                req_imp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retry",
                    data=json.dumps({"id": imported_id}).encode("utf-8"),
                    headers={"Content-Type": "application/json"}
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_imp, timeout=3.0)
                self.assertEqual(ctx.exception.code, 400)

                # 7. REST API: POST /api/retry cancel and all items
                req_cancel = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retry",
                    data=json.dumps({"id": skipped_id, "cancel": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req_cancel, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res_cancel = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res_cancel["status"], "ok")
                    self.assertTrue(res_cancel["success"])

                post_data = json.dumps({"all": True}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retry",
                    data=post_data,
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res["status"], "ok")
                    self.assertIn("count", res)

                # 7b. REST API: POST /api/scan, POST /api/backfill, and POST /api/webhook
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/scan", method="POST")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res["status"], "ok")

                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/backfill", method="POST")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res["status"], "ok")

                wh_test = json.dumps({"eventType": "Test"}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/webhook",
                    data=wh_test,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)

                wh_live = json.dumps({"eventType": "ManualInteractionRequired"}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/webhook/sonarr",
                    data=wh_live,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)

                self.assertIn(f"retry:{skipped_id}", triggered_sources)
                self.assertIn("manual", triggered_sources)
                self.assertIn("backfill", triggered_sources)
                self.assertIn("webhook:ManualInteractionRequired", triggered_sources)

                # 8. Official Logo Asset
                req = urllib.request.Request(f"http://127.0.0.1:{port}/assets/logo.png")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type", ""), "image/png")

            finally:
                server.stop()

    def test_database_persistence_and_retention(self):
        """Verify DatabaseManager persistent storage, key indexing, retry toggles, and retention purge."""
        from datetime import datetime, timedelta, timezone
        from src.database import DatabaseManager

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "test.db"
            db = DatabaseManager(db_path=str(db_file), retention_days=30)

            # Initially not attempted
            item_keys = ["dl:abc123", "path:/data/downloads/Test.Show.S01E01", "item:12:Test.Show"]
            self.assertFalse(db.is_item_attempted(item_keys))

            # Record item as skipped (still in queue, eligible for retry)
            item_id = db.record_processed_item(
                app="Sonarr",
                title="Test.Show.S01E01",
                category="low_confidence",
                status="skipped",
                confidence=0.45,
                model="gemini-flash",
                reasoning="Low confidence",
                details="Left in queue",
                item_keys=item_keys
            )
            self.assertGreater(item_id, 0)

            # Now is_item_attempted should be True (retry not requested)
            self.assertTrue(db.is_item_attempted(item_keys))
            self.assertTrue(db.is_item_attempted(["dl:abc123"]))
            self.assertTrue(db.is_item_attempted_within_days(["dl:abc123"], days=7))

            # Mark for retry
            ok = db.mark_item_for_retry(item_id)
            self.assertTrue(ok)

            # Cancel retry
            cancel_ok = db.cancel_item_retry(item_id)
            self.assertTrue(cancel_ok)
            self.assertTrue(db.is_item_attempted(item_keys))

            # Mark again
            ok = db.mark_item_for_retry(item_id)
            self.assertTrue(ok)

            # Now is_item_attempted should be False (allows re-scan!)
            self.assertFalse(db.is_item_attempted(item_keys))
            self.assertFalse(db.is_item_attempted_within_days(["dl:abc123"], days=7))

            # Record again (simulating re-evaluation success)
            new_id = db.record_processed_item(
                app="Sonarr",
                title="Test.Show.S01E01",
                category="id_match",
                status="imported",
                confidence=0.99,
                model="gemini-flash",
                reasoning="Confirmed match",
                details="Imported 1 file",
                item_keys=item_keys
            )
            # Re-recording clears retry_requested, so it is once again marked as attempted
            self.assertTrue(db.is_item_attempted(item_keys))
            # Imported item cannot be marked for retry
            self.assertFalse(db.mark_item_for_retry(new_id))

            # Test mark_all_rejected_for_retry only marks retryable (skipped/failed/dry_run) items, not rejected/dismissed
            del_id = db.record_processed_item(
                app="Radarr",
                title="Movie.Deleted.1",
                category="malware_or_corrupt",
                status="rejected",
                item_keys=["dl:del1"]
            )
            dis_id = db.record_processed_item(
                app="Radarr",
                title="Movie.Dismissed.1",
                category="quality_downgrade",
                status="dismissed",
                item_keys=["dl:dis1"]
            )
            skip_id1 = db.record_processed_item(
                app="Radarr",
                title="Movie.Skipped.1",
                category="low_confidence",
                status="skipped",
                item_keys=["dl:skip1"]
            )
            fail_id2 = db.record_processed_item(
                app="Radarr",
                title="Movie.Failed.2",
                category="id_match",
                status="failed",
                item_keys=["dl:fail2"]
            )
            self.assertFalse(db.mark_item_for_retry(del_id))
            self.assertFalse(db.mark_item_for_retry(dis_id))

            count = db.mark_all_rejected_for_retry()
            self.assertEqual(count, 2) # skip_id1 + fail_id2
            self.assertTrue(db.is_item_attempted(["dl:del1"]))
            self.assertTrue(db.is_item_attempted(["dl:dis1"]))
            self.assertFalse(db.is_item_attempted(["dl:skip1"]))
            self.assertFalse(db.is_item_attempted(["dl:fail2"]))

            # Test token recording
            tok_id = db.record_token_usage(
                operation="test_op",
                model="gemini-flash",
                prompt_tokens=100,
                thinking_tokens=50,
                completion_tokens=20,
                total_tokens=170,
                duration_ms=150,
                item_title="Movie.Rejected.1",
                success=True,
                prompt_text="Test prompt",
                response_text="Test response",
            )
            self.assertGreater(tok_id, 0)

            stats = db.get_summary_stats()
            self.assertGreaterEqual(stats["total_items_processed"], 3)
            self.assertEqual(stats["total_tokens"], 170)
            self.assertEqual(stats["total_thinking_tokens"], 50)
            self.assertEqual(stats["tokens_by_model"]["gemini-flash"]["thinking_tokens"], 50)

            history = db.get_token_history(limit=5)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["thinking_tokens"], 50)
            self.assertEqual(history[0]["prompt_text"], "Test prompt")
            self.assertEqual(history[0]["response_text"], "Test response")

            # Test retention purge (insert old records directly with timestamp 40 days ago)
            old_time = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
            conn = db._get_connection()
            with conn:
                conn.execute(
                    "INSERT INTO processed_items (app, title, category, status, timestamp) VALUES (?, ?, ?, ?, ?)",
                    ("Sonarr", "Ancient.Item", "other", "rejected", old_time)
                )
                conn.execute(
                    "INSERT INTO token_usage (timestamp, operation, model, total_tokens) VALUES (?, ?, ?, ?)",
                    (old_time, "old_call", "gemini-flash", 50)
                )

            purged = db.purge_old_records(retention_days=30)
            self.assertGreaterEqual(purged, 2)

            db.close()

    def test_web_ui_and_metrics_render_version(self):
        """Verify Web UI renders version tag and metrics.get_summary() includes version."""
        from src import __version__
        from src.web import RENDERED_DASHBOARD_HTML
        from src.metrics import metrics

        self.assertIn(f"v{__version__}", RENDERED_DASHBOARD_HTML)
        self.assertIn('class="version-tag"', RENDERED_DASHBOARD_HTML)
        summary = metrics.get_summary()
        self.assertEqual(summary.get("version"), __version__)

    def test_task_status_tracking_and_web_ui(self):
        """Verify background task status tracking in metrics and its rendering in Web UI."""
        from src.metrics import metrics
        from src.web import RENDERED_DASHBOARD_HTML

        # Initial tasks in summary
        summary = metrics.get_summary()
        self.assertIn("tasks", summary)
        self.assertIn("season_pack_backfill", summary["tasks"])
        self.assertIn("missing_episode_retry", summary["tasks"])

        # Update task status
        metrics.update_task_status(
            "season_pack_backfill",
            state="running",
            progress="Searching season packs for 'Survivor - Season 47' (1/5)...",
            last_run="2026-10-23T16:00:00Z",
        )
        updated = metrics.get_summary()["tasks"]["season_pack_backfill"]
        self.assertEqual(updated["state"], "running")
        self.assertEqual(updated["current_progress"], "Searching season packs for 'Survivor - Season 47' (1/5)...")
        self.assertEqual(updated["last_run"], "2026-10-23T16:00:00Z")

        # Complete task
        metrics.update_task_status(
            "season_pack_backfill",
            state="idle",
            items_grabbed=1,
            duration_sec=3.456,
            next_run="2026-10-23T22:00:00Z",
        )
        done = metrics.get_summary()["tasks"]["season_pack_backfill"]
        self.assertEqual(done["state"], "idle")
        self.assertIsNone(done["current_progress"])
        self.assertEqual(done["items_grabbed_last_run"], 1)
        self.assertEqual(done["last_duration_sec"], 3.46)
        self.assertEqual(done["next_run"], "2026-10-23T22:00:00Z")

        # Web UI contains automation tasks markup and filter pills
        self.assertIn('id="task-backfill-card"', RENDERED_DASHBOARD_HTML)
        self.assertIn('id="task-episode-retry-card"', RENDERED_DASHBOARD_HTML)
        self.assertIn('id="btn-trigger-backfill"', RENDERED_DASHBOARD_HTML)
        self.assertIn('id="btn-trigger-episode-retry"', RENDERED_DASHBOARD_HTML)
        self.assertIn('data-filter="skipped"', RENDERED_DASHBOARD_HTML)
        self.assertIn('data-filter="failed"', RENDERED_DASHBOARD_HTML)

    def test_ai_debug_trace_error_details_and_nonzero_tokens(self):
        """Verify errors record error_code, detailed response_text, and non-zero estimated prompt tokens."""
        import json
        import tempfile
        from src.database import DatabaseManager
        from src.metrics import MetricsTracker
        from src.ai.gemini import extract_gemini_error_details
        from src.ai.ollama import extract_ollama_error_details
        from src.web import RENDERED_DASHBOARD_HTML

        class MockResponse:
            def __init__(self, status_code, json_data, text=""):
                self.status_code = status_code
                self._json = json_data
                self.text = text or json.dumps(json_data)

            def json(self):
                return self._json

        class MockHttpError(Exception):
            def __init__(self, message, response):
                super().__init__(message)
                self.response = response

        # 1. Test error detail extraction
        # Mock Gemini 429 quota error
        resp_429 = MockResponse(
            429,
            json_data={"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED"}},
        )
        err_429 = MockHttpError("Client error '429 Too Many Requests'", response=resp_429)
        code, desc = extract_gemini_error_details(err_429)
        self.assertIn("429", code)
        self.assertIn("RESOURCE_EXHAUSTED", code)
        self.assertIn("Resource has been exhausted", desc)

        # Mock Ollama 500 context length error
        resp_500 = MockResponse(500, json_data={"error": "context length exceeded"})
        err_ol = MockHttpError("Client error '500 Internal Server Error'", response=resp_500)
        code_ol, desc_ol = extract_ollama_error_details(err_ol)
        self.assertEqual(code_ol, "HTTP 500")
        self.assertIn("context length exceeded", desc_ol)

        # Mock Ollama timeout with dynamic timeout value
        class MockTimeoutException(Exception):
            pass
        code_to, desc_to = extract_ollama_error_details(MockTimeoutException("read timeout"), timeout_seconds=90.0)
        self.assertEqual(code_to, "TIMEOUT")
        self.assertIn("after 90s", desc_to)

        # 2. Test token recording with prompt_tokens=0 on error -> estimates non-zero input tokens
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test_tokens.db"
            db = DatabaseManager(db_path=db_path, retention_days=7)
            metrics_tracker = MetricsTracker(db_manager=db)

            sample_prompt = "You are an expert TV parser. Match the following 20 releases to Series X."
            metrics_tracker.record_token_usage(
                operation="evaluate_backfill_episodes_bulk",
                model="gemini-2.5-flash",
                prompt_tokens=0,  # simulate API failure returning 0 tokens
                completion_tokens=0,
                total_tokens=0,
                duration_ms=120,
                item_title="Series X S01 Bulk",
                success=False,
                error_code="HTTP 429 (RESOURCE_EXHAUSTED)",
                prompt_text=sample_prompt,
                response_text=desc,
            )

            # In-memory record
            tok_record = metrics_tracker.token_history[0]
            self.assertGreater(tok_record["prompt_tokens"], 0)
            self.assertEqual(tok_record["error_code"], "HTTP 429 (RESOURCE_EXHAUSTED)")
            self.assertFalse(tok_record["success"])
            self.assertIn("RESOURCE_EXHAUSTED", tok_record["response_text"])

            # SQLite persisted record
            db_history = db.get_token_history(limit=5)
            self.assertEqual(len(db_history), 1)
            self.assertGreater(db_history[0]["prompt_tokens"], 0)
            self.assertEqual(db_history[0]["error_code"], "HTTP 429 (RESOURCE_EXHAUSTED)")
            self.assertEqual(db_history[0]["success"], 0)

            db.close()

        # 3. Web UI markup verification
        self.assertIn("debug-error-banner", RENDERED_DASHBOARD_HTML)
        self.assertIn("debug-error-code", RENDERED_DASHBOARD_HTML)
        self.assertIn("debug-error-reason", RENDERED_DASHBOARD_HTML)

    def test_history_and_token_pagination(self):
        """Test database and REST API pagination, filtering, and search for processed and token history."""
        from src.database import DatabaseManager
        from src.metrics import MetricsTracker
        from src.web import RENDERED_DASHBOARD_HTML
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test_pagination.db"
            db = DatabaseManager(db_path=db_path, retention_days=7)
            metrics_tracker = MetricsTracker(db_manager=db)

            # Insert 12 processed items
            for i in range(1, 13):
                status = "imported" if i % 2 == 0 else "rejected"
                category = "season_backfill" if i == 12 else "test_cat"
                db.record_processed_item(
                    app="Sonarr",
                    title=f"Show.Title.S01E{i:02d}",
                    category=category,
                    status=status,
                    confidence=0.95,
                    model="test-model",
                    reasoning=f"Reasoning for episode {i}",
                    details="",
                    item_keys=[f"key_{i}"],
                )

            # Insert 7 token items
            for i in range(1, 8):
                db.record_token_usage(
                    operation="evaluate_media",
                    model="qwen2.5:7b",
                    prompt_tokens=100 * i,
                    completion_tokens=20 * i,
                    total_tokens=120 * i,
                    duration_ms=50 * i,
                    item_title=f"Show.Title.S01E{i:02d}",
                    success=True,
                    prompt_text=f"Prompt {i}",
                    response_text=f"Response {i}",
                )

            # 1. Test database pagination for processed items
            page1 = db.get_processed_history(limit=5, page=1)
            self.assertEqual(len(page1["items"]), 5)
            self.assertEqual(page1["total"], 12)
            self.assertEqual(page1["page"], 1)
            self.assertEqual(page1["limit"], 5)
            self.assertEqual(page1["total_pages"], 3)

            page2 = db.get_processed_history(limit=5, page=2)
            self.assertEqual(len(page2["items"]), 5)
            self.assertEqual(page2["page"], 2)

            page3 = db.get_processed_history(limit=5, page=3)
            self.assertEqual(len(page3["items"]), 2)

            # Search and filter
            search_res = db.get_processed_history(limit=5, page=1, search="E03")
            self.assertEqual(search_res["total"], 1)
            self.assertEqual(search_res["items"][0]["title"], "Show.Title.S01E03")

            filter_res = db.get_processed_history(limit=10, page=1, filter_status="rejected")
            self.assertEqual(filter_res["total"], 6)

            cat_res = db.get_processed_history(limit=10, page=1, filter_status="season_backfill")
            self.assertEqual(cat_res["total"], 1)

            # 2. Test database pagination for token items
            tok_page1 = db.get_token_history(limit=3, page=1)
            self.assertEqual(len(tok_page1["items"]), 3)
            self.assertEqual(tok_page1["total"], 7)
            self.assertEqual(tok_page1["total_pages"], 3)

            tok_search = db.get_token_history(limit=5, page=1, search="S01E02")
            self.assertEqual(tok_search["total"], 1)

            # 3. Test in-memory fallback pagination in MetricsTracker
            mem_tracker = MetricsTracker(db_manager=None)
            for i in range(1, 8):
                mem_tracker.record_token_usage(
                    operation="test_op",
                    model="model-x",
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    duration_ms=10,
                    item_title=f"Mem Item {i}",
                )
            mem_tok_page = mem_tracker.get_token_history(limit=3, page=1)
            self.assertEqual(len(mem_tok_page["items"]), 3)
            self.assertEqual(mem_tok_page["total"], 7)
            self.assertEqual(mem_tok_page["total_pages"], 3)
            self.assertEqual(mem_tok_page["global_total"], 7)

            tracker_with_db = MetricsTracker(db_manager=db)
            db_hist_page = tracker_with_db.get_processed_history(limit=5, page=1)
            self.assertIn("global_total", db_hist_page)
            db_tok_page = tracker_with_db.get_token_history(limit=5, page=1)
            self.assertIn("global_total", db_tok_page)

            db.close()

        # 4. Web UI markup verification
        self.assertIn("table-pagination", RENDERED_DASHBOARD_HTML)
        self.assertIn("history-page-size", RENDERED_DASHBOARD_HTML)
        self.assertIn("tokens-page-size", RENDERED_DASHBOARD_HTML)
        self.assertIn("tokens-search", RENDERED_DASHBOARD_HTML)
        self.assertIn("history-new-items-pill", RENDERED_DASHBOARD_HTML)
        self.assertIn("tokens-new-items-pill", RENDERED_DASHBOARD_HTML)
        self.assertIn("fetchStatsOnly", RENDERED_DASHBOARD_HTML)
        self.assertIn("hasHistoryChanged", RENDERED_DASHBOARD_HTML)
        self.assertIn("loadNewProcessedItems", RENDERED_DASHBOARD_HTML)
        self.assertIn("loadNewTokenItems", RENDERED_DASHBOARD_HTML)
        self.assertIn("lastKnownGlobalHistoryTotal", RENDERED_DASHBOARD_HTML)
        self.assertIn("lastKnownGlobalTokensTotal", RENDERED_DASHBOARD_HTML)
        self.assertIn("aimportarr_stats_interval", RENDERED_DASHBOARD_HTML)
        self.assertIn("Stats update:", RENDERED_DASHBOARD_HTML)

        self.assertIn("openReasoningIds", RENDERED_DASHBOARD_HTML)
        self.assertIn("toggleReasoning", RENDERED_DASHBOARD_HTML)
        self.assertIn("openTokenIds", RENDERED_DASHBOARD_HTML)
        self.assertIn("toggleTokenDetails", RENDERED_DASHBOARD_HTML)

    def test_clear_database_history_and_api(self):
        """Verify DatabaseManager.clear_history, MetricsTracker.clear_history, and POST /api/history/clear."""
        import json
        import urllib.request
        from src.database import DatabaseManager
        from src.metrics import MetricsTracker
        from src.config import AppConfig
        from src.web import WebServerRunner, RENDERED_DASHBOARD_HTML

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test_clear.db"
            db = DatabaseManager(db_path=db_path, retention_days=30)
            metrics_tracker = MetricsTracker(db_manager=db)

            # Insert sample items
            for i in range(5):
                db.record_processed_item(
                    app="sonarr",
                    title=f"Sample.Show.S01E0{i}",
                    category="id_match",
                    status="imported" if i % 2 == 0 else "rejected",
                    confidence=0.95,
                    model="test-ai",
                    reasoning="Matched",
                    details="Imported cleanly",
                    item_keys=[f"key_{i}", f"path_{i}"]
                )
                db.record_token_usage(
                    operation="evaluate_import_decision",
                    model="test-ai",
                    prompt_tokens=100,
                    completion_tokens=50,
                    total_tokens=150,
                    duration_ms=250,
                    item_title=f"Sample.Show.S01E0{i}",
                )

            # Check counts
            hist_before = db.get_processed_history(page=1)
            tok_before = db.get_token_history(page=1)
            self.assertEqual(hist_before["total"], 5)
            self.assertEqual(tok_before["total"], 5)
            self.assertTrue(db.is_item_attempted(["key_0"]))

            # 1. Test partial clear (tokens only)
            res1 = db.clear_history(clear_items=False, clear_tokens=True)
            self.assertEqual(res1["deleted_tokens"], 5)
            self.assertEqual(res1["deleted_items"], 0)
            self.assertEqual(db.get_token_history(page=1)["total"], 0)
            self.assertEqual(db.get_processed_history(page=1)["total"], 5)
            self.assertTrue(db.is_item_attempted(["key_0"]))

            # 2. Test items clear
            res2 = db.clear_history(clear_items=True, clear_tokens=False)
            self.assertEqual(res2["deleted_items"], 5)
            self.assertGreaterEqual(res2["deleted_keys"], 10)
            self.assertEqual(db.get_processed_history(page=1)["total"], 0)
            # Item is no longer marked attempted
            self.assertFalse(db.is_item_attempted(["key_0"]))

            # 3. Test Web API POST /api/history/clear
            # Repopulate
            db.record_processed_item(
                app="radarr",
                title="Sample.Movie.2024",
                category="id_match",
                status="rejected",
                confidence=0.9,
                model="test-ai",
                reasoning="Rejected",
                details="Downgrade",
                item_keys=["movie_key_1"]
            )
            db.record_token_usage(
                operation="evaluate_import_decision",
                model="test-ai",
                prompt_tokens=80,
                completion_tokens=20,
                total_tokens=100,
                duration_ms=150,
                item_title="Sample.Movie.2024",
            )
            metrics_tracker._load_from_db()
            self.assertEqual(len(metrics_tracker.processed_history), 1)

            cfg = AppConfig()
            cfg.web.port = 19199
            server = WebServerRunner(
                host="127.0.0.1",
                port=cfg.web.port,
                metrics_instance=metrics_tracker,
                config_instance=cfg,
            )
            server.start()
            try:
                # Issue POST /api/history/clear
                req = urllib.request.Request(
                    f"http://127.0.0.1:{cfg.web.port}/api/history/clear",
                    data=json.dumps({"items": True, "tokens": True, "counters": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(req) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["status"], "ok")
                    self.assertIn("Cleared", data["message"])
                    self.assertEqual(data["result"]["deleted_items"], 1)
                    self.assertEqual(data["result"]["deleted_tokens"], 1)

                # Verify database & metrics are completely empty
                self.assertEqual(db.get_processed_history(page=1)["total"], 0)
                self.assertEqual(db.get_token_history(page=1)["total"], 0)
                self.assertEqual(len(metrics_tracker.processed_history), 0)
                self.assertEqual(metrics_tracker.total_items_processed, 0)
                self.assertEqual(metrics_tracker.total_tokens, 0)
            finally:
                server.stop()
                db.close()

        # 4. Verify UI markup
        self.assertIn("btn-clear-history", RENDERED_DASHBOARD_HTML)
        self.assertIn("btn-clear-tokens", RENDERED_DASHBOARD_HTML)
        self.assertIn("modal-clear-history", RENDERED_DASHBOARD_HTML)
        self.assertIn("openClearHistoryModal", RENDERED_DASHBOARD_HTML)
        self.assertIn("closeClearHistoryModal", RENDERED_DASHBOARD_HTML)
        self.assertIn("submitClearHistory", RENDERED_DASHBOARD_HTML)
        self.assertIn("/api/history/clear", RENDERED_DASHBOARD_HTML)

    def test_database_metadata_cache_and_preservation(self):
        """Verify DatabaseManager.get_metadata and set_metadata store and preserve Gemini catalog across counter resets."""
        from src.database import DatabaseManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = str(Path(tmp_dir) / "test_meta.db")
            db = DatabaseManager(db_path=db_path)
            try:
                self.assertIsNone(db.get_metadata("gemini_model_catalog"))
                db.set_metadata("gemini_model_catalog", '["gemini-2.5-flash", "gemini-2.0-flash"]')
                db.set_metadata("lifetime_processed_count", "42")

                self.assertEqual(db.get_metadata("gemini_model_catalog"), '["gemini-2.5-flash", "gemini-2.0-flash"]')
                self.assertEqual(db.get_metadata("lifetime_processed_count"), "42")

                # Reset counters should clear lifetime counters but preserve gemini catalog
                db.clear_history(reset_counters=True)
                self.assertIsNone(db.get_metadata("lifetime_processed_count"))
                self.assertEqual(db.get_metadata("gemini_model_catalog"), '["gemini-2.5-flash", "gemini-2.0-flash"]')
            finally:
                db.close()

    def test_processed_history_provenance_and_trigger_filtering(self):
        """Verify trigger provenance fields and filtering across database and in-memory tracker."""
        from src.database import DatabaseManager
        from src.metrics import MetricsTracker
        from src.web import RENDERED_DASHBOARD_HTML

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = str(Path(tmp_dir) / "test_prov.db")
            db = DatabaseManager(db_path=db_path)
            try:
                # 1. Record queue item
                db.record_processed_item(
                    app="Sonarr",
                    title="Series.S01E01",
                    category="already_imported",
                    status="dismissed",
                    confidence=1.0,
                    model="Sonarr (Quality Rule)",
                    reasoning="All files already imported",
                    details="All 1 file(s) already in library (0 imported, queue cleared)",
                    item_keys=["dl:HASH1"],
                    trigger_source="queue",
                    queue_messages="Episode file already imported",
                    release_source="Rss",
                    indexer="baoziPT Freeleach",
                )

                # 2. Record automated backfill item
                db.record_processed_item(
                    app="Sonarr",
                    title="Series - Season 01",
                    category="season_backfill",
                    status="imported",
                    confidence=0.95,
                    model="Gemini",
                    reasoning="Found season pack",
                    details="Grabbed season pack",
                    item_keys=["backfill:1"],
                    trigger_source="season_backfill",
                    release_source="AImportarr Backfill",
                    indexer="baoziPT Prowlarr",
                )

                # Query all
                all_res = db.get_processed_history(page=1, limit=10)
                self.assertEqual(all_res["total"], 2)

                # Filter trigger = queue
                queue_res = db.get_processed_history(page=1, limit=10, filter_trigger="queue")
                self.assertEqual(queue_res["total"], 1)
                self.assertEqual(queue_res["items"][0]["trigger_source"], "queue")
                self.assertEqual(queue_res["items"][0]["queue_messages"], "Episode file already imported")
                self.assertEqual(queue_res["items"][0]["release_source"], "Rss")
                self.assertEqual(queue_res["items"][0]["indexer"], "baoziPT Freeleach")

                # Filter trigger = automated
                auto_res = db.get_processed_history(page=1, limit=10, filter_trigger="automated")
                self.assertEqual(auto_res["total"], 1)
                self.assertEqual(auto_res["items"][0]["trigger_source"], "season_backfill")
                self.assertEqual(auto_res["items"][0]["release_source"], "AImportarr Backfill")

                # Search by indexer
                search_res = db.get_processed_history(page=1, limit=10, search="Freeleach")
                self.assertEqual(search_res["total"], 1)
                self.assertEqual(search_res["items"][0]["indexer"], "baoziPT Freeleach")

                # 3. Test in-memory tracker fallback
                mem_tracker = MetricsTracker(db_manager=None)
                mem_tracker.record_processed_item(
                    app="Sonarr",
                    title="Mem.Item.Q",
                    category="already_imported",
                    status="dismissed",
                    trigger_source="queue",
                    queue_messages="Stuck error",
                    release_source="Usenet",
                    indexer="NZBGeek",
                )
                mem_tracker.record_processed_item(
                    app="Sonarr",
                    title="Mem.Item.A",
                    category="episode_retry",
                    status="imported",
                    trigger_source="episode_retry",
                    release_source="AImportarr Retry",
                    indexer="NZBGeek",
                )

                mem_queue = mem_tracker.get_processed_history(page=1, filter_trigger="queue")
                self.assertEqual(mem_queue["total"], 1)
                self.assertEqual(mem_queue["items"][0]["title"], "Mem.Item.Q")

                mem_auto = mem_tracker.get_processed_history(page=1, filter_trigger="automated")
                self.assertEqual(mem_auto["total"], 1)
                self.assertEqual(mem_auto["items"][0]["title"], "Mem.Item.A")

                # Verify get_item_by_id on both DatabaseManager and MetricsTracker
                rec_db = db.get_item_by_id(all_res["items"][0]["id"])
                self.assertIsNotNone(rec_db)
                self.assertEqual(rec_db["title"], all_res["items"][0]["title"])
                self.assertIsNone(db.get_item_by_id(999999))
                first_mem_id = mem_auto["items"][0]["id"]
                self.assertEqual(mem_tracker.get_item_by_id(first_mem_id)["title"], "Mem.Item.A")
                self.assertIsNone(mem_tracker.get_item_by_id(999999))
            finally:
                db.close()

            # 4. Legacy reasoning migration verification
            import sqlite3
            from datetime import datetime, timezone, timedelta
            recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_path_legacy = str(Path(tmp_dir) / "test_legacy.db")
            conn = sqlite3.connect(db_path_legacy)
            conn.execute("""
            CREATE TABLE processed_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                app TEXT NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL,
                confidence REAL,
                model TEXT,
                reasoning TEXT,
                details TEXT,
                retry_requested INTEGER DEFAULT 0
            );
            """)
            conn.execute("""
            INSERT INTO processed_items (timestamp, app, title, category, status, confidence, model, reasoning, details)
            VALUES (?, 'Sonarr', '[百日谎言].100.Days.of.Deception.S01.Complete', 'already_imported', 'dismissed', 1.0, 'Sonarr (Quality Rule)', 'Season pack delivered 1 missing episode(s); remaining 0 file(s) already on disk at equal/higher quality', 'All file(s) already in library (0 imported, queue cleared)');
            """, (recent_ts,))
            conn.commit()
            conn.close()

            db_migrated = DatabaseManager(db_path=db_path_legacy)
            try:
                hist = db_migrated.get_processed_history(page=1)
                self.assertEqual(len(hist["items"]), 1)
                self.assertIn("Download redundant: all episode(s) were already imported in Sonarr", hist["items"][0]["reasoning"])
                self.assertNotIn("Season pack delivered", hist["items"][0]["reasoning"])
            finally:
                db_migrated.close()

        # 5. Web UI verification
        self.assertIn("trigger-pill", RENDERED_DASHBOARD_HTML)
        self.assertIn('data-trigger="queue"', RENDERED_DASHBOARD_HTML)
        self.assertIn('data-trigger="automated"', RENDERED_DASHBOARD_HTML)
        self.assertIn("badge-trigger", RENDERED_DASHBOARD_HTML)
        self.assertIn("cat-already-imported", RENDERED_DASHBOARD_HTML)
        self.assertIn("setTriggerFilter", RENDERED_DASHBOARD_HTML)
        self.assertIn("formatCategoryBadge", RENDERED_DASHBOARD_HTML)
        self.assertIn("isAiDecider", RENDERED_DASHBOARD_HTML)
        self.assertIn("Decider / Model", RENDERED_DASHBOARD_HTML)
        self.assertIn("Rule Decision", RENDERED_DASHBOARD_HTML)
        self.assertIn("Packaging Note", RENDERED_DASHBOARD_HTML)
        self.assertIn('id="cfg-radarr-movie-search-min-seeders"', RENDERED_DASHBOARD_HTML)
        self.assertIn('id="cfg-radarr-movie-search-min-cf"', RENDERED_DASHBOARD_HTML)

    def test_main_imports_os_for_timezone_startup(self):
        """Verify src.main imports os so startup timezone lookup never raises NameError."""
        import src.main as main_mod
        self.assertTrue(hasattr(main_mod, "os"))
        self.assertTrue(callable(main_mod.os.getenv))

    def test_r3_5_collect_settings_payload_nan_fallback(self):
        """R3.5: collectSettingsPayload() must not use parseInt/parseFloat ?? fallback (NaN is truthy for ??)."""
        import json
        import re
        from src.web import RENDERED_DASHBOARD_HTML

        start_match = re.search(r"function collectSettingsPayload\(\)\s*\{", RENDERED_DASHBOARD_HTML)
        self.assertIsNotNone(start_match, "collectSettingsPayload() must exist in RENDERED_DASHBOARD_HTML")
        brace_depth = 0
        end_idx = None
        in_quote = None
        escaped = False
        for idx in range(start_match.end() - 1, len(RENDERED_DASHBOARD_HTML)):
            ch = RENDERED_DASHBOARD_HTML[idx]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quote:
                escaped = True
                continue
            if in_quote:
                if ch == in_quote:
                    in_quote = None
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
                if brace_depth == 0:
                    end_idx = idx + 1
                    break
        self.assertIsNotNone(end_idx, "collectSettingsPayload() closing brace not found")
        fn_body = RENDERED_DASHBOARD_HTML[start_match.start():end_idx]

        # Must not contain buggy `parseInt(...) ??` or `parseFloat(...) ??` patterns
        self.assertIsNone(
            re.search(r"parse(?:Int|Float)\([^)]*\)\s*\?\?", fn_body),
            "collectSettingsPayload() still contains parseInt/parseFloat ?? fallback bug",
        )

        # Must use Number.isNaN guard for min_release_delay_days and its siblings
        self.assertIn("Number.isNaN", fn_body)
        for field_id in (
            "cfg-radarr-movie-search-delay",
            "cfg-ai-cooldown",
            "cfg-sonarr-backfill-missing-days",
            "cfg-sonarr-ep-retry-delay",
        ):
            self.assertIn(field_id, fn_body)
        self.assertRegex(fn_body, r"min_release_delay_days\s*:\s*parseIntOr\(\s*['\"]cfg-radarr-movie-search-delay['\"]\s*,\s*1\s*\)")
        self.assertRegex(fn_body, r"ai_cooldown_seconds\s*:\s*parseFloatOr\(\s*['\"]cfg-ai-cooldown['\"]\s*,\s*4(?:\.0)?\s*\)")
        self.assertRegex(fn_body, r"min_missing_days\s*:\s*parseIntOr\(\s*['\"]cfg-sonarr-backfill-missing-days['\"]\s*,\s*3\s*\)")
        self.assertRegex(fn_body, r"min_air_delay_hours\s*:\s*parseIntOr\(\s*['\"]cfg-sonarr-ep-retry-delay['\"]\s*,\s*6\s*\)")

        # Behavioral JS evaluation when node is available
        node_bin = shutil.which("node")
        if node_bin:
            js_harness = f"""
const values = JSON.parse(process.argv[1]);
const document = {{
  querySelectorAll: () => [],
  getElementById: (id) => (id in values ? {{ value: values[id], checked: false }} : null),
}};
{fn_body}
process.stdout.write(JSON.stringify(collectSettingsPayload()));
"""
            # 1. Valid '0' must be preserved (not replaced by fallback)
            zero_inputs = {
                "cfg-radarr-movie-search-delay": "0",
                "cfg-ai-cooldown": "0",
                "cfg-sonarr-backfill-missing-days": "0",
                "cfg-sonarr-ep-retry-delay": "0",
            }
            proc_zero = subprocess.run(
                [node_bin, "-e", js_harness, json.dumps(zero_inputs)],
                capture_output=True,
                text=True,
                check=True,
            )
            payload_zero = json.loads(proc_zero.stdout)
            self.assertEqual(payload_zero["radarr"]["missing_movie_search"]["min_release_delay_days"], 0)
            self.assertEqual(payload_zero["general"]["ai_cooldown_seconds"], 0)
            self.assertEqual(payload_zero["sonarr"]["season_pack_backfill"]["min_missing_days"], 0)
            self.assertEqual(payload_zero["sonarr"]["missing_episode_retry"]["min_air_delay_hours"], 0)

            # 2. Empty / non-numeric inputs produce NaN -> must fall back to defaults
            nan_inputs = {
                "cfg-radarr-movie-search-delay": "",
                "cfg-ai-cooldown": "abc",
                "cfg-sonarr-backfill-missing-days": "",
                "cfg-sonarr-ep-retry-delay": "bad",
            }
            proc_nan = subprocess.run(
                [node_bin, "-e", js_harness, json.dumps(nan_inputs)],
                capture_output=True,
                text=True,
                check=True,
            )
            payload_nan = json.loads(proc_nan.stdout)
            self.assertEqual(payload_nan["radarr"]["missing_movie_search"]["min_release_delay_days"], 1)
            self.assertEqual(payload_nan["general"]["ai_cooldown_seconds"], 4)
            self.assertEqual(payload_nan["sonarr"]["season_pack_backfill"]["min_missing_days"], 3)
            self.assertEqual(payload_nan["sonarr"]["missing_episode_retry"]["min_air_delay_hours"], 6)

if __name__ == "__main__":
    unittest.main()
