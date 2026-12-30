import asyncio
import logging
import re
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import httpx
from .ai.base import (
    BaseAIProvider,
    Stage1TriageResult,
    Stage2DecisionResult,
    ApprovedFileItem,
)
from .classifier import (
    classify_issue,
    ErrorCategory,
    QUALITY_REJECTION_KEYWORDS,
    ALREADY_IMPORTED_KEYWORDS,
    resolve_import_quality,
    is_plausible_title_match,
)
from .config import ExtractionConfig, MissingMovieSearchConfig
from .extractor import (
    find_archive_file,
    inspect_archive,
    extract_archive,
    resolve_local_path,
    VIDEO_EXTENSIONS,
    SUSPICIOUS_EXTENSIONS,
)
from .metrics import metrics

logger = logging.getLogger("aimportarr.radarr")

EXISTING_FILE_MOVIE_REJECTION_PATTERNS = (
    "existing file on disk",
    "not an upgrade",
    "not a custom format upgrade",
    "cutoff already met",
    "existing file meets cutoff",
)

# Note: Intentionally excludes "unable to parse" because when Radarr cannot parse
# a release title it lacks reliable quality/source metadata. For "Unknown Movie"
# rejections, Radarr short-circuits and skips quality-profile and Custom Format
# checks, so classify_movie_release() validates Tier 2 candidates against the
# movie's live Radarr quality profile before sending them to AI.
TITLE_MISMATCH_MOVIE_REJECTION_PATTERNS = (
    "unknown movie",
    "no movie",
    "not matched to any movie",
)


class RadarrClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        min_confidence: float = 0.85,
        dry_run: bool = False,
        reject_on_low_confidence: bool = False,
        extraction_config: Optional[ExtractionConfig] = None,
        missing_movie_config: Optional[MissingMovieSearchConfig] = None,
        path_mappings: Optional[List[Any]] = None,
        categories: Optional[Any] = None,  # Ignored legacy parameter if passed by external callers
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.min_confidence = min_confidence
        self.dry_run = bool(dry_run)
        self.reject_on_low_confidence = bool(reject_on_low_confidence)
        self.extraction_config = extraction_config or ExtractionConfig()
        self.missing_movie_config = missing_movie_config or MissingMovieSearchConfig()
        self.path_mappings = path_mappings or []
        self._dismissed_downloads: set = set()
        self._attempted_items: set = set()
        self._attempted_movie_retry_keys: set = set()
        self._grab_provenance_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        self._last_grab_error: str = ""
        self.headers = {
            "X-Api-Key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.base_url}/api/v3/{endpoint.lstrip('/')}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers=self.headers, params=params)
            resp.raise_for_status()
            return resp.json()

    async def _post(self, endpoint: str, data: Dict[str, Any]) -> Any:
        url = f"{self.base_url}/api/v3/{endpoint.lstrip('/')}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, headers=self.headers, json=data)
            resp.raise_for_status()
            return resp.json()

    async def _delete(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self.base_url}/api/v3/{endpoint.lstrip('/')}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request("DELETE", url, headers=self.headers, params=params, json=json)
            resp.raise_for_status()
            if resp.content:
                try:
                    return resp.json()
                except Exception:
                    return resp.text
            return None

    async def get_queue(self) -> List[Dict[str, Any]]:
        """Fetch all items from the Radarr download queue."""
        data = await self._get(
            "queue",
            params={
                "pageSize": 100,
                "includeUnknownMovieItems": True,
                "includeMovie": True,
            },
        )
        return data.get("records", [])

    async def get_grab_provenance(self, download_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """Look up releaseSource and indexer for a downloadId from Radarr history.
        eventType=1 corresponds to 'grabbed'.
        Returns (release_source, indexer).
        """
        if not download_id:
            return None, None

        dl_key = str(download_id).strip().upper()
        if dl_key in self._grab_provenance_cache:
            return self._grab_provenance_cache[dl_key]

        try:
            records = await self._get("history", params={"downloadId": dl_key, "eventType": 1})
            if isinstance(records, dict):
                records = records.get("records", [])
            if not records and dl_key != str(download_id).strip():
                records = await self._get("history", params={"downloadId": str(download_id).strip(), "eventType": 1})
                if isinstance(records, dict):
                    records = records.get("records", [])

            if records and isinstance(records, list):
                grab_record = records[0]
                data = grab_record.get("data", {})
                release_source = data.get("releaseSource") or data.get("grabMethod") or grab_record.get("sourceTitle")
                indexer = data.get("indexer") or grab_record.get("indexer")
                res = (release_source, indexer)
                self._grab_provenance_cache[dl_key] = res
                return res
        except Exception as e:
            logger.debug(f"Failed to fetch grab provenance for downloadId {download_id}: {e}")

        self._grab_provenance_cache[dl_key] = (None, None)
        return (None, None)

    async def get_movie(self, movie_id: int) -> Dict[str, Any]:
        """Fetch detailed movie metadata (including movieFile if downloaded)."""
        try:
            return await self._get(f"movie/{movie_id}")
        except Exception as e:
            logger.debug(f"Failed to fetch movie {movie_id} from Radarr: {e}")
            return {}

    async def get_all_movies(self) -> List[Dict[str, Any]]:
        """Fetch all tracked movies from Radarr library."""
        try:
            return await self._get("movie")
        except Exception as e:
            logger.error(f"Failed to fetch movies list from Radarr: {e}")
            return []

    async def get_download_clients(self) -> List[Dict[str, Any]]:
        """Fetch configured download clients from Radarr."""
        try:
            res = await self._get("downloadclient")
            return res if isinstance(res, list) else []
        except Exception as e:
            logger.debug(f"Failed to fetch download clients from Radarr: {e}")
            return []

    async def get_manual_import_items(
        self, folder: str, download_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Query Radarr for media files detected in the download directory or queue item.
        Prioritizes querying by downloadId if available.
        Never passes movieId to prevent Radarr from scanning the library folder.
        """
        if download_id:
            try:
                items = await self._get("manualimport", params={"downloadId": download_id})
                if items:
                    return items
            except Exception as e:
                logger.debug(f"Query Radarr /manualimport by downloadId '{download_id}' failed: {e}")

        if not folder or folder.strip() in (".", "/"):
            return []

        p = Path(folder)
        folder_dir = (
            str(p.parent)
            if p.suffix.lower() in (".mkv", ".mp4", ".avi", ".ts", ".m4v", ".mov", ".wmv")
            else str(p)
        )
        params: Dict[str, Any] = {"folder": folder_dir, "filterExistingFiles": True}
        if download_id:
            params["downloadId"] = download_id

        try:
            return await self._get("manualimport", params=params)
        except Exception as e:
            if download_id:
                try:
                    logger.debug(f"Retrying Radarr /manualimport for folder '{folder_dir}' without downloadId...")
                    return await self._get("manualimport", params={"folder": folder_dir, "filterExistingFiles": True})
                except Exception as fe:
                    logger.error(f"Failed to query Radarr /manualimport for folder '{folder_dir}': {fe}")
                    return []
            logger.error(f"Failed to query Radarr /manualimport for folder '{folder_dir}': {e}")
            return []

    async def trigger_manual_import(
        self,
        files_to_import: List[Dict[str, Any]],
        dry_run: Optional[bool] = None,
        category_tag: str = "imported",
    ) -> bool:
        """Submit resolved movie files to Radarr for execution and track command status."""
        if not files_to_import:
            return False

        is_dry = self.dry_run if dry_run is None else dry_run

        if is_dry:
            logger.info(f"[DRY RUN] Would import {len(files_to_import)} movie file(s) to Radarr [{category_tag}]")
            for f in files_to_import:
                logger.debug(f"  [DRY RUN] File: {f.get('path')} | MovieId: {f.get('movieId')}")
            return True

        payload = {
            "name": "ManualImport",
            "files": files_to_import,
            "importMode": "auto",
        }
        try:
            logger.info(f"Submitting {len(files_to_import)} movie file(s) to Radarr for import [{category_tag}]...")
            res = await self._post("command", payload)
            cmd_id = res.get("id")
            logger.debug(f"Triggered Radarr ManualImport command ID: {cmd_id}")

            if cmd_id:
                for _ in range(5):
                    await asyncio.sleep(2)
                    try:
                        cmd_status = await self._get(f"command/{cmd_id}")
                        state = cmd_status.get("status") or cmd_status.get("state")
                        if state == "completed":
                            # Post-import verification: Radarr's command runner reports 'completed'
                            # even if the background import threw an unhandled DB exception (e.g. SQLite NOT NULL).
                            target_movie_ids = {f.get("movieId") for f in files_to_import if f.get("movieId")}
                            target_dl_ids = {f.get("downloadId") for f in files_to_import if f.get("downloadId")}
                            if target_dl_ids and target_movie_ids:
                                try:
                                    current_queue = await self.get_queue()
                                    stuck_items = [
                                        q for q in current_queue
                                        if q.get("downloadId") in target_dl_ids
                                        and (
                                            q.get("trackedDownloadStatus") in ("warning", "error")
                                            or (q.get("trackedDownloadState") or "").lower() in ("importblocked", "importpending")
                                            and q.get("statusMessages")
                                        )
                                    ]
                                    if stuck_items:
                                        movies_without_file = []
                                        for mid in target_movie_ids:
                                            m_check = await self.get_movie(mid)
                                            if not m_check.get("hasFile"):
                                                movies_without_file.append(mid)
                                        if movies_without_file:
                                            logger.warning(
                                                f"Radarr ManualImport command {cmd_id} finished, but movie(s) {movies_without_file} "
                                                f"still have no file on disk and download remains stuck in queue. Marking import as failed."
                                            )
                                            return False
                                except Exception as ve:
                                    logger.debug(f"Failed to verify Radarr import status: {ve}")

                            logger.info(
                                f"Radarr successfully imported {len(files_to_import)} movie file(s) (Command ID: {cmd_id})"
                            )
                            return True
                        elif state == "failed":
                            logger.error(
                                f"Radarr ManualImport command {cmd_id} failed: {cmd_status.get('message', 'Unknown failure')}"
                            )
                            return False
                    except Exception as pe:
                        logger.debug(f"Failed to poll Radarr command {cmd_id} status: {pe}")
                        break

            return True
        except Exception as e:
            logger.error(f"Failed to trigger Radarr ManualImport command: {e}")
            return False

    async def resolve_queue_item(
        self,
        queue_id: Optional[int],
        download_id: Optional[str] = None,
        remove_from_client: bool = False,
        blocklist: bool = False,
        skip_redownload: bool = False,
        dry_run: Optional[bool] = None,
        title: str = "",
    ) -> bool:
        """
        Unified queue removal handler for Radarr:
        - Virus / Sample-only / Corrupt: remove_from_client=True, blocklist=True, skip_redownload=False
        - Quality Downgrade / Wrong Media (Keep in Client): remove_from_client=False, blocklist=True, skip_redownload=False
        """
        if not queue_id:
            return False

        is_dry = self.dry_run if dry_run is None else dry_run
        ids_to_remove = [queue_id]
        if download_id:
            try:
                current_queue = await self.get_queue()
                matching_ids = [
                    q.get("id")
                    for q in current_queue
                    if q.get("downloadId") == download_id and q.get("id")
                ]
                if matching_ids:
                    ids_to_remove = list(set(ids_to_remove + matching_ids))
            except Exception as e:
                logger.debug(f"Failed to lookup all queue items for downloadId '{download_id}': {e}")

        params = {
            "removeFromClient": "true" if remove_from_client else "false",
            "blocklist": "true" if blocklist else "false",
            "skipRedownload": "true" if skip_redownload else "false",
        }
        action_desc = (
            "delete from client & blocklist"
            if remove_from_client
            else ("dismiss (keep in client), blocklist & re-search" if blocklist else "dismiss warning (keep in client)")
        )

        if is_dry:
            logger.info(
                f"  [DRY RUN] Would {action_desc} for '{title}' (Queue IDs: {ids_to_remove}, params={params})"
            )
            if download_id:
                self._dismissed_downloads.add(download_id)
            return True

        logger.info(f"  Executing Radarr queue action ({action_desc}) for '{title}' (Queue IDs: {ids_to_remove})...")
        try:
            if len(ids_to_remove) > 1:
                try:
                    await self._delete("queue/bulk", params=params, json={"ids": ids_to_remove})
                except Exception as be:
                    logger.debug(f"Bulk queue delete failed, falling back to individual deletes: {be}")
                    for qid in ids_to_remove:
                        try:
                            await self._delete(f"queue/{qid}", params=params)
                        except Exception:
                            pass
            else:
                await self._delete(f"queue/{queue_id}", params=params)

            if download_id:
                self._dismissed_downloads.add(download_id)
            return True
        except Exception as e:
            logger.error(f"  Failed to execute queue action ({action_desc}) for '{title}': {e}")
            return False

    async def dismiss_queue_warning(
        self,
        queue_id: int,
        download_id: Optional[str] = None,
        dry_run: bool = False,
        title: str = "",
    ) -> bool:
        """Dismiss a stuck queue warning while keeping the download in the client and without blocklisting."""
        return await self.resolve_queue_item(
            queue_id=queue_id,
            download_id=download_id,
            remove_from_client=False,
            blocklist=False,
            skip_redownload=True,
            dry_run=dry_run,
            title=title,
        )

    async def delete_and_blocklist(
        self,
        queue_id: int,
        download_id: Optional[str] = None,
        dry_run: bool = False,
        title: str = "",
    ) -> bool:
        """Delete a virus/sample/corrupt release from download client, blocklist it, and allow redownload."""
        return await self.resolve_queue_item(
            queue_id=queue_id,
            download_id=download_id,
            remove_from_client=True,
            blocklist=True,
            skip_redownload=False,
            dry_run=dry_run,
            title=title,
        )

    def _get_item_keys(self, item: Dict[str, Any]) -> List[str]:
        keys = []
        dl_id = item.get("downloadId")
        if dl_id:
            keys.append(f"dl:{dl_id}")
        out = item.get("outputPath")
        if out and out.strip() not in (".", "/"):
            keys.append(f"path:{out.strip()}")
        q_id = item.get("id")
        title = item.get("title", "")
        if q_id or title:
            keys.append(f"item:{q_id}:{title}")
        return keys

    def _list_local_files(self, p_local: Path) -> List[str]:
        if not p_local.exists():
            return []
        if p_local.is_file():
            return [p_local.name]
        files = []
        try:
            for f in p_local.rglob("*"):
                if f.is_file() and self.extraction_config.staging_suffix not in str(f):
                    files.append(str(f.relative_to(p_local)))
        except Exception:
            pass
        return files

    def is_item_eligible(self, item: Dict[str, Any]) -> tuple[bool, str]:
        """
        Lightweight pre-filter to determine if a queue item is stuck and eligible to enter the FIFO queue.
        Returns (is_eligible, dedup_key).
        """
        title = item.get("title", "")
        status = (item.get("trackedDownloadStatus") or "").lower()
        tracked_state = (item.get("trackedDownloadState") or "").lower()
        status_messages = item.get("statusMessages", [])
        output_path = item.get("outputPath", "")
        download_id = item.get("downloadId", "")
        queue_id = item.get("id")
        movie_info = item.get("movie")
        dedup_key = f"radarr:{download_id or queue_id or title}"

        if download_id and download_id in self._dismissed_downloads:
            return False, dedup_key

        item_keys = self._get_item_keys(item)
        latest_rec = metrics.get_latest_item_record(item_keys)
        if latest_rec:
            if bool(latest_rec.get("retry_requested")):
                pass
            elif latest_rec.get("status") == "imported" and (status in ("warning", "error") or tracked_state == "importblocked"):
                logger.info(
                    f"Queue item '{title}' was previously marked 'imported' (ID #{latest_rec.get('id')}), "
                    f"but is still stuck in Radarr queue with status='{status}', state='{tracked_state}'. Re-evaluating."
                )
            else:
                return False, dedup_key

        all_messages: List[str] = []
        for sm in status_messages:
            all_messages.extend(sm.get("messages", []))

        if tracked_state in ("downloading", "importing", "imported", "queued", "delay", "paused"):
            return False, dedup_key

        if tracked_state == "importpending" and status not in ("warning", "error") and not all_messages:
            return False, dedup_key

        if not output_path or not output_path.strip() or output_path.strip() in (".", "/"):
            return False, dedup_key

        error_msg = (item.get("errorMessage") or "").lower()
        if "stalled" in error_msg and ("no connections" in error_msg or not all_messages):
            return False, dedup_key
        if any("stalled with no connections" in m.lower() for m in all_messages):
            return False, dedup_key

        if status not in ("warning", "error") and tracked_state != "importblocked" and not all_messages and movie_info:
            return False, dedup_key

        return True, dedup_key

    async def process_queue_item(self, item: Dict[str, Any], ai_provider: BaseAIProvider) -> bool:
        """
        4-Step / Two-Stage Pipeline for Radarr Queue Items:
        1. Let Radarr process normal downloads naturally.
        2. Stage 1 (Hybrid Archive & Malware Triage): Inspect disk/7z headers; auto-extract clean archives,
           and use Stage 1 AI when suspicious files or archive anomalies are detected.
        3. (Optional) Extract archive into temporary staging directory (<stem>_extracted).
        4. Stage 2: Query /manualimport + existing on-disk movieFile quality. Fast-path unambiguous cases
           (cleanly mapped or hard quality downgrade) and invoke Stage 2 AI for everything else.
        """
        title = item.get("title", "")
        status = (item.get("trackedDownloadStatus") or "").lower()
        tracked_state = (item.get("trackedDownloadState") or "").lower()
        status_messages = item.get("statusMessages", [])
        output_path = item.get("outputPath", "")
        download_id = item.get("downloadId", "")
        queue_id = item.get("id")
        movie_info = item.get("movie")

        # ------------------------------------------------------------------
        # STEP 1: Hands-off checks (let Radarr handle normal downloads)
        # ------------------------------------------------------------------
        if download_id and download_id in self._dismissed_downloads:
            logger.debug(f"Skipping '{title}': downloadId '{download_id}' was already handled.")
            return True

        item_keys = self._get_item_keys(item)
        if metrics.is_item_attempted(item_keys):
            logger.debug(f"Skipping '{title}': previously attempted.")
            return False

        all_messages: List[str] = []
        for sm in status_messages:
            all_messages.extend(sm.get("messages", []))

        if tracked_state in ("downloading", "importing", "imported", "queued", "delay", "paused"):
            return False

        if tracked_state == "importpending" and status not in ("warning", "error") and not all_messages:
            return False

        if not output_path or not output_path.strip() or output_path.strip() in (".", "/"):
            return False

        error_msg = (item.get("errorMessage") or "").lower()
        if "stalled" in error_msg and ("no connections" in error_msg or not all_messages):
            return False
        if any("stalled with no connections" in m.lower() for m in all_messages):
            return False

        initial_category = classify_issue(all_messages, has_media_info=bool(movie_info), title=title)

        if status not in ("warning", "error") and tracked_state != "importblocked" and not all_messages and movie_info:
            return False

        is_dry_run = self.dry_run
        mode_tag = "[DRY RUN]" if is_dry_run else "[LIVE]"
        logger.info(f"Processing stuck Radarr movie: '{title}' [{initial_category.value}] {mode_tag}")

        queue_messages_str = "; ".join(all_messages) or item.get("errorMessage") or (f"Status: {status}, State: {tracked_state}" if (status or tracked_state) else "")
        release_source, indexer = await self.get_grab_provenance(download_id)
        if not indexer and item.get("indexer"):
            indexer = item.get("indexer")

        def record_item(**kwargs):
            kwargs.setdefault("trigger_source", "queue")
            kwargs.setdefault("queue_messages", queue_messages_str)
            kwargs.setdefault("release_source", release_source)
            kwargs.setdefault("indexer", indexer)
            return metrics.record_processed_item(**kwargs)

        # ------------------------------------------------------------------
        # STEP 2 & STEP 3: Stage 1 Triage & Optional Archive Extraction
        # ------------------------------------------------------------------
        staging_dir_to_clean: Optional[Path] = None
        is_extracted_archive = False
        p_local = resolve_local_path(output_path, self.path_mappings)
        raw_disk_files = self._list_local_files(p_local)

        try:
            if self.extraction_config.enabled and output_path:
                if not p_local.exists():
                    logger.warning(
                        f"  ⚠️ Download directory '{output_path}' was not found inside container (resolved to '{p_local}')."
                    )
                archive_file = find_archive_file(p_local)
                if archive_file:
                    logger.info(f"  🔍 Archive detected: '{archive_file.name}'. Inspecting contents...")
                    inspection = await inspect_archive(archive_file)
                    if inspection and inspection.has_video_files and not inspection.has_suspicious_files:
                        # Clean video archive -> deterministic staging extraction (0 AI tokens)
                        logger.info(
                            f"  📦 Valid media archive detected ({len(inspection.video_files)} video file(s)). Extracting to staging folder..."
                        )
                        staging_dir = archive_file.parent / f"{archive_file.stem}{self.extraction_config.staging_suffix}"
                        extract_ok = await extract_archive(archive_file, staging_dir)
                        if not extract_ok:
                            logger.error(f"  Failed to extract archive '{archive_file.name}'")
                            return False
                        metrics.record_archive_extracted()
                        is_extracted_archive = True
                        staging_dir_to_clean = staging_dir
                        logger.info(f"  ✔ Extraction complete: '{staging_dir}'. Scanning for import...")
                        try:
                            archive_rel_parent = archive_file.parent.relative_to(p_local)
                            remote_staging_dir = (
                                Path(output_path)
                                / archive_rel_parent
                                / f"{archive_file.stem}{self.extraction_config.staging_suffix}"
                            )
                            output_path = str(remote_staging_dir)
                        except Exception:
                            output_path = str(staging_dir)
                    else:
                        # Suspicious or 0-video archive -> Stage 1 AI Triage
                        arch_files = [e.path for e in inspection.files] if inspection else []
                        logger.warning(
                            f"  Archive '{archive_file.name}' has suspicious files or 0 videos. Running Stage 1 AI triage..."
                        )
                        triage = await ai_provider.evaluate_stage1_triage(
                            release_title=title,
                            error_messages=all_messages,
                            disk_files=raw_disk_files,
                            archive_name=archive_file.name,
                            archive_files=arch_files,
                        )
                        model_label = triage.model_name or "AI"
                        if triage.action == "reject_delete" and triage.confidence >= self.min_confidence:
                            logger.warning(
                                f"  🚨 Stage 1 AI confirmed malware/corrupt archive: '{title}' | Model: {model_label} | Confidence: {triage.confidence:.0%}"
                            )
                            record_item(
                                app="Radarr",
                                title=title,
                                category=triage.category_tag or "malware_or_corrupt",
                                status="dry_run" if is_dry_run else "rejected",
                                confidence=triage.confidence,
                                model=model_label,
                                reasoning=triage.reasoning,
                                details=f"Deleted from client & blocklisted ({archive_file.name})",
                                item_keys=item_keys,
                            )
                            return await self.delete_and_blocklist(
                                queue_id=queue_id,
                                download_id=download_id,
                                dry_run=is_dry_run,
                                title=title,
                            )
                        elif triage.action == "extract" and inspection:
                            staging_dir = archive_file.parent / f"{archive_file.stem}{self.extraction_config.staging_suffix}"
                            if await extract_archive(archive_file, staging_dir):
                                metrics.record_archive_extracted()
                                is_extracted_archive = True
                                staging_dir_to_clean = staging_dir
                                output_path = str(staging_dir)

            # Check non-archive Stage 1 malware/suspicious triggers
            has_suspicious_disk_file = any(
                Path(f).suffix.lower() in SUSPICIOUS_EXTENSIONS for f in raw_disk_files
            )
            if not is_extracted_archive and (
                initial_category == ErrorCategory.FAKE_OR_MALWARE or has_suspicious_disk_file
            ):
                logger.info(f"  Running Stage 1 AI triage on suspicious release: '{title}'...")
                triage = await ai_provider.evaluate_stage1_triage(
                    release_title=title,
                    error_messages=all_messages,
                    disk_files=raw_disk_files or [Path(output_path).name or title],
                )
                model_label = triage.model_name or "AI"
                if triage.action == "reject_delete" and triage.confidence >= self.min_confidence:
                    logger.warning(
                        f"  🚨 Stage 1 AI confirmed fake/malware release: '{title}' | Model: {model_label} | Confidence: {triage.confidence:.0%}"
                    )
                    record_item(
                        app="Radarr",
                        title=title,
                        category=triage.category_tag or "malware_or_corrupt",
                        status="dry_run" if is_dry_run else "rejected",
                        confidence=triage.confidence,
                        model=model_label,
                        reasoning=triage.reasoning,
                        details="Deleted from client & blocklisted",
                        item_keys=item_keys,
                    )
                    return await self.delete_and_blocklist(
                        queue_id=queue_id,
                        download_id=download_id,
                        dry_run=is_dry_run,
                        title=title,
                    )
                elif triage.action == "reject_delete" and triage.confidence < self.min_confidence:
                    if self.reject_on_low_confidence:
                        record_item(
                            app="Radarr",
                            title=title,
                            category="low_confidence",
                            status="dry_run" if is_dry_run else "dismissed",
                            confidence=triage.confidence,
                            model=model_label,
                            reasoning=triage.reasoning,
                            details="Low-confidence suspicious item; dismissed & blocklisted (kept in client)",
                            item_keys=item_keys,
                        )
                        return await self.resolve_queue_item(
                            queue_id=queue_id,
                            download_id=download_id,
                            remove_from_client=False,
                            blocklist=True,
                            skip_redownload=False,
                            dry_run=is_dry_run,
                            title=title,
                        )
                    record_item(
                        app="Radarr",
                        title=title,
                        category="low_confidence",
                        status="skipped",
                        confidence=triage.confidence,
                        model=model_label,
                        reasoning=triage.reasoning,
                        details="Left in queue (AI confidence below threshold)",
                        item_keys=item_keys,
                    )
                    return False

            # ------------------------------------------------------------------
            # STEP 4: Stage 2 — Query /manualimport, Fast-Path, or Stage 2 AI
            # ------------------------------------------------------------------
            query_download_id = None if staging_dir_to_clean else download_id
            manual_items = await self.get_manual_import_items(
                folder=output_path, download_id=query_download_id
            )

            movie_path = (movie_info.get("path") or "").rstrip("/") if movie_info else ""
            if movie_path:
                manual_items = [
                    m for m in manual_items
                    if not (m.get("path") or "").startswith(movie_path)
                ]

            if not manual_items:
                if not p_local.exists():
                    logger.warning(
                        f"  Radarr returned 0 files for '{title}' and local path '{p_local}' is not accessible. Leaving in queue."
                    )
                    record_item(
                        app="Radarr",
                        title=title,
                        category="path_unreachable",
                        status="skipped",
                        confidence=0.0,
                        model=None,
                        reasoning=f"Radarr returned 0 importable files and local path '{p_local}' is not mounted.",
                        details="0 files found (path not mounted)",
                        item_keys=item_keys,
                    )
                    return False

                triage = await ai_provider.evaluate_stage1_triage(
                    release_title=title,
                    error_messages=all_messages,
                    disk_files=raw_disk_files,
                )
                model_label = triage.model_name or "AI"
                if triage.action == "reject_delete" and triage.confidence >= self.min_confidence:
                    record_item(
                        app="Radarr",
                        title=title,
                        category=triage.category_tag or "sample_only",
                        status="dry_run" if is_dry_run else "rejected",
                        confidence=triage.confidence,
                        model=model_label,
                        reasoning=triage.reasoning,
                        details="0 valid videos; deleted from client & blocklisted",
                        item_keys=item_keys,
                    )
                    return await self.delete_and_blocklist(
                        queue_id=queue_id,
                        download_id=download_id,
                        dry_run=is_dry_run,
                        title=title,
                    )
                record_item(
                    app="Radarr",
                    title=title,
                    category="no_importable_files",
                    status="skipped",
                    confidence=triage.confidence,
                    model=model_label,
                    reasoning=triage.reasoning or "Radarr manual import returned 0 importable files",
                    details="Left in queue (0 importable files found)",
                    item_keys=item_keys,
                )
                return False

            # Gather existing on-disk movieFile metadata for Upgrade vs. Downgrade checking
            movie_id = movie_info.get("id") if movie_info else None
            existing_disk_files = []
            if movie_info:
                mf = movie_info.get("movieFile")
                if not mf and movie_info.get("hasFile") and movie_id:
                    full_movie = await self.get_movie(movie_id)
                    mf = full_movie.get("movieFile")
                if mf and isinstance(mf, dict):
                    existing_disk_files.append({
                        "movieId": movie_id,
                        "quality": (mf.get("quality") or {}).get("quality", {}).get("name"),
                        "customFormatScore": mf.get("customFormatScore"),
                        "size": mf.get("size"),
                    })

            # Evaluate fast-path eligibility and hard quality rejections
            fast_path_import_files: List[Dict[str, Any]] = []
            quality_rejected_count = 0
            already_imported_count = 0
            needs_ai_stage2 = False
            all_rejection_reasons: List[str] = []

            if not movie_info or initial_category == ErrorCategory.ID_MATCH:
                needs_ai_stage2 = True

            for m_file in manual_items:
                f_path = m_file.get("path", "")
                f_name = m_file.get("name") or Path(f_path).name
                rejections = [r.get("reason", "") for r in m_file.get("rejections", [])]
                all_rejection_reasons.extend(rejections)
                curr_movie = m_file.get("movie") or movie_info
                target_movie_id = curr_movie.get("id") if curr_movie else movie_id

                if any("matched to movie by id" in r.lower() or "matched by id" in r.lower() for r in rejections):
                    needs_ai_stage2 = True

                already_imported_rejs = [
                    r for r in rejections
                    if any(k in r.lower() for k in ALREADY_IMPORTED_KEYWORDS)
                ]
                if already_imported_rejs:
                    logger.info(
                        f"  ✔ Skipping file '{f_name}': movie file already imported ({'; '.join(already_imported_rejs)})."
                    )
                    already_imported_count += 1
                    continue

                quality_rejs = [
                    r for r in rejections
                    if any(k in r.lower() for k in QUALITY_REJECTION_KEYWORDS)
                ]
                if quality_rejs:
                    logger.warning(
                        f"  ✖ Skipping file '{f_name}': Radarr quality rule rejected import ({'; '.join(quality_rejs)})."
                    )
                    quality_rejected_count += 1
                    continue

                if target_movie_id and not rejections and not needs_ai_stage2:
                    payload_item = {
                        "path": f_path,
                        "movieId": target_movie_id,
                        "quality": resolve_import_quality(m_file.get("quality"), item.get("quality")),
                        "languages": m_file.get("languages", []),
                        "releaseGroup": m_file.get("releaseGroup"),
                    }
                    if download_id:
                        payload_item["downloadId"] = download_id
                    fast_path_import_files.append(payload_item)
                else:
                    needs_ai_stage2 = True

            # FAST-PATH A: All candidate files were either already imported or rejected by Radarr's hard quality/CF rules
            if (quality_rejected_count + already_imported_count) == len(manual_items):
                reason_str = "; ".join(sorted(set(all_rejection_reasons))) or "Existing file on disk has equal or higher quality"
                if already_imported_count > 0:
                    record_item(
                        app="Radarr",
                        title=title,
                        category="already_imported",
                        status="dry_run" if is_dry_run else "dismissed",
                        confidence=1.0,
                        model="Radarr (Quality Rule)",
                        reasoning=f"Download redundant: movie file was already imported in Radarr at an earlier time ({reason_str}). Dismissed stuck download from queue.",
                        details=f"All {already_imported_count} file(s) already in library (0 imported, queue cleared)",
                        item_keys=item_keys,
                    )
                    await self.dismiss_queue_warning(
                        queue_id=queue_id,
                        download_id=download_id,
                        dry_run=is_dry_run,
                        title=title,
                    )
                    return True

                record_item(
                    app="Radarr",
                    title=title,
                    category="quality_downgrade",
                    status="dry_run" if is_dry_run else "dismissed",
                    confidence=1.0,
                    model="Radarr (Quality Rule)",
                    reasoning=f"Rejected by Radarr quality rules: {reason_str}",
                    details="Dismissed & blocklisted (kept in client)",
                    item_keys=item_keys,
                )
                await self.resolve_queue_item(
                    queue_id=queue_id,
                    download_id=download_id,
                    remove_from_client=False,
                    blocklist=True,
                    skip_redownload=False,
                    dry_run=is_dry_run,
                    title=title,
                )
                return False

            # FAST-PATH B: Cleanly mapped movie files with 0 rejections (e.g., extracted archive)
            if not needs_ai_stage2 and fast_path_import_files:
                decider = "Radarr (Extracted Archive)" if is_extracted_archive else "Radarr (Direct Match)"
                cat_tag = "archive_extracted" if is_extracted_archive else "direct_match"
                candidate_title = movie_info.get("title", "") if movie_info else title
                logger.info(
                    f"  ✔ Fast-path approved {len(fast_path_import_files)} file(s) for '{candidate_title}' | Model: {decider}"
                )
                import_ok = await self.trigger_manual_import(
                    fast_path_import_files, dry_run=is_dry_run, category_tag=cat_tag
                )
                status_label = "dry_run" if is_dry_run else ("imported" if import_ok else "failed")
                record_item(
                    app="Radarr",
                    title=title,
                    category=cat_tag,
                    status=status_label,
                    confidence=1.0,
                    model=decider,
                    reasoning=f"Cleanly mapped {len(fast_path_import_files)} file(s) with 0 quality/identity rejections",
                    details=f"Imported {len(fast_path_import_files)} movie file(s) into '{candidate_title}'",
                    item_keys=item_keys,
                )
                if import_ok and (quality_rejected_count > 0 or already_imported_count > 0):
                    await self.dismiss_queue_warning(
                        queue_id=queue_id,
                        download_id=download_id,
                        dry_run=is_dry_run,
                        title=title,
                    )
                return import_ok

            # ------------------------------------------------------------------
            # STAGE 2 AI: Ambiguity Remains -> Unified AI Import/Reject Decision
            # ------------------------------------------------------------------
            p_out = Path(output_path)
            folder_name = (
                p_out.parent.name
                if p_out.suffix.lower() in VIDEO_EXTENSIONS
                else (p_out.name or title)
            )

            all_movies: List[Dict[str, Any]] = []
            library_candidates: Optional[List[Dict[str, Any]]] = None
            candidate_title = movie_info.get("title", "") if movie_info else ""
            target_aliases = [a.get("title") for a in (movie_info.get("alternateTitles", []) if movie_info else [])]
            is_matching_candidate = bool(movie_info and is_plausible_title_match(title, candidate_title, target_aliases))

            if not movie_info or (initial_category == ErrorCategory.ID_MATCH and not is_matching_candidate):
                all_movies = await self.get_all_movies()
                library_candidates = [
                    {
                        "id": m.get("id"),
                        "title": m.get("title"),
                        "year": m.get("year"),
                        "aliases": [a.get("title") for a in m.get("alternateTitles", [])],
                    }
                    for m in all_movies
                ]

            skip_rejection_keywords = QUALITY_REJECTION_KEYWORDS + ALREADY_IMPORTED_KEYWORDS
            eligible_manual_items = [
                m for m in manual_items
                if not any(
                    any(k in r.get("reason", "").lower() for k in skip_rejection_keywords)
                    for r in m.get("rejections", [])
                )
            ]

            logger.info(f"  Running Stage 2 AI evaluation for '{title}'...")
            stage2 = await ai_provider.evaluate_import_decision(
                media_type="movie",
                release_title=title,
                folder_name=folder_name,
                queue_messages=all_messages,
                candidate_media={
                    "id": movie_info.get("id"),
                    "title": movie_info.get("title"),
                    "year": movie_info.get("year"),
                    "aliases": [a.get("title") for a in movie_info.get("alternateTitles", [])],
                }
                if movie_info
                else None,
                library_candidates=library_candidates,
                manual_import_files=[
                    {
                        "path": m.get("path"),
                        "name": m.get("name") or Path(m.get("path", "")).name,
                        "size": m.get("size"),
                        "quality": (m.get("quality") or {}).get("quality", {}).get("name"),
                        "customFormatScore": m.get("customFormatScore"),
                        "languages": [l.get("name") for l in m.get("languages", []) if isinstance(l, dict)],
                        "rejections": [r.get("reason", "") for r in m.get("rejections", [])],
                    }
                    for m in eligible_manual_items
                ],
                existing_disk_files=existing_disk_files,
                known_episodes=None,
                raw_disk_files=raw_disk_files,
            )
            model_label = stage2.model_name or "AI"

            if stage2.confidence < self.min_confidence:
                logger.warning(
                    f"  ⚠️ Stage 2 AI confidence ({stage2.confidence:.0%}) is below threshold ({self.min_confidence:.0%}) for '{title}': {stage2.reasoning}"
                )
                if self.reject_on_low_confidence:
                    record_item(
                        app="Radarr",
                        title=title,
                        category="low_confidence",
                        status="dry_run" if is_dry_run else "dismissed",
                        confidence=stage2.confidence,
                        model=model_label,
                        reasoning=stage2.reasoning,
                        details="Low confidence; dismissed & blocklisted (kept in client)",
                        item_keys=item_keys,
                    )
                    await self.resolve_queue_item(
                        queue_id=queue_id,
                        download_id=download_id,
                        remove_from_client=False,
                        blocklist=True,
                        skip_redownload=False,
                        dry_run=is_dry_run,
                        title=title,
                    )
                    return False

                record_item(
                    app="Radarr",
                    title=title,
                    category="low_confidence",
                    status="skipped",
                    confidence=stage2.confidence,
                    model=model_label,
                    reasoning=stage2.reasoning,
                    details="Left in queue (AI confidence below threshold)",
                    item_keys=item_keys,
                )
                return False

            if stage2.decision == "import":
                if stage2.matched_media_id and (not movie_info or movie_info.get("id") != stage2.matched_media_id):
                    if not all_movies:
                        all_movies = await self.get_all_movies()
                    matched_movie = next(
                        (m for m in all_movies if m.get("id") == stage2.matched_media_id),
                        None,
                    )
                    if matched_movie:
                        movie_info = matched_movie
                        movie_id = movie_info.get("id")

                candidate_title = movie_info.get("title", title) if movie_info else title
                target_aliases = [a.get("title") for a in (movie_info.get("alternateTitles", []) if movie_info else [])]

                # Anti-hallucination guard on ID_MATCH: verify title actually corresponds to media
                if initial_category == ErrorCategory.ID_MATCH:
                    if not is_plausible_title_match(title, candidate_title, target_aliases):
                        logger.info(
                            f"  🔍 ID_MATCH has zero direct word overlap with '{candidate_title}'. "
                            f"Running focused Second-Opinion AI Identity Confirmation for '{title}'..."
                        )
                        alias_check = await ai_provider.verify_media_alias(
                            release_title=title,
                            candidate_media={
                                "id": movie_info.get("id") if movie_info else None,
                                "title": candidate_title,
                                "year": movie_info.get("year") if movie_info else None,
                                "aliases": target_aliases,
                            },
                            media_type="movie",
                        )
                        if not alias_check.is_same_media or alias_check.confidence < self.min_confidence:
                            logger.warning(
                                f"  ✖ Second-Opinion AI rejected identity: '{title}' is NOT an alias or translation of "
                                f"'{candidate_title}' ({alias_check.media_relationship}, confidence {alias_check.confidence:.0%}): {alias_check.reasoning}"
                            )
                            stage2.decision = "reject_keep_in_client"
                            stage2.category_tag = "wrong_media"
                            stage2.reasoning = (
                                f"Rejected unrelated media (confirmed by AI identity verification): "
                                f"release '{title}' is not an alias or translation of '{candidate_title}'. {alias_check.reasoning}"
                            )
                        else:
                            logger.info(
                                f"  ✔ Second-Opinion AI confirmed identity: '{title}' is a verified alias/translation of "
                                f"'{candidate_title}' ({alias_check.media_relationship}, confidence {alias_check.confidence:.0%}): {alias_check.reasoning}"
                            )
                            stage2.reasoning = f"{stage2.reasoning} | Verified alias: {alias_check.reasoning}"


            if stage2.decision == "import":
                if not movie_id:
                    record_item(
                        app="Radarr",
                        title=title,
                        category="unknown_media",
                        status="dry_run" if is_dry_run else "dismissed",
                        confidence=stage2.confidence,
                        model=model_label,
                        reasoning=stage2.reasoning or "Could not resolve movie ID in Radarr library",
                        details="Dismissed & blocklisted (kept in client)",
                        item_keys=item_keys,
                    )
                    await self.resolve_queue_item(
                        queue_id=queue_id,
                        download_id=download_id,
                        remove_from_client=False,
                        blocklist=True,
                        skip_redownload=False,
                        dry_run=is_dry_run,
                        title=title,
                    )
                    return False

                candidate_title = movie_info.get("title", title) if movie_info else title
                m_by_path = {m.get("path"): m for m in eligible_manual_items if m.get("path")}
                m_by_name = {
                    (m.get("name") or Path(m.get("path", "")).name): m
                    for m in eligible_manual_items
                }

                files_to_import: List[Dict[str, Any]] = []
                for app_file in stage2.files_to_import:
                    m_file = m_by_path.get(app_file.path) or m_by_name.get(Path(app_file.path).name)
                    if not m_file and len(eligible_manual_items) == 1:
                        m_file = eligible_manual_items[0]
                    if not m_file:
                        continue

                    payload_item = {
                        "path": m_file.get("path"),
                        "movieId": movie_id,
                        "quality": resolve_import_quality(m_file.get("quality"), item.get("quality")),
                        "languages": m_file.get("languages", []),
                        "releaseGroup": m_file.get("releaseGroup"),
                    }
                    if download_id:
                        payload_item["downloadId"] = download_id
                    files_to_import.append(payload_item)

                if files_to_import:
                    cat_tag = stage2.category_tag or ("archive_extracted" if is_extracted_archive else "ai_imported")
                    import_ok = await self.trigger_manual_import(
                        files_to_import, dry_run=is_dry_run, category_tag=cat_tag
                    )
                    status_label = "dry_run" if is_dry_run else ("imported" if import_ok else "failed")
                    record_item(
                        app="Radarr",
                        title=title,
                        category=cat_tag,
                        status=status_label,
                        confidence=stage2.confidence,
                        model=model_label,
                        reasoning=stage2.reasoning,
                        details=f"Imported {len(files_to_import)} movie file(s) into '{candidate_title}'",
                        item_keys=item_keys,
                    )
                    return import_ok

            if stage2.decision == "reject_delete":
                cat_tag = stage2.category_tag or "malware_or_corrupt"
                record_item(
                    app="Radarr",
                    title=title,
                    category=cat_tag,
                    status="dry_run" if is_dry_run else "rejected",
                    confidence=stage2.confidence,
                    model=model_label,
                    reasoning=stage2.reasoning,
                    details="Deleted from client & blocklisted",
                    item_keys=item_keys,
                )
                await self.delete_and_blocklist(
                    queue_id=queue_id,
                    download_id=download_id,
                    dry_run=is_dry_run,
                    title=title,
                )
                return False

            cat_tag = stage2.category_tag or "dismissed"
            record_item(
                app="Radarr",
                title=title,
                category=cat_tag,
                status="dry_run" if is_dry_run else "dismissed",
                confidence=stage2.confidence,
                model=model_label,
                reasoning=stage2.reasoning,
                details="Dismissed, blocklisted & re-searched (kept in client)",
                item_keys=item_keys,
            )
            await self.resolve_queue_item(
                queue_id=queue_id,
                download_id=download_id,
                remove_from_client=False,
                blocklist=True,
                skip_redownload=False,
                dry_run=is_dry_run,
                title=title,
            )
            return False

        finally:
            if self.extraction_config.delete_after_import and staging_dir_to_clean and staging_dir_to_clean.exists():
                try:
                    shutil.rmtree(staging_dir_to_clean, ignore_errors=True)
                    logger.info(
                        f"  🧹 Cleaned up extracted staging folder '{staging_dir_to_clean}'. Original archive preserved."
                    )
                except Exception as ce:
                    logger.debug(f"Failed to clean up staging folder '{staging_dir_to_clean}': {ce}")

    # =========================================================================
    # Missing Movie Search Engine (Radarr)
    # =========================================================================

    async def get_quality_profiles(self) -> Dict[int, Dict[str, Any]]:
        """Fetch Radarr's live quality profiles keyed by profile ID."""
        try:
            data = await self._get("qualityprofile")
            if not isinstance(data, list):
                return {}
            profiles: Dict[int, Dict[str, Any]] = {}
            for p in data:
                if not isinstance(p, dict):
                    continue
                raw_id = p.get("id")
                if raw_id is None or isinstance(raw_id, bool):
                    continue
                try:
                    pid = int(raw_id)
                except (TypeError, ValueError):
                    continue
                profiles[pid] = p
            return profiles
        except Exception as e:
            logger.warning(f"  ⚠️ Failed to fetch Radarr quality profiles: {e}")
            return {}

    @staticmethod
    def parse_quality_profile_rules(profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """
        Parse a live Radarr quality profile into allowed quality IDs, low-to-high
        group ranks (preserving Radarr's item ordering), and minFormatScore.
        """
        if not isinstance(profile, dict):
            return None

        allowed_quality_ids = set()
        quality_group_ranks: Dict[int, int] = {}
        items = profile.get("items") or []
        if isinstance(items, list):
            for idx, item in enumerate(items):
                if not isinstance(item, dict) or not item.get("allowed"):
                    continue
                sub_items = item.get("items") or []
                if isinstance(sub_items, list) and sub_items:
                    # Radarr v3 controls `allowed` only on the parent group; child entries
                    # routinely carry `"allowed": false` (e.g. Recyclarr/TRaSH-synced profiles).
                    for sub in sub_items:
                        if not isinstance(sub, dict):
                            continue
                        q = sub.get("quality")
                        if isinstance(q, dict) and q.get("id") is not None:
                            try:
                                qid = int(q["id"])
                            except (TypeError, ValueError):
                                continue
                            allowed_quality_ids.add(qid)
                            quality_group_ranks[qid] = idx
                else:
                    q = item.get("quality")
                    if isinstance(q, dict) and q.get("id") is not None:
                        try:
                            qid = int(q["id"])
                        except (TypeError, ValueError):
                            continue
                        allowed_quality_ids.add(qid)
                        quality_group_ranks[qid] = idx

        raw_min_cf = profile.get("minFormatScore")
        min_format_score: Optional[int] = None
        if raw_min_cf is not None:
            try:
                min_format_score = int(raw_min_cf)
            except (TypeError, ValueError):
                min_format_score = None

        return {
            "allowed_quality_ids": allowed_quality_ids,
            "quality_group_ranks": quality_group_ranks,
            "min_format_score": min_format_score,
            "name": str(profile.get("name") or ""),
        }

    async def get_movie_releases(self, movie_id: int) -> List[Dict[str, Any]]:
        """Query Radarr's Interactive Search endpoint for all releases of a specific movie."""
        url = f"{self.base_url}/api/v3/release"
        params = {"movieId": movie_id}
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.get(url, headers=self.headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []

    async def grab_release(
        self,
        guid: str,
        indexer_id: int,
        movie_id: int,
        dry_run: Optional[bool] = None,
        title: str = "",
        release: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Force-grab a specific release via POST /api/v3/release."""
        self._last_grab_error = ""
        if not guid or indexer_id is None or not movie_id:
            return False

        if isinstance(indexer_id, bool) or isinstance(movie_id, bool):
            self._last_grab_error = f"Invalid indexerId/movieId: indexerId={indexer_id!r}, movieId={movie_id!r}"[:200]
            logger.warning(f"  ⚠️ Force-grab failed for release '{title}': {self._last_grab_error}")
            return False

        try:
            coerced_indexer_id = int(indexer_id)
            coerced_movie_id = int(movie_id)
        except (TypeError, ValueError) as e:
            self._last_grab_error = f"Invalid indexerId/movieId ({e})"[:200]
            logger.warning(f"  ⚠️ Force-grab failed for release '{title}': {self._last_grab_error}")
            return False

        is_dry = self.dry_run if dry_run is None else dry_run
        if is_dry:
            logger.info(
                f"  [DRY RUN] Would force-grab release '{title}' (GUID: {guid}, Indexer: {coerced_indexer_id}, MovieId: {coerced_movie_id})"
            )
            return True

        payload: Dict[str, Any] = {
            "guid": guid,
            "indexerId": coerced_indexer_id,
            "movieId": coerced_movie_id,
        }
        if release:
            for field in (
                "title",
                "downloadUrl",
                "protocol",
                "publishDate",
                "size",
                "indexer",
                "infoUrl",
                "commentUrl",
            ):
                val = release.get(field)
                if val is not None and field not in payload:
                    payload[field] = val

        url = f"{self.base_url}/api/v3/release"
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(url, headers=self.headers, json=payload)
                if resp.status_code in (200, 201):
                    logger.info(
                        f"  ✔ Force-grabbed release '{title}' (Indexer: {coerced_indexer_id}, MovieId: {coerced_movie_id})"
                    )
                    return True
                else:
                    self._last_grab_error = (resp.text or f"HTTP {resp.status_code}")[:200]
                    logger.warning(
                        f"  ⚠️ Force-grab failed for release '{title}' (HTTP {resp.status_code}): {resp.text}"
                    )
                    return False
        except Exception as e:
            resp_obj = getattr(e, "response", None)
            resp_text = getattr(resp_obj, "text", None) if resp_obj is not None else None
            err_msg = f"{e}: {resp_text}" if resp_text else str(e)
            if not err_msg:
                err_msg = type(e).__name__
            self._last_grab_error = err_msg[:200]
            logger.warning(f"  ⚠️ Force-grab error for release '{title}': {self._last_grab_error}")
            return False

    @staticmethod
    def _safe_int(val: Any, default: int = 0) -> int:
        """Safely coerce a value to int, returning default for None, bool, or non-numeric values."""
        if val is None or isinstance(val, bool):
            return default
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_iso_date(val: Any) -> Optional[datetime]:
        """Parse an ISO-8601 date string into a timezone-aware UTC datetime."""
        if not val or not isinstance(val, str):
            return None
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    @staticmethod
    def _extract_quality_name(release: Dict[str, Any]) -> str:
        """Safely extract the nested quality name from a Radarr release payload."""
        outer = release.get("quality")
        if not isinstance(outer, dict):
            return ""
        inner = outer.get("quality")
        if not isinstance(inner, dict):
            return ""
        name = inner.get("name")
        return str(name).strip() if name else ""

    @staticmethod
    def _extract_quality_id(release: Dict[str, Any]) -> int:
        """Safely extract the nested quality id from a Radarr release payload."""
        outer = release.get("quality")
        if not isinstance(outer, dict):
            return 0
        inner = outer.get("quality")
        if not isinstance(inner, dict):
            return 0
        return RadarrClient._safe_int(inner.get("id"), 0)

    @staticmethod
    def _normalize_rejections(release: Dict[str, Any]) -> List[str]:
        """Safely normalize Radarr rejection entries (strings or dicts) into lowercase non-empty strings."""
        raw = release.get("rejections") or []
        if not isinstance(raw, list):
            return []
        result: List[str] = []
        for r in raw:
            if isinstance(r, dict):
                text = str(r.get("reason") or "").strip().lower()
            elif r is not None:
                text = str(r).strip().lower()
            else:
                text = ""
            if text:
                result.append(text)
        return result

    @staticmethod
    def _extract_language_names(release: Dict[str, Any]) -> List[str]:
        """Safely extract non-empty language names from a Radarr release payload."""
        raw = release.get("languages") or []
        if not isinstance(raw, list):
            return []
        names: List[str] = []
        for lang in raw:
            if isinstance(lang, dict):
                name = str(lang.get("name") or "").strip()
            elif lang is not None:
                name = str(lang).strip()
            else:
                name = ""
            if name:
                names.append(name)
        return names

    @classmethod
    def _rank_movie_release(
        cls,
        release: Dict[str, Any],
        quality_profile: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, int, int, int, int, int]:
        """
        Rank Radarr-approved releases first, then by the live Radarr profile's
        quality-group tier (so cross-tier hierarchy is respected), then by
        customFormatScore (so CF preferences break ties within grouped qualities,
        e.g. Bluray/WEBDL-1080p beating fallback Remux-1080p inside the same group),
        followed by qualityWeight, seeders, and size.
        """
        approved_rank = 1 if release.get("approved") else 0
        rules = cls.parse_quality_profile_rules(quality_profile)
        if rules is not None:
            group_rank = rules["quality_group_ranks"].get(cls._extract_quality_id(release), -1)
        else:
            group_rank = 0
        score = cls._safe_int(release.get("customFormatScore"), 0)
        qw = cls._safe_int(release.get("qualityWeight"), 0) or cls._extract_quality_id(release)
        seeders = cls._safe_int(release.get("seeders"), 0)
        size = cls._safe_int(release.get("size"), 0)
        return (approved_rank, group_rank, score, qw, seeders, size)

    @classmethod
    def classify_movie_release(
        cls,
        release: Dict[str, Any],
        movie: Dict[str, Any],
        min_seeders: int = 1,
        min_custom_format_score: Optional[int] = None,
        quality_profile: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Classify a Radarr release candidate using an allowlist-only model that defers
        quality, custom format, language, release-profile, and availability rules to Radarr:
        - 'tier1_eligible': Approved by Radarr (or rejected solely due to existing-file
                            quality/cutoff rules with a clean title match and no extra sequel token).
        - 'tier2_candidate': Rejected solely for title-matching issues (e.g. 'Unknown Movie')
                             with zero profile/quality/language/CF/seeder/blocklist rejections.
                             When `quality_profile` is supplied, also enforces the live profile's
                             allowed quality IDs and minFormatScore because Radarr short-circuits
                             those checks whenever title matching fails.
        - 'rejected': Empty title, <100MB sample/trailer, below configured min_seeders or
                      min_custom_format_score, disallowed by the live Radarr quality profile on
                      title-mismatch releases, or rejected by Radarr for any non-title reason.
        """
        title = str(release.get("title") or "").strip()
        size = cls._safe_int(release.get("size"), 0)
        if not title or size < 100 * 1024 * 1024:  # Less than 100MB is likely sample/trailer
            return "rejected"

        protocol = str(release.get("protocol") or "").lower()
        if protocol == "torrent" and min_seeders > 0 and cls._safe_int(release.get("seeders"), 0) < min_seeders:
            return "rejected"

        cf_score = cls._safe_int(release.get("customFormatScore"), 0)
        if min_custom_format_score is not None and cf_score < min_custom_format_score:
            return "rejected"

        rejections = cls._normalize_rejections(release)
        is_approved = bool(release.get("approved"))

        if is_approved and not rejections:
            return "tier1_eligible"

        if not rejections:
            return "rejected"

        has_title_mismatch = False
        for r_low in rejections:
            is_title_mismatch = any(p in r_low for p in TITLE_MISMATCH_MOVIE_REJECTION_PATTERNS)
            is_existing_quality = any(p in r_low for p in EXISTING_FILE_MOVIE_REJECTION_PATTERNS)
            if is_title_mismatch:
                has_title_mismatch = True
            elif not is_existing_quality:
                # Respect all other Radarr rejections (profile, quality, CF, language, blocklist, seeders, size, etc.)
                return "rejected"

        if has_title_mismatch:
            # Radarr short-circuits profile/quality/CF checks when it cannot match the movie
            # title ("Unknown Movie"), omitting "<Quality> is not wanted in profile" and
            # CF-minimum rejections. Validate against the movie's live Radarr quality profile
            # so unchecked formats (e.g. SDTV, DVD, CAM, 2160p) and sub-minimum CF scores
            # cannot slip past Radarr rules via Tier 2 AI.
            rules = cls.parse_quality_profile_rules(quality_profile)
            if rules is None:
                if movie.get("qualityProfileId") is not None:
                    return "rejected"
                return "tier2_candidate"

            qid = cls._extract_quality_id(release)
            if qid not in rules["allowed_quality_ids"]:
                return "rejected"
            if rules["min_format_score"] is not None:
                min_cf = rules["min_format_score"]
                # On "Unknown Movie" releases Radarr short-circuits CF evaluation to
                # customFormatScore=0 / customFormats=[], so only enforce a positive
                # minFormatScore when Radarr actually evaluated CFs.
                cfs_evaluated = bool(release.get("customFormats")) or cf_score != 0
                if cf_score < min_cf and (min_cf <= 0 or cfs_evaluated):
                    return "rejected"
            return "tier2_candidate"

        # Rejections were solely existing-file/cutoff related: guard against wrong-movie/sequel false positives
        movie_title = str(movie.get("title") or "").lower()
        clean_title = str(movie.get("cleanTitle") or "").lower()
        title_lower = title.lower()

        is_clean_title = is_plausible_title_match(title, movie_title, [clean_title] if clean_title else None)
        sequel_tokens = {"part", "chapter", "sequel", "ii", "iii", "iv", "v", "two", "three", "four", "five", "2", "3", "4", "5"}
        rel_lower_tokens = set(re.findall(r"[a-z0-9]+", title_lower))
        movie_lower_tokens = set(re.findall(r"[a-z0-9]+", movie_title))
        has_extra_sequel = bool((rel_lower_tokens & sequel_tokens) - (movie_lower_tokens & sequel_tokens))

        if is_clean_title and not has_extra_sequel:
            return "tier1_eligible"

        return "tier2_candidate"

    @staticmethod
    def is_movie_eligible_for_search(
        movie: Dict[str, Any],
        min_release_delay_days: int = 1,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """
        Determine if a movie is monitored, missing from disk, and available for search
        according to Radarr's minimumAvailability / isAvailable and release dates plus grace delay.
        """
        if not movie.get("monitored") or movie.get("hasFile"):
            return False

        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        delay = timedelta(days=max(0, int(min_release_delay_days)))

        status = str(movie.get("status") or "").lower()
        min_avail = str(movie.get("minimumAvailability") or "").lower()
        is_available = movie.get("isAvailable")

        # If Radarr explicitly reports the movie is not yet available under its
        # configured minimumAvailability (or Availability Delay), defer to Radarr.
        if is_available is False:
            return False

        home_dates = [
            dt for dt in (
                RadarrClient._parse_iso_date(movie.get("digitalRelease")),
                RadarrClient._parse_iso_date(movie.get("physicalRelease")),
            )
            if dt is not None
        ]
        cinema_dt = RadarrClient._parse_iso_date(movie.get("inCinemas"))

        # 1. Digital/physical home release dates satisfy all availability modes once past grace delay.
        if home_dates:
            if now >= (min(home_dates) + delay):
                return True
            if min_avail == "announced":
                return True
            if min_avail == "incinemas":
                if cinema_dt is not None:
                    return now >= (cinema_dt + delay)
                return bool(is_available)
            return False

        # 2. Only inCinemas date is present (no digital/physical dates in metadata).
        if cinema_dt is not None:
            if min_avail == "announced":
                return True
            if min_avail == "incinemas":
                return now >= (cinema_dt + delay)
            # Default / minimumAvailability == "released":
            # Wait for release; allow once Radarr marks status == "released" or isAvailable == True.
            if status == "released" or is_available is True:
                return now >= (cinema_dt + delay)
            return False

        # 3. No explicit dates — fall back to Radarr availability/status flags.
        if min_avail == "announced":
            return True
        return bool(is_available) or status == "released"

    async def run_missing_movie_search(
        self,
        ai_provider: Optional[BaseAIProvider] = None,
        dry_run: Optional[bool] = None,
        force: bool = False,
    ) -> int:
        """
        Scan Radarr library for monitored missing movies and search/grab qualifying releases.
        1. Find released missing movies not in cooldown.
        2. Query Radarr indexers via GET /api/v3/release?movieId=X.
        3. Match Tier 1 approved releases in-memory for 0 AI tokens.
        4. For remaining movies with candidate releases, evaluate via AI movie matcher.
        5. Force-grab winning release and update cooldown/metrics.
        """
        is_dry_run = self.dry_run if dry_run is None else dry_run
        if not self.missing_movie_config.enabled and not force:
            logger.debug("Missing movie search is disabled in config.")
            return 0

        cooldown_days = max(1, int(self.missing_movie_config.movie_cooldown_days))
        max_movies = max(1, int(self.missing_movie_config.max_movies_per_run))
        delay_days = max(0, int(self.missing_movie_config.min_release_delay_days))

        metrics.update_task_status(
            "missing_movie_search",
            state="running",
            progress="Scanning Radarr library for missing movies...",
        )
        logger.info(
            f"🎬 Running Radarr Missing Movie Search (Max movies: {max_movies}, Release delay: {delay_days}d, Cooldown: {cooldown_days}d)..."
        )

        try:
            all_movies = await self.get_all_movies()
        except Exception as e:
            logger.error(f"  ❌ Failed to fetch movies from Radarr: {e}")
            metrics.update_task_status("missing_movie_search", state="idle", progress=f"Error fetching movies: {e}")
            return 0

        # Filter eligible movies
        eligible_movies = [
            m for m in all_movies
            if self.is_movie_eligible_for_search(m, delay_days)
        ]

        active_movies: List[Dict[str, Any]] = []
        for m in eligible_movies:
            mid = self._safe_int(m.get("id"), 0)
            if not mid:
                continue
            retry_key = f"movie_retry:radarr:{mid}"
            if metrics.is_item_attempted_within_days([retry_key], days=cooldown_days):
                continue
            if not metrics.db and retry_key in self._attempted_movie_retry_keys:
                continue
            active_movies.append(m)

        if not active_movies:
            logger.info("  ✔ No eligible missing movies due for search (all satisfied, unreleased, or on cooldown).")
            metrics.update_task_status("missing_movie_search", state="idle", progress="No movies due for search.")
            return 0

        # Prioritize and take up to max_movies
        target_movies = active_movies[:max_movies]
        logger.info(f"  🎬 Found {len(active_movies)} eligible missing movie(s). Processing top {len(target_movies)}...")

        quality_profiles: Dict[int, Dict[str, Any]] = {}
        if any(m.get("qualityProfileId") is not None for m in target_movies):
            quality_profiles = await self.get_quality_profiles()

        grabbed_count = 0
        for m in target_movies:
            mid = self._safe_int(m.get("id"), 0)
            title = m.get("title") or f"Movie #{mid}"
            year = m.get("year") or ""
            movie_label = f"{title} ({year})" if year else title
            retry_key = f"movie_retry:radarr:{mid}"

            movie_profile: Optional[Dict[str, Any]] = None
            raw_pid = m.get("qualityProfileId")
            profile_unavailable = False
            if raw_pid is not None:
                if not isinstance(raw_pid, bool):
                    try:
                        movie_profile = quality_profiles.get(int(raw_pid))
                    except (TypeError, ValueError):
                        movie_profile = None
                if movie_profile is None:
                    profile_unavailable = True
                    logger.warning(
                        f"  ⚠️ Quality profile {raw_pid!r} unavailable for '{movie_label}'; "
                        "skipping Tier 2 candidates (fail closed)."
                    )

            metrics.update_task_status(
                "missing_movie_search",
                progress=f"Searching releases for '{movie_label}'...",
            )
            logger.info(f"  🔎 Searching releases for missing movie '{movie_label}'...")

            try:
                releases = await self.get_movie_releases(mid)
            except Exception as e:
                logger.warning(f"  ⚠️ Failed to fetch releases for '{movie_label}': {e}")
                releases = []

            if not releases:
                logger.info(f"  ℹ️ No indexer releases found for '{movie_label}'. Marking cooldown.")
                metrics.record_processed_item(
                    app="Radarr",
                    title=movie_label,
                    category="missing_movie",
                    status="skipped",
                    confidence=None,
                    model="Radarr (Interactive Search)",
                    reasoning=f"No indexer releases found for missing movie '{movie_label}'.",
                    details=f"Checked Radarr indexers; 0 releases returned.",
                    item_keys=[retry_key],
                    trigger_source="movie_search",
                    release_source="AImportarr Movie Search",
                    indexer=None,
                    queue_messages=f"Missing movie ({movie_label})",
                )
                self._attempted_movie_retry_keys.add(retry_key)
                continue

            # Classify releases
            tier1_candidates = []
            tier2_candidates = []
            for rel in releases:
                cls = self.classify_movie_release(
                    rel,
                    m,
                    min_seeders=self.missing_movie_config.min_seeders,
                    min_custom_format_score=self.missing_movie_config.min_custom_format_score,
                    quality_profile=movie_profile,
                )
                if cls == "tier1_eligible":
                    tier1_candidates.append(rel)
                elif cls == "tier2_candidate":
                    tier2_candidates.append(rel)

            winning_rel = None
            decider_model = ""
            conf = 0.0
            reason = ""

            # Tier 1 in-memory match (0 AI tokens)
            if tier1_candidates:
                tier1_candidates.sort(
                    key=lambda r: self._rank_movie_release(r, quality_profile=movie_profile),
                    reverse=True,
                )
                winning_rel = tier1_candidates[0]
                decider_model = "Radarr (Direct Match)"
                conf = 1.0
                reason = f"Selected top approved release '{winning_rel.get('title')}' for missing movie '{movie_label}'."
                logger.info(f"  ✔ Tier 1 match found for '{movie_label}': '{winning_rel.get('title')}'")

            # Tier 2 AI matcher fallback
            elif tier2_candidates and ai_provider and not profile_unavailable:
                tier2_candidates.sort(
                    key=lambda r: self._rank_movie_release(r, quality_profile=movie_profile),
                    reverse=True,
                )
                logger.info(f"  🤖 Evaluating {len(tier2_candidates)} rejected candidate(s) for '{movie_label}' with AI...")
                orig_lang_obj = m.get("originalLanguage")
                orig_lang_name = (
                    str(orig_lang_obj.get("name") or "").strip()
                    if isinstance(orig_lang_obj, dict)
                    else ""
                )
                movie_info = {
                    "id": mid,
                    "title": title,
                    "originalTitle": m.get("originalTitle"),
                    "originalLanguage": orig_lang_name or None,
                    "year": year,
                    "aliases": [
                        a.get("title")
                        for a in (m.get("alternateTitles") or [])
                        if isinstance(a, dict) and a.get("title")
                    ],
                }
                compact_candidates = [
                    {
                        "guid": r.get("guid"),
                        "title": r.get("title"),
                        "quality": self._extract_quality_name(r) or "Unknown",
                        "languages": self._extract_language_names(r),
                        "customFormatScore": self._safe_int(r.get("customFormatScore"), 0),
                        "qualityWeight": self._safe_int(r.get("qualityWeight"), 0),
                        "seeders": self._safe_int(r.get("seeders"), 0),
                        "size": self._safe_int(r.get("size"), 0),
                        "rejections": self._normalize_rejections(r),
                    }
                    for r in tier2_candidates[:25]
                ]
                try:
                    match_result = await ai_provider.evaluate_missing_movie(movie_info, compact_candidates)
                    if match_result.matched_guid and match_result.confidence >= self.min_confidence:
                        winning_rel = next((r for r in tier2_candidates if r.get("guid") == match_result.matched_guid), None)
                        if winning_rel:
                            decider_model = match_result.model_name
                            conf = match_result.confidence
                            reason = match_result.reasoning
                            logger.info(
                                f"  ✔ Stage 2 AI matched '{winning_rel.get('title')}' for '{movie_label}' "
                                f"(Model: {decider_model}, Confidence: {int(conf * 100)}%)"
                            )
                except Exception as e:
                    logger.warning(f"  ⚠️ AI movie matching failed for '{movie_label}': {e}")

            if winning_rel:
                grab_ok = await self.grab_release(
                    guid=winning_rel.get("guid"),
                    indexer_id=winning_rel.get("indexerId"),
                    movie_id=mid,
                    dry_run=is_dry_run,
                    title=winning_rel.get("title", ""),
                    release=winning_rel,
                )
                if grab_ok:
                    grabbed_count += 1
                    status = "dry_run" if is_dry_run else "imported"
                    metrics.record_processed_item(
                        app="Radarr",
                        title=movie_label,
                        category="missing_movie",
                        status=status,
                        confidence=conf,
                        model=decider_model,
                        reasoning=reason,
                        details=f"{'Would grab' if is_dry_run else 'Grabbed'} release: {winning_rel.get('title')}",
                        item_keys=[retry_key],
                        trigger_source="movie_search",
                        release_source="AImportarr Movie Search",
                        indexer=winning_rel.get("indexer") if winning_rel else None,
                        queue_messages=f"Missing movie ({movie_label})",
                    )
                    self._attempted_movie_retry_keys.add(retry_key)
                else:
                    err_note = f" ({self._last_grab_error})" if self._last_grab_error else ""
                    metrics.record_processed_item(
                        app="Radarr",
                        title=movie_label,
                        category="missing_movie",
                        status="failed",
                        confidence=conf,
                        model=decider_model,
                        reasoning=f"{reason} Grab failed: {self._last_grab_error}".strip() if self._last_grab_error else reason,
                        details=f"Failed to grab release: {winning_rel.get('title')}{err_note}",
                        item_keys=[retry_key],
                        trigger_source="movie_search",
                        release_source="AImportarr Movie Search",
                        indexer=winning_rel.get("indexer") if winning_rel else None,
                        queue_messages=f"Missing movie ({movie_label})",
                    )
                    self._attempted_movie_retry_keys.add(retry_key)
            else:
                logger.info(f"  ℹ️ No qualifying release found for '{movie_label}'. Marking cooldown.")
                metrics.record_processed_item(
                    app="Radarr",
                    title=movie_label,
                    category="missing_movie",
                    status="skipped",
                    confidence=conf if conf > 0 else None,
                    model=decider_model or "Radarr (Interactive Search)",
                    reasoning=f"No qualifying release found among {len(releases)} candidate(s) for '{movie_label}'.",
                    details=f"Checked {len(releases)} release(s); none passed criteria.",
                    item_keys=[retry_key],
                    trigger_source="movie_search",
                    release_source="AImportarr Movie Search",
                    indexer=None,
                    queue_messages=f"Missing movie ({movie_label})",
                )
                self._attempted_movie_retry_keys.add(retry_key)

        metrics.update_task_status(
            "missing_movie_search",
            state="idle",
            progress=f"Grabbed {grabbed_count} movie(s)",
            last_run=datetime.now(timezone.utc).isoformat(),
            items_grabbed=grabbed_count,
        )
        return grabbed_count
