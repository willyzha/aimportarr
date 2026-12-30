import unittest
import asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, AsyncMock, patch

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

        d = config_to_dict(cfg)
        self.assertTrue(d["radarr"]["missing_movie_search"]["enabled"])
        self.assertEqual(d["radarr"]["missing_movie_search"]["cron"], "0 4 * * *")
        self.assertEqual(d["radarr"]["missing_movie_search"]["min_release_delay_days"], 2)
        self.assertEqual(d["radarr"]["missing_movie_search"]["max_movies_per_run"], 10)
        self.assertEqual(d["radarr"]["missing_movie_search"]["movie_cooldown_days"], 14)

        # Test update_config_from_dict
        update_config_from_dict(cfg, {
            "radarr": {
                "missing_movie_search": {
                    "enabled": False,
                    "cron": "0 5 * * *",
                    "max_movies_per_run": 3,
                }
            }
        })
        self.assertFalse(cfg.radarr.missing_movie_search.enabled)
        self.assertEqual(cfg.radarr.missing_movie_search.cron, "0 5 * * *")
        self.assertEqual(cfg.radarr.missing_movie_search.max_movies_per_run, 3)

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

        # 5. Recent theatrical movie (inCinemas 10d ago, no digital release) -> eligible
        ten_days_ago = (now - timedelta(days=10)).strftime("%Y-%m-%d")
        movie_theatrical = {
            "id": 103,
            "title": "Theatrical Movie",
            "monitored": True,
            "hasFile": False,
            "inCinemas": ten_days_ago,
        }
        self.assertTrue(self.client.is_movie_eligible_for_search(movie_theatrical, min_release_delay_days=1))

        # 6. Brand-new theatrical movie (inCinemas 2d ago, < 7d CAM delay) -> ineligible
        two_days_ago = (now - timedelta(days=2)).strftime("%Y-%m-%d")
        movie_too_new = {**movie_theatrical, "id": 104, "inCinemas": two_days_ago}
        self.assertFalse(self.client.is_movie_eligible_for_search(movie_too_new, min_release_delay_days=1))

    def test_cam_and_quality_guardrails(self):
        now = datetime.now(timezone.utc)
        in_cinemas_10d = (now - timedelta(days=10)).strftime("%Y-%m-%d")
        digital_2d = (now - timedelta(days=2)).strftime("%Y-%m-%d")

        theatrical_movie = {
            "id": 201,
            "title": "Wildwood",
            "cleanTitle": "wildwood",
            "originalLanguage": {"name": "English"},
            "inCinemas": in_cinemas_10d,
        }

        # Clean original-language CAM with >= 3 seeders during theatrical window -> tier1_eligible
        rel_cam_ok = {
            "title": "Wildwood.2026.1080p.HDCAM.ENG.x264-GROUP",
            "size": 2 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 5,
            "customFormatScore": 0,
            "quality": {"quality": {"name": "CAM"}},
            "languages": [{"name": "English"}],
            "rejections": ["CAM is not wanted in profile"],
        }
        self.assertEqual(self.client.classify_movie_release(rel_cam_ok, theatrical_movie), "tier1_eligible")

        # CAM for a movie whose digital release is already out -> rejected
        digital_movie = {**theatrical_movie, "digitalRelease": digital_2d}
        self.assertEqual(self.client.classify_movie_release(rel_cam_ok, digital_movie), "rejected")

        # Low-seeder torrent (seeders=1) -> rejected
        rel_low_seed = {**rel_cam_ok, "seeders": 1}
        self.assertEqual(self.client.classify_movie_release(rel_low_seed, theatrical_movie), "rejected")

        # Negative CF score (-10000) -> rejected
        rel_bad_cf = {**rel_cam_ok, "customFormatScore": -10000}
        self.assertEqual(self.client.classify_movie_release(rel_bad_cf, theatrical_movie), "rejected")

        # Fake pre-digital HDTV spam -> rejected
        rel_fake_hdtv = {
            "title": "Wildwood 2026 1080p HD h264 ETHEL",
            "size": 2 * 1024 * 1024 * 1024,
            "approved": True,
            "protocol": "torrent",
            "seeders": 10,
            "customFormatScore": 0,
            "quality": {"quality": {"name": "HDTV-1080p"}},
            "languages": [{"name": "English"}],
            "rejections": [],
        }
        self.assertEqual(self.client.classify_movie_release(rel_fake_hdtv, theatrical_movie), "rejected")

        # Old movie DVD fallback loop ("Behind the Planet of the Apes") -> rejected
        old_movie = {
            "id": 202,
            "title": "Behind the Planet of the Apes",
            "cleanTitle": "behindtheplanetoftheapes",
            "originalLanguage": {"name": "English"},
            "digitalRelease": "1999-01-01",
        }
        rel_dvd = {
            "title": "Behind the Planet of the Apes (1998) DvDrip",
            "size": 700 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 5,
            "customFormatScore": 0,
            "quality": {"quality": {"name": "DVD"}},
            "languages": [{"name": "English"}],
            "rejections": ["DVD is not wanted in profile"],
        }
        self.assertEqual(self.client.classify_movie_release(rel_dvd, old_movie), "rejected")

        # Hardcoded-sub / foreign-dub release ("Dune Part Three 1080p HC DCPRip [PT-BR Dub]") -> rejected
        dune_three = {
            "id": 203,
            "title": "Dune: Part Three",
            "cleanTitle": "dunepartthree",
            "originalLanguage": {"name": "English"},
            "inCinemas": in_cinemas_10d,
        }
        rel_hc_dub = {
            "title": "DUNE: PART THREE (2026) 1080p HC DCPRip AAC5 1 [PT-BR Dub]",
            "size": 3 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 12,
            "customFormatScore": 0,
            "quality": {"quality": {"name": "HDTV-1080p"}},
            "languages": [{"name": "Portuguese"}],
            "rejections": ["Hardcoded subtitles not wanted"],
        }
        self.assertEqual(self.client.classify_movie_release(rel_hc_dub, dune_three), "rejected")

        # Foreign-language only release (without HC) -> rejected
        rel_foreign = {
            "title": "Wildwood.2026.1080p.WEB-DL.FRENCH.x264",
            "size": 4 * 1024 * 1024 * 1024,
            "approved": False,
            "protocol": "torrent",
            "seeders": 10,
            "customFormatScore": 0,
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "languages": [{"name": "French"}],
            "rejections": ["Unknown Movie"],
        }
        self.assertEqual(self.client.classify_movie_release(rel_foreign, theatrical_movie), "rejected")

        # Spam release marker (1XBET) -> rejected
        rel_spam = {**rel_cam_ok, "title": "Wildwood.2026.1080p.HDCAM.1XBET"}
        self.assertEqual(self.client.classify_movie_release(rel_spam, theatrical_movie), "rejected")

        # Ranking: approved 1080p always outranks CAM even with lower seeders/size
        rel_1080 = {
            "title": "Wildwood.2026.1080p.WEB-DL.x265",
            "size": 5 * 1024 * 1024 * 1024,
            "approved": True,
            "seeders": 4,
            "customFormatScore": 250,
            "qualityWeight": 10,
            "quality": {"quality": {"name": "WEBDL-1080p"}},
        }
        rel_cam_big = {
            **rel_cam_ok,
            "seeders": 500,
            "customFormatScore": 0,
            "qualityWeight": 1,
            "size": 8 * 1024 * 1024 * 1024,
        }
        self.assertGreater(
            self.client._rank_movie_release(rel_1080),
            self.client._rank_movie_release(rel_cam_big),
        )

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
            "EXTRACTION_STAGING_SUFFIX": "_unpacked",
        }
        with patch.dict("os.environ", env_vars, clear=False):
            loaded = load_config("/tmp/nonexistent_aimportarr_test_config.yml")
            self.assertTrue(loaded.radarr.missing_movie_search.enabled)
            self.assertEqual(loaded.radarr.missing_movie_search.cron, "15 4 * * *")
            self.assertEqual(loaded.radarr.missing_movie_search.min_release_delay_days, 3)
            self.assertEqual(loaded.radarr.missing_movie_search.max_movies_per_run, 12)
            self.assertEqual(loaded.radarr.missing_movie_search.movie_cooldown_days, 14)
            self.assertEqual(loaded.extraction.staging_suffix, "_unpacked")


if __name__ == "__main__":
    unittest.main()
