import asyncio
import copy
import sys
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure dependencies mocked if not installed in local environment
try:
    import pydantic
except ImportError:
    pyd = MagicMock()

    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in list(getattr(self.__class__, "__dict__", {}).items()):
                if not k.startswith("_") and not callable(v):
                    setattr(self, k, copy.deepcopy(v))
            for k, v in kwargs.items():
                setattr(self, k, v)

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

from src.config import AppConfig, StalledCleanerConfig, config_to_dict, load_config, update_config_from_dict
from src.stalled_cleaner import (
    evaluate_stalled_torrent,
    extract_qbit_clients,
    parse_torrent_tags,
    run_stalled_torrent_cleaner,
)


class StalledCleanerTests(unittest.IsolatedAsyncioTestCase):
    def test_config_parsing_serialization_and_env_overrides(self):
        """Verify StalledCleanerConfig handles string/list ignore_tags, clamping, serialization, and env overrides."""
        cfg = AppConfig()
        self.assertFalse(cfg.stalled_cleaner.enabled)
        self.assertEqual(cfg.stalled_cleaner.ignore_tags, ["private"])

        update_config_from_dict(
            cfg,
            {
                "stalled_cleaner": {
                    "enabled": True,
                    "cron": "*/10 * * * *",
                    "max_stalled_hours": 0.1,
                    "include_metadata_stuck": False,
                    "ignore_tags": "private, keep, cross-seed ",
                    "ignore_private_trackers": False,
                    "trigger_research": False,
                }
            },
        )
        self.assertTrue(cfg.stalled_cleaner.enabled)
        self.assertEqual(cfg.stalled_cleaner.max_stalled_hours, 0.25)
        self.assertFalse(cfg.stalled_cleaner.include_metadata_stuck)
        self.assertEqual(cfg.stalled_cleaner.ignore_tags, ["private", "keep", "cross-seed"])
        self.assertFalse(cfg.stalled_cleaner.ignore_private_trackers)
        self.assertFalse(cfg.stalled_cleaner.trigger_research)

        d = config_to_dict(cfg)
        self.assertEqual(d["stalled_cleaner"]["ignore_tags"], ["private", "keep", "cross-seed"])
        self.assertEqual(d["stalled_cleaner"]["cron"], "*/10 * * * *")

        env_vars = {
            "STALLED_CLEANER_ENABLED": "true",
            "STALLED_CLEANER_CRON": "*/20 * * * *",
            "STALLED_CLEANER_MAX_HOURS": "12",
            "STALLED_CLEANER_INCLUDE_METADATA": "false",
            "STALLED_CLEANER_IGNORE_TAGS": "private, seedbox",
            "STALLED_CLEANER_IGNORE_PRIVATE": "true",
            "STALLED_CLEANER_TRIGGER_RESEARCH": "false",
        }
        with patch.dict("os.environ", env_vars, clear=False):
            loaded = load_config("/nonexistent/path/config.yml")
            self.assertTrue(loaded.stalled_cleaner.enabled)
            self.assertEqual(loaded.stalled_cleaner.cron, "*/20 * * * *")
            self.assertEqual(loaded.stalled_cleaner.max_stalled_hours, 12.0)
            self.assertFalse(loaded.stalled_cleaner.include_metadata_stuck)
            self.assertEqual(loaded.stalled_cleaner.ignore_tags, ["private", "seedbox"])
            self.assertTrue(loaded.stalled_cleaner.ignore_private_trackers)
            self.assertFalse(loaded.stalled_cleaner.trigger_research)

    def test_evaluate_stalled_torrent_rules(self):
        """Verify stalled duration, state, private-tracker, and case-insensitive ignored-tag protections."""
        now = 1_700_000_000.0
        cfg = StalledCleanerConfig(
            enabled=True,
            max_stalled_hours=6.0,
            include_metadata_stuck=True,
            ignore_tags=["private", "Keep"],
            ignore_private_trackers=True,
        )

        # 1. Public stalledDL past threshold (7h) -> True
        ok, reason, hrs = evaluate_stalled_torrent(
            {
                "state": "stalledDL",
                "progress": 0.12,
                "amount_left": 500_000,
                "dlspeed": 0,
                "tags": "other, stalledDL",
                "is_private": False,
                "last_activity": int(now - 7 * 3600),
                "added_on": int(now - 8 * 3600),
            },
            cfg,
            now_epoch=now,
        )
        self.assertTrue(ok, reason)
        self.assertAlmostEqual(hrs, 7.0, places=1)

        # 2. Public metaDL past threshold -> True if include_metadata_stuck=True, False if False
        meta_tor = {
            "state": "metaDL",
            "progress": 0.0,
            "amount_left": 0 if False else 1,
            "dlspeed": 0,
            "tags": "other",
            "is_private": False,
            "added_on": int(now - 6.5 * 3600),
            "last_activity": 0,
        }
        ok_meta, _, _ = evaluate_stalled_torrent(meta_tor, cfg, now_epoch=now)
        self.assertTrue(ok_meta)

        cfg_no_meta = StalledCleanerConfig(enabled=True, include_metadata_stuck=False)
        no_meta, _, _ = evaluate_stalled_torrent(meta_tor, cfg_no_meta, now_epoch=now)
        self.assertFalse(no_meta)

        # 3. Stalled below threshold (2h < 6h) -> False
        too_early, _, _ = evaluate_stalled_torrent(
            {
                "state": "stalledDL",
                "progress": 0.2,
                "amount_left": 1000,
                "dlspeed": 0,
                "tags": "other",
                "is_private": False,
                "last_activity": int(now - 2 * 3600),
            },
            cfg,
            now_epoch=now,
        )
        self.assertFalse(too_early)

        # 4. Protected by ignored tag (case-insensitive) -> False
        tagged_priv, r_priv, _ = evaluate_stalled_torrent(
            {
                "state": "stalledDL",
                "progress": 0.0,
                "amount_left": 1000,
                "dlspeed": 0,
                "tags": "Avistaz, Private, stalledDL",
                "is_private": False,
                "last_activity": int(now - 10 * 3600),
            },
            cfg,
            now_epoch=now,
        )
        self.assertFalse(tagged_priv)
        self.assertIn("private", r_priv.lower())

        tagged_keep, r_keep, _ = evaluate_stalled_torrent(
            {
                "state": "stalledDL",
                "progress": 0.0,
                "amount_left": 1000,
                "dlspeed": 0,
                "tags": "keep, stalledDL",
                "is_private": False,
                "last_activity": int(now - 10 * 3600),
            },
            cfg,
            now_epoch=now,
        )
        self.assertFalse(tagged_keep)
        self.assertIn("keep", r_keep.lower())

        # 5. Protected by is_private=True when ignore_private_trackers=True -> False; False -> True
        priv_untagged = {
            "state": "stalledDL",
            "progress": 0.0,
            "amount_left": 1000,
            "dlspeed": 0,
            "tags": "",
            "is_private": True,
            "last_activity": int(now - 10 * 3600),
        }
        self.assertFalse(evaluate_stalled_torrent(priv_untagged, cfg, now_epoch=now)[0])
        cfg_allow_priv = StalledCleanerConfig(enabled=True, ignore_tags=[], ignore_private_trackers=False)
        self.assertTrue(evaluate_stalled_torrent(priv_untagged, cfg_allow_priv, now_epoch=now)[0])

        # 6. Non-stalled states or completed -> False
        self.assertFalse(
            evaluate_stalled_torrent(
                {"state": "downloading", "progress": 0.5, "amount_left": 100, "last_activity": int(now - 10 * 3600)},
                cfg,
                now_epoch=now,
            )[0]
        )
        self.assertFalse(
            evaluate_stalled_torrent(
                {"state": "stalledDL", "progress": 1.0, "amount_left": 0, "last_activity": int(now - 10 * 3600)},
                cfg,
                now_epoch=now,
            )[0]
        )

    async def test_run_stalled_torrent_cleaner_end_to_end_and_safety(self):
        """Verify cleaner deletes/blocklists dead public torrents, skips ignored tags, and stays safe if qBit unreachable."""
        now = time.time()
        cfg = StalledCleanerConfig(
            enabled=True,
            max_stalled_hours=6.0,
            include_metadata_stuck=True,
            ignore_tags=["private", "keep"],
            ignore_private_trackers=True,
            trigger_research=True,
        )

        sonarr_queue = [
            {"id": 101, "protocol": "torrent", "downloadId": "HASH_PUB_DEAD", "title": "Dead.Public.Show.S01E01", "trackedDownloadState": "downloading"},
            {"id": 102, "protocol": "torrent", "downloadId": "HASH_PRIV", "title": "Slow.Private.Show.S01E02", "trackedDownloadState": "downloading"},
            {"id": 103, "protocol": "torrent", "downloadId": "HASH_KEEP", "title": "Protected.Keep.Show.S01E03", "trackedDownloadState": "downloading"},
            {"id": 104, "protocol": "usenet", "downloadId": "NZB_1", "title": "Usenet.Show", "trackedDownloadState": "downloading"},
        ]
        radarr_queue = [
            {"id": 201, "protocol": "torrent", "downloadId": "HASH_MOVIE_META", "title": "Dead.Magnet.Movie.2025", "trackedDownloadState": "downloading"},
        ]
        dc_list = [
            {
                "enable": True,
                "implementation": "QBittorrent",
                "fields": [{"name": "host", "value": "192.168.1.10"}, {"name": "port", "value": 8081}],
            }
        ]
        qbit_torrents = [
            {
                "hash": "hash_pub_dead",
                "state": "stalledDL",
                "progress": 0.05,
                "amount_left": 900_000,
                "dlspeed": 0,
                "tags": "other, stalledDL",
                "is_private": False,
                "last_activity": int(now - 8 * 3600),
            },
            {
                "hash": "hash_priv",
                "state": "stalledDL",
                "progress": 0.1,
                "amount_left": 900_000,
                "dlspeed": 0,
                "tags": "Private, Avistaz",
                "is_private": True,
                "last_activity": int(now - 12 * 3600),
            },
            {
                "hash": "hash_keep",
                "state": "stalledDL",
                "progress": 0.1,
                "amount_left": 900_000,
                "dlspeed": 0,
                "tags": "keep, other",
                "is_private": False,
                "last_activity": int(now - 12 * 3600),
            },
            {
                "hash": "hash_movie_meta",
                "state": "metaDL",
                "progress": 0.0,
                "amount_left": 100,
                "dlspeed": 0,
                "tags": "other",
                "is_private": False,
                "added_on": int(now - 7 * 3600),
                "last_activity": 0,
            },
        ]

        mock_sonarr = MagicMock()
        mock_sonarr._dismissed_downloads = set()
        mock_sonarr.get_queue = AsyncMock(return_value=sonarr_queue)
        mock_sonarr.get_download_clients = AsyncMock(return_value=dc_list)
        mock_sonarr.get_grab_provenance = AsyncMock(return_value=("Rss", "EZTV (Prowlarr)"))
        mock_sonarr.resolve_queue_item = AsyncMock(return_value=True)

        mock_radarr = MagicMock()
        mock_radarr._dismissed_downloads = set()
        mock_radarr.get_queue = AsyncMock(return_value=radarr_queue)
        mock_radarr.get_download_clients = AsyncMock(return_value=dc_list)
        mock_radarr.get_grab_provenance = AsyncMock(return_value=("Search", "1337x (Prowlarr)"))
        mock_radarr.resolve_queue_item = AsyncMock(return_value=True)

        recorded = []
        with patch("src.stalled_cleaner.query_qbittorrent_torrents", new_callable=AsyncMock, return_value=qbit_torrents), \
             patch("src.stalled_cleaner.metrics.record_processed_item", side_effect=lambda **kw: recorded.append(kw)):
            cleaned = await run_stalled_torrent_cleaner(mock_sonarr, mock_radarr, cfg, dry_run=False)

        self.assertEqual(cleaned, 2)
        mock_sonarr.resolve_queue_item.assert_called_once_with(
            queue_id=101,
            download_id="HASH_PUB_DEAD",
            remove_from_client=True,
            blocklist=True,
            skip_redownload=False,
            dry_run=False,
            title="Dead.Public.Show.S01E01",
        )
        mock_radarr.resolve_queue_item.assert_called_once_with(
            queue_id=201,
            download_id="HASH_MOVIE_META",
            remove_from_client=True,
            blocklist=True,
            skip_redownload=False,
            dry_run=False,
            title="Dead.Magnet.Movie.2025",
        )
        self.assertEqual(len(recorded), 2)
        self.assertEqual(recorded[0]["category"], "stalled_torrent")
        self.assertEqual(recorded[0]["trigger_source"], "stalled_cleaner")
        self.assertEqual(recorded[0]["model"], "Sonarr (Stalled Rule)")
        self.assertEqual(recorded[0]["indexer"], "EZTV (Prowlarr)")

        # Safety check: if qBittorrent is unreachable (returns None), 0 items deleted
        mock_sonarr.resolve_queue_item.reset_mock()
        mock_radarr.resolve_queue_item.reset_mock()
        with patch("src.stalled_cleaner.query_qbittorrent_torrents", new_callable=AsyncMock, return_value=None):
            cleaned_none = await run_stalled_torrent_cleaner(mock_sonarr, mock_radarr, cfg, dry_run=False)
        self.assertEqual(cleaned_none, 0)
        mock_sonarr.resolve_queue_item.assert_not_called()
        mock_radarr.resolve_queue_item.assert_not_called()

    async def test_automation_worker_handles_stalled_cleaner_event(self):
        """Verify automation_worker_loop runs run_stalled_torrent_cleaner immediately on stalled_cleaner_event."""
        import src.main as main_mod

        cfg = AppConfig(stalled_cleaner={"enabled": True})
        mock_sonarr = MagicMock()
        mock_sonarr.run_season_pack_backfill = AsyncMock(return_value=0)
        mock_sonarr.run_missing_episode_retry = AsyncMock(return_value=0)

        backfill_ev = asyncio.Event()
        ep_retry_ev = asyncio.Event()
        movie_ev = asyncio.Event()
        stalled_ev = asyncio.Event()
        stalled_ev.set()

        orig_running = main_mod.running
        main_mod.running = True
        called = asyncio.Event()

        async def fake_cleaner(s, r, c, dry_run=False):
            called.set()
            main_mod.running = False
            return 1

        try:
            with patch("src.main.run_stalled_torrent_cleaner", side_effect=fake_cleaner) as mock_run:
                await asyncio.wait_for(
                    main_mod.automation_worker_loop(
                        backfill_ev,
                        ep_retry_ev,
                        movie_ev,
                        {"sonarr_client": mock_sonarr, "radarr_client": None, "ai_provider": None},
                        cfg,
                        stalled_cleaner_event=stalled_ev,
                    ),
                    timeout=3.0,
                )
                self.assertTrue(called.is_set())
                mock_run.assert_called_once()
        finally:
            main_mod.running = orig_running

    def test_web_ui_contains_stalled_cleaner_controls(self):
        """Verify Web UI exposes Stalled Torrent Cleaner settings, ignored tags field, task card, and endpoint."""
        from src.web import RENDERED_DASHBOARD_HTML

        self.assertIn("cfg-stalled-enabled", RENDERED_DASHBOARD_HTML)
        self.assertIn("cfg-stalled-ignore-tags", RENDERED_DASHBOARD_HTML)
        self.assertIn("cfg-stalled-ignore-private", RENDERED_DASHBOARD_HTML)
        self.assertIn("cfg-stalled-max-hours", RENDERED_DASHBOARD_HTML)
        self.assertIn("task-stalled-cleaner-card", RENDERED_DASHBOARD_HTML)
        self.assertIn("/api/stalled-cleaner", RENDERED_DASHBOARD_HTML)
        self.assertIn("stalled_torrent", RENDERED_DASHBOARD_HTML)


if __name__ == "__main__":
    unittest.main()
