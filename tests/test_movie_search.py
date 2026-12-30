import unittest
import asyncio
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock, patch

import httpx

from src.config import (
    AppConfig,
    MissingMovieSearchConfig,
    config_to_dict,
    load_config,
    update_config_from_dict,
)
from src.radarr import RadarrClient
from src.ai.base import BackfillPackMatchResult
from src.main import automation_worker_loop
from src.metrics import metrics


class MissingMovieSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        metrics.db = None
        self.mock_ai = MagicMock()
        self.client = RadarrClient(
            base_url="http://localhost:7878",
            api_key="test_api_key",
            missing_movie_config=MissingMovieSearchConfig(
                enabled=True,
                cron="0 3 * * *",
                min_release_delay_days=1,
                max_movies_per_run=5,
                movie_cooldown_days=7,
            ),
        )

    def test_config_parsing_and_serialization(self):
        cfg = AppConfig()
        cfg.radarr.enabled = True
        cfg.radarr.missing_movie_search.enabled = True
        cfg.radarr.missing_movie_search.cron = "0 4 * * *"
        cfg.radarr.missing_movie_search.min_release_delay_days = 2
        cfg.radarr.missing_movie_search.max_movies_per_run = 10
        cfg.radarr.missing_movie_search.movie_cooldown_days = 14
        cfg.radarr.missing_movie_search.min_seeders = 3
        cfg.radarr.missing_movie_search.min_custom_format_score = -500

        d = config_to_dict(cfg)
        self.assertTrue(d["radarr"]["missing_movie_search"]["enabled"])
        self.assertEqual(d["radarr"]["missing_movie_search"]["cron"], "0 4 * * *")
        self.assertEqual(d["radarr"]["missing_movie_search"]["min_release_delay_days"], 2)
        self.assertEqual(d["radarr"]["missing_movie_search"]["max_movies_per_run"], 10)
        self.assertEqual(d["radarr"]["missing_movie_search"]["movie_cooldown_days"], 14)
        self.assertEqual(d["radarr"]["missing_movie_search"]["min_seeders"], 3)
        self.assertEqual(d["radarr"]["missing_movie_search"]["min_custom_format_score"], -500)

        # Test update_config_from_dict
        update_config_from_dict(cfg, {
            "radarr": {
                "missing_movie_search": {
                    "enabled": False,
                    "cron": "0 5 * * *",
                    "max_movies_per_run": 3,
                    "min_seeders": 0,
                    "min_custom_format_score": "",
                }
            }
        })
        self.assertFalse(cfg.radarr.missing_movie_search.enabled)
        self.assertEqual(cfg.radarr.missing_movie_search.cron, "0 5 * * *")
        self.assertEqual(cfg.radarr.missing_movie_search.max_movies_per_run, 3)
        self.assertEqual(cfg.radarr.missing_movie_search.min_seeders, 0)
        self.assertIsNone(cfg.radarr.missing_movie_search.min_custom_format_score)

    def test_is_movie_eligible_for_search(self):
        now = datetime.now(timezone.utc)
        yesterday = (now - timedelta(days=2)).strftime("%Y-%m-%d")
        future = (now + timedelta(days=5)).strftime("%Y-%m-%d")

        # 1. Monitored and missing, digital release 2 days ago -> eligible
        movie_eligible = {
            "id": 101,
            "title": "Eligible Movie",
            "monitored": True,
            "hasFile": False,
            "digitalRelease": yesterday,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_eligible, min_release_delay_days=1))

        # 2. Not monitored -> ineligible
        movie_unmonitored = {**movie_eligible, "monitored": False}
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_unmonitored))

        # 3. Already has file -> ineligible
        movie_has_file = {**movie_eligible, "hasFile": True}
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_has_file))

        # 4. Release date in the future -> ineligible
        movie_future = {
            "id": 102,
            "title": "Future Movie",
            "monitored": True,
            "hasFile": False,
            "physicalRelease": future,
        }
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_future, min_release_delay_days=1))

        # 5. In-cinemas movie with minimumAvailability="released" (isAvailable=False) -> ineligible
        ten_days_ago = (now - timedelta(days=10)).strftime("%Y-%m-%d")
        movie_theatrical_unreleased = {
            "id": 103,
            "title": "Theatrical Movie",
            "monitored": True,
            "hasFile": False,
            "status": "inCinemas",
            "minimumAvailability": "released",
            "isAvailable": False,
            "inCinemas": ten_days_ago,
        }
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_theatrical_unreleased, min_release_delay_days=1))

        # 6. In-cinemas movie with minimumAvailability="inCinemas" (user opted in via Radarr) -> eligible past delay
        movie_theatrical_opted_in = {
            **movie_theatrical_unreleased,
            "id": 104,
            "minimumAvailability": "inCinemas",
            "isAvailable": True,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_theatrical_opted_in, min_release_delay_days=1))

        # 7. In-cinemas movie with future digitalRelease & minimumAvailability="inCinemas" -> eligible past inCinemas delay
        movie_theatrical_future_digital = {
            **movie_theatrical_opted_in,
            "id": 105,
            "digitalRelease": future,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_theatrical_future_digital, min_release_delay_days=1))

        # 8. Older inCinemas-only movie (>180d ago, no digital/physical dates, status="released") -> eligible
        old_cinema = (now - timedelta(days=400)).strftime("%Y-%m-%d")
        movie_old_cinema_only = {
            "id": 106,
            "title": "Older Cinema Only Movie",
            "monitored": True,
            "hasFile": False,
            "status": "released",
            "minimumAvailability": "released",
            "isAvailable": True,
            "inCinemas": old_cinema,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_old_cinema_only, min_release_delay_days=1))

        # 9. Brand-new digital release within grace period (6h ago, 1d delay) -> ineligible
        six_hours_ago = (now - timedelta(hours=6)).isoformat()
        movie_in_grace = {
            "id": 107,
            "title": "Fresh Digital Release",
            "monitored": True,
            "hasFile": False,
            "status": "released",
            "minimumAvailability": "released",
            "isAvailable": True,
            "digitalRelease": six_hours_ago,
        }
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_in_grace, min_release_delay_days=1))

        # 10. minimumAvailability="announced" -> eligible even without release dates
        movie_announced = {
            "id": 108,
            "title": "Announced Movie",
            "monitored": True,
            "hasFile": False,
            "status": "announced",
            "minimumAvailability": "announced",
            "isAvailable": True,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_announced, min_release_delay_days=1))

    def test_radarr_delegated_allowlist_and_generic_thresholds(self):
        movie = {
            "id": 201,
            "title": "Wildwood",
            "cleanTitle": "wildwood",
            "originalLanguage": {"name": "English"},
            "digitalRelease": "2026-01-01",
        }
        base_rel = {
            "title": "Wildwood.2026.1080p.WEB-DL.x264-GROUP",
            "size": 3 * 1024 * 1024 * 1024,
            "approved": True,
            "protocol": "torrent",
            "seeders": 5,
            "customFormatScore": 0,
            "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
            "languages": [{"name": "English"}],
            "rejections": [],
        }

        # 1. Strict Radarr delegation: any non-title Radarr rejection disqualifies the candidate
        non_title_rejections = [
            ["DVD is not wanted in profile"],
            ["CAM is not wanted in profile"],
            ["Hardcoded subtitles not wanted"],
            ["French is not wanted in profile"],
            ["Custom Formats x265-HD have score -10000 below Radarr's minimum of 0"],
            ["Release is blocklisted"],
            ["Not enough seeders"],
            ["Movie is not available yet"],
            ["Unknown Movie", "DVD is not wanted in profile"],
            [{"reason": "CAM is not wanted in profile"}],
        ]
        for rej_list in non_title_rejections:
            rel_rej = {**base_rel, "approved": False, "rejections": rej_list}
            self.assertEqual(
                self.client.classify_movie_release(rel_rej, movie),
                "rejected",
                f"Expected rejected for Radarr rejections={rej_list!r}",
            )

        # Unapproved release with empty rejections is also rejected
        self.assertEqual(
            self.client.classify_movie_release({**base_rel, "approved": False, "rejections": []}, movie),
            "rejected",
        )

        # Dict-formatted 'Unknown Movie' rejection reaches Tier 2 AI
        rel_dict_unknown = {**base_rel, "approved": False, "rejections": [{"reason": "Unknown Movie"}]}
        self.assertEqual(self.client.classify_movie_release(rel_dict_unknown, movie), "tier2_candidate")

        # 2. No false positives on Radarr-approved releases (titles containing Cam/TS/HC, low-seed private, Usenet, approved CAM)
        approved_cases = [
            {**base_rel, "title": "Cam.2018.1080p.WEB-DL.x264-GRP"},
            {**base_rel, "title": "Taylor.Swift.TS.Tour.2023.1080p.WEB-DL"},
            {**base_rel, "title": "Wildwood.2026.1080p.BluRay-HC"},
            {**base_rel, "seeders": 2},
            {**base_rel, "protocol": "usenet", "seeders": 0},
            {**base_rel, "title": "Wildwood.2026.HDCAM-GRP", "quality": {"quality": {"id": 1, "name": "CAM"}}},
        ]
        for rel_ok in approved_cases:
            self.assertEqual(
                self.client.classify_movie_release(rel_ok, movie),
                "tier1_eligible",
                f"Expected tier1_eligible for approved release {rel_ok['title']!r}",
            )

        # 3. Configurable generic min_seeders (default 1; 0 disables; custom e.g. 3)
        rel_zero_seed = {**base_rel, "seeders": 0}
        self.assertEqual(self.client.classify_movie_release(rel_zero_seed, movie), "rejected")
        self.assertEqual(self.client.classify_movie_release(rel_zero_seed, movie, min_seeders=0), "tier1_eligible")
        self.assertEqual(self.client.classify_movie_release({**base_rel, "seeders": 2}, movie, min_seeders=3), "rejected")
        self.assertEqual(self.client.classify_movie_release({**base_rel, "seeders": 3}, movie, min_seeders=3), "tier1_eligible")

        # 4. Configurable optional min_custom_format_score (None defers to Radarr)
        rel_neg_cf = {**base_rel, "customFormatScore": -10000}
        self.assertEqual(self.client.classify_movie_release(rel_neg_cf, movie), "tier1_eligible")
        self.assertEqual(self.client.classify_movie_release(rel_neg_cf, movie, min_custom_format_score=-1000), "rejected")
        self.assertEqual(
            self.client.classify_movie_release({**base_rel, "customFormatScore": -1000}, movie, min_custom_format_score=-1000),
            "tier1_eligible",
        )

        # 5. JSON null resilience across nested fields (must not raise AttributeError)
        null_movie = {**movie, "originalLanguage": {"name": None}, "title": None, "cleanTitle": None}
        null_releases = [
            {**base_rel, "quality": None},
            {**base_rel, "quality": {"quality": None}},
            {**base_rel, "quality": {"quality": {"id": None, "name": None}}},
            {**base_rel, "approved": False, "rejections": [{"reason": None}, "Unknown Movie"]},
            {**base_rel, "languages": [{"name": None}, None]},
        ]
        for nr in null_releases:
            self.assertIn(self.client.classify_movie_release(nr, null_movie), ("tier1_eligible", "tier2_candidate", "rejected"))
            self.assertIsInstance(self.client._rank_movie_release(nr), tuple)

        # 6. Ranking: approved outranks unapproved; higher CF score outranks lower
        rel_1080 = {**base_rel, "customFormatScore": 250, "qualityWeight": 10, "seeders": 4}
        rel_unapproved = {**base_rel, "approved": False, "customFormatScore": 500, "qualityWeight": 20, "seeders": 500}
        self.assertGreater(self.client._rank_movie_release(rel_1080), self.client._rank_movie_release(rel_unapproved))

    def test_classify_movie_release(self):
        movie = {"id": 1, "title": "Inception", "cleanTitle": "inception"}

        # Approved release (approved=True, no rejections, valid size)
        rel_approved = {
            "title": "Inception.2010.1080p.WEB-DL",
            "size": 2 * 1024 * 1024 * 1024,
            "approved": True,
            "rejections": [],
        }
        status = self.client.classify_movie_release(rel_approved, movie)
        self.assertEqual(status, "tier1_eligible")

        # Quality override allowed
        rel_quality_rej = {
            "title": "Inception.2010.720p.HDTV",
            "size": 1024 * 1024 * 1024,
            "approved": False,
            "rejections": ["Existing file on disk has equal or higher quality"],
        }
        status = self.client.classify_movie_release(rel_quality_rej, movie)
        self.assertEqual(status, "tier1_eligible")

        # Sample / tiny size rejected
        rel_tiny = {
            "title": "Inception.2010.sample",
            "size": 10 * 1024 * 1024,
            "approved": True,
        }
        status = self.client.classify_movie_release(rel_tiny, movie)
        self.assertEqual(status, "rejected")

        # Ambiguous candidate needing AI
        rel_ai = {
            "title": "Inception.Origins.2010.1080p",
            "size": 2 * 1024 * 1024 * 1024,
            "approved": False,
            "rejections": ["Unknown Movie"],
        }
        status = self.client.classify_movie_release(rel_ai, movie)
        self.assertEqual(status, "tier2_candidate")

        # False-positive prevention: short title "Up" must NOT match "Super Mario" as Tier 1
        movie_up = {"id": 2, "title": "Up", "cleanTitle": "up"}
        rel_super_mario = {
            "title": "Super.Mario.Bros.2023.1080p",
            "size": 2 * 1024 * 1024 * 1024,
            "approved": False,
            "rejections": ["Existing file on disk has equal or higher quality"],
        }
        status = self.client.classify_movie_release(rel_super_mario, movie_up)
        self.assertEqual(status, "tier2_candidate")

        # False-positive prevention: sequel "Dune Part Two" must NOT match "Dune (2021)" as Tier 1
        movie_dune = {"id": 3, "title": "Dune", "cleanTitle": "dune"}
        rel_dune_two = {
            "title": "Dune.Part.Two.2024.1080p.WEB-DL",
            "size": 3 * 1024 * 1024 * 1024,
            "approved": False,
            "rejections": ["Existing file on disk has equal or higher quality"],
        }
        status = self.client.classify_movie_release(rel_dune_two, movie_dune)
        self.assertEqual(status, "tier2_candidate")

        # Matching sequel title "Dune: Part Two" with "Dune Part Two" DOES match as Tier 1
        movie_dune_two = {"id": 4, "title": "Dune: Part Two", "cleanTitle": "duneparttwo"}
        status = self.client.classify_movie_release(rel_dune_two, movie_dune_two)
        self.assertEqual(status, "tier1_eligible")

    async def test_run_missing_movie_search_tier1_match(self):
        """Tier 1: clean title/year match automatically grabbed with 0 AI tokens."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        movies_mock = [
            {
                "id": 55,
                "title": "Inception",
                "cleanTitle": "inception",
                "year": 2010,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
            }
        ]

        releases_mock = [
            {
                "guid": "guid-55-tier1",
                "title": "Inception.2010.1080p.BluRay.x264",
                "size": 4 * 1024 * 1024 * 1024,
                "approved": True,
                "rejections": [],
                "indexerId": 3,
                "protocol": "torrent",
                "seeders": 15,
            }
        ]

        self.client.get_all_movies = AsyncMock(return_value=movies_mock)
        self.client.get_movie_releases = AsyncMock(return_value=releases_mock)
        self.client.grab_release = AsyncMock(return_value={"status": "ok"})

        grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
        self.assertEqual(grabbed, 1)
        self.client.grab_release.assert_called_once()
        call_kwargs = self.client.grab_release.call_args[1]
        self.assertEqual(call_kwargs["guid"], "guid-55-tier1")
        self.assertEqual(call_kwargs["indexer_id"], 3)
        # AI provider should not be called because Tier 1 succeeded!
        self.mock_ai.evaluate_missing_movie.assert_not_called()

    async def test_run_missing_movie_search_tier2_ai_match(self):
        """Tier 2: ambiguous title evaluated and approved by AI provider."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        movies_mock = [
            {
                "id": 77,
                "title": "Dune Part Two",
                "cleanTitle": "duneparttwo",
                "year": 2024,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
            }
        ]

        # Candidate release does not have exact title match (e.g. Roman numeral 'II')
        releases_mock = [
            {
                "guid": "guid-77-tier2",
                "title": "Dune.II.2024.IMAX.1080p.WEB-DL",
                "size": 3 * 1024 * 1024 * 1024,
                "approved": False,
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
                "protocol": "torrent",
                "seeders": 25,
            }
        ]

        self.client.get_all_movies = AsyncMock(return_value=movies_mock)
        self.client.get_movie_releases = AsyncMock(return_value=releases_mock)
        self.client.grab_release = AsyncMock(return_value={"status": "ok"})

        self.mock_ai.evaluate_missing_movie = AsyncMock(
            return_value=BackfillPackMatchResult(
                matched_guid="guid-77-tier2",
                confidence=0.95,
                reasoning="Dune II corresponds to Dune Part Two (2024).",
                model_name="MockAI",
            )
        )

        grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
        self.assertEqual(grabbed, 1)
        self.mock_ai.evaluate_missing_movie.assert_called_once()
        self.client.grab_release.assert_called_once()
        call_kwargs = self.client.grab_release.call_args[1]
        self.assertEqual(call_kwargs["guid"], "guid-77-tier2")
        self.assertEqual(call_kwargs["indexer_id"], 4)

    async def test_run_missing_movie_search_tier2_ranks_before_slicing_and_passes_metadata(self):
        """Tier 2 candidates are ranked before [:25] slicing and include language/rejection metadata."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        movies_mock = [
            {
                "id": 88,
                "title": "Dune Part Two",
                "cleanTitle": "duneparttwo",
                "originalLanguage": {"name": "English"},
                "year": 2024,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
                "alternateTitles": [{"title": "Dune II"}, None],
            }
        ]

        # Build 30 low-ranked candidates + 1 high-ranked candidate at index 30 (beyond [:25] if unsorted)
        releases_mock = [
            {
                "guid": f"guid-low-{i}",
                "title": f"Dune.II.2024.720p.WEB-DL.v{i}",
                "size": 2 * 1024 * 1024 * 1024,
                "approved": False,
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
                "protocol": "torrent",
                "seeders": 5,
                "customFormatScore": 0,
                "qualityWeight": 5,
                "quality": {"quality": {"name": "WEBDL-720p"}},
                "languages": [{"name": "English"}],
            }
            for i in range(30)
        ]
        releases_mock.append(
            {
                "guid": "guid-best-beyond-25",
                "title": "Dune.II.2024.2160p.REMUX",
                "size": 20 * 1024 * 1024 * 1024,
                "approved": False,
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
                "protocol": "torrent",
                "seeders": 80,
                "customFormatScore": 500,
                "qualityWeight": 25,
                "quality": {"quality": {"name": "Remux-2160p"}},
                "languages": [{"name": "English"}],
            }
        )

        self.client.get_all_movies = AsyncMock(return_value=movies_mock)
        self.client.get_movie_releases = AsyncMock(return_value=releases_mock)
        self.client.grab_release = AsyncMock(return_value={"status": "ok"})
        self.mock_ai.evaluate_missing_movie = AsyncMock(
            return_value=BackfillPackMatchResult(
                matched_guid="guid-best-beyond-25",
                confidence=0.96,
                reasoning="Top ranked Remux match.",
                model_name="MockAI",
            )
        )

        grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
        self.assertEqual(grabbed, 1)
        movie_info_arg, candidates_arg = self.mock_ai.evaluate_missing_movie.call_args[0]
        self.assertEqual(movie_info_arg["originalLanguage"], "English")
        self.assertEqual(movie_info_arg["aliases"], ["Dune II"])
        self.assertEqual(len(candidates_arg), 25)
        self.assertEqual(candidates_arg[0]["guid"], "guid-best-beyond-25")
        self.assertEqual(candidates_arg[0]["languages"], ["English"])
        self.assertEqual(candidates_arg[0]["rejections"], ["unknown movie"])

    async def test_automation_worker_loop_handles_movie_search_event(self):
        """Worker loop responds to movie_search_event and triggers search."""
        cfg = AppConfig()
        cfg.radarr.enabled = True
        cfg.radarr.missing_movie_search.enabled = True
        cfg.radarr.missing_movie_search.cron = "0 3 * * *"

        mock_radarr = MagicMock()
        mock_radarr.run_missing_movie_search = AsyncMock(return_value=1)

        state = {
            "radarr_client": mock_radarr,
            "ai_provider": self.mock_ai,
        }

        backfill_event = asyncio.Event()
        episode_retry_event = asyncio.Event()
        movie_search_event = asyncio.Event()
        movie_search_event.set()  # Manual trigger

        import src.main as main_mod
        main_mod.running = True

        async def stop_after_brief():
            await asyncio.sleep(0.05)
            main_mod.running = False
            movie_search_event.set()

        asyncio.create_task(stop_after_brief())

        await automation_worker_loop(
            backfill_event=backfill_event,
            episode_retry_event=episode_retry_event,
            movie_search_event=movie_search_event,
            state=state,
            config=cfg,
        )

        mock_radarr.run_missing_movie_search.assert_called_once()

    def test_radarr_movie_search_and_extraction_env_overrides(self):
        """Verify RADARR_MOVIE_SEARCH_* and EXTRACTION_STAGING_SUFFIX env vars override defaults."""
        env_vars = {
            "RADARR_MOVIE_SEARCH_ENABLED": "true",
            "RADARR_MOVIE_SEARCH_CRON": "15 4 * * *",
            "RADARR_MOVIE_SEARCH_MIN_RELEASE_DELAY_DAYS": "3",
            "RADARR_MOVIE_SEARCH_MAX_MOVIES_PER_RUN": "12",
            "RADARR_MOVIE_SEARCH_COOLDOWN_DAYS": "14",
            "RADARR_MOVIE_SEARCH_MIN_SEEDERS": "3",
            "RADARR_MOVIE_SEARCH_MIN_CUSTOM_FORMAT_SCORE": "-500",
            "EXTRACTION_STAGING_SUFFIX": "_unpacked",
        }
        with patch.dict("os.environ", env_vars, clear=False):
            loaded = load_config("/tmp/nonexistent_aimportarr_test_config.yml")
            self.assertTrue(loaded.radarr.missing_movie_search.enabled)
            self.assertEqual(loaded.radarr.missing_movie_search.cron, "15 4 * * *")
            self.assertEqual(loaded.radarr.missing_movie_search.min_release_delay_days, 3)
            self.assertEqual(loaded.radarr.missing_movie_search.max_movies_per_run, 12)
            self.assertEqual(loaded.radarr.missing_movie_search.movie_cooldown_days, 14)
            self.assertEqual(loaded.radarr.missing_movie_search.min_seeders, 3)
            self.assertEqual(loaded.radarr.missing_movie_search.min_custom_format_score, -500)
            self.assertEqual(loaded.extraction.staging_suffix, "_unpacked")

        with patch.dict("os.environ", {"RADARR_MOVIE_SEARCH_MIN_SEEDERS": "0", "RADARR_MOVIE_SEARCH_MIN_CUSTOM_FORMAT_SCORE": ""}, clear=False):
            loaded_zero = load_config("/tmp/nonexistent_aimportarr_test_config.yml")
            self.assertEqual(loaded_zero.radarr.missing_movie_search.min_seeders, 0)
            self.assertIsNone(loaded_zero.radarr.missing_movie_search.min_custom_format_score)

    def test_live_quality_profile_guard_and_group_ranking(self):
        """
        Verify Radarr's short-circuit on 'Unknown Movie' cannot bypass unchecked qualities
        or minFormatScore, 'Unable to parse release' is excluded from Tier 2, and ranking
        respects profile group tiers before Custom Format score.
        """
        profile_9 = {
            "id": 9,
            "name": "Efficient 1080p",
            "minFormatScore": -200,
            "items": [
                {"quality": {"id": 0, "name": "Unknown"}, "items": [], "allowed": False},
                {"quality": {"id": 25, "name": "CAM"}, "items": [], "allowed": False},
                {"quality": {"id": 1, "name": "SDTV"}, "items": [], "allowed": False},
                {"quality": {"id": 31, "name": "Remux-2160p"}, "items": [], "allowed": False},
                {"quality": {"id": 9, "name": "HDTV-1080p"}, "items": [], "allowed": True},
                {
                    "id": 1001,
                    "name": "1080p",
                    "allowed": True,
                    "items": [
                        {"quality": {"id": 3, "name": "WEBDL-1080p"}, "items": [], "allowed": True},
                        {"quality": {"id": 7, "name": "Bluray-1080p"}, "items": [], "allowed": True},
                        {"quality": {"id": 30, "name": "Remux-1080p"}, "items": [], "allowed": True},
                    ],
                },
            ],
        }
        rules = self.client.parse_quality_profile_rules(profile_9)
        self.assertEqual(rules["allowed_quality_ids"], {9, 3, 7, 30})
        self.assertEqual(rules["min_format_score"], -200)
        self.assertLess(rules["quality_group_ranks"][9], rules["quality_group_ranks"][3])
        self.assertEqual(rules["quality_group_ranks"][3], rules["quality_group_ranks"][7])
        self.assertEqual(rules["quality_group_ranks"][7], rules["quality_group_ranks"][30])

        movie = {"id": 301, "title": "Dune Part Two", "cleanTitle": "duneparttwo", "qualityProfileId": 9}
        base_unknown = {
            "title": "Dune.II.2024.Release",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 10,
            "customFormatScore": 0,
            "rejections": ["Unknown Movie. Unable to match to correct movie using release title."],
        }

        # Disallowed qualities short-circuited by 'Unknown Movie' -> rejected
        for qid, qname in [(1, "SDTV"), (25, "CAM"), (31, "Remux-2160p"), (0, "Unknown")]:
            rel = {**base_unknown, "quality": {"quality": {"id": qid, "name": qname}}}
            self.assertEqual(
                self.client.classify_movie_release(rel, movie, quality_profile=profile_9),
                "rejected",
                f"Expected rejected for disallowed quality {qname}",
            )

        # 'Unable to parse release' excluded from Tier 2 even with an allowed quality
        rel_unparseable = {
            **base_unknown,
            "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
            "rejections": ["Unable to parse release"],
        }
        self.assertEqual(
            self.client.classify_movie_release(rel_unparseable, movie, quality_profile=profile_9),
            "rejected",
        )

        # Allowed quality with CF below profile minFormatScore (-10000 < -200) -> rejected
        rel_bad_cf = {
            **base_unknown,
            "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
            "customFormatScore": -10000,
        }
        self.assertEqual(
            self.client.classify_movie_release(rel_bad_cf, movie, quality_profile=profile_9),
            "rejected",
        )

        # Allowed WEBDL-1080p (cf=0) and fallback Remux-1080p (cf=-100 >= -200) -> tier2_candidate
        rel_web = {**base_unknown, "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}}, "customFormatScore": 0}
        rel_remux = {**base_unknown, "quality": {"quality": {"id": 30, "name": "Remux-1080p"}}, "customFormatScore": -100}
        self.assertEqual(
            self.client.classify_movie_release(rel_web, movie, quality_profile=profile_9),
            "tier2_candidate",
        )
        self.assertEqual(
            self.client.classify_movie_release(rel_remux, movie, quality_profile=profile_9),
            "tier2_candidate",
        )

        # Cross-tier ranking: WEBDL-1080p (cf=0) outranks HDTV-1080p (cf=250)
        rel_hdtv = {
            **base_unknown,
            "quality": {"quality": {"id": 9, "name": "HDTV-1080p"}},
            "customFormatScore": 250,
            "qualityWeight": 1601,
        }
        rel_web_ranked = {**rel_web, "qualityWeight": 1701}
        rel_bd_ranked = {
            **base_unknown,
            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
            "customFormatScore": 250,
            "qualityWeight": 1801,
        }
        rel_remux_ranked = {**rel_remux, "qualityWeight": 1901}
        self.assertGreater(
            self.client._rank_movie_release(rel_web_ranked, quality_profile=profile_9),
            self.client._rank_movie_release(rel_hdtv, quality_profile=profile_9),
        )
        # Within same 1080p group: CF score breaks ties (Bluray +250 > WEBDL 0 > Remux -100)
        self.assertGreater(
            self.client._rank_movie_release(rel_bd_ranked, quality_profile=profile_9),
            self.client._rank_movie_release(rel_web_ranked, quality_profile=profile_9),
        )
        self.assertGreater(
            self.client._rank_movie_release(rel_web_ranked, quality_profile=profile_9),
            self.client._rank_movie_release(rel_remux_ranked, quality_profile=profile_9),
        )

    def test_grouped_children_allowed_false_and_positive_min_format_score(self):
        """
        Radarr v3 edge cases:
        1. Child items inside an `allowed: True` group often carry `allowed: False`
           and must still be treated as allowed with the parent group's rank.
        2. Profiles with positive `minFormatScore` must not reject unevaluated
           'Unknown Movie' candidates (customFormatScore=0, customFormats=[]),
           while still rejecting evaluated sub-minimum CF scores.
        """
        profile_trash = {
            "id": 10,
            "name": "[Anime] SQP-1080p",
            "minFormatScore": 100,
            "items": [
                {"quality": {"id": 9, "name": "HDTV-1080p"}, "items": [], "allowed": True},
                {
                    "id": 1001,
                    "name": "WEB 1080p",
                    "allowed": True,
                    "items": [
                        {"quality": {"id": 3, "name": "WEBDL-1080p"}, "items": [], "allowed": False},
                        {"quality": {"id": 15, "name": "WEBRip-1080p"}, "items": [], "allowed": False},
                    ],
                },
            ],
        }
        rules = self.client.parse_quality_profile_rules(profile_trash)
        self.assertEqual(rules["allowed_quality_ids"], {9, 3, 15})
        self.assertEqual(rules["quality_group_ranks"][3], rules["quality_group_ranks"][15])
        self.assertGreater(rules["quality_group_ranks"][3], rules["quality_group_ranks"][9])

        movie = {"id": 302, "title": "Suzume", "cleanTitle": "suzume", "qualityProfileId": 10}
        rel_hdtv = {
            "title": "Suzume.no.Tojimari.2022.1080p.HDTV",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 10,
            "customFormatScore": 0,
            "customFormats": [],
            "quality": {"quality": {"id": 9, "name": "HDTV-1080p"}},
            "qualityWeight": 1601,
            "rejections": ["Unknown Movie"],
        }
        rel_web_unevaluated = {
            **rel_hdtv,
            "title": "Suzume.no.Tojimari.2022.1080p.WEB-DL",
            "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
            "qualityWeight": 1701,
        }
        # Grouped child with allowed: False passes Tier 2 even when minFormatScore=100 & CFs unevaluated
        self.assertEqual(
            self.client.classify_movie_release(rel_web_unevaluated, movie, quality_profile=profile_trash),
            "tier2_candidate",
        )
        # Grouped child keeps parent group rank and outranks ungrouped HDTV-1080p
        self.assertGreater(
            self.client._rank_movie_release(rel_web_unevaluated, quality_profile=profile_trash),
            self.client._rank_movie_release(rel_hdtv, quality_profile=profile_trash),
        )
        # Evaluated sub-minimum CF scores are still rejected
        rel_eval_low = {**rel_web_unevaluated, "customFormatScore": 50, "customFormats": [{"name": "SomeCF"}]}
        rel_eval_neg = {**rel_web_unevaluated, "customFormatScore": -10000, "customFormats": []}
        self.assertEqual(
            self.client.classify_movie_release(rel_eval_low, movie, quality_profile=profile_trash),
            "rejected",
        )
        self.assertEqual(
            self.client.classify_movie_release(rel_eval_neg, movie, quality_profile=profile_trash),
            "rejected",
        )

    async def test_run_missing_movie_search_filters_tier2_using_live_quality_profile(self):
        """End-to-end: disallowed SDTV/Remux-2160p 'Unknown Movie' releases are dropped before AI."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        profile_9 = {
            "id": 9,
            "name": "Efficient 1080p",
            "minFormatScore": -200,
            "items": [
                {"quality": {"id": 1, "name": "SDTV"}, "items": [], "allowed": False},
                {"quality": {"id": 31, "name": "Remux-2160p"}, "items": [], "allowed": False},
                {
                    "id": 1001,
                    "name": "1080p",
                    "allowed": True,
                    "items": [
                        {"quality": {"id": 3, "name": "WEBDL-1080p"}, "items": [], "allowed": True},
                    ],
                },
            ],
        }
        movies_mock = [
            {
                "id": 99,
                "title": "Dune Part Two",
                "cleanTitle": "duneparttwo",
                "year": 2024,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
                "qualityProfileId": 9,
            }
        ]
        releases_mock = [
            {
                "guid": "guid-sdtv",
                "title": "Dune.II.2024.SDTV",
                "size": 1024 * 1024 * 1024,
                "approved": False,
                "protocol": "torrent",
                "seeders": 50,
                "customFormatScore": 0,
                "quality": {"quality": {"id": 1, "name": "SDTV"}},
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
            },
            {
                "guid": "guid-4k-remux",
                "title": "Dune.II.2024.2160p.REMUX",
                "size": 50 * 1024 * 1024 * 1024,
                "approved": False,
                "protocol": "torrent",
                "seeders": 80,
                "customFormatScore": 0,
                "quality": {"quality": {"id": 31, "name": "Remux-2160p"}},
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
            },
            {
                "guid": "guid-web-1080p",
                "title": "Dune.II.2024.1080p.WEB-DL",
                "size": 6 * 1024 * 1024 * 1024,
                "approved": False,
                "protocol": "torrent",
                "seeders": 20,
                "customFormatScore": 0,
                "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
                "rejections": ["Unknown Movie"],
                "indexerId": 4,
            },
        ]

        self.client.get_all_movies = AsyncMock(return_value=movies_mock)
        self.client.get_quality_profiles = AsyncMock(return_value={9: profile_9})
        self.client.get_movie_releases = AsyncMock(return_value=releases_mock)
        self.client.grab_release = AsyncMock(return_value={"status": "ok"})
        self.mock_ai.evaluate_missing_movie = AsyncMock(
            return_value=BackfillPackMatchResult(
                matched_guid="guid-web-1080p",
                confidence=0.95,
                reasoning="Allowed 1080p match.",
                model_name="MockAI",
            )
        )

        grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
        self.assertEqual(grabbed, 1)
        self.client.get_quality_profiles.assert_called_once()
        _, candidates_arg = self.mock_ai.evaluate_missing_movie.call_args[0]
        self.assertEqual([c["guid"] for c in candidates_arg], ["guid-web-1080p"])
        self.assertEqual(self.client.grab_release.call_args[1]["guid"], "guid-web-1080p")

    async def test_r1_get_quality_profiles_skips_malformed_entries(self):
        """R1: get_quality_profiles() skips malformed entries (e.g. id='bad') while retaining valid profiles."""
        self.client._get = AsyncMock(
            return_value=[
                {"id": "bad", "name": "Malformed Profile"},
                {"id": None, "name": "Missing ID Profile"},
                "not-a-dict",
                {"id": 9, "name": "Efficient 1080p", "items": []},
                {"id": "12", "name": "4K Profile", "items": []},
            ]
        )
        profiles = await self.client.get_quality_profiles()
        self.assertEqual(set(profiles.keys()), {9, 12})
        self.assertEqual(profiles[9]["name"], "Efficient 1080p")
        self.assertEqual(profiles[12]["name"], "4K Profile")

        # Non-list or exception returns {}
        self.client._get = AsyncMock(return_value={"unexpected": True})
        self.assertEqual(await self.client.get_quality_profiles(), {})

        self.client._get = AsyncMock(side_effect=RuntimeError("API down"))
        self.assertEqual(await self.client.get_quality_profiles(), {})

    def test_r1_classify_movie_release_fail_closed_when_quality_profile_missing(self):
        """R1: classify_movie_release fails closed for Tier 2 when qualityProfileId is set & quality_profile=None."""
        rel_tier1_approved = {
            "title": "Dune.Part.Two.2024.1080p.WEB-DL",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": True,
            "protocol": "torrent",
            "seeders": 10,
            "rejections": [],
        }
        rel_tier1_cutoff = {
            "title": "Dune.Part.Two.2024.1080p.WEB-DL",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 10,
            "rejections": ["Existing file on disk has equal or higher quality"],
        }
        rel_tier2_unknown = {
            "title": "Dune.II.2024.1080p.WEB-DL",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 10,
            "rejections": ["Unknown Movie"],
        }

        movie_with_pid = {
            "id": 401,
            "title": "Dune: Part Two",
            "cleanTitle": "duneparttwo",
            "qualityProfileId": 9,
        }
        # Tier 1 still passes even when quality_profile is unavailable
        self.assertEqual(
            self.client.classify_movie_release(rel_tier1_approved, movie_with_pid, quality_profile=None),
            "tier1_eligible",
        )
        self.assertEqual(
            self.client.classify_movie_release(rel_tier1_cutoff, movie_with_pid, quality_profile=None),
            "tier1_eligible",
        )
        # Tier 2 fails closed when qualityProfileId is set & quality_profile=None
        self.assertEqual(
            self.client.classify_movie_release(rel_tier2_unknown, movie_with_pid, quality_profile=None),
            "rejected",
        )

        # Synthetic tests omitting qualityProfileId preserve backward compatibility
        movie_without_pid = {
            "id": 402,
            "title": "Dune: Part Two",
            "cleanTitle": "duneparttwo",
        }
        self.assertEqual(
            self.client.classify_movie_release(rel_tier2_unknown, movie_without_pid, quality_profile=None),
            "tier2_candidate",
        )

    async def test_r1_run_missing_movie_search_skips_tier2_when_profile_unavailable(self):
        """R1: run_missing_movie_search skips Tier 2 AI & grab when profile is unavailable, while Tier 1 still grabs."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        movie_tier2_only = {
            "id": 410,
            "title": "Dune Part Two",
            "cleanTitle": "duneparttwo",
            "year": 2024,
            "monitored": True,
            "hasFile": False,
            "digitalRelease": released_date,
            "qualityProfileId": 9,
        }
        movie_has_tier1 = {
            "id": 411,
            "title": "Inception",
            "cleanTitle": "inception",
            "year": 2010,
            "monitored": True,
            "hasFile": False,
            "digitalRelease": released_date,
            "qualityProfileId": 9,
        }

        releases_by_movie = {
            410: [
                {
                    "guid": "guid-410-tier2",
                    "title": "Dune.II.2024.1080p.WEB-DL",
                    "size": 4 * 1024 * 1024 * 1024,
                    "approved": False,
                    "protocol": "torrent",
                    "seeders": 20,
                    "rejections": ["Unknown Movie"],
                    "indexerId": 4,
                }
            ],
            411: [
                {
                    "guid": "guid-411-tier2",
                    "title": "Inception.Special.Cut.2010.1080p.WEB-DL",
                    "size": 4 * 1024 * 1024 * 1024,
                    "approved": False,
                    "protocol": "torrent",
                    "seeders": 20,
                    "rejections": ["Unknown Movie"],
                    "indexerId": 4,
                },
                {
                    "guid": "guid-411-tier1",
                    "title": "Inception.2010.1080p.BluRay.x264",
                    "size": 4 * 1024 * 1024 * 1024,
                    "approved": True,
                    "protocol": "torrent",
                    "seeders": 20,
                    "rejections": [],
                    "indexerId": 4,
                },
            ],
        }

        for profiles_return in ({}, {1: {"id": 1, "name": "Other", "items": []}}):
            with self.subTest(profiles_return=profiles_return):
                self.client._attempted_movie_retry_keys.clear()
                self.mock_ai.evaluate_missing_movie.reset_mock()
                self.client.get_all_movies = AsyncMock(return_value=[movie_tier2_only, movie_has_tier1])
                self.client.get_quality_profiles = AsyncMock(return_value=profiles_return)
                self.client.get_movie_releases = AsyncMock(side_effect=lambda mid: releases_by_movie[mid])
                self.client.grab_release = AsyncMock(return_value=True)

                grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
                self.assertEqual(grabbed, 1)
                self.mock_ai.evaluate_missing_movie.assert_not_called()
                self.client.grab_release.assert_called_once()
                self.assertEqual(self.client.grab_release.call_args[1]["guid"], "guid-411-tier1")

    def test_r2_empty_allowed_quality_ids_rejects_tier2(self):
        """R2: classify_movie_release rejects Tier 2 'Unknown Movie' when allowed_quality_ids is empty."""
        movie = {
            "id": 420,
            "title": "Dune Part Two",
            "cleanTitle": "duneparttwo",
            "qualityProfileId": 9,
        }
        rel_unknown = {
            "title": "Dune.II.2024.1080p.WEB-DL",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 15,
            "customFormatScore": 0,
            "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
            "rejections": ["Unknown Movie"],
        }
        empty_profiles = [
            {"id": 9, "name": "All Disallowed", "items": [{"quality": {"id": 3}, "allowed": False}]},
            {"id": 9, "name": "Empty Items", "items": []},
        ]
        for profile in empty_profiles:
            with self.subTest(profile=profile["name"]):
                rules = self.client.parse_quality_profile_rules(profile)
                self.assertEqual(rules["allowed_quality_ids"], set())
                self.assertEqual(
                    self.client.classify_movie_release(rel_unknown, movie, quality_profile=profile),
                    "rejected",
                )

    async def test_r3_1_malformed_release_fields_do_not_raise(self):
        """R3.1: malformed string/bool release fields degrade safely without ValueError/TypeError."""
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        movie = {
            "id": 430,
            "title": "Dune Part Two",
            "cleanTitle": "duneparttwo",
            "year": 2024,
            "monitored": True,
            "hasFile": False,
            "digitalRelease": released_date,
        }
        malformed_small = {
            "guid": "guid-malformed-small",
            "title": "Dune.II.2024.1080p.WEB-DL",
            "size": "invalid",
            "seeders": "N/A",
            "customFormatScore": "bad",
            "qualityWeight": "",
            "approved": False,
            "protocol": "torrent",
            "rejections": ["Unknown Movie"],
            "indexerId": 4,
        }
        malformed_tier2_usenet = {
            "guid": "guid-malformed-tier2",
            "title": "Dune.II.2024.1080p.WEB-DL",
            "size": 4 * 1024 * 1024 * 1024,
            "seeders": "N/A",
            "customFormatScore": "bad",
            "qualityWeight": "",
            "approved": False,
            "protocol": "usenet",
            "rejections": ["Unknown Movie"],
            "indexerId": 4,
        }
        malformed_bools = {
            "guid": "guid-malformed-bools",
            "title": "Dune.II.2024.1080p.WEB-DL",
            "size": True,
            "seeders": False,
            "customFormatScore": True,
            "qualityWeight": {},
            "approved": False,
            "protocol": "torrent",
            "rejections": ["Unknown Movie"],
            "indexerId": 4,
        }

        self.assertEqual(self.client.classify_movie_release(malformed_small, movie), "rejected")
        self.assertEqual(self.client.classify_movie_release(malformed_bools, movie), "rejected")
        self.assertEqual(self.client.classify_movie_release(malformed_tier2_usenet, movie), "tier2_candidate")

        for rel in (malformed_small, malformed_tier2_usenet, malformed_bools):
            rank = self.client._rank_movie_release(rel)
            self.assertIsInstance(rank, tuple)
            self.assertTrue(all(isinstance(x, int) for x in rank))

        self.client.get_all_movies = AsyncMock(return_value=[movie])
        self.client.get_movie_releases = AsyncMock(
            return_value=[malformed_small, malformed_bools, malformed_tier2_usenet]
        )
        self.client.grab_release = AsyncMock(return_value=True)
        self.mock_ai.evaluate_missing_movie = AsyncMock(
            return_value=BackfillPackMatchResult(
                matched_guid="guid-malformed-tier2",
                confidence=0.95,
                reasoning="Matched despite malformed numeric fields.",
                model_name="MockAI",
            )
        )

        grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai)
        self.assertEqual(grabbed, 1)
        _, candidates_arg = self.mock_ai.evaluate_missing_movie.call_args[0]
        self.assertEqual(len(candidates_arg), 1)
        self.assertEqual(candidates_arg[0]["customFormatScore"], 0)
        self.assertEqual(candidates_arg[0]["qualityWeight"], 0)
        self.assertEqual(candidates_arg[0]["seeders"], 0)

    async def test_r3_2_grab_release_handles_httpx_errors_and_continues(self):
        """R3.2: grab_release catches httpx exceptions, sets _last_grab_error, and run_missing_movie_search continues."""
        for exc in (
            httpx.TimeoutException("read timed out"),
            httpx.ConnectError("connection refused"),
            httpx.RequestError("network failure"),
        ):
            with self.subTest(exc_type=type(exc).__name__):
                mock_http_client = MagicMock()
                mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
                mock_http_client.__aexit__ = AsyncMock(return_value=False)
                mock_http_client.post = AsyncMock(side_effect=exc)

                with patch("src.radarr.httpx.AsyncClient", return_value=mock_http_client):
                    ok = await self.client.grab_release(
                        guid="guid-err",
                        indexer_id=4,
                        movie_id=101,
                        dry_run=False,
                        title="Failing.Movie.2024.1080p",
                    )
                self.assertFalse(ok)
                self.assertTrue(self.client._last_grab_error)

        # End-to-end: movie 1 grab raises TimeoutException -> recorded as 'failed', movie 2 still grabs
        now = datetime.now(timezone.utc)
        released_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")
        movies_mock = [
            {
                "id": 441,
                "title": "Movie One",
                "cleanTitle": "movieone",
                "year": 2024,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
            },
            {
                "id": 442,
                "title": "Movie Two",
                "cleanTitle": "movietwo",
                "year": 2024,
                "monitored": True,
                "hasFile": False,
                "digitalRelease": released_date,
            },
        ]
        releases_by_movie = {
            441: [
                {
                    "guid": "guid-441",
                    "title": "Movie.One.2024.1080p.WEB-DL",
                    "size": 3 * 1024 * 1024 * 1024,
                    "approved": True,
                    "protocol": "torrent",
                    "seeders": 10,
                    "rejections": [],
                    "indexerId": 3,
                }
            ],
            442: [
                {
                    "guid": "guid-442",
                    "title": "Movie.Two.2024.1080p.WEB-DL",
                    "size": 3 * 1024 * 1024 * 1024,
                    "approved": True,
                    "protocol": "torrent",
                    "seeders": 10,
                    "rejections": [],
                    "indexerId": 3,
                }
            ],
        }

        resp_ok = MagicMock()
        resp_ok.status_code = 201
        mock_http_client = MagicMock()
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)
        mock_http_client.post = AsyncMock(
            side_effect=[httpx.TimeoutException("Radarr grab timeout"), resp_ok]
        )

        self.client._attempted_movie_retry_keys.clear()
        self.client.get_all_movies = AsyncMock(return_value=movies_mock)
        self.client.get_movie_releases = AsyncMock(side_effect=lambda mid: releases_by_movie[mid])

        with patch("src.radarr.httpx.AsyncClient", return_value=mock_http_client), \
             patch.object(metrics, "record_processed_item", wraps=metrics.record_processed_item) as spy_rec:
            grabbed = await self.client.run_missing_movie_search(ai_provider=self.mock_ai, dry_run=False)

        self.assertEqual(grabbed, 1)
        recorded_statuses = {c.kwargs["title"]: c.kwargs["status"] for c in spy_rec.call_args_list}
        self.assertEqual(recorded_statuses.get("Movie One (2024)"), "failed")
        self.assertEqual(recorded_statuses.get("Movie Two (2024)"), "imported")
        self.assertEqual(metrics.get_summary()["tasks"]["missing_movie_search"]["state"], "idle")

    def test_r3_3_is_movie_eligible_for_search_naive_now_utc(self):
        """R3.3: is_movie_eligible_for_search accepts timezone-naive now_utc without TypeError."""
        naive_now = datetime(2026, 6, 1, 12, 0)

        movie_digital_past = {
            "id": 451,
            "title": "Digital Past",
            "monitored": True,
            "hasFile": False,
            "digitalRelease": "2026-05-25T00:00:00Z",
        }
        movie_digital_grace = {
            "id": 452,
            "title": "Digital Grace",
            "monitored": True,
            "hasFile": False,
            "digitalRelease": "2026-06-01T06:00:00Z",
        }
        movie_in_cinemas = {
            "id": 453,
            "title": "In Cinemas",
            "monitored": True,
            "hasFile": False,
            "status": "inCinemas",
            "minimumAvailability": "inCinemas",
            "isAvailable": True,
            "inCinemas": "2026-05-20",
        }

        self.assertTrue(
            self.client.is_movie_eligible_for_search(movie_digital_past, min_release_delay_days=1, now_utc=naive_now)
        )
        self.assertFalse(
            self.client.is_movie_eligible_for_search(movie_digital_grace, min_release_delay_days=1, now_utc=naive_now)
        )
        self.assertTrue(
            self.client.is_movie_eligible_for_search(movie_in_cinemas, min_release_delay_days=1, now_utc=naive_now)
        )

    def test_r3_4_invalid_min_custom_format_score_config_handling(self):
        """R3.4: load_config and update_config_from_dict handle invalid min_custom_format_score safely."""
        cfg = AppConfig()
        cfg.radarr.missing_movie_search.min_custom_format_score = -250

        # Invalid values must not raise ValueError and must preserve prior value
        for invalid_val in ("not-an-int", True, False):
            with self.subTest(invalid_val=invalid_val):
                update_config_from_dict(
                    cfg,
                    {"radarr": {"missing_movie_search": {"min_custom_format_score": invalid_val}}},
                )
                self.assertEqual(cfg.radarr.missing_movie_search.min_custom_format_score, -250)

        # Valid values: 0, -500, "" -> None, None
        update_config_from_dict(cfg, {"radarr": {"missing_movie_search": {"min_custom_format_score": 0}}})
        self.assertEqual(cfg.radarr.missing_movie_search.min_custom_format_score, 0)

        update_config_from_dict(cfg, {"radarr": {"missing_movie_search": {"min_custom_format_score": -500}}})
        self.assertEqual(cfg.radarr.missing_movie_search.min_custom_format_score, -500)

        update_config_from_dict(cfg, {"radarr": {"missing_movie_search": {"min_custom_format_score": ""}}})
        self.assertIsNone(cfg.radarr.missing_movie_search.min_custom_format_score)

        update_config_from_dict(cfg, {"radarr": {"missing_movie_search": {"min_custom_format_score": -100}}})
        update_config_from_dict(cfg, {"radarr": {"missing_movie_search": {"min_custom_format_score": None}}})
        self.assertIsNone(cfg.radarr.missing_movie_search.min_custom_format_score)

        # load_config from YAML with invalid and valid values
        with tempfile.TemporaryDirectory() as td:
            for yaml_val, expected in [
                ('"not-an-int"', None),
                ("true", None),
                ("0", 0),
                ("-500", -500),
                ('""', None),
            ]:
                cfg_file = Path(td) / "cfg.yml"
                cfg_file.write_text(
                    f"radarr:\n  missing_movie_search:\n    min_custom_format_score: {yaml_val}\n",
                    encoding="utf-8",
                )
                with patch.dict("os.environ", {}, clear=False):
                    loaded = load_config(str(cfg_file))
                self.assertEqual(loaded.radarr.missing_movie_search.min_custom_format_score, expected)


if __name__ == "__main__":
    unittest.main()
