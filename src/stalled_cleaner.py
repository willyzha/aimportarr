import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import httpx

from .config import StalledCleanerConfig
from .metrics import metrics

logger = logging.getLogger("aimportarr.stalled_cleaner")

STALLED_DL_STATES = {"stalleddl"}
META_STUCK_STATES = {"metadl", "forcedmetadl"}
INCOMPLETE_IGNORED_QUEUE_STATES = {"imported", "importing"}


def parse_torrent_tags(raw_tags: Any) -> Set[str]:
    """Parse qBittorrent tags (comma-separated string or list) into normalized lowercase tags."""
    if not raw_tags:
        return set()
    if isinstance(raw_tags, list):
        return {str(t).strip().lower() for t in raw_tags if str(t).strip()}
    return {t.strip().lower() for t in str(raw_tags).split(",") if t.strip()}


def extract_qbit_clients(download_clients: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract enabled qBittorrent client connection specs from Sonarr/Radarr /downloadclient records."""
    clients: List[Dict[str, Any]] = []
    for dc in download_clients or []:
        if not dc.get("enable", True):
            continue
        if str(dc.get("implementation") or "").lower() != "qbittorrent":
            continue
        fields = {
            f.get("name"): f.get("value")
            for f in (dc.get("fields") or [])
            if isinstance(f, dict) and f.get("name")
        }
        host = str(fields.get("host") or "").strip()
        port = fields.get("port")
        if not host or not port:
            continue
        scheme = "https" if fields.get("useSsl") else "http"
        url_base = str(fields.get("urlBase") or "").strip().strip("/")
        base_prefix = f"/{url_base}" if url_base else ""
        clients.append({
            "url": f"{scheme}://{host}:{port}{base_prefix}",
            "host": host,
            "username": str(fields.get("username") or "").strip() or None,
            "password": str(fields.get("password") or "") or None,
        })
    return clients


async def query_qbittorrent_torrents(
    qbit_url: str,
    hashes: Optional[List[str]] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Query qBittorrent /api/v2/torrents/info, logging in first only when required."""
    params: Dict[str, Any] = {}
    if hashes:
        params["hashes"] = "|".join(str(h).strip().lower() for h in hashes if h)

    base = qbit_url.rstrip("/")
    info_url = f"{base}/api/v2/torrents/info"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(info_url, params=params)
            if resp.status_code in (401, 403) and username and password:
                login_resp = await client.post(
                    f"{base}/api/v2/auth/login",
                    data={"username": username, "password": password},
                )
                if login_resp.status_code == 200 and "Ok" in (login_resp.text or ""):
                    resp = await client.get(info_url, params=params)
            if resp.status_code != 200:
                logger.debug(f"qBittorrent query '{info_url}' returned HTTP {resp.status_code}")
                return None
            data = resp.json()
            return data if isinstance(data, list) else None
    except Exception as e:
        logger.debug(f"qBittorrent query '{info_url}' failed: {e}")
        return None


def evaluate_stalled_torrent(
    torrent: Dict[str, Any],
    cfg: StalledCleanerConfig,
    now_epoch: Optional[float] = None,
) -> Tuple[bool, str, float]:
    """
    Determine if a qBittorrent torrent qualifies for stalled cleanup.
    Returns (should_clean, reason, stalled_hours).
    """
    state_raw = str(torrent.get("state") or "")
    state = state_raw.strip().lower()
    allowed_states = set(STALLED_DL_STATES)
    if cfg.include_metadata_stuck:
        allowed_states |= META_STUCK_STATES

    if state not in allowed_states:
        return False, f"state '{state_raw}' is not stalled", 0.0

    progress = float(torrent.get("progress") or 0.0)
    amount_left = torrent.get("amount_left")
    if progress >= 0.999 or amount_left == 0:
        return False, "torrent is already completed", 0.0

    if int(torrent.get("dlspeed") or 0) >= 1024:
        return False, "torrent is actively downloading", 0.0

    if cfg.ignore_private_trackers and (bool(torrent.get("is_private")) or bool(torrent.get("private"))):
        return False, "protected private tracker torrent (is_private=True)", 0.0

    t_tags = parse_torrent_tags(torrent.get("tags", ""))
    ignored = {str(t).strip().lower() for t in (cfg.ignore_tags or []) if str(t).strip()}
    matched_tags = sorted(t_tags & ignored)
    if matched_tags:
        return False, f"protected by ignored tag(s): {', '.join(matched_tags)}", 0.0

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    last_act = int(torrent.get("last_activity") or 0)
    added_on = int(torrent.get("added_on") or 0)
    ref_ts = max(last_act, added_on)
    if ref_ts <= 0:
        return False, "missing torrent activity/added timestamp", 0.0

    stalled_hours = max(0.0, (now_ts - ref_ts) / 3600.0)
    threshold = max(0.25, float(cfg.max_stalled_hours))
    if stalled_hours < threshold:
        return False, f"stalled {stalled_hours:.1f}h < threshold {threshold:.1f}h", stalled_hours

    tag_desc = sorted(t_tags) or ["none"]
    return (
        True,
        f"stalled in '{state_raw}' for {stalled_hours:.1f}h (threshold: {threshold:.1f}h, progress: {progress:.1%}, tags: {tag_desc})",
        stalled_hours,
    )


def _is_torrent_queue_item(item: Dict[str, Any]) -> bool:
    proto = str(item.get("protocol") or "").strip().lower()
    if proto == "torrent":
        return True
    if proto:
        return False
    dl_id = str(item.get("downloadId") or "").strip()
    return len(dl_id) == 40 and all(c in "0123456789abcdefABCDEF" for c in dl_id)


async def run_stalled_torrent_cleaner(
    sonarr_client: Optional[Any],
    radarr_client: Optional[Any],
    cfg: StalledCleanerConfig,
    dry_run: bool = False,
) -> int:
    """
    Scan active Sonarr and Radarr download queues, verify stalled downloads directly
    in qBittorrent, skip protected/ignored tags, and delete + blocklist dead public torrents.
    Returns the number of stalled torrents cleaned (or simulated in dry_run).
    """
    logger.info(
        f"🧹 Running Stalled Public Torrent Cleaner (Threshold: {cfg.max_stalled_hours:.1f}h, "
        f"Ignore tags: {cfg.ignore_tags or []}, Ignore private trackers: {cfg.ignore_private_trackers})..."
    )
    metrics.update_task_status(
        "stalled_cleaner",
        state="running",
        progress="Scanning Sonarr & Radarr queues for stalled torrents...",
    )

    cleaned_count = 0
    apps = [(label, client) for label, client in (("Sonarr", sonarr_client), ("Radarr", radarr_client)) if client]

    for app_label, client in apps:
        try:
            queue_items = await client.get_queue()
        except Exception as e:
            logger.warning(f"  ⚠️ Failed to fetch {app_label} queue for stalled check: {e}")
            continue

        candidates: List[Dict[str, Any]] = []
        seen_hashes: Set[str] = set()
        dismissed = getattr(client, "_dismissed_downloads", set())

        for item in queue_items or []:
            dl_id = str(item.get("downloadId") or "").strip()
            if not dl_id or not _is_torrent_queue_item(item):
                continue
            dl_key = dl_id.upper()
            if dl_key in seen_hashes or dl_id in dismissed:
                continue
            tracked_state = str(item.get("trackedDownloadState") or "").strip().lower()
            if tracked_state in INCOMPLETE_IGNORED_QUEUE_STATES:
                continue
            seen_hashes.add(dl_key)
            candidates.append(item)

        if not candidates:
            continue

        try:
            download_clients = await client.get_download_clients()
        except Exception:
            download_clients = []
        qbit_clients = extract_qbit_clients(download_clients)
        if not qbit_clients:
            logger.debug(f"  ℹ️ No enabled qBittorrent client found in {app_label}; skipping stalled check safely.")
            continue

        torrents_by_hash: Dict[str, Dict[str, Any]] = {}
        target_hashes = [str(c.get("downloadId") or "").strip() for c in candidates if c.get("downloadId")]
        for qbit in qbit_clients:
            res = await query_qbittorrent_torrents(
                qbit["url"],
                hashes=target_hashes,
                username=qbit.get("username"),
                password=qbit.get("password"),
            )
            if res:
                for t in res:
                    t_hash = str(t.get("hash") or "").strip().upper()
                    if t_hash:
                        torrents_by_hash[t_hash] = t

        if not torrents_by_hash:
            logger.debug(f"  ℹ️ Could not match any queued {app_label} torrent hashes in qBittorrent.")
            continue

        for item in candidates:
            dl_id = str(item.get("downloadId") or "").strip()
            queue_id = item.get("id")
            title = str(item.get("title") or dl_id)
            torrent = torrents_by_hash.get(dl_id.upper())
            if not torrent or not queue_id:
                continue

            should_clean, reason, stalled_hours = evaluate_stalled_torrent(torrent, cfg)
            if not should_clean:
                logger.debug(f"  Skipping '{title}' ({app_label}): {reason}")
                continue

            release_source, indexer = (None, None)
            try:
                release_source, indexer = await client.get_grab_provenance(dl_id)
            except Exception:
                pass

            action_ok = await client.resolve_queue_item(
                queue_id=int(queue_id),
                download_id=dl_id,
                remove_from_client=True,
                blocklist=True,
                skip_redownload=not cfg.trigger_research,
                dry_run=dry_run,
                title=title,
            )

            t_state = str(torrent.get("state") or "stalledDL")
            t_progress = float(torrent.get("progress") or 0.0)
            research_note = ", and triggered replacement search" if cfg.trigger_research else ""
            research_tag = " + re-searched" if cfg.trigger_research else ""
            status_val = "dry_run" if dry_run else ("rejected" if action_ok else "failed")

            metrics.record_processed_item(
                app=app_label,
                title=title,
                category="stalled_torrent",
                status=status_val,
                confidence=1.0,
                model=f"{app_label} (Stalled Rule)",
                reasoning=(
                    f"Stalled public torrent cleanup: {reason}. Removed from qBittorrent, "
                    f"blocklisted in {app_label}{research_note}."
                ),
                details=(
                    f"{'Would delete' if dry_run else ('Deleted' if action_ok else 'Failed to delete')} "
                    f"stalled torrent ({t_state}, {stalled_hours:.1f}h inactive) & blocklisted{research_tag}"
                ),
                item_keys=[f"stalled:{app_label.lower()}:{dl_id}"],
                trigger_source="stalled_cleaner",
                queue_messages=f"qBittorrent state: {t_state} ({t_progress:.1%}, inactive {stalled_hours:.1f}h)",
                release_source=release_source,
                indexer=indexer,
            )
            if action_ok:
                cleaned_count += 1

    metrics.update_task_status(
        "stalled_cleaner",
        progress=None,
        items_grabbed=cleaned_count,
    )
    return cleaned_count
