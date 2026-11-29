from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import bindparam, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.db import GetDB
from app.db.crud.user import _explicit_ids, _review_user_select_stmt, _safe_on_hold_expire_duration
from app.db.models import User, UserStatus
from app.fork.crud.user_locks import on_primary_key
from app.fork.proxy_secrets.locks import read_committed_rows

USER_LIMIT_BATCH_SIZE = 500
LIMITABLE_STATUSES = (UserStatus.active, UserStatus.on_hold)


def plan_never_started(user: User) -> bool:
    return user.expire is None and user.on_hold_expire_duration is not None


async def start_held_plans(
    db: AsyncSession, held: Iterable[tuple[int, int | None]], *, still_matching: Iterable = ()
) -> list[dict]:
    now = datetime.now(UTC)
    params = []
    for user_id, on_hold_expire_duration in held:
        duration = _safe_on_hold_expire_duration(on_hold_expire_duration)
        expire_time = now + timedelta(seconds=duration) if duration is not None else None
        params.append({"u_id": user_id, "u_expire": expire_time})
    if params:
        await db.execute(
            on_primary_key(update(User.__table__))
            .where(User.__table__.c.id == bindparam("u_id"), *still_matching)
            .values(expire=bindparam("u_expire"), on_hold_expire_duration=None, on_hold_timeout=None)
            .execution_options(synchronize_session=False),
            params,
        )
    return params


async def start_limited_holds(db: AsyncSession, user_ids: Sequence[int]) -> None:
    if not user_ids:
        return
    never_started_limited = (
        User.status == UserStatus.limited,
        User.expire.is_(None),
        User.on_hold_expire_duration.isnot(None),
    )
    held = (
        select(User.id, User.on_hold_expire_duration)
        .where(_explicit_ids(User.id, user_ids), *never_started_limited)
        .order_by(User.id)
    )
    await start_held_plans(db, await read_committed_rows(db, held), still_matching=never_started_limited)


async def start_on_hold_plans(db: AsyncSession, users: Iterable[User]) -> None:
    on_hold = [user for user in users if user.status == UserStatus.on_hold]
    params = await start_held_plans(db, [(user.id, user.on_hold_expire_duration) for user in on_hold])
    for user, param in zip(on_hold, params, strict=True):
        set_committed_value(user, "_expire", param["u_expire"])
        set_committed_value(user, "on_hold_expire_duration", None)
        set_committed_value(user, "on_hold_timeout", None)


async def _lock_limitable_users(db: AsyncSession, user_ids: list[int], statuses: tuple[UserStatus, ...]) -> list[User]:
    locked_ids = list(
        (
            await db.execute(
                select(User.id)
                .where(User.id.in_(user_ids), User.status.in_(statuses), User.is_limited)
                .order_by(User.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not locked_ids:
        return []
    stmt = _review_user_select_stmt().where(User.id.in_(locked_ids)).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).unique().scalars().all())


async def limit_users_under_lock(user_ids: Iterable[int], statuses: Iterable[UserStatus]) -> None:
    from app.fork.jobs.status_review import renew_next_plan_users
    from app.jobs.review_users import apply_status_changes

    ordered_ids = sorted(set(user_ids))
    allowed = tuple(statuses)
    if not ordered_ids:
        return

    async def lock_limitable(db: AsyncSession, ids: list[int]) -> list[User]:
        return await _lock_limitable_users(db, ids, allowed)

    async with GetDB() as db:
        for start in range(0, len(ordered_ids), USER_LIMIT_BATCH_SIZE):
            users = await _lock_limitable_users(db, ordered_ids[start : start + USER_LIMIT_BATCH_SIZE], allowed)
            await apply_status_changes(db, [user for user in users if user.next_plan is None], UserStatus.limited)
            await db.commit()
            await renew_next_plan_users(
                db, [user.id for user in users if user.next_plan is not None], lock_limitable, UserStatus.limited
            )


async def enforce_user_limits_now(user_ids: Iterable[int]) -> None:
    await limit_users_under_lock(user_ids, LIMITABLE_STATUSES)
