# -*- coding: utf-8 -*-
"""创建任务前的分享链接可达性校验。

设计约束（INV-16）：
1. 明确失效（发布者取消分享 / 外链不存在）→ 判定 dead，创建任务时必须阻断；
2. 网络抖动、超时、账号异常 → 判定 transient，**必须放行**，
   不能因为一次网络抖动让用户建不了任务；
3. 拿不到明确结论 → 判定 unknown，同样放行，只记日志；
4. 判定只依赖网盘侧返回文案，不访问任何第三方资源站。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 仅类型检查期需要，避免纯逻辑测试依赖 sqlalchemy
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# 明确"链接已死"的文案特征（各网盘常见写法）
DEAD_MARKERS: tuple[str, ...] = (
    "外链不存在",
    "外链被分享者取消",
    "分享已被取消",
    "分享已取消",
    "分享不存在",
    "链接不存在",
    "链接已失效",
    "分享已失效",
    "已过期",
    "文件已删除",
    "share not found",
    "share has been cancelled",
    "share cancelled",
)

# 网络/临时性错误特征
TRANSIENT_MARKERS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "time out",
    "connection",
    "connectionerror",
    "network",
    "temporarily",
    "proxy",
    "ssl",
    "econnreset",
    "502",
    "503",
    "504",
    "请求超时",
    "网络",
    "服务暂不可用",
)


def classify_share_probe_error(message: str | None) -> str:
    """把网盘返回的失败文案归类为 dead / transient / unknown。

    纯函数，不依赖网络，便于单测覆盖。
    """
    text = str(message or "").strip().lower()
    if not text:
        return "unknown"
    for marker in DEAD_MARKERS:
        if marker.lower() in text:
            return "dead"
    for marker in TRANSIENT_MARKERS:
        if marker.lower() in text:
            return "transient"
    return "unknown"


def probe_share_link(db: "Session", shareurl: str, account_name: str | None = None) -> tuple[str, str | None]:
    """探测一条分享链接是否可用。

    返回 (status, message)：
      ok        —— 拿到 stoken，链接可用
      dead      —— 明确失效，应阻断创建
      transient —— 网络/账号临时问题，应放行
      unknown   —— 无法判断，应放行
    """
    from app.extensions.runtime.account_manager import DatabaseAccountManager
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    url = str(shareurl or "").strip()
    if not url:
        return ("unknown", "缺少分享链接")
    if AdapterRegistry.detect_drive_type(url) is None:
        return ("unknown", "无法识别的网盘分享链接")

    task_payload: dict[str, Any] = {"shareurl": url, "account_name": account_name or None}
    try:
        manager = DatabaseAccountManager(db)
        manager.init_for_tasks([task_payload])
        adapter = manager.get_adapter_for_task(task_payload)
    except Exception as exc:  # noqa: BLE001 - 账号初始化失败不能阻断用户
        logger.warning("分享链接探测: 账号初始化失败 url=%s err=%s", url, exc)
        return ("transient", str(exc) or type(exc).__name__)
    if adapter is None:
        return ("transient", "没有可用的网盘账号")

    try:
        pwd_id, passcode, _pdir, _ = adapter.extract_url(url)
        if not pwd_id:
            return ("dead", "无法解析分享链接")
        resp = adapter.get_stoken(pwd_id, passcode or "")
    except Exception as exc:  # noqa: BLE001 - 网络异常按 transient 处理
        return (classify_share_probe_error(str(exc)) if str(exc).strip() else "transient", str(exc))
    if ((resp or {}).get("data") or {}).get("stoken"):
        return ("ok", None)
    message = str((resp or {}).get("message") or "获取分享 token 失败")
    status = classify_share_probe_error(message)
    logger.info("分享链接探测: url=%s status=%s message=%s", url, status, message)
    return (status, message)
