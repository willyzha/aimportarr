import json
import logging
import math
import time
from datetime import datetime
from typing import List, Optional, Dict, Any, Tuple
import httpx
from ..metrics import metrics
from .base import (
    BaseAIProvider,
    Stage1TriageResult,
    ApprovedFileItem,
    Stage2DecisionResult,
    BackfillPackMatchResult,
    EpisodeMatchItem,
    BackfillBulkEpisodesMatchResult,
    AliasVerificationResult,
    AIProviderError,
    compact_stage2_context,
    compact_ollama_stage2_context,
    validate_stage1_payload,
    validate_stage2_payload,
    validate_backfill_payload,
    validate_bulk_episodes_payload,
    validate_alias_payload,
    build_stage3_repair_prompt,
)

logger = logging.getLogger("aimportarr.ai.ollama")


def extract_ollama_error_details(e: Exception, timeout_seconds: Optional[float] = None) -> Tuple[str, str]:
    """Extract structured (error_code, detailed_reason) from an Ollama exception."""
    if hasattr(e, "response") and getattr(e.response, "status_code", None) is not None:
        status = e.response.status_code
        err_body = getattr(e.response, "text", "")
        try:
            err_json = e.response.json()
            if isinstance(err_json, dict) and "error" in err_json:
                msg = err_json["error"]
                return f"HTTP {status}", f"Ollama returned HTTP {status}: {msg}"
        except Exception:
            pass
        return f"HTTP {status}", f"Ollama returned HTTP {status}: {err_body or str(e)}"
    err_name = type(e).__name__.lower()
    if "timeout" in err_name:
        dur_str = f" after {int(timeout_seconds) if timeout_seconds.is_integer() else timeout_seconds}s" if timeout_seconds else ""
        return "TIMEOUT", f"Ollama API request timed out{dur_str}: {e}"
    elif "connect" in err_name:
        return "CONNECT_ERROR", f"Cannot connect to Ollama server (connection refused): {e}"
    elif "request" in err_name:
        return "NETWORK_ERROR", f"Network error communicating with Ollama: {e}"
    else:
        err_type = type(e).__name__
        return err_type, f"{err_type}: {e}"


class OllamaProvider(BaseAIProvider):
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "qwen2.5:7b",
        num_gpu: Optional[int] = None,
        timeout: float = 60.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.num_gpu = num_gpu
        self.timeout = float(timeout)
        self.chat_url = f"{self.base_url}/api/chat"

    @property
    def name(self) -> str:
        return f"Ollama ({self.model})"

    async def _call_ollama_with_raw(
        self,
        system_prompt: str,
        user_prompt: str,
        operation: str = "ai_query",
        item_title: Optional[str] = None,
        response_format: Optional[str] = "json",
    ) -> Tuple[Optional[Any], str, Optional[str]]:
        options = {"temperature": 0.1}
        if self.num_gpu is not None:
            options["num_gpu"] = self.num_gpu

        full_prompt = f"[System]\n{system_prompt}\n\n[User]\n{user_prompt}"
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "stream": False,
            "options": options
        }
        if response_format:
            payload["format"] = response_format

        start_time = time.time()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.chat_url, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            err_code, err_msg = extract_ollama_error_details(e, timeout_seconds=self.timeout)
            p_tok = max(1, math.ceil(len(full_prompt) / 3.8))
            metrics.record_token_usage(
                operation=operation,
                model=self.model,
                prompt_tokens=p_tok,
                completion_tokens=0,
                total_tokens=p_tok,
                duration_ms=duration_ms,
                item_title=item_title,
                success=False,
                error_code=err_code,
                prompt_text=full_prompt,
                response_text=err_msg,
            )
            if isinstance(e, httpx.HTTPStatusError):
                raise AIProviderError(f"Ollama server returned {err_code}: {err_msg}") from e
            elif isinstance(e, (httpx.RequestError, httpx.TimeoutException)):
                raise AIProviderError(f"Cannot connect to Ollama at '{self.chat_url}': {err_msg}") from e
            raise AIProviderError(f"Unexpected error calling Ollama: {err_msg}") from e

        p_tok = data.get("prompt_eval_count", 0)
        if p_tok == 0 and full_prompt:
            p_tok = max(1, math.ceil(len(full_prompt) / 3.8))
        c_tok = data.get("eval_count", 0)
        t_tok = p_tok + c_tok
        duration_ns = data.get("total_duration", 0)
        duration_ms = int(duration_ns / 1_000_000) if duration_ns else int((time.time() - start_time) * 1000)

        message = data.get("message", {})
        raw_text = message.get("content", "{}")

        metrics.record_token_usage(
            operation=operation,
            model=self.model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            duration_ms=duration_ms,
            item_title=item_title,
            success=True,
            prompt_text=full_prompt,
            response_text=raw_text,
        )

        if response_format == "json":
            try:
                parsed = json.loads(raw_text)
                return parsed, raw_text, None
            except json.JSONDecodeError as e:
                return None, raw_text, f"Invalid JSON syntax: {e}"
        return None, raw_text, None

    async def _call_ollama_text(
        self,
        system_prompt: str,
        user_prompt: str,
        operation: str = "ai_query",
        item_title: Optional[str] = None
    ) -> str:
        _, raw_text, _ = await self._call_ollama_with_raw(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation=operation,
            item_title=item_title,
            response_format=None,
        )
        return raw_text.strip()

    async def _call_ollama(
        self,
        system_prompt: str,
        user_prompt: str,
        operation: str = "ai_query",
        item_title: Optional[str] = None
    ) -> dict:
        parsed, raw_text, err = await self._call_ollama_with_raw(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation=operation,
            item_title=item_title,
        )
        if err or parsed is None:
            raise AIProviderError(f"Failed to parse Ollama JSON output: {raw_text}")
        return parsed

    async def _repair_with_stage3(
        self,
        stage_name: str,
        raw_output: str,
        validation_errors: List[str],
        target_schema: str,
        reference_context: Dict[str, Any],
        item_title: Optional[str] = None,
    ) -> dict:
        logger.warning(
            "Stage '%s' output from '%s' failed schema validation (%s). Running Stage 3 AI Output Interpreter...",
            stage_name,
            self.name,
            "; ".join(validation_errors),
        )
        sys_p, usr_p = build_stage3_repair_prompt(
            stage_name=stage_name,
            raw_output=raw_output,
            validation_errors=validation_errors,
            target_schema=target_schema,
            reference_context=reference_context,
        )
        repaired = await self._call_ollama(
            sys_p,
            usr_p,
            operation="stage3_output_interpreter",
            item_title=item_title,
        )
        return repaired

    async def evaluate_stage1_triage(
        self,
        release_title: str,
        error_messages: List[str],
        disk_files: List[str],
        archive_name: Optional[str] = None,
        archive_files: Optional[List[str]] = None,
    ) -> Stage1TriageResult:
        today_str = datetime.now().strftime("%Y-%m-%d")
        target_schema = (
            "{\n"
            '  "reasoning": "step-by-step triage analysis",\n'
            '  "action": "extract" | "no_extraction" | "reject_delete",\n'
            '  "category_tag": "malware_or_corrupt" | "sample_only" | "archive_extracted" | "triage_passed",\n'
            '  "confidence": 0.95\n'
            "}"
        )
        system_prompt = (
            f"You are a media and archive triage assistant for Sonarr and Radarr. Current date: {today_str}. "
            "Respond ONLY with a valid JSON object with keys: "
            "'reasoning' (string), "
            "'action' ('extract' | 'no_extraction' | 'reject_delete'), "
            "'category_tag' ('malware_or_corrupt' | 'sample_only' | 'archive_extracted' | 'triage_passed'), "
            "and 'confidence' (float 0.0-1.0)."
        )
        user_prompt = (
            f"Release Title: {release_title}\n"
            f"Queue Messages: {error_messages}\n"
            f"Files on Disk: {disk_files[:30]}\n"
            f"Archive Name: {archive_name or 'None'}\n"
            f"Archive Contents: {(archive_files or [])[:30]}\n\n"
            "Task:\n"
            "- Choose 'reject_delete' ONLY if the release is malware/virus (.exe, .scr, .bat, .lnk, .iso, crypted binaries), corrupt, or sample-only with no real video.\n"
            "- Choose 'extract' if there is a valid archive containing video files.\n"
            "- Choose 'no_extraction' if valid unpacked video files are already on disk.\n\n"
            f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
        )
        res, raw_text, parse_err = await self._call_ollama_with_raw(
            system_prompt,
            user_prompt,
            operation="evaluate_stage1_triage",
            item_title=release_title
        )
        val_errors = [parse_err] if parse_err else validate_stage1_payload(res)
        if val_errors:
            res = await self._repair_with_stage3(
                stage_name="evaluate_stage1_triage",
                raw_output=raw_text,
                validation_errors=val_errors,
                target_schema=target_schema,
                reference_context={
                    "release_title": release_title,
                    "error_messages": error_messages[:10],
                    "disk_files": disk_files[:15],
                    "archive_name": archive_name,
                },
                item_title=release_title,
            )
            post_errors = validate_stage1_payload(res)
            if post_errors:
                raise AIProviderError(
                    f"Stage 3 AI Output Interpreter failed to repair Stage 1 output: {'; '.join(post_errors)}"
                )

        assert isinstance(res, dict)
        return Stage1TriageResult(
            action=str(res.get("action", "no_extraction")),
            category_tag=str(res.get("category_tag", "malware_or_corrupt")),
            confidence=float(res.get("confidence", 0.0)),
            reasoning=str(res.get("reasoning", "")),
            model_name=self.name,
        )

    async def evaluate_import_decision(
        self,
        media_type: str,
        release_title: str,
        folder_name: str,
        queue_messages: List[str],
        candidate_media: Optional[Dict[str, Any]],
        library_candidates: Optional[List[Dict[str, Any]]],
        manual_import_files: List[Dict[str, Any]],
        existing_disk_files: List[Dict[str, Any]],
        known_episodes: Optional[List[Dict[str, Any]]] = None,
        raw_disk_files: Optional[List[str]] = None,
    ) -> Stage2DecisionResult:
        return await self._evaluate_import_decision_chunked(
            media_type=media_type,
            release_title=release_title,
            folder_name=folder_name,
            queue_messages=queue_messages,
            candidate_media=candidate_media,
            library_candidates=library_candidates,
            manual_import_files=manual_import_files,
            existing_disk_files=existing_disk_files,
            known_episodes=known_episodes,
            raw_disk_files=raw_disk_files,
            chunk_size=10,
            batch_fn=self._evaluate_import_decision_batch,
        )

    async def _evaluate_import_decision_batch(
        self,
        media_type: str,
        release_title: str,
        folder_name: str,
        queue_messages: List[str],
        candidate_media: Optional[Dict[str, Any]],
        library_candidates: Optional[List[Dict[str, Any]]],
        manual_import_files: List[Dict[str, Any]],
        existing_disk_files: List[Dict[str, Any]],
        known_episodes: Optional[List[Dict[str, Any]]] = None,
        raw_disk_files: Optional[List[str]] = None,
    ) -> Stage2DecisionResult:
        today_str = datetime.now().strftime("%Y-%m-%d")
        pruned_library, comp_candidates, comp_disk, comp_known = compact_ollama_stage2_context(
            candidate_media=candidate_media,
            library_candidates=library_candidates,
            manual_import_files=manual_import_files,
            existing_disk_files=existing_disk_files,
            known_episodes=known_episodes,
        )

        # ------------------------------------------------------------------
        # PASS 1: Deliberation Pass (evaluate_import_decision_thinking)
        # Unconstrained conversational reasoning to simulate deep CoT thinking
        # ------------------------------------------------------------------
        thinking_system_prompt = (
            f"You are an expert TV and movie media parser and quality evaluator. Current date: {today_str}.\n"
            "Deliberate on the release and candidate media carefully. "
            "Write a concise analysis covering:\n"
            "1. Identity: Does the release match Candidate Media (or an alias/translation)? "
            "Never assume an ID match is correct if titles represent completely different works.\n"
            "2. Quality/Upgrade: Does this release fill missing content (hasFile=false) or upgrade on-disk files? "
            "If it is equal or lower quality than what's already on disk, it is a downgrade.\n"
            "3. Action & Files: State clearly: import (which episode/movie files, excluding samples), "
            "reject_keep_in_client (downgrade or wrong media), or dismiss_pack."
        )
        thinking_user_prompt = (
            f"Media Type: {media_type}\n"
            f"Release Title: {release_title}\n"
            f"Folder Name: {folder_name}\n"
            f"Queue Status Messages: {json.dumps(queue_messages[:6], ensure_ascii=False)}\n"
            f"Candidate Media: {json.dumps(candidate_media, ensure_ascii=False)}\n"
        )
        if pruned_library:
            thinking_user_prompt += f"Library Candidates: {json.dumps(pruned_library, ensure_ascii=False)}\n"
        thinking_user_prompt += (
            f"Candidate Files: {json.dumps(comp_candidates, ensure_ascii=False)}\n"
            f"On-Disk Existing Files: {json.dumps(comp_disk, ensure_ascii=False)}\n"
        )
        if comp_known:
            thinking_user_prompt += f"Known Episodes: {json.dumps(comp_known, ensure_ascii=False)}\n"
        if raw_disk_files and not comp_candidates:
            thinking_user_prompt += f"Raw Disk Files: {json.dumps(raw_disk_files[:10], ensure_ascii=False)}\n"
        thinking_user_prompt += "\nWrite your concise 3-point expert deliberation:"

        deliberation_text = await self._call_ollama_text(
            system_prompt=thinking_system_prompt,
            user_prompt=thinking_user_prompt,
            operation="evaluate_import_decision_thinking",
            item_title=release_title,
        )

        # ------------------------------------------------------------------
        # PASS 2: Structured JSON Extraction Pass (evaluate_import_decision_json)
        # Pure translation from Pass 1 deliberation into strict target JSON schema
        # ------------------------------------------------------------------
        target_schema = (
            "{\n"
            '  "reasoning": "concise summary of identity, quality check, and file choices",\n'
            '  "decision": "import" | "reject_keep_in_client" | "reject_delete" | "dismiss_pack",\n'
            '  "matched_media_id": integer or null (series/movie ID from Candidate Media or Library Candidates, NOT an episode id),\n'
            '  "files_to_import": [{"path": "exact file path string", "season_number": integer or null, "episode_numbers": [integer]}],\n'
            '  "category_tag": "short_snake_case_reason",\n'
            '  "confidence": float (0.0 to 1.0)\n'
            "}"
        )
        json_system_prompt = (
            f"You are an expert JSON schema translator for media imports. Current date: {today_str}. "
            "Translate the expert analysis below into ONLY a valid JSON object matching the required schema."
        )
        candidate_file_stems = [
            {
                "path": m.get("path"),
                "name": m.get("name"),
                "size": m.get("size"),
                "episodes": [
                    {"season": e.get("seasonNumber"), "episode": e.get("episodeNumber")}
                    for e in m.get("episodes", [])
                ],
            }
            for m in comp_candidates
        ]
        json_user_prompt = (
            f"Release Title: {release_title}\n"
            f"Candidate Media: {json.dumps(candidate_media, ensure_ascii=False)}\n"
            f"Candidate Files: {json.dumps(candidate_file_stems, ensure_ascii=False)}\n\n"
            f"Expert Deliberation:\n{deliberation_text}\n\n"
            "Instructions:\n"
            "1. Output a JSON object matching the schema below based on the Expert Deliberation.\n"
            "2. 'reasoning' must summarize the identity, quality, and file choice.\n"
            "3. 'decision' must be 'import', 'reject_keep_in_client', 'reject_delete', or 'dismiss_pack'.\n"
            "4. 'matched_media_id' must be the series/movie ID.\n"
            "5. 'files_to_import' must list the approved video file paths (excluding sample files).\n\n"
            f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
        )
        res, raw_text, parse_err = await self._call_ollama_with_raw(
            system_prompt=json_system_prompt,
            user_prompt=json_user_prompt,
            operation="evaluate_import_decision_json",
            item_title=release_title,
            response_format="json",
        )
        val_errors = (
            [parse_err]
            if parse_err
            else validate_stage2_payload(res, candidate_media, library_candidates, manual_import_files)
        )
        if val_errors:
            res = await self._repair_with_stage3(
                stage_name="evaluate_import_decision_json",
                raw_output=raw_text,
                validation_errors=val_errors,
                target_schema=target_schema,
                reference_context={
                    "release_title": release_title,
                    "candidate_media": candidate_media,
                    "library_candidates": (library_candidates or [])[:20],
                    "valid_candidate_files": [
                        {
                            "path": m.get("path"),
                            "name": m.get("name"),
                            "episodes": m.get("episodes", []),
                        }
                        for m in comp_candidates
                    ],
                },
                item_title=release_title,
            )
            post_errors = validate_stage2_payload(res, candidate_media, library_candidates, manual_import_files)
            if post_errors:
                raise AIProviderError(
                    f"Stage 3 AI Output Interpreter failed to repair Stage 2 output: {'; '.join(post_errors)}"
                )

        assert isinstance(res, dict)
        files = []
        for f in res.get("files_to_import") or []:
            if isinstance(f, dict) and f.get("path"):
                ep_nums = f.get("episode_numbers") or []
                if isinstance(ep_nums, int):
                    ep_nums = [ep_nums]
                files.append(
                    ApprovedFileItem(
                        path=str(f["path"]),
                        season_number=int(f["season_number"]) if f.get("season_number") is not None else None,
                        episode_numbers=[int(x) for x in ep_nums],
                    )
                )
        reasoning_summary = res.get("reasoning", "").strip()
        combined_reasoning = f"{reasoning_summary} | Thinking: {deliberation_text}" if deliberation_text else reasoning_summary

        return Stage2DecisionResult(
            decision=str(res.get("decision", "reject_keep_in_client")),
            matched_media_id=int(res["matched_media_id"]) if res.get("matched_media_id") is not None else None,
            files_to_import=files,
            category_tag=str(res.get("category_tag", "ai_decision")),
            confidence=float(res.get("confidence", 0.0)),
            reasoning=combined_reasoning,
            model_name=self.name,
        )

    async def evaluate_backfill_season_pack(
        self,
        series_info: Dict[str, Any],
        season_number: int,
        candidate_releases: List[Dict[str, Any]],
    ) -> BackfillPackMatchResult:
        if not candidate_releases:
            return BackfillPackMatchResult(
                matched_guid=None,
                confidence=0.0,
                reasoning="No candidate releases provided for backfill evaluation.",
                model_name=self.name,
            )

        today_str = datetime.now().strftime("%Y-%m-%d")
        target_schema = (
            "{\n"
            '  "reasoning": "step-by-step analysis: 1. check series title & aliases; 2. check exact season specification; 3. quality comparison and conclusion",\n'
            '  "matched_guid": "exact guid string from Candidate Releases or null",\n'
            '  "confidence": float (0.0 to 1.0)\n'
            "}"
        )
        system_prompt = (
            f"You are an expert TV media release matcher for Sonarr. Current date: {today_str}. "
            "Respond ONLY with a valid JSON object with keys: "
            "'reasoning' (string), 'matched_guid' (string or null), and 'confidence' (float 0.0-1.0)."
        )
        series_label = f"{series_info.get('title', 'Series')} S{season_number:02d}"

        # Chunk candidate releases into batches of 5 to protect Ollama context window and avoid confusing smaller models
        chunk_size = 5
        chunks = [
            candidate_releases[i : i + chunk_size]
            for i in range(0, min(len(candidate_releases), 20), chunk_size)
        ]

        best_result: Optional[BackfillPackMatchResult] = None

        for chunk_idx, chunk in enumerate(chunks):
            chunk_label = f"{series_label} (Batch {chunk_idx + 1}/{len(chunks)})"
            user_prompt = (
                f"Target Series: {json.dumps(series_info, ensure_ascii=False)}\n"
                f"Target Season Number: Season {season_number:02d}\n"
                f"Candidate Releases (Batch {chunk_idx + 1}): {json.dumps(chunk, ensure_ascii=False)}\n\n"
                "Task:\n"
                "1. Series Identity: Verify that the candidate release belongs to Target Series (accounting for aliases, Romaji, Pinyin, English, and foreign titles).\n"
                f"2. Season Verification: Candidate release MUST be a full-season pack specifically for Season {season_number:02d} (e.g. 'S{season_number:02d}', 'Season {season_number}', or 'Season {season_number:02d}').\n"
                "   - CAUTION: Reject multi-season packs or complete series packs (e.g. 'S01-S02', 'complete S01 and 2', 'Seasons 1-4', 'Complete Series') when searching for a single target season, as they span multiple seasons or may be misidentified.\n"
                "   - Reject releases belonging to other seasons (e.g. S02, S03).\n"
                f"3. If multiple candidates are valid packs for Season {season_number:02d}, pick the one with highest customFormatScore / qualityWeight / seeders.\n"
                f"4. If none of the candidates in this batch are valid packs for Season {season_number:02d}, return matched_guid: null with confidence 0.0.\n\n"
                f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
            )
            res, raw_text, parse_err = await self._call_ollama_with_raw(
                system_prompt,
                user_prompt,
                operation="evaluate_backfill_season_pack",
                item_title=chunk_label,
            )
            val_errors = [parse_err] if parse_err else validate_backfill_payload(res, chunk)
            if val_errors:
                res = await self._repair_with_stage3(
                    stage_name="evaluate_backfill_season_pack",
                    raw_output=raw_text,
                    validation_errors=val_errors,
                    target_schema=target_schema,
                    reference_context={
                        "target_series": series_info,
                        "season_number": season_number,
                        "candidate_releases": chunk,
                    },
                    item_title=chunk_label,
                )
                post_errors = validate_backfill_payload(res, chunk)
                if post_errors:
                    raise AIProviderError(
                        f"Stage 3 AI Output Interpreter failed to repair backfill output: {'; '.join(post_errors)}"
                    )
            assert isinstance(res, dict)
            match_res = BackfillPackMatchResult(
                matched_guid=str(res["matched_guid"]) if res.get("matched_guid") else None,
                confidence=float(res.get("confidence", 0.0)),
                reasoning=str(res.get("reasoning", "")),
                model_name=self.name,
            )
            if match_res.matched_guid:
                if match_res.confidence >= 0.85:
                    return match_res
                if best_result is None or match_res.confidence > best_result.confidence:
                    best_result = match_res
            elif best_result is None:
                best_result = match_res

        return best_result or BackfillPackMatchResult(
            matched_guid=None,
            confidence=0.0,
            reasoning="No suitable match found across candidate releases.",
            model_name=self.name,
        )

    async def evaluate_backfill_episode(
        self,
        series_info: Dict[str, Any],
        season_number: int,
        episode_number: int,
        episode_title: str,
        candidate_releases: List[Dict[str, Any]],
    ) -> BackfillPackMatchResult:
        if not candidate_releases:
            return BackfillPackMatchResult(
                matched_guid=None,
                confidence=0.0,
                reasoning="No candidate releases provided for episode retry evaluation.",
                model_name=self.name,
            )

        today_str = datetime.now().strftime("%Y-%m-%d")
        target_schema = (
            "{\n"
            '  "reasoning": "step-by-step analysis: 1. check series title & aliases; 2. verify exact season and episode; 3. quality comparison and conclusion",\n'
            '  "matched_guid": "exact guid string from Candidate Releases or null",\n'
            '  "confidence": float (0.0 to 1.0)\n'
            "}"
        )
        system_prompt = (
            f"You are an expert TV episode release matcher for Sonarr. Current date: {today_str}. "
            "Respond ONLY with a valid JSON object with keys: "
            "'reasoning' (string), 'matched_guid' (string or null), and 'confidence' (float 0.0-1.0)."
        )
        ep_label = f"{series_info.get('title', 'Series')} S{season_number:02d}E{episode_number:02d}"

        # Chunk candidate releases into batches of 5 to protect Ollama context window
        chunk_size = 5
        chunks = [
            candidate_releases[i : i + chunk_size]
            for i in range(0, min(len(candidate_releases), 20), chunk_size)
        ]

        best_result: Optional[BackfillPackMatchResult] = None

        for chunk_idx, chunk in enumerate(chunks):
            chunk_label = f"{ep_label} (Batch {chunk_idx + 1}/{len(chunks)})"
            user_prompt = (
                f"Target Series: {json.dumps(series_info, ensure_ascii=False)}\n"
                f"Target Episode: S{season_number:02d}E{episode_number:02d} ({episode_title})\n"
                f"Candidate Releases (Batch {chunk_idx + 1}): {json.dumps(chunk, ensure_ascii=False)}\n\n"
                "Task:\n"
                "1. Series Identity: Verify that the candidate release belongs to Target Series (accounting for aliases, Romaji, Pinyin, English, and foreign titles).\n"
                f"2. Episode Verification: Candidate release MUST be a genuine episode release specifically for S{season_number:02d}E{episode_number:02d} "
                "(or a multi-episode release containing this episode). Reject releases belonging to different seasons or episodes.\n"
                "3. If multiple candidates match the series and episode, pick the one with highest qualityWeight / customFormatScore / seeders.\n"
                "4. If none of the candidates in this batch match this episode, return matched_guid: null with confidence 0.0.\n\n"
                f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
            )
            res, raw_text, parse_err = await self._call_ollama_with_raw(
                system_prompt,
                user_prompt,
                operation="evaluate_backfill_episode",
                item_title=chunk_label,
            )
            val_errors = [parse_err] if parse_err else validate_backfill_payload(res, chunk)
            if val_errors:
                res = await self._repair_with_stage3(
                    stage_name="evaluate_backfill_episode",
                    raw_output=raw_text,
                    validation_errors=val_errors,
                    target_schema=target_schema,
                    reference_context={
                        "target_series": series_info,
                        "season_number": season_number,
                        "episode_number": episode_number,
                        "candidate_releases": chunk,
                    },
                    item_title=chunk_label,
                )
                post_errors = validate_backfill_payload(res, chunk)
                if post_errors:
                    raise AIProviderError(
                        f"Stage 3 AI Output Interpreter failed to repair episode retry output: {'; '.join(post_errors)}"
                    )
            assert isinstance(res, dict)
            match_res = BackfillPackMatchResult(
                matched_guid=str(res["matched_guid"]) if res.get("matched_guid") else None,
                confidence=float(res.get("confidence", 0.0)),
                reasoning=str(res.get("reasoning", "")),
                model_name=self.name,
            )
            if match_res.matched_guid:
                if match_res.confidence >= 0.85:
                    return match_res
                if best_result is None or match_res.confidence > best_result.confidence:
                    best_result = match_res
            elif best_result is None:
                best_result = match_res

        return best_result or BackfillPackMatchResult(
            matched_guid=None,
            confidence=0.0,
            reasoning="No suitable match found across candidate releases.",
            model_name=self.name,
        )

    async def evaluate_backfill_episodes_bulk(
        self,
        series_info: Dict[str, Any],
        season_number: int,
        missing_episodes: List[Dict[str, Any]],
        candidate_releases: List[Dict[str, Any]],
    ) -> BackfillBulkEpisodesMatchResult:
        if not missing_episodes or not candidate_releases:
            return BackfillBulkEpisodesMatchResult(matches=[], model_name=self.name)

        today_str = datetime.now().strftime("%Y-%m-%d")
        target_schema = (
            "{\n"
            '  "matches": [\n'
            '    {\n'
            '      "episode_number": integer,\n'
            '      "reasoning": "step-by-step rationale for matching or rejecting candidate releases for this episode",\n'
            '      "matched_guid": "exact guid from candidate_releases or null",\n'
            '      "confidence": float (0.0 to 1.0)\n'
            '    }\n'
            '  ]\n'
            "}"
        )
        system_prompt = (
            f"You are an expert TV episode release matcher for Sonarr. Current date: {today_str}. "
            "Respond ONLY with a valid JSON object with key 'matches' containing a list of objects with: "
            "'episode_number' (integer), 'reasoning' (string), 'matched_guid' (string or null), and 'confidence' (float 0.0-1.0)."
        )

        # Chunk missing episodes into batches of 4 to prevent context saturation in smaller local models
        ep_chunk_size = 4
        ep_chunks = [
            missing_episodes[i : i + ep_chunk_size]
            for i in range(0, len(missing_episodes), ep_chunk_size)
        ]

        all_matches: List[EpisodeMatchItem] = []
        series_label = f"{series_info.get('title', 'Series')} S{season_number:02d}"

        for chunk_idx, ep_chunk in enumerate(ep_chunks):
            # Evaluate against top 12 pre-ranked candidates in first pass
            top_candidates = candidate_releases[:12]
            batch_label = f"{series_label} Bulk (Batch {chunk_idx + 1}/{len(ep_chunks)}, {len(ep_chunk)} eps)"

            user_prompt = (
                f"Target Series: {json.dumps(series_info, ensure_ascii=False)}\n"
                f"Target Season: Season {season_number:02d}\n"
                f"Missing Episodes to Match: {json.dumps([{'episode_number': e.get('episodeNumber'), 'title': e.get('title')} for e in ep_chunk], ensure_ascii=False)}\n"
                f"Candidate Releases from Season Search:\n{json.dumps(top_candidates, ensure_ascii=False)}\n\n"
                "Task:\n"
                "1. For each missing episode, determine if any candidate release is a valid release for that episode of the Target Series "
                "(accounting for aliases, Chinese Pinyin, Romaji, and foreign release titles).\n"
                "2. Provide step-by-step 'reasoning' before 'matched_guid'.\n"
                "3. Note: A multi-episode release (e.g. EP01-EP02 or S01E01-E02) may match multiple missing episodes.\n"
                "4. If multiple releases match an episode, pick the one with highest qualityWeight / customFormatScore / seeders.\n"
                "5. If no candidate release matches an episode, set matched_guid to null with confidence 0.0.\n\n"
                f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
            )
            res, raw_text, parse_err = await self._call_ollama_with_raw(
                system_prompt,
                user_prompt,
                operation="evaluate_backfill_episodes_bulk",
                item_title=batch_label,
            )
            val_errors = (
                [parse_err]
                if parse_err
                else validate_bulk_episodes_payload(res, top_candidates, ep_chunk)
            )
            if val_errors:
                res = await self._repair_with_stage3(
                    stage_name="evaluate_backfill_episodes_bulk",
                    raw_output=raw_text,
                    validation_errors=val_errors,
                    target_schema=target_schema,
                    reference_context={
                        "target_series": series_info,
                        "season_number": season_number,
                        "missing_episodes": ep_chunk,
                        "candidate_releases": top_candidates,
                    },
                    item_title=batch_label,
                )
                post_errors = validate_bulk_episodes_payload(res, top_candidates, ep_chunk)
                if post_errors:
                    raise AIProviderError(
                        f"Stage 3 AI Output Interpreter failed to repair bulk episode retry output: {'; '.join(post_errors)}"
                    )
            assert isinstance(res, dict)
            batch_matches = {
                int(m["episode_number"]): EpisodeMatchItem(
                    episode_number=int(m["episode_number"]),
                    matched_guid=str(m["matched_guid"]) if m.get("matched_guid") else None,
                    confidence=float(m.get("confidence", 0.0)),
                    reasoning=str(m.get("reasoning", "")),
                )
                for m in (res.get("matches") or [])
                if isinstance(m, dict) and m.get("episode_number") is not None
            }

            # If there are unresolved episodes and more candidate releases available (>12), evaluate next page
            unresolved = [
                e for e in ep_chunk
                if not batch_matches.get(int(e.get("episodeNumber")))
                or not batch_matches[int(e.get("episodeNumber"))].matched_guid
            ]
            if unresolved and len(candidate_releases) > 12:
                next_candidates = candidate_releases[12:24]
                sub_label = f"{series_label} Bulk Pass 2 ({len(unresolved)} eps)"
                user_prompt_p2 = (
                    f"Target Series: {json.dumps(series_info, ensure_ascii=False)}\n"
                    f"Target Season: Season {season_number:02d}\n"
                    f"Missing Episodes to Match: {json.dumps([{'episode_number': e.get('episodeNumber'), 'title': e.get('title')} for e in unresolved], ensure_ascii=False)}\n"
                    f"Candidate Releases from Season Search (Pass 2):\n{json.dumps(next_candidates, ensure_ascii=False)}\n\n"
                    "Task:\n"
                    "1. For each missing episode, determine if any candidate release is a valid release for that episode of the Target Series.\n"
                    "2. Provide step-by-step 'reasoning' before 'matched_guid'.\n"
                    "3. If no candidate release matches an episode, set matched_guid to null with confidence 0.0.\n\n"
                    f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
                )
                res_p2, raw_p2, err_p2 = await self._call_ollama_with_raw(
                    system_prompt,
                    user_prompt_p2,
                    operation="evaluate_backfill_episodes_bulk",
                    item_title=sub_label,
                )
                val_errs_p2 = (
                    [err_p2]
                    if err_p2
                    else validate_bulk_episodes_payload(res_p2, next_candidates, unresolved)
                )
                if not val_errs_p2 and isinstance(res_p2, dict):
                    for m in (res_p2.get("matches") or []):
                        if isinstance(m, dict) and m.get("episode_number") is not None and m.get("matched_guid"):
                            ep_num = int(m["episode_number"])
                            batch_matches[ep_num] = EpisodeMatchItem(
                                episode_number=ep_num,
                                matched_guid=str(m["matched_guid"]),
                                confidence=float(m.get("confidence", 0.0)),
                                reasoning=str(m.get("reasoning", "")),
                            )

            for e in ep_chunk:
                ep_num = int(e.get("episodeNumber"))
                if ep_num in batch_matches:
                    all_matches.append(batch_matches[ep_num])
                else:
                    all_matches.append(
                        EpisodeMatchItem(
                            episode_number=ep_num,
                            matched_guid=None,
                            confidence=0.0,
                            reasoning="No candidate match found in chunk.",
                        )
                    )

        return BackfillBulkEpisodesMatchResult(matches=all_matches, model_name=self.name)

    async def evaluate_missing_movie(
        self,
        movie_info: Dict[str, Any],
        candidate_releases: List[Dict[str, Any]],
    ) -> BackfillPackMatchResult:
        if not candidate_releases:
            return BackfillPackMatchResult(
                matched_guid=None,
                confidence=0.0,
                reasoning="No candidate releases provided for movie evaluation.",
                model_name=self.name,
            )

        today_str = datetime.now().strftime("%Y-%m-%d")
        target_schema = (
            "{\n"
            '  "reasoning": "step-by-step analysis: 1. check movie title & aliases; 2. check release year (allow ±1 year for variance); 3. verify full movie release (not trailer/sample/OST); 4. quality comparison and conclusion",\n'
            '  "matched_guid": "exact guid string from Candidate Releases or null",\n'
            '  "confidence": float (0.0 to 1.0)\n'
            "}"
        )
        system_prompt = (
            f"You are an expert movie release matcher for Radarr. Current date: {today_str}. "
            "Respond ONLY with a valid JSON object with keys: 'reasoning' (string), 'matched_guid' (string or null), and 'confidence' (float 0.0-1.0)."
        )

        movie_label = f"{movie_info.get('title', 'Movie')} ({movie_info.get('year', '')})"
        chunk_size = 5
        chunks = [
            candidate_releases[i : i + chunk_size]
            for i in range(0, min(len(candidate_releases), 25), chunk_size)
        ]
        if not chunks:
            chunks = [candidate_releases[:5]]

        best_result: Optional[BackfillPackMatchResult] = None

        for chunk_idx, chunk in enumerate(chunks):
            chunk_label = f"{movie_label} (Batch {chunk_idx + 1}/{len(chunks)})"
            user_prompt = (
                f"Target Movie: {json.dumps(movie_info, ensure_ascii=False)}\n"
                f"Candidate Releases (Batch {chunk_idx + 1}): {json.dumps(chunk, ensure_ascii=False)}\n\n"
                "Task:\n"
                "1. Movie Identity: Verify that the candidate release belongs to Target Movie (accounting for aliases, Romaji, Pinyin, English, and foreign titles, or year variations ±1 year).\n"
                "2. Content Verification: Candidate release MUST be a full movie release. Reject trailers, samples, soundtracks/OST, featurettes, spam/fake releases, or different movies/sequels.\n"
                "3. Language & Quality: When Target Movie specifies originalLanguage, prefer releases whose languages match originalLanguage (or Multi/Unknown) over unrelated foreign-only dubs; among valid matches, pick the one with highest customFormatScore / qualityWeight / seeders.\n"
                "4. If none of the candidates in this batch match Target Movie, return matched_guid: null with confidence 0.0.\n\n"
                f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
            )
            res, raw_text, parse_err = await self._call_ollama_with_raw(
                system_prompt,
                user_prompt,
                operation="evaluate_missing_movie",
                item_title=chunk_label,
            )
            val_errors = [parse_err] if parse_err else validate_backfill_payload(res, chunk)
            if val_errors:
                res = await self._repair_with_stage3(
                    stage_name="evaluate_missing_movie",
                    raw_output=raw_text,
                    validation_errors=val_errors,
                    target_schema=target_schema,
                    reference_context={
                        "target_movie": movie_info,
                        "candidate_releases": chunk,
                    },
                    item_title=chunk_label,
                )
                post_errors = validate_backfill_payload(res, chunk)
                if post_errors:
                    raise AIProviderError(
                        f"Stage 3 AI Output Interpreter failed to repair movie match output: {'; '.join(post_errors)}"
                    )
            assert isinstance(res, dict)
            match_res = BackfillPackMatchResult(
                matched_guid=str(res["matched_guid"]) if res.get("matched_guid") else None,
                confidence=float(res.get("confidence", 0.0)),
                reasoning=str(res.get("reasoning", "")),
                model_name=self.name,
            )
            if match_res.matched_guid:
                if match_res.confidence >= 0.85:
                    return match_res
                if best_result is None or match_res.confidence > best_result.confidence:
                    best_result = match_res
            elif best_result is None:
                best_result = match_res

        return best_result or BackfillPackMatchResult(
            matched_guid=None,
            confidence=0.0,
            reasoning="No suitable match found across candidate releases.",
            model_name=self.name,
        )

    async def verify_media_alias(
        self,
        release_title: str,
        candidate_media: Dict[str, Any],
        media_type: str = "series",
    ) -> AliasVerificationResult:
        """
        Focused zero-shot identity verification: Confirm whether a release title is genuinely an
        alternate title, translation, or alias of candidate_media, or an entirely different show/movie.
        """
        media_label = "TV Series" if media_type == "series" else "Movie"
        target_title = candidate_media.get("title", "")
        target_year = candidate_media.get("year", "")
        target_aliases = candidate_media.get("aliases", [])

        target_schema = (
            "{\n"
            '  "is_same_media": boolean,\n'
            '  "media_relationship": "identical" | "official_translation" | "alternate_alias" | "completely_different_media",\n'
            '  "confidence": float (0.0 to 1.0),\n'
            '  "reasoning": "step-by-step verification explaining whether the release title refers to this specific production or a different work"\n'
            "}"
        )
        system_prompt = (
            f"You are an expert entertainment metadata investigator for Sonarr and Radarr. Current date: {datetime.now().strftime('%Y-%m-%d')}. "
            "Determine if the release filename refers to the Target media or a completely different production. "
            "Respond ONLY with a valid JSON object matching the requested schema."
        )
        user_prompt = (
            f"Task: Determine if the release filename refers to the Target {media_label}, OR if it is an entirely DIFFERENT production.\n\n"
            f"Target {media_label}: {target_title} ({target_year})\n"
            f"Known Aliases/Alternate Titles: {json.dumps(target_aliases, ensure_ascii=False)}\n"
            f"Release Filename: {release_title}\n\n"
            "Investigation Instructions:\n"
            f"1. Is '{release_title}' the original title, an official localized title, an international translation (e.g. English, CJK, Cyrillic, Pinyin, Romaji), or a verified working title of the {media_label} '{target_title}' ({target_year})?\n"
            f"2. CRITICAL CAUTION: Different productions can have separate releases released in the same year or on similar networks. If the release title refers to a distinct, separate {media_label} (for example, 'A Love Other Than Yours' vs '100 Days of Deception'), they are TWO COMPLETELY DIFFERENT PRODUCTIONS.\n"
            "3. If they are different productions, set is_same_media: false and media_relationship: 'completely_different_media'.\n"
            "4. Only set is_same_media: true if you have high confidence that this release is genuinely the exact same production.\n\n"
            f"REQUIRED JSON OUTPUT SCHEMA:\n{target_schema}"
        )
        res, raw_text, parse_err = await self._call_ollama_with_raw(
            system_prompt,
            user_prompt,
            operation="verify_media_alias",
            item_title=f"{target_title} vs {release_title}",
        )
        val_errors = [parse_err] if parse_err else validate_alias_payload(res)
        if val_errors:
            res = await self._repair_with_stage3(
                stage_name="verify_media_alias",
                raw_output=raw_text,
                validation_errors=val_errors,
                target_schema=target_schema,
                reference_context={
                    "target_media": candidate_media,
                    "release_title": release_title,
                },
                item_title=f"{target_title} vs {release_title}",
            )
            post_errors = validate_alias_payload(res)
            if post_errors:
                raise AIProviderError(
                    f"Stage 3 AI Output Interpreter failed to repair alias verification output: {'; '.join(post_errors)}"
                )

        assert isinstance(res, dict)
        return AliasVerificationResult(
            is_same_media=bool(res.get("is_same_media", False)),
            media_relationship=str(res.get("media_relationship", "completely_different_media")),
            confidence=float(res.get("confidence", 0.0)),
            reasoning=str(res.get("reasoning", "")),
            model_name=self.name,
        )

