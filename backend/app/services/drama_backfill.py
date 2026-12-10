"""补齐缺集：从快照已存最新集补到 TMDB 最新集。

缺集判定（纯函数，不依赖数据库/网络，可单测）：
- 起点：快照已存最新集 (snapshot_latest)，不含该集本身。
- 终点：TMDB 最新集 (tmdb_latest)，含该集。
- 中间每一集都要补；成功凭证和任务集数下限均不改变快照区间。
- 分享链接里没有的集不在这里判定，由转存计划在执行时记日志并跳过。
"""
from __future__ import annotations

import re
import threading


_BACKFILL_LOCK = threading.Lock()


class BackfillAlreadyRunningError(RuntimeError):
    """已有补齐缺集正在进行时抛出，调用方应返回 409 / error 事件。"""


def backfill_task_summary_line(result: dict) -> str:
    """把单个任务的补齐结果写成一行日志，供流式进度使用。"""
    name = str(result.get("task_name") or result.get("task_id") or "任务")
    status = str(result.get("status") or "")
    if status == "no_missing":
        return f"{name}：没有缺集"
    if status == "skipped":
        return f"{name}：跳过（{result.get('message') or '无缺集可补'}）"
    transferred = result.get("transferred") or []
    missing_in_share = result.get("missing_in_share") or []
    failed = result.get("failed") or []
    parts = []
    if transferred:
        parts.append(f"已补 {len(transferred)} 集（{'、'.join(transferred)}）")
    if missing_in_share:
        parts.append(f"链接里没有 {len(missing_in_share)} 集（{'、'.join(missing_in_share)}）")
    if failed:
        parts.append(f"失败 {len(failed)} 集（{'、'.join(failed)}）")
    if not parts:
        parts.append("没有可转存的集")
    line = f"{name}：{'；'.join(parts)}"
    if status == "failed" and result.get("message"):
        line += f"；{result.get('message')}"
    return line


def episode_label(season: int, episode: int) -> str:
    return f"S{int(season):02d}E{int(episode):02d}"


def latest_aired_episode(payload, today, resource_season=None):
    """同时核对顶层最新集与季明细，排除未来集和其他所选季。"""
    candidates = []
    def add(item, season_hint=None):
        if not isinstance(item, dict):
            return
        try:
            key = (int(item.get("season_number") or season_hint), int(item.get("episode_number")))
        except (TypeError, ValueError):
            return
        air_date = str(item.get("air_date") or "")[:10]
        if key[0] <= 0 or key[1] <= 0 or not air_date or air_date > today:
            return
        if resource_season is None or key[0] == resource_season:
            candidates.append(key)
    add(payload.get("last_episode_to_air"))
    add(payload.get("next_episode_to_air"))
    for season in payload.get("seasons_full") or []:
        if isinstance(season, dict):
            for item in season.get("episodes") or []:
                add(item, season.get("season_number"))
    return max(candidates) if candidates else None


def parse_successful_transfers(items) -> set:
    out = set()
    for item in items or []:
        try:
            if isinstance(item, dict):
                out.add((int(item.get("season")), int(item.get("episode"))))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                out.add((int(item[0]), int(item[1])))
        except (TypeError, ValueError):
            continue
    return out


def compute_missing_episodes(snapshot_latest, tmdb_latest, successful=None, min_episode=None, season_episode_counts=None):
    if not snapshot_latest or not tmdb_latest:
        return []
    try:
        s_season, s_ep = int(snapshot_latest[0]), int(snapshot_latest[1])
        t_season, t_ep = int(tmdb_latest[0]), int(tmdb_latest[1])
    except (TypeError, ValueError, IndexError):
        return []
    if (t_season, t_ep) <= (s_season, s_ep):
        return []
    # 保留旧参数以兼容调用方；它们不参与快照区间判定。
    counts = season_episode_counts or {}
    out = []
    def _add(season, ep):
        out.append((season, ep))
    if s_season == t_season:
        for ep in range(s_ep + 1, t_ep + 1):
            _add(s_season, ep)
        return out
    end_ep = counts.get(s_season)
    if not end_ep:
        raise ValueError(f"TMDB 缺少第 {s_season} 季集数，无法确定完整补齐范围")
    if end_ep:
        for ep in range(s_ep + 1, int(end_ep) + 1):
            _add(s_season, ep)
    for season in range(s_season + 1, t_season):
        end_ep = counts.get(season)
        if not end_ep:
            raise ValueError(f"TMDB 缺少第 {season} 季集数，无法确定完整补齐范围")
        for ep in range(1, int(end_ep) + 1):
            _add(season, ep)
    for ep in range(1, t_ep + 1):
        _add(t_season, ep)
    return out


def classify_backfill_outcome(missing, transferred, missing_in_share):
    transferred_set = {(int(a), int(b)) for a, b in (transferred or [])}
    share_set = {(int(a), int(b)) for a, b in (missing_in_share or [])}
    done, no_link, failed = [], [], []
    for ep in missing or []:
        if ep in transferred_set:
            done.append(ep)
        elif ep in share_set:
            no_link.append(ep)
        else:
            failed.append(ep)
    return {"transferred": done, "missing_in_share": no_link, "failed": failed}


def missing_in_share_from_log(lines):
    out = set()
    if isinstance(lines, str):
        lines = [lines]
    pattern = re.compile(r"补齐缺集：S(\d+)E(\d+) 分享链接中没有该集")
    for line in lines or []:
        try:
            text = line if isinstance(line, str) else str(getattr(line, "text", line))
        except Exception:
            continue
        for match in pattern.finditer(text or ""):
            out.add((int(match.group(1)), int(match.group(2))))
    return out


def _season_episode_counts(task_data):
    counts = {}
    try:
        payload = (task_data or {}).get("tmdb_run_detail")
        detail = payload.get("detail") if isinstance(payload, dict) else None
        seasons = (detail or {}).get("seasons") or []
        for season in seasons:
            if isinstance(season, dict):
                counts[int(season.get("season_number"))] = int(season.get("episode_count"))
    except (TypeError, ValueError, AttributeError):
        pass
    return counts


def _log_lines(payload):
    """从 TaskExecution、ExecutionLog、字符串或行列表中提取日志行。"""
    if payload is None:
        return []
    if isinstance(payload, str):
        return payload.splitlines()
    if isinstance(payload, (list, tuple)):
        lines = []
        for item in payload:
            lines.extend(_log_lines(item))
        return lines
    run_log = getattr(payload, "run_log", None)
    if run_log is not None and run_log is not payload:
        return _log_lines(run_log)
    lines = getattr(payload, "lines", None)
    if isinstance(lines, (list, tuple)):
        out = []
        for item in lines:
            out.extend(_log_lines(item))
        return out
    render = getattr(payload, "render", None)
    if callable(render):
        try:
            return str(render()).splitlines()
        except Exception:
            return []
    return [str(payload)]


def _snapshot_latest(db, task_uid):
    from app.models.task_savepath_snapshot import TaskSavepathSnapshot
    row = db.query(TaskSavepathSnapshot).filter(TaskSavepathSnapshot.task_uid == task_uid).first()
    if row is None or row.saved_latest_season is None or row.saved_latest_episode is None:
        return None
    return int(row.saved_latest_season), int(row.saved_latest_episode)


def transferred_from_tree(tree):
    """仅统计本轮实际转存文件，旧凭证绝不能冒充本轮补齐成功。"""
    out = set()
    for entry in getattr(tree, "_transferred_history_entries", None) or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("target_name") or entry.get("origin_name") or ""
        for match in re.finditer(r"S(\d+)E(\d+)", name, re.I):
            out.add((int(match[1]), int(match[2])))
    return out


def compute_task_backfill(executor, task):
    task_data = executor._task_to_dict(task)
    task_id = int(getattr(task, "id", 0) or 0)
    task_name = str(task_data.get("taskname") or getattr(task, "taskname", "") or task_id)
    base = {"task_id": task_id, "task_name": task_name, "missing": [], "reason": None}
    task_type = str(task_data.get("task_type") or getattr(task, "task_type", "") or "").lower()
    if task_type != "drama":
        base["reason"] = "非追剧任务"
        return base
    try:
        _status, t_season, t_ep = executor._tmdb_completion_info(task_data)
    except Exception as exc:
        base["reason"] = f"无法确定 TMDB 最新集：{exc}"
        return base
    if t_season is None or t_ep is None:
        base["reason"] = "无法确定 TMDB 最新集"
        return base
    tmdb_latest = (int(t_season), int(t_ep))
    snapshot_latest = executor._read_with_session(
        lambda db: _snapshot_latest(db, str(task_data.get("task_uid") or getattr(task, "task_uid", "") or ""))
    )
    base.update({"snapshot_latest": snapshot_latest, "tmdb_latest": tmdb_latest})
    if snapshot_latest is None:
        base["reason"] = "快照已存最新集为空，跳过"
        return base
    base["missing"] = compute_missing_episodes(
        snapshot_latest, tmdb_latest, season_episode_counts=_season_episode_counts(task_data)
    )
    return base


def run_drama_backfill(db, tasks, executor=None, audit_actor=None, audit_ip=None, on_progress=None):
    """逐个任务补齐缺集。on_progress(event) 在每个任务开始/完成时回调一次，
    事件为 {"type": "task_start" / "task_done", "index": i, "total": n, ...}；
    同一时间只允许一次补齐，否则抛 BackfillAlreadyRunningError。"""
    if not _BACKFILL_LOCK.acquire(blocking=False):
        raise BackfillAlreadyRunningError("已有补齐缺集正在进行，请稍后再试")
    try:
        return _run_drama_backfill_locked(
            db, tasks, executor=executor, audit_actor=audit_actor, audit_ip=audit_ip, on_progress=on_progress
        )
    finally:
        _BACKFILL_LOCK.release()


def _run_drama_backfill_locked(db, tasks, executor=None, audit_actor=None, audit_ip=None, on_progress=None):
    from app.extensions.runtime.execution_log import ExecutionLog
    if executor is None:
        from app.extensions.runtime.task_executor import TaskExecutor
        executor = TaskExecutor(db)
    results = []
    total_transferred = 0
    total_no_link = 0
    total_failed = 0
    total = len(tasks or [])

    def _emit(event):
        if on_progress is None:
            return
        try:
            on_progress(event)
        except Exception:
            pass

    def _append(result):
        results.append(result)
        _emit({"type": "task_done", "index": index, "total": total, "task": result})

    for index, task in enumerate(tasks or []):
        try:
            info = compute_task_backfill(executor, task)
        except Exception as exc:
            _append({"task_id": int(getattr(task, "id", 0) or 0), "task_name": str(getattr(task, "taskname", "")), "status": "skipped", "message": str(exc), "snapshot_latest": None, "tmdb_latest": None, "missing": [], "transferred": [], "missing_in_share": [], "failed": []})
            continue
        task_id = info.get("task_id") or 0
        task_name = info.get("task_name") or ""
        missing = info.get("missing") or []
        labels = [episode_label(s, e) for s, e in missing]
        snapshot_label = episode_label(*info["snapshot_latest"]) if info.get("snapshot_latest") else None
        tmdb_label = episode_label(*info["tmdb_latest"]) if info.get("tmdb_latest") else None
        if info.get("reason"):
            _append({"task_id": task_id, "task_name": task_name, "status": "skipped", "message": info["reason"], "snapshot_latest": snapshot_label, "tmdb_latest": tmdb_label, "missing": [], "transferred": [], "missing_in_share": [], "failed": []})
            continue
        if not missing:
            _append({"task_id": task_id, "task_name": task_name, "status": "no_missing", "message": "没有缺集", "snapshot_latest": snapshot_label, "tmdb_latest": tmdb_label, "missing": [], "transferred": [], "missing_in_share": [], "failed": []})
            continue
        try:
            _emit({"type": "task_start", "index": index, "total": total, "task_id": task_id, "task_name": task_name, "missing": labels})
            task._runtime_tree = None
            log = ExecutionLog()
            payload = executor.run_task(task, backfill_episodes=missing, log=log, keep_runtime_tree=True, repair_banned_after=False, audit_actor=audit_actor, audit_ip=audit_ip)
        except Exception as exc:
            total_failed += len(labels)
            _append({"task_id": task_id, "task_name": task_name, "status": "failed", "message": str(exc), "snapshot_latest": snapshot_label, "tmdb_latest": tmdb_label, "missing": labels, "transferred": [], "missing_in_share": [], "failed": labels})
            continue
        expire_all = getattr(db, "expire_all", None)
        if callable(expire_all):
            expire_all()
        transferred = transferred_from_tree(getattr(task, "_runtime_tree", None))
        outcome = classify_backfill_outcome(missing, transferred, missing_in_share_from_log(_log_lines(log) + _log_lines(payload)))
        status = "completed" if not outcome["failed"] else "partial"
        total_transferred += len(outcome["transferred"])
        total_no_link += len(outcome["missing_in_share"])
        total_failed += len(outcome["failed"])
        _append({"task_id": task_id, "task_name": task_name, "status": status, "message": str(getattr(payload, "message", "") or ""), "snapshot_latest": snapshot_label, "tmdb_latest": tmdb_label, "missing": labels, "transferred": [episode_label(s, e) for s, e in outcome["transferred"]], "missing_in_share": [episode_label(s, e) for s, e in outcome["missing_in_share"]], "failed": [episode_label(s, e) for s, e in outcome["failed"]]})
    return {"tasks": results, "total_tasks": len(results), "total_missing": sum(len(r["missing"]) for r in results), "total_transferred": total_transferred, "total_missing_in_share": total_no_link, "total_failed": total_failed}
