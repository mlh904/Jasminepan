from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.guessit_fallback import guessit_episode_numbers
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services.tmdb_cache import get_tmdb_detail_cached


logger = logging.getLogger(__name__)


def preserve_saved_progress(previous, observed):
    """同步目录现状不能将已确认的快照进度写低；不读取成功凭证。"""
    old_s, old_e, _ = previous
    new_s, new_e, _ = observed
    if new_s is None or new_e is None:
        return previous
    if old_s is not None and old_e is not None and (int(old_s), int(old_e)) > (int(new_s), int(new_e)):
        return previous
    return observed


_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso",
    ".cas",
    ".zip"
}


def _normalize_savepath(savepath: str | None) -> str | None:
    raw = str(savepath or "").strip()
    if not raw:
        return None
    if raw in {"0", "/"}:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    raw = raw.rstrip("/")
    return raw or "/"


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError):
        return None


def _resolve_drive_account_id(db: Session, account_name: str) -> int | None:
    name = str(account_name or "").strip()
    if not name:
        return None
    return db.execute(select(DriveAccount.id).where(DriveAccount.name == name)).scalars().first()


def _resolve_dir_fid(adapter: Any, savepath: str) -> str | None:
    if savepath == "/":
        return "0"
    fid_list = adapter.get_fids([savepath]) or []
    match = None
    for item in fid_list:
        item_path = item.get("file_path") or item.get("path") or item.get("filePath")
        if str(item_path) == savepath:
            match = item
            break
    if match is None and fid_list:
        match = fid_list[0]
    fid = match.get("fid") if match else None
    return str(fid) if fid else None


def fetch_savepath_files(adapter: Any, savepath: str, *, root_fid: str | None = None) -> list[dict[str, Any]]:
    fid = root_fid or _resolve_dir_fid(adapter, savepath)
    if not fid:
        raise RuntimeError("保存目录不存在，保留原快照")
    # 剧名目录下的视频位于 Season 子目录，必须递归扫描真实文件。
    result: list[dict[str, Any]] = []
    pending = [(str(fid), "")]
    visited: set[str] = set()
    while pending:
        current_fid, relative_dir = pending.pop()
        if current_fid in visited:
            continue
        visited.add(current_fid)
        listing = adapter.ls_dir(current_fid, max_items=0) or {}
        if listing.get("code") not in (None, 0, "0"):
            raise RuntimeError("读取保存目录失败，保留原快照")
        raw_items = ((listing.get("data") or {}).get("list")) or []
        for raw in raw_items:
            name = _pick_name(raw)
            if not name:
                continue
            relative_path = f"{relative_dir}/{name}" if relative_dir else name
            if _bool_is_dir(raw):
                child_fid = raw.get("fid") or raw.get("fs_id") or raw.get("file_id") or raw.get("id")
                if child_fid:
                    pending.append((str(child_fid), relative_path))
                continue
            result.append({
                "file_name": name, "relative_path": relative_path,
                "size": _pick_size(raw), "updated_at": _pick_updated_at(raw),
            })
    return result


def _is_video_name(name: str) -> bool:
    base, ext = os.path.splitext(str(name or ""))
    if not base:
        return False
    if not ext:
        return True
    return ext.lower() in _VIDEO_EXTS


def _pick_tv_seasons(details: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if not isinstance(details, dict):
        return None
    raw = details.get("seasons")
    return raw if isinstance(raw, list) else None


# 北京时间：快照里“转存成功”的日期一律按北京时间记录，与 TMDB 当天集数的
# 中国日期保持一致；文件被移走后，这些记录也不删除，快照即凭证。
BEIJING_TZ = ZoneInfo("Asia/Shanghai")


def beijing_today_str(now: datetime | None = None) -> str:
    return (now or datetime.now(BEIJING_TZ)).date().isoformat()


def _normalize_successful_transfers(raw: Any) -> list[dict[str, Any]]:
    """把成功记录归一化为按 (date, season, episode) 去重的有序列表。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    merged: dict[tuple[str, int, int], dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        date_str = str(item.get("date") or "").strip()
        if not (len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-" and date_str.replace("-", "").isdigit()):
            continue
        try:
            season = int(item.get("season"))
            episode = int(item.get("episode"))
        except (TypeError, ValueError):
            continue
        if episode <= 0 or season < 0:
            continue
        if str(item.get("status") or "success") != "success":
            continue
        saved_names = item.get("saved_names") or []
        if isinstance(saved_names, str):
            saved_names = [saved_names]
        saved_names = [str(name) for name in saved_names if str(name).strip()]
        key = (date_str, season, episode)
        record = {
            "date": date_str,
            "season": season,
            "episode": episode,
            "status": "success",
            "saved_at": str(item.get("saved_at") or ""),
            "saved_names": saved_names,
        }
        previous = merged.get(key)
        if previous is None or record["saved_at"] >= str(previous.get("saved_at") or ""):
            merged[key] = record
    return [merged[key] for key in sorted(merged)]


def _merge_successful_transfers(
    existing: list[dict[str, Any]], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return _normalize_successful_transfers([*existing, *new])


def get_successful_transfers(db: Session, task_uid: str) -> list[dict[str, Any]]:
    """读出某任务快照里记下的全部转存成功记录（日期为北京时间）。"""
    uid = str(task_uid or "").strip()
    if not uid:
        return []
    row = db.execute(
        select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == uid)
    ).scalar_one_or_none()
    if row is None:
        return []
    return _normalize_successful_transfers(
        getattr(row, "successful_transfers_json", None)
    )


def successful_episodes_on(
    db: Session, *, task_uid: str, date_str: str
) -> set[tuple[int, int]]:
    return {
        (int(item["season"]), int(item["episode"]))
        for item in get_successful_transfers(db, task_uid)
        if item["date"] == str(date_str or "").strip()
    }


def is_episode_successfully_transferred(
    db: Session, *, task_uid: str, date_str: str, season: int, episode: int
) -> bool:
    return (int(season), int(episode)) in successful_episodes_on(
        db, task_uid=task_uid, date_str=date_str
    )


def record_successful_transfers(
    db: Session,
    *,
    task_uid: str,
    episodes: list[tuple[int, int]],
    date_str: str | None = None,
    saved_at: str | None = None,
    saved_names_by_episode: dict[tuple[int, int], list[str]] | None = None,
    task_execution_id: int | None = None,
) -> list[dict[str, Any]]:
    """只在转存成功后调用：把 (北京时间日期, 季, 集) 记进快照。

    不提交事务，由调用方 commit；失败的集不要调用本函数，下次继续转。
    """
    uid = str(task_uid or "").strip()
    if not uid:
        raise ValueError("task_uid 为空，无法记录转存成功")
    clean_episodes: list[tuple[int, int]] = []
    for season, episode in episodes or []:
        try:
            season_i, episode_i = int(season), int(episode)
        except (TypeError, ValueError):
            continue
        if episode_i > 0 and season_i >= 0 and (season_i, episode_i) not in clean_episodes:
            clean_episodes.append((season_i, episode_i))
    if not clean_episodes:
        return get_successful_transfers(db, uid)
    day = str(date_str or "").strip() or beijing_today_str()
    stamp = str(saved_at or "").strip() or datetime.now(BEIJING_TZ).isoformat(timespec="seconds")
    names_by_episode = saved_names_by_episode or {}
    new_records = [
        {
            "date": day,
            "season": season,
            "episode": episode,
            "status": "success",
            "saved_at": stamp,
            "saved_names": [
                str(name)
                for name in names_by_episode.get((season, episode), [])
                if str(name).strip()
            ],
        }
        for season, episode in clean_episodes
    ]
    row = db.execute(
        select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == uid)
    ).scalar_one_or_none()
    # 进度来自本轮实际转存结果，不从历史凭证反推；文件随后移走也不会丢失起点。
    latest_key = max(clean_episodes)
    latest_names = names_by_episode.get(latest_key) or []
    latest_progress = (*latest_key, str(latest_names[-1]) if latest_names else None)
    if row is None:
        merged = _normalize_successful_transfers(new_records)
        row = TaskSavepathSnapshot(
            task_uid=uid,
            task_execution_id=task_execution_id,
            drive_account_id=None,
            savepath="",
            files_json=json.dumps([], ensure_ascii=False),
            file_count=0,
            total_size=None,
            saved_latest_season=latest_progress[0],
            saved_latest_episode=latest_progress[1],
            saved_latest_name=latest_progress[2],
            successful_transfers_json=json.dumps(merged, ensure_ascii=False),
            captured_at=datetime.now(),
        )
        db.add(row)
        return merged
    merged = _merge_successful_transfers(
        _normalize_successful_transfers(
            getattr(row, "successful_transfers_json", None)
        ),
        new_records,
    )
    row.saved_latest_season, row.saved_latest_episode, row.saved_latest_name = preserve_saved_progress(
        (row.saved_latest_season, row.saved_latest_episode, row.saved_latest_name), latest_progress
    )
    row.successful_transfers_json = json.dumps(merged, ensure_ascii=False)
    if task_execution_id is not None:
        row.task_execution_id = task_execution_id
    return merged


def record_successful_transfers_from_names(
    db: Session,
    *,
    task_uid: str,
    names: list[str],
    date_str: str | None = None,
    saved_at: str | None = None,
    task_execution_id: int | None = None,
) -> list[tuple[int, int]]:
    """从已保存（且已重命名）的文件名解析季集号并记成功；解析不到的不记。"""
    episodes: list[tuple[int, int]] = []
    names_by_episode: dict[tuple[int, int], list[str]] = {}
    for name in names or []:
        if not str(name or "").strip():
            continue
        season, episode = guessit_episode_numbers(str(name))
        if season is None or episode is None:
            match = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", str(name))
            if match is None:
                continue
            season, episode = int(match.group(1)), int(match.group(2))
        key = (int(season), int(episode))
        if key not in episodes:
            episodes.append(key)
        names_by_episode.setdefault(key, []).append(str(name))
    if not episodes:
        return []
    record_successful_transfers(
        db,
        task_uid=task_uid,
        episodes=episodes,
        date_str=date_str,
        saved_at=saved_at,
        saved_names_by_episode=names_by_episode,
        task_execution_id=task_execution_id,
    )
    return episodes


def resolve_saved_latest_progress(



    db: Session,
    *,
    task_uid: str,
    files: list[dict[str, Any]],
) -> tuple[int | None, int | None, str | None]:
    uid = str(task_uid or "").strip()
    if not uid:
        return None, None, None

    task = db.execute(select(Task).where(Task.task_uid == uid)).scalars().first()
    if task is None:
        return None, None, None
    if str(getattr(task, "task_type", "") or "") != "drama":
        return None, None, None
    if str(getattr(task, "tmdb_media_type", "") or "").strip().lower() != "tv":
        return None, None, None
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except Exception:
        tmdb_id = 0
    if tmdb_id <= 0:
        return None, None, None

    try:
        configured, detail, _update_weekdays, _episode_weekdays, _row = get_tmdb_detail_cached(
            db, media_type="tv", tmdb_id=tmdb_id,
        )
    except Exception:
        configured, detail = False, None
    # 标准 SxxExx 文件名本身即可认集，不依赖 TMDB 网络/缓存是否可用。
    tv_seasons = _pick_tv_seasons(detail if configured else None)
    try:
        extra = json.loads(task.extra_json or "{}")
        resource_season = int(extra.get("resource_season") or 0) or None
    except (TypeError, ValueError):
        resource_season = None
    best_key: tuple[int, int] | None = None
    best_name: str | None = None
    for item in files:
        if not isinstance(item, dict):
            continue
        name = str(item.get("file_name") or "").strip()
        if not name or not _is_video_name(name):
            continue
        season, episode = guessit_episode_numbers(name, tv_seasons=tv_seasons, season_override=resource_season)
        if season is None or episode is None:
            continue
        try:
            key = (int(season), int(episode))
        except Exception:
            continue
        if key[0] <= 0 or key[1] <= 0:
            continue
        if best_key is None or key > best_key:
            best_key = key
            best_name = name
    if best_key is not None:
        return int(best_key[0]), int(best_key[1]), best_name

    return None, None, None


def upsert_task_savepath_snapshot(
    db: Session,
    *,
    task_uid: str,
    task_execution_id: int | None,
    drive_account_id: int | None,
    savepath: str,
    files: list[dict[str, Any]],
    saved_latest_season: int | None = None,
    saved_latest_episode: int | None = None,
    saved_latest_name: str | None = None,
    successful_transfers: list[dict[str, Any]] | None = None,
) -> TaskSavepathSnapshot:
    files_json = json.dumps(files, ensure_ascii=False)
    file_count = len(files)
    total_size: int | None = 0
    for item in files:
        sz = item.get("size")
        if sz is None:
            total_size = None
            break
        try:
            total_size += int(sz)
        except (TypeError, ValueError):
            total_size = None
            break

    uid = str(task_uid or "").strip()
    if not uid:
        raise ValueError("task_uid required")
    row = db.execute(select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == uid)).scalars().first()
    if row is None:
        row = TaskSavepathSnapshot(
            task_uid=uid,
            task_execution_id=task_execution_id,
            drive_account_id=drive_account_id,
            savepath=savepath,
            files_json=files_json,
            file_count=file_count,
            total_size=total_size,
            saved_latest_season=saved_latest_season,
            saved_latest_episode=saved_latest_episode,
            saved_latest_name=saved_latest_name,
            successful_transfers_json=(
                json.dumps(_normalize_successful_transfers(successful_transfers), ensure_ascii=False)
                if successful_transfers is not None
                else None
            ),
            captured_at=datetime.now(),
        )
        db.add(row)
        return row

    row.task_execution_id = task_execution_id
    row.drive_account_id = drive_account_id
    row.savepath = savepath
    row.files_json = files_json
    row.file_count = file_count
    row.total_size = total_size
    previous = (row.saved_latest_season, row.saved_latest_episode, row.saved_latest_name)
    observed = (saved_latest_season, saved_latest_episode, saved_latest_name)
    kept = preserve_saved_progress(previous, observed)
    row.saved_latest_season, row.saved_latest_episode, row.saved_latest_name = kept
    logger.info("快照同步 task_uid=%s previous=%s observed=%s saved=%s files=%s", uid, previous[:2], observed[:2], kept[:2], file_count)
    if successful_transfers is not None:
        # 捕获只刷新目标目录现状；成功记录是凭证，合并保留，永不因文件移走而清除。
        row.successful_transfers_json = json.dumps(
            _merge_successful_transfers(
                _normalize_successful_transfers(
                    getattr(row, "successful_transfers_json", None)
                ),
                successful_transfers,
            ),
            ensure_ascii=False,
        )
    row.captured_at = datetime.now()
    return row


def _resolve_snapshot_roots(db: Session, task_uid: str, adapter: Any, savepath: str) -> list[tuple[str, str]]:
    """只认本剧的新旧目录；兼容旧表单留下的不存在的分类层，不创建目录。"""
    task = db.execute(select(Task).where(Task.task_uid == task_uid)).scalars().first()
    if task is None or task.task_type != "drama" or task.tmdb_media_type != "tv":
        fid = _resolve_dir_fid(adapter, savepath)
        return [(savepath, fid)] if fid else []
    title = re.sub(r'[\\/:*?"<>|]', " ", task.taskname).strip()
    tid = int(task.tmdb_id or 0)
    def is_series(name: str) -> bool:
        return name == title or bool(re.fullmatch(
            re.escape(title) + r"\s*\(\d{4}\)(?: \{tmdb-" + str(tid) + r"\})?", name,
        ))
    root = savepath.rstrip("/")
    if re.fullmatch(r"Season \d+", os.path.basename(root), re.I):
        root = os.path.dirname(root)
    parent = os.path.dirname(root) if is_series(os.path.basename(root)) else root
    while parent:
        parent_fid = _resolve_dir_fid(adapter, parent)
        if parent_fid:
            listing = adapter.ls_dir(parent_fid, max_items=0) or {}
            if listing.get("code") not in (None, 0, "0"):
                raise RuntimeError("读取剧名父目录失败，保留原快照")
            roots = []
            for item in ((listing.get("data") or {}).get("list")) or []:
                name = _pick_name(item)
                fid = item.get("fid") or item.get("fs_id") or item.get("file_id") or item.get("id")
                if fid and _bool_is_dir(item) and is_series(name):
                    roots.append((f"{parent.rstrip('/')}/{name}", str(fid)))
            # 优先新格式目录，同时扫描未迁完的旧目录，避免漏记已存集数。
            roots.sort(key=lambda item: ("{tmdb-" not in item[0], item[0]))
            return roots
        parent = os.path.dirname(parent.rstrip("/")) or ("/" if parent != "/" else "")
    return []


def capture_and_upsert_snapshot(
    db: Session,
    *,
    task_uid: str,
    savepath: str | None,
    adapter: Any,
    account_name: str,
    emit_line: Any | None = None,
) -> TaskSavepathSnapshot | None:
    normalized = _normalize_savepath(savepath)
    if not normalized:
        return None

    drive_account_id = _resolve_drive_account_id(db, account_name)
    if drive_account_id is None:
        if emit_line:
            emit_line("保存路径快照: 跳过（无法解析 drive_account_id）")
        return None

    try:
        roots = _resolve_snapshot_roots(db, task_uid, adapter, normalized)
        if not roots:
            raise RuntimeError("未找到本剧实际保存目录，保留原快照")
        files = []
        for path, fid in roots:
            if emit_line:
                emit_line(f"保存路径快照: 扫描剧名目录 {path}")
            files.extend(fetch_savepath_files(adapter, path, root_fid=fid))
        normalized = roots[0][0]
        if not files:
            if emit_line:
                emit_line("保存路径快照: 目录为空，保留原快照")
            return None
    except Exception as e:
        if emit_line:
            emit_line(f"保存路径快照: 失败（{str(e)}）")
        return None

    saved_latest_season = None
    saved_latest_episode = None
    saved_latest_name = None
    try:
        saved_latest_season, saved_latest_episode, saved_latest_name = resolve_saved_latest_progress(
            db,
            task_uid=str(task_uid or "").strip(),
            files=files,
        )
    except Exception as e:
        if emit_line:
            emit_line(f"快照进度解析: 失败（{str(e)}）")

    if emit_line:
        emit_line(f"保存路径快照: OK（{len(files)} 个文件）")
        if saved_latest_season is not None and saved_latest_episode is not None:
            emit_line(f"快照进度解析: S{int(saved_latest_season):02d}E{int(saved_latest_episode):02d}")
        else:
            emit_line("快照进度解析: 未识别到剧集文件")
    return upsert_task_savepath_snapshot(
        db,
        task_uid=task_uid,
        task_execution_id=None,
        drive_account_id=drive_account_id,
        savepath=normalized,
        files=files,
        saved_latest_season=saved_latest_season,
        saved_latest_episode=saved_latest_episode,
        saved_latest_name=saved_latest_name,
    )
