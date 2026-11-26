import json
import sys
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
                    setattr(self, k, v)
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

from src.config import OllamaConfig
from src.ai.ollama import OllamaProvider
from src.ai.gemini import GeminiProvider


class OllamaChunkingAndReasoningTests(unittest.IsolatedAsyncioTestCase):
    def test_default_models(self):
        """Verify Ollama default model upgraded to qwen2.5:7b across config and provider."""
        cfg = OllamaConfig()
        self.assertEqual(cfg.model, "qwen2.5:7b")

        provider = OllamaProvider()
        self.assertEqual(provider.model, "qwen2.5:7b")
        self.assertEqual(provider.name, "Ollama (qwen2.5:7b)")

    async def test_season_pack_chunking_short_circuit(self):
        """
        Verify that season pack backfill splits candidates into chunks of 5
        and short-circuits on high-confidence match (>=0.85) in the first chunk.
        """
        provider = OllamaProvider(base_url="http://localhost:11434", model="qwen2.5:7b")

        # Create 12 candidate releases
        candidates = [
            {"guid": f"guid-{i}", "title": f"Series S01 Rel {i}", "quality": "1080p", "seeders": 10 - i}
            for i in range(12)
        ]

        # First chunk matches guid-0 with 0.95 confidence
        mock_resp = {
            "reasoning": "Valid S01 full pack with high quality and seeders.",
            "matched_guid": "guid-0",
            "confidence": 0.95,
        }

        with patch.object(
            provider,
            "_call_ollama_with_raw",
            new_callable=AsyncMock,
            return_value=(mock_resp, json.dumps(mock_resp), None),
        ) as mock_call:
            res = await provider.evaluate_backfill_season_pack(
                series_info={"id": 1, "title": "Test Show", "year": 2024},
                season_number=1,
                candidate_releases=candidates,
            )
            # Only 1 call made because chunk 0 matched with >= 0.85 confidence
            self.assertEqual(mock_call.call_count, 1)
            self.assertEqual(res.matched_guid, "guid-0")
            self.assertEqual(res.confidence, 0.95)

            # Check that prompt only received the first 5 candidates
            user_prompt = mock_call.call_args[0][1]
            self.assertIn("guid-0", user_prompt)
            self.assertIn("guid-4", user_prompt)
            self.assertNotIn("guid-5", user_prompt)

    async def test_season_pack_chunking_continuation_to_chunk_2(self):
        """
        Verify that if chunk 0 returns null/unmatched, it evaluates chunk 1.
        """
        provider = OllamaProvider(base_url="http://localhost:11434", model="qwen2.5:7b")

        candidates = [
            {"guid": f"guid-{i}", "title": f"Series S01 Rel {i}", "quality": "1080p", "seeders": 10 - i}
            for i in range(10)
        ]

        # Chunk 0 returns null; Chunk 1 returns match guid-6
        chunk0_resp = {
            "reasoning": "No clean S01 pack in this batch.",
            "matched_guid": None,
            "confidence": 0.0,
        }
        chunk1_resp = {
            "reasoning": "Found clean S01 pack.",
            "matched_guid": "guid-6",
            "confidence": 0.92,
        }

        with patch.object(
            provider,
            "_call_ollama_with_raw",
            new_callable=AsyncMock,
            side_effect=[
                (chunk0_resp, json.dumps(chunk0_resp), None),
                (chunk1_resp, json.dumps(chunk1_resp), None),
            ],
        ) as mock_call:
            res = await provider.evaluate_backfill_season_pack(
                series_info={"id": 1, "title": "Test Show", "year": 2024},
                season_number=1,
                candidate_releases=candidates,
            )
            self.assertEqual(mock_call.call_count, 2)
            self.assertEqual(res.matched_guid, "guid-6")
            self.assertEqual(res.confidence, 0.92)

    async def test_bulk_episodes_chunking_across_episodes(self):
        """
        Verify that bulk episode retry splits missing episodes into batches of 4
        and merges all episode match results cleanly.
        """
        provider = OllamaProvider(base_url="http://localhost:11434", model="qwen2.5:7b")

        # 6 missing episodes (E01 to E06) -> 2 batches (4 and 2)
        missing_eps = [
            {"episodeNumber": i, "title": f"Episode {i}"}
            for i in range(1, 7)
        ]
        candidates = [
            {"guid": f"rel-{i}", "title": f"Test Show S01E0{i}", "seeders": 5}
            for i in range(1, 7)
        ]

        batch1_resp = {
            "matches": [
                {"episode_number": 1, "reasoning": "Match Ep 1", "matched_guid": "rel-1", "confidence": 0.9},
                {"episode_number": 2, "reasoning": "Match Ep 2", "matched_guid": "rel-2", "confidence": 0.9},
                {"episode_number": 3, "reasoning": "Match Ep 3", "matched_guid": "rel-3", "confidence": 0.9},
                {"episode_number": 4, "reasoning": "Match Ep 4", "matched_guid": "rel-4", "confidence": 0.9},
            ]
        }
        batch2_resp = {
            "matches": [
                {"episode_number": 5, "reasoning": "Match Ep 5", "matched_guid": "rel-5", "confidence": 0.9},
                {"episode_number": 6, "reasoning": "Match Ep 6", "matched_guid": "rel-6", "confidence": 0.9},
            ]
        }

        with patch.object(
            provider,
            "_call_ollama_with_raw",
            new_callable=AsyncMock,
            side_effect=[
                (batch1_resp, json.dumps(batch1_resp), None),
                (batch2_resp, json.dumps(batch2_resp), None),
            ],
        ) as mock_call:
            res = await provider.evaluate_backfill_episodes_bulk(
                series_info={"id": 1, "title": "Test Show", "year": 2024},
                season_number=1,
                missing_episodes=missing_eps,
                candidate_releases=candidates,
            )
            # 2 calls made for 2 batches of episodes
            self.assertEqual(mock_call.call_count, 2)
            self.assertEqual(len(res.matches), 6)
            matched_guids = [m.matched_guid for m in res.matches]
            self.assertEqual(matched_guids, ["rel-1", "rel-2", "rel-3", "rel-4", "rel-5", "rel-6"])

    async def test_reasoning_first_prompt_format(self):
        """
        Verify that Ollama prompt schema specifies reasoning before matched_guid.
        """
        provider = OllamaProvider()

        with patch.object(
            provider,
            "_call_ollama_with_raw",
            new_callable=AsyncMock,
            return_value=({"reasoning": "ok", "matched_guid": None, "confidence": 0.0}, "{}", None),
        ) as mock_call:
            await provider.evaluate_backfill_season_pack(
                series_info={"id": 1, "title": "Test Show", "year": 2024},
                season_number=1,
                candidate_releases=[{"guid": "g1", "title": "Show S01", "seeders": 1}],
            )
            sys_prompt = mock_call.call_args[0][0]
            usr_prompt = mock_call.call_args[0][1]

            # In system prompt, keys should list reasoning before matched_guid
            self.assertIn("'reasoning'", sys_prompt)
            # In user prompt schema, reasoning should appear before matched_guid
            reasoning_idx = usr_prompt.find('"reasoning"')
            matched_idx = usr_prompt.find('"matched_guid"')
            self.assertNotEqual(reasoning_idx, -1)
            self.assertNotEqual(matched_idx, -1)
            self.assertLess(reasoning_idx, matched_idx, "reasoning must appear before matched_guid in prompt schema")

    def test_format_bytes(self):
        """Verify human readable byte formatting."""
        from src.web import format_bytes
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(1024), "1.0 KB")
        self.assertEqual(format_bytes(1048576), "1.0 MB")
        self.assertEqual(format_bytes(4682456488), "4.36 GB")

    def test_get_ollama_models(self):
        """Verify get_ollama_models parses and formats Ollama tags."""
        from src.web import get_ollama_models
        import urllib.request
        from io import BytesIO

        mock_payload = json.dumps({
            "models": [
                {
                    "name": "qwen2.5:7b",
                    "model": "qwen2.5:7b",
                    "size": 4682456488,
                    "details": {
                        "family": "qwen2",
                        "parameter_size": "7B",
                        "quantization_level": "Q4_K_M"
                    }
                }
            ]
        }).encode("utf-8")

        mock_resp = MagicMock()
        mock_resp.read.return_value = mock_payload
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = get_ollama_models("http://localhost:11434")
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(res["models"]), 1)
            self.assertEqual(res["models"][0]["name"], "qwen2.5:7b")
            self.assertEqual(res["models"][0]["size_human"], "4.36 GB")
            self.assertEqual(res["models"][0]["parameter_size"], "7B")

    def test_delete_ollama_model(self):
        """Verify delete_ollama_model executes DELETE request."""
        from src.web import delete_ollama_model

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            ok, msg = delete_ollama_model("http://localhost:11434", "qwen2.5:7b")
            self.assertTrue(ok)
            self.assertIn("Successfully deleted", msg)

    def test_ollama_pull_manager(self):
        """Verify OllamaPullManager tracks status and rejects simultaneous pulls."""
        from src.web import OllamaPullManager

        mgr = OllamaPullManager()
        self.assertEqual(mgr.get_status()["status"], "idle")

        with patch.object(mgr, "_run_pull"):
            ok, msg = mgr.start_pull("http://localhost:11434", "qwen2.5:7b")
            self.assertTrue(ok)
            self.assertEqual(mgr.get_status()["status"], "pulling")
            self.assertEqual(mgr.get_status()["model"], "qwen2.5:7b")

            # Simultaneous pull rejected
            ok2, msg2 = mgr.start_pull("http://localhost:11434", "llama3:latest")
            self.assertFalse(ok2)
            self.assertIn("already in progress", msg2)

    def test_dashboard_html_consolidated_ollama(self):
        """Verify dashboard HTML has consolidated Ollama configuration and no redundant dropdown in settings."""
        from src.web import DASHBOARD_HTML
        self.assertIn('id="tab-ollama"', DASHBOARD_HTML)
        self.assertIn('id="summary-ollama-host"', DASHBOARD_HTML)
        self.assertIn('id="summary-ollama-model"', DASHBOARD_HTML)
        self.assertIn('setOllamaHostPreset', DASHBOARD_HTML)
        self.assertNotIn('cfg-ollama-model-select', DASHBOARD_HTML)

    def test_compact_ollama_stage2_context(self):
        """Verify Ollama context compactor prunes library candidates and compacts on-disk ranges."""
        from src.ai.base import compact_ollama_stage2_context, format_episode_ranges

        # 1. Range formatter
        self.assertEqual(format_episode_ranges([1, 2, 3, 4, 5]), "E01-E05")
        self.assertEqual(format_episode_ranges([1, 2, 4, 5, 8]), "E01-E02, E04-E05, E08")
        self.assertEqual(format_episode_ranges([]), "none")

        # 2. Prunes library candidates when candidate_media is known
        lib_cands = [{"id": i, "title": f"Show {i}", "year": 2020} for i in range(20)]
        pruned_lib, c_files, c_disk, c_known = compact_ollama_stage2_context(
            candidate_media={"id": 10, "title": "Target Show"},
            library_candidates=lib_cands,
            manual_import_files=[{"path": f"/downloads/ep{i}.mkv"} for i in range(15)],
            existing_disk_files=[
                {"season": 1, "episode": ep, "quality": "WEBDL-1080p", "customFormatScore": 75}
                for ep in range(1, 7)
            ],
            known_episodes=[
                {"season": 1, "episode": ep, "hasFile": ep <= 6}
                for ep in range(1, 17)
            ],
        )
        self.assertIsNone(pruned_lib, "library_candidates must be pruned when candidate_media is known")
        self.assertEqual(len(c_files), 10, "Candidate files must be capped at 10 for Ollama")
        self.assertEqual(len(c_disk), 1)
        self.assertEqual(c_disk[0]["on_disk"], "E01-E06 (WEBDL-1080p, CF:75)")
        self.assertEqual(c_known[0]["missing"], "E07-E16")

        # 3. Retains top 5 library candidates when candidate_media is None
        pruned_lib_none, _, _, _ = compact_ollama_stage2_context(
            candidate_media=None,
            library_candidates=lib_cands,
            manual_import_files=[],
            existing_disk_files=[],
        )
        self.assertIsNotNone(pruned_lib_none)
        self.assertEqual(len(pruned_lib_none), 5)

    async def test_ollama_two_pass_simulated_thinking_pipeline(self):
        """Verify evaluate_import_decision executes Pass 1 (thinking) then Pass 2 (JSON) with deliberation text."""
        provider = OllamaProvider(base_url="http://localhost:11434", model="qwen2.5:7b")

        deliberation_output = (
            "1. Identity: Release 'Show.S01E12' corresponds directly to Target Show S01.\n"
            "2. Quality: Target episode 12 is missing on disk. Candidate WEBDL-1080p is valid.\n"
            "3. Action: Import candidate file for S01E12."
        )

        json_output = {
            "reasoning": "Episode 12 is missing from disk, matching candidate file.",
            "decision": "import",
            "matched_media_id": 10,
            "files_to_import": [
                {"path": "/downloads/Show.S01E12.mkv", "season_number": 1, "episode_numbers": [12]}
            ],
            "category_tag": "missing_backfill",
            "confidence": 0.95,
        }

        call_log = []

        async def mock_call_with_raw(system_prompt, user_prompt, operation="ai_query", item_title=None, response_format="json"):
            call_log.append({
                "operation": operation,
                "response_format": response_format,
                "user_prompt": user_prompt,
            })
            if response_format is None:
                # Pass 1: thinking text
                return None, deliberation_output, None
            else:
                # Pass 2: JSON
                return json_output, json.dumps(json_output), None

        with patch.object(provider, "_call_ollama_with_raw", side_effect=mock_call_with_raw):
            res = await provider.evaluate_import_decision(
                media_type="series",
                release_title="Show.S01E12.1080p",
                folder_name="Show.S01E12",
                queue_messages=[],
                candidate_media={"id": 10, "title": "Target Show"},
                library_candidates=[],
                manual_import_files=[{
                    "path": "/downloads/Show.S01E12.mkv",
                    "name": "Show.S01E12.mkv",
                    "episodes": [{"seasonNumber": 1, "episodeNumber": 12}],
                }],
                existing_disk_files=[],
            )

            # Two calls must be made
            self.assertEqual(len(call_log), 2)
            self.assertEqual(call_log[0]["operation"], "evaluate_import_decision_thinking")
            self.assertIsNone(call_log[0]["response_format"])
            self.assertEqual(call_log[1]["operation"], "evaluate_import_decision_json")
            self.assertEqual(call_log[1]["response_format"], "json")

            # Pass 2 prompt must receive deliberation text from Pass 1
            self.assertIn("Expert Deliberation:\n", call_log[1]["user_prompt"])
            self.assertIn("Release 'Show.S01E12' corresponds directly to Target Show", call_log[1]["user_prompt"])

            # Result decision and combined reasoning
            self.assertEqual(res.decision, "import")
            self.assertEqual(res.matched_media_id, 10)
            self.assertEqual(len(res.files_to_import), 1)
            self.assertIn("Episode 12 is missing from disk", res.reasoning)
            self.assertIn("Thinking:", res.reasoning)

    async def test_gemini_native_system_instruction(self):
        """Verify Gemini provider routes persona and rules to systemInstruction in API payload."""
        gemini = GeminiProvider(api_key="test_api_key", model="gemini-2.5-flash")

        captured_payload = {}

        class MockResp:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return {
                    "candidates": [{
                        "content": {
                            "parts": [{"text": '{"reasoning": "ok", "decision": "import", "matched_media_id": 1, "files_to_import": [{"path": "/test.mkv", "season_number": 1, "episode_numbers": [1]}], "category_tag": "ok", "confidence": 1.0}'}]
                        }
                    }]
                }

        async def mock_post(url, json=None):
            captured_payload.update(json or {})
            return MockResp()

        with patch("httpx.AsyncClient.post", side_effect=mock_post):
            res = await gemini.evaluate_import_decision(
                media_type="series",
                release_title="Show.S01E01.1080p",
                folder_name="Show.S01E01",
                queue_messages=[],
                candidate_media={"id": 1, "title": "Test Show"},
                library_candidates=[],
                manual_import_files=[{"path": "/test.mkv", "episodes": [{"seasonNumber": 1, "episodeNumber": 1}]}],
                existing_disk_files=[],
            )
            self.assertEqual(res.decision, "import")
            # Verify systemInstruction presence in payload
            self.assertIn("systemInstruction", captured_payload)
            sys_text = captured_payload["systemInstruction"]["parts"][0]["text"]
            self.assertIn("Stage 2 Unified Import vs. Reject Evaluation Rules", sys_text)
            self.assertIn("ANTI-HALLUCINATION CAUTION", sys_text)
            # Verify contents is purely user prompt
            user_text = captured_payload["contents"][0]["parts"][0]["text"]
            self.assertIn("Show.S01E01.1080p", user_text)
            self.assertNotIn("Stage 2 Unified Import vs. Reject Evaluation Rules", user_text)

    async def test_ollama_stage2_chunks_across_15_files(self):
        """Verify OllamaProvider.evaluate_import_decision chunks >10 files into batches of 10 and merges approvals."""
        provider = OllamaProvider(base_url="http://localhost:11434", model="qwen2.5:7b")

        batch_counts = []

        async def mock_batch(**kwargs):
            files = kwargs["manual_import_files"]
            batch_counts.append(len(files))
            from src.ai.base import ApprovedFileItem, Stage2DecisionResult
            return Stage2DecisionResult(
                decision="import",
                matched_media_id=10,
                files_to_import=[
                    ApprovedFileItem(path=f["path"], season_number=1, episode_numbers=[idx + 1])
                    for idx, f in enumerate(files)
                ],
                category_tag="id_match",
                confidence=0.92,
                reasoning="Approved batch",
                model_name=provider.name,
            )

        files_15 = [
            {"path": f"/downloads/Show.S01E{ep:02d}.mkv", "name": f"Show.S01E{ep:02d}.mkv"}
            for ep in range(1, 16)
        ]

        with patch.object(provider, "_evaluate_import_decision_batch", side_effect=mock_batch):
            res = await provider.evaluate_import_decision(
                media_type="series",
                release_title="Show.S01.1080p",
                folder_name="Show.S01",
                queue_messages=[],
                candidate_media={"id": 10, "title": "Target Show"},
                library_candidates=None,
                manual_import_files=files_15,
                existing_disk_files=[],
            )
            self.assertEqual(batch_counts, [10, 5])
            self.assertEqual(res.decision, "import")
            self.assertEqual(len(res.files_to_import), 15)
            self.assertIn("across 2 batches", res.reasoning)
