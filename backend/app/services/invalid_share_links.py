from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.invalid_share_link import InvalidShareLink

# 失效判定不是终审判决：分享链接会被站方更换（如 INME 换链）、
# 探测也可能因网络抖动误判。超过该时限的失效记录不再参与过滤，
# 给链接"复活"的机会；真失效的链接很快会被重新探测并写回。
INVALID_LINK_TTL = timedelta(hours=24)


def upsert_invalid_share_link(
    db: Session,
    *,
    shareurl: str,
    drive_type: str | None = None,
    message: str | None = None,
) -> bool:
    url = str(shareurl or "").strip()
    if not url:
        return False

    item = db.get(InvalidShareLink, url)
    if item is None:
        item = InvalidShareLink(shareurl=url)
        db.add(item)

    item.drive_type = str(drive_type or "").strip() or None
    item.message = str(message or "").strip() or None
    item.hit_count = int(getattr(item, "hit_count", 0) or 0) + 1
    db.flush()
    return True


def list_invalid_shareurls(db: Session, *, shareurls: list[str]) -> set[str]:
    urls = [str(x or "").strip() for x in (shareurls or [])]
    urls = [x for x in urls if x]
    if not urls:
        return set()

    deadline = datetime.now(timezone.utc) - INVALID_LINK_TTL
    rows = db.execute(
        select(InvalidShareLink.shareurl, InvalidShareLink.updated_at).where(
            InvalidShareLink.shareurl.in_(urls)
        )
    ).all()
    out: set[str] = set()
    for shareurl, updated_at in rows:
        if not shareurl:
            continue
        # updated_at 可能是 naive（SQLite）；统一按 UTC 补时区后比较。
        if updated_at is not None:
            ts = updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=timezone.utc)
            if ts < deadline:
                continue
        out.add(str(shareurl))
    return out


def list_invalid_share_links(
    db: Session,
    *,
    page: int,
    page_size: int,
    q: str | None,
    drive_type: str | None,
) -> tuple[list[InvalidShareLink], int]:
    stmt = select(InvalidShareLink)
    if q:
        like = f"%{str(q).strip()}%"
        stmt = stmt.where(InvalidShareLink.shareurl.like(like))
    if drive_type:
        dt = str(drive_type).strip()
        if dt:
            stmt = stmt.where(InvalidShareLink.drive_type == dt)

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        db.execute(
            stmt.order_by(InvalidShareLink.updated_at.desc())
            .offset((max(int(page), 1) - 1) * max(int(page_size), 1))
            .limit(max(int(page_size), 1))
        )
        .scalars()
        .all()
    )
    return rows, int(total)


def delete_invalid_share_link(db: Session, *, shareurl: str) -> int:
    url = str(shareurl or "").strip()
    if not url:
        return 0
    res = db.execute(delete(InvalidShareLink).where(InvalidShareLink.shareurl == url))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def clear_invalid_share_links(db: Session, *, drive_type: str | None = None) -> int:
    stmt = delete(InvalidShareLink)
    if drive_type:
        dt = str(drive_type).strip()
        if dt:
            stmt = stmt.where(InvalidShareLink.drive_type == dt)
    res = db.execute(stmt)
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)
