from collections.abc import Iterator, Sequence
from datetime import UTC, datetime as dt
from typing import Literal

from sqlalchemy import and_, case, cast, delete, false, func, insert, literal, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.db.models import (
    Admin,
    Group,
    NextPlan,
    NodeUserUsage,
    User,
    UserStatus,
    UserUsageResetLogs,
    users_groups_association,
)
from app.fork.crud.admin_scope import locked_targets
from app.fork.crud.bulk_result_bounds import (
    BulkUserResultOutOfRange,
    bulk_result_guard,
    expire_as_bulk_reads_it,
    out_of_range_detail,
    out_of_range_result_exists,
)
from app.fork.crud.group_scope import user_in_allowed_groups
from app.fork.crud.user_locks import USER_LOCK_BATCH_SIZE, on_primary_key
from app.fork.jobs.usage_limits import start_held_plans
from app.fork.proxy_secrets.locks import holds_row_locks, mark_nowait_refusal, read_committed_rows
from app.models.group import BulkGroup
from app.models.user import BulkUser, BulkUserFilter, BulkUsersProxy

from .general import get_datetime_add_expression
from .user import _build_user_select_stmt, _explicit_ids


def _bulk_user_reload_stmt(*, load_group_inbounds: bool = False) -> Select:
    """Reload bulk results with batched relationships and aggregate lifetime usage."""
    # Bulk SQL bypasses relationship collections; replace any cached memberships.
    return _build_user_select_stmt(
        load_admin_role=True,
        load_usage_logs=False,
        load_group_inbounds=load_group_inbounds,
        load_lifetime_used_traffic=True,
    ).execution_options(populate_existing=True)


def _chunked(ids: Sequence[int]) -> Iterator[Sequence[int]]:
    """Yield ids 5k at a time. asyncpg rejects statements with more than 32767 bind parameters, and these
    statements bind the group ids next to the user ids, so stay well below 10k."""
    for start in range(0, len(ids), 5_000):
        yield ids[start : start + 5_000]


async def _reload_group_users(db: AsyncSession, user_ids: Sequence[int]) -> list[User]:
    """Reload users for a node sync after a bulk change, with their groups' inbounds preloaded."""
    users: list[User] = []
    for chunk in _chunked(user_ids):
        result = await db.execute(_bulk_user_reload_stmt(load_group_inbounds=True).where(User.id.in_(chunk)))
        users += result.scalars().all()
    return users


async def reset_all_users_data_usage(
    db: AsyncSession,
    admin: Admin | None = None,
    *,
    clean_chart_data: bool = False,
    allowed_group_ids: list[int] | None = None,
):
    """
    Efficiently resets data usage for all users, or users under a specific admin if provided.

    This function performs a high-performance reset by executing bulk database operations
    rather than iterating over ORM-mapped objects, improving speed and reducing memory usage.

    Operations performed:
        - Sets `used_traffic` to 0 for all target users.
        - Sets `status` to `active` for all users, unless filtered by admin.
        - Deletes all related `UserUsageResetLogs` and `NextPlan` entries.
        - Deletes `NodeUserUsage` chart rows when `clean_chart_data` is enabled.

    Args:
        db (AsyncSession): The SQLAlchemy async session used for database operations.
        admin (Optional[Admin]): If provided, only resets data usage for users belonging to this admin.
                                 If None, resets usage for all users in the system.

    Notes:
        - All operations are executed in bulk for performance.
        - This function assumes proper foreign key constraints and cascading rules are in place.
        - The function commits changes at the end of the operation.
    """
    user_ids = select(User.id).where(User.admin_id == admin.id) if admin else select(User.id)
    if allowed_group_ids is not None:
        user_ids = user_ids.where(user_in_allowed_groups(User.id, allowed_group_ids))

    reset_status = case((User.status == UserStatus.limited, UserStatus.active), else_=User.status)
    reset_users = update(User).values(used_traffic=0, usage_epoch=User.usage_epoch + 1, status=reset_status)
    if admin:
        reset_users = reset_users.where(User.admin_id == admin.id)
    if allowed_group_ids is not None:
        reset_users = reset_users.where(user_in_allowed_groups(User.id, allowed_group_ids))
    await _hold_write_lock_without_row_locks(db)
    condition = user_ids.whereclause if user_ids.whereclause is not None else true()
    targets = sorted(await _lock_matching_rows(db, condition, (User.id,)))
    never_started_limited = (
        condition,
        User.status == UserStatus.limited,
        User.expire.is_(None),
        User.on_hold_expire_duration.isnot(None),
    )
    held = select(User.id, User.on_hold_expire_duration).where(*never_started_limited).order_by(User.id)
    for statement in locked_targets(held, targets):
        await start_held_plans(db, await read_committed_rows(db, statement), still_matching=never_started_limited)
    for statement in locked_targets(reset_users, targets):
        await db.execute(statement)

    for chunk in _id_chunks(targets):
        await db.execute(delete(UserUsageResetLogs).where(UserUsageResetLogs.user_id.in_(chunk)))
    if clean_chart_data:
        for chunk in _id_chunks(targets):
            await db.execute(delete(NodeUserUsage).where(NodeUserUsage.user_id.in_(chunk)))
    for chunk in _id_chunks(targets):
        await db.execute(delete(NextPlan).where(NextPlan.user_id.in_(chunk)))

    await db.commit()


async def disable_all_active_users(
    db: AsyncSession,
    admin: Admin | None = None,
    *,
    allowed_group_ids: list[int] | None = None,
    user_ids: list[int] | None = None,
):
    """
    Disable all active users or users under a specific admin.

    Args:
        db (AsyncSession): Database session.
        admin (Optional[Admin]): Admin to filter users by, if any.
    """
    query = update(User).where(User.status.in_((UserStatus.active, UserStatus.on_hold)))
    if admin and (user_ids is None or not holds_row_locks(db)):
        query = query.filter(User.admin_id == admin.id)
    if allowed_group_ids is not None:
        query = query.filter(user_in_allowed_groups(User.id, allowed_group_ids))

    query = query.values({User.status: UserStatus.disabled, User.last_status_change: dt.now(UTC)})
    for statement in locked_targets(query, user_ids):
        await db.execute(statement)

    await db.commit()
    await db.refresh(admin)


async def activate_all_disabled_users(
    db: AsyncSession,
    admin: Admin | None = None,
    *,
    allowed_group_ids: list[int] | None = None,
    user_ids: list[int] | None = None,
):
    """
    Activate all disabled users or users under a specific admin.

    Users whose expire date has passed become expired and users over their
    data limit become limited instead of being revived to active.

    Args:
        db (AsyncSession): Database session.
        admin (Optional[Admin]): Admin to filter users by, if any.
    """
    filters = [User.status == UserStatus.disabled]
    if admin and (user_ids is None or not holds_row_locks(db)):
        filters.append(User.admin_id == admin.id)
    if allowed_group_ids is not None:
        filters.append(user_in_allowed_groups(User.id, allowed_group_ids))

    never_started_over_limit = (
        *filters,
        User.is_limited,
        User.expire.is_(None),
        User.on_hold_expire_duration.isnot(None),
    )
    held = select(User.id, User.on_hold_expire_duration).where(*never_started_over_limit).order_by(User.id)
    for statement in locked_targets(held, user_ids):
        await start_held_plans(db, await read_committed_rows(db, statement), still_matching=never_started_over_limit)

    status_type = User.__table__.c.status.type
    back_on_hold = and_(~User.is_limited, User.expire.is_(None), User.on_hold_expire_duration.isnot(None))
    status_case = case(
        (User.is_expired, literal(UserStatus.expired, status_type)),
        (User.is_limited, literal(UserStatus.limited, status_type)),
        (back_on_hold, literal(UserStatus.on_hold, status_type)),
        else_=literal(UserStatus.active, status_type),
    )
    # Back on hold: like an edit, it makes earlier traffic not count as coming online.
    now = dt.now(UTC)

    query = (
        update(User)
        .where(and_(*filters))
        .values(
            {
                User.status: status_case,
                User.last_status_change: now,
                User.edit_at: case((back_on_hold, literal(now, User.__table__.c.edit_at.type)), else_=User.edit_at),
            },
        )
    )
    for statement in locked_targets(query, user_ids):
        await db.execute(statement)

    await db.commit()
    await db.refresh(admin)


def _create_group_filter(bulk_model: BulkGroup, allowed_group_ids: list[int] | None = None):
    """Create a comprehensive SQLAlchemy filter condition from a BulkGroup model."""
    other_conditions = []
    if bulk_model.admins:
        other_conditions.append(User.admin_id.in_(bulk_model.admins))
    if bulk_model.has_group_ids:
        other_conditions.append(User.groups.any(Group.id.in_(bulk_model.has_group_ids)))
    if bulk_model.has_no_group:
        other_conditions.append(~User.groups.any())

    user_ids = bulk_model.users or []

    filter_conditions = []
    if user_ids:
        filter_conditions.append(_explicit_ids(User.id, user_ids))
    if other_conditions:
        filter_conditions.append(and_(*other_conditions))

    if len(filter_conditions) > 1:
        target = or_(*filter_conditions)
    elif filter_conditions:
        target = filter_conditions[0]
    else:
        target = True
    if allowed_group_ids is None:
        return target
    return and_(target, user_in_allowed_groups(User.id, allowed_group_ids))


async def add_groups_to_users(
    db: AsyncSession, bulk_model: BulkGroup, allowed_group_ids: list[int] | None = None
) -> tuple[list, int] | tuple[list[User], int]:
    """
    Bulk add groups to users and return list of affected User objects.
    """
    final_filter = _create_group_filter(bulk_model, allowed_group_ids)
    count_effctive_users = await count_bulk_group_scope(db, bulk_model, allowed_group_ids)

    # Users in scope that miss at least one of the requested groups (snapshot taken before any insert).
    memberships = (
        select(func.count(users_groups_association.c.groups_id))
        .where(
            users_groups_association.c.user_id == User.id,
            users_groups_association.c.groups_id.in_(bulk_model.group_ids),
        )
        .scalar_subquery()
    )
    missing_group = memberships < len(bulk_model.group_ids)
    result = await db.execute(select(User.id).where(final_filter, missing_group))
    affected_user_ids = result.scalars().all()

    if not affected_user_ids:
        return [], count_effctive_users

    # Insert the missing (user, group) pairs server-side, one statement per chunk of users.
    for user_ids in _chunked(affected_user_ids):
        missing_pairs = (
            select(User.id, Group.id)
            .select_from(User)
            .join(Group, true())
            .where(
                User.id.in_(user_ids),
                Group.id.in_(bulk_model.group_ids),
                ~select(users_groups_association.c.user_id)
                .where(
                    users_groups_association.c.user_id == User.id,
                    users_groups_association.c.groups_id == Group.id,
                )
                .exists(),
            )
        )
        await db.execute(
            insert(users_groups_association).from_select(["user_id", "groups_id"], missing_pairs),
        )
    # No commit: the caller reconciles WireGuard addresses first and commits both together.
    await db.flush()

    # Return users that actually had groups added
    return await _reload_group_users(db, affected_user_ids), count_effctive_users


async def remove_groups_from_users(
    db: AsyncSession, bulk_model: BulkGroup, allowed_group_ids: list[int] | None = None
) -> tuple[list, int] | tuple[list[User], int]:
    """
    Bulk remove groups from users and return list of affected User objects.
    """
    final_filter = _create_group_filter(bulk_model, allowed_group_ids)
    count_effctive_users = await count_bulk_group_scope(db, bulk_model, allowed_group_ids)

    # Identify affected users (those in scope who actually have the groups to be removed)
    has_group = (
        select(users_groups_association.c.user_id)
        .where(
            users_groups_association.c.user_id == User.id,
            users_groups_association.c.groups_id.in_(bulk_model.group_ids),
        )
        .exists()
    )
    result = await db.execute(select(User.id).where(final_filter, has_group))
    affected_user_ids = result.scalars().all()

    if not affected_user_ids:
        return [], count_effctive_users

    for user_ids in _chunked(affected_user_ids):
        await db.execute(
            delete(users_groups_association).where(
                users_groups_association.c.user_id.in_(user_ids),
                users_groups_association.c.groups_id.in_(bulk_model.group_ids),
            )
        )
    # No commit: the caller reconciles WireGuard addresses first and commits both together.
    await db.flush()
    return await _reload_group_users(db, affected_user_ids), count_effctive_users


class BulkUserUpdateConflict(ValueError):
    """A checked target changed before the conditional bulk update completed."""


def _bulk_target_conditions(bulk_model: BulkUser, field: Literal["expire", "data_limit"]) -> tuple:
    if field == "expire":
        return (User.expire.isnot(None),)
    conditions = [User.data_limit.isnot(None), User.data_limit != 0]
    if bulk_model.amount < 0:
        conditions.append(User.data_limit > -bulk_model.amount)
    return tuple(conditions)


def _bulk_user_target_filter(
    bulk_model: BulkUser, field: Literal["expire", "data_limit"], allowed_group_ids: list[int] | None = None
):
    """Select exactly the finite values that the requested bulk adjustment can change."""
    return and_(_create_final_filter(bulk_model, allowed_group_ids), *_bulk_target_conditions(bulk_model, field))


async def get_bulk_user_limit_targets(
    db: AsyncSession,
    bulk_model: BulkUser,
    field: Literal["expire", "data_limit"],
    allowed_group_ids: list[int] | None = None,
    *,
    lock: bool = True,
) -> list[tuple]:
    """Read only IDs and values for limit validation, locking targets before a write."""
    column = expire_as_bulk_reads_it(db) if field == "expire" else User.data_limit
    condition = _bulk_user_target_filter(bulk_model, field, allowed_group_ids)
    if not lock:
        return [
            tuple(row) for row in (await db.execute(select(User.id, column).where(condition).order_by(User.id))).all()
        ]
    locked = await _lock_matching_rows(db, condition, (User.id, column))
    return [locked[user_id] for user_id in sorted(locked)]


def _bulk_final_value_bounds(value, minimum, maximum):
    """Constrain final values again in the write to protect against concurrent changes."""
    conditions = []
    if minimum is not None:
        conditions.append(value >= minimum)
    if maximum is not None:
        conditions.append(value <= maximum)
    return and_(*conditions) if conditions else true()


async def count_bulk_expire_targets(
    db: AsyncSession, bulk_model: BulkUser, allowed_group_ids: list[int] | None = None
) -> int:
    """Count finite expirations eligible for the requested adjustment."""
    final_filter = _bulk_user_target_filter(bulk_model, "expire", allowed_group_ids)
    return (await db.execute(select(func.count(User.id)).where(final_filter))).scalar_one_or_none() or 0


async def count_bulk_datalimit_targets(
    db: AsyncSession, bulk_model: BulkUser, allowed_group_ids: list[int] | None = None
) -> int:
    """Count finite quotas eligible for the requested adjustment, including subtraction guards."""
    final_filter = _bulk_user_target_filter(bulk_model, "data_limit", allowed_group_ids)
    return (await db.execute(select(func.count(User.id)).where(final_filter))).scalar_one_or_none() or 0


async def bulk_out_of_range_target_exists(
    db: AsyncSession,
    bulk_model: BulkUser,
    field: Literal["expire", "data_limit"],
    allowed_group_ids: list[int] | None = None,
) -> bool:
    final_filter = _bulk_user_target_filter(bulk_model, field, allowed_group_ids)
    return await out_of_range_result_exists(db, field, bulk_model.amount, final_filter, lock=False)


async def count_bulk_proxy_targets(
    db: AsyncSession, bulk_model: BulkUsersProxy, allowed_group_ids: list[int] | None = None
) -> int:
    final_filter = _create_final_filter(bulk_model, allowed_group_ids)
    return (await db.execute(select(func.count(User.id)).where(final_filter))).scalar_one_or_none() or 0


async def count_bulk_group_scope(
    db: AsyncSession, bulk_model: BulkGroup, allowed_group_ids: list[int] | None = None
) -> int:
    final_filter = _create_group_filter(bulk_model, allowed_group_ids)
    return (await db.execute(select(func.count(User.id)).where(final_filter))).scalar_one_or_none() or 0


def _create_final_filter(bulk_model: BulkUserFilter, allowed_group_ids: list[int] | None = None):
    """Create a comprehensive SQLAlchemy filter condition from a bulk model."""
    restrictions = []
    if bulk_model.status:
        restrictions.append(User.status.in_([i.value for i in bulk_model.status]))
    if bulk_model.expire_after:
        restrictions.append(User.expire >= bulk_model.expire_after)
    if bulk_model.expire_before:
        restrictions.append(User.expire <= bulk_model.expire_before)

    membership = []
    if bulk_model.admins:
        membership.append(User.admin_id.in_([i for i in bulk_model.admins]))
    if bulk_model.group_ids:
        membership.append(User.groups.any(Group.id.in_(bulk_model.group_ids)))

    targets = []
    if membership:
        targets.append(and_(*membership))
    if bulk_model.users:
        targets.append(_explicit_ids(User.id, bulk_model.users))

    conditions = list(restrictions)
    if targets:
        conditions.append(or_(*targets))
    if allowed_group_ids is not None:
        conditions.append(user_in_allowed_groups(User.id, allowed_group_ids))

    if not conditions:
        return True
    return and_(*conditions)


BULK_STATUS_CHUNK_SIZE = USER_LOCK_BATCH_SIZE


def _id_chunks(user_ids: list[int]) -> list[list[int]]:
    return [user_ids[i : i + BULK_STATUS_CHUNK_SIZE] for i in range(0, len(user_ids), BULK_STATUS_CHUNK_SIZE)]


async def _lock_rows_by_id(
    db: AsyncSession, condition, columns: tuple, user_ids, *, nowait: bool = False
) -> dict[int, tuple]:
    locked: dict[int, tuple] = {}
    for chunk in _id_chunks(sorted(user_ids)):
        statement = (
            on_primary_key(select(*columns))
            .where(condition, User.id.in_(chunk))
            .order_by(User.id)
            .with_for_update(nowait=nowait)
        )
        try:
            rows = await db.execute(statement)
        except DBAPIError as exc:
            if nowait:
                mark_nowait_refusal(exc)
            raise
        locked.update({row[0]: tuple(row) for row in rows.all()})
    return locked


async def _committed_matching_ids(db: AsyncSession, condition) -> set[int]:
    return {user_id for (user_id,) in await read_committed_rows(db, select(User.id).where(condition))}


async def _lock_matching_rows(db: AsyncSession, condition, columns: tuple) -> dict[int, tuple]:
    candidates = await _committed_matching_ids(db, condition)
    locked = await _lock_rows_by_id(db, condition, columns, candidates)
    late = await _committed_matching_ids(db, condition) - locked.keys()
    if not holds_row_locks(db):
        locked.update(await _lock_rows_by_id(db, condition, columns, late))
        return locked
    frontier = max(candidates, default=0)
    below_frontier = {user_id for user_id in late if user_id < frontier}
    locked.update(await _lock_rows_by_id(db, condition, columns, below_frontier, nowait=True))
    locked.update(await _lock_rows_by_id(db, condition, columns, late - below_frontier))
    return locked


async def _lock_bulk_targets(
    db: AsyncSession, condition, target_ids: Sequence[int] | None = None
) -> dict[int, UserStatus]:
    columns = (User.id, User.status)
    if target_ids is None:
        rows = await _lock_matching_rows(db, condition, columns)
        return {user_id: status for user_id, status in rows.values()}
    candidates = set(target_ids)
    locked = {
        user_id: status for user_id, status in (await _lock_rows_by_id(db, condition, columns, candidates)).values()
    }
    if len(locked) != len(candidates):
        await db.rollback()
        raise BulkUserUpdateConflict("Selected users changed during the bulk update; retry the request")
    return locked


async def _hold_write_lock_without_row_locks(db: AsyncSession) -> None:
    if not holds_row_locks(db):
        users_table = User.__table__
        await db.execute(update(users_table).where(false()).values(id=users_table.c.id))


async def _reject_out_of_range_locked_targets(
    db: AsyncSession, locked: dict[int, UserStatus], field: Literal["expire", "data_limit"], amount: int
) -> None:
    for chunk in _id_chunks(sorted(locked)):
        if await out_of_range_result_exists(db, field, amount, User.id.in_(chunk), lock=True):
            await db.rollback()
            raise BulkUserResultOutOfRange(out_of_range_detail(field))


async def _apply_to_locked_targets(
    db: AsyncSession,
    locked: dict[int, UserStatus],
    conditions: tuple,
    field: Literal["expire", "data_limit"],
    amount: int,
    *,
    strict: bool = False,
    **values,
) -> list[User]:
    changed_ids: list[int] = []
    in_range = ~bulk_result_guard(db, field, amount)
    for chunk in _id_chunks(sorted(locked)):
        result = await db.execute(
            on_primary_key(update(User))
            .where(User.id.in_(chunk), *conditions, in_range)
            .values(**values)
            .execution_options(synchronize_session="fetch")
        )
        if result.rowcount != len(chunk):
            if await out_of_range_result_exists(db, field, amount, User.id.in_(chunk), lock=True):
                await db.rollback()
                raise BulkUserResultOutOfRange(out_of_range_detail(field))
            if strict:
                await db.rollback()
                raise BulkUserUpdateConflict("Selected users changed during the bulk update; retry the request")
        rows = await db.execute(
            on_primary_key(select(User.id, User.status)).where(User.id.in_(chunk)).with_for_update()
        )
        changed_ids.extend(user_id for user_id, status in rows.all() if status != locked[user_id])
    await db.commit()

    users: list[User] = []
    for chunk in _id_chunks(changed_ids):
        users.extend(
            (await db.execute(_bulk_user_reload_stmt(load_group_inbounds=True).where(User.id.in_(chunk))))
            .scalars()
            .all()
        )
    return users


async def update_users_expire(
    db: AsyncSession,
    bulk_model: BulkUser,
    allowed_group_ids: list[int] | None = None,
    *,
    target_ids: Sequence[int] | None = None,
    minimum: dt | None = None,
    maximum: dt | None = None,
) -> tuple[list[User], int] | tuple[list, int]:
    """
    Bulk update user expiration dates and return list of User objects where status changed.
    """
    await _hold_write_lock_without_row_locks(db)
    locked = await _lock_bulk_targets(db, _bulk_user_target_filter(bulk_model, "expire", allowed_group_ids), target_ids)
    if not locked:
        await db.commit()
        return [], 0
    await _reject_out_of_range_locked_targets(db, locked, "expire", bulk_model.amount)

    new_expire = get_datetime_add_expression(db, User.expire, bulk_model.amount)
    target_conditions = (
        *_bulk_target_conditions(bulk_model, "expire"),
        _bulk_final_value_bounds(new_expire, minimum, maximum),
    )
    current_time = dt.now(UTC)
    status_cases = [
        (and_(new_expire <= current_time, User.status == UserStatus.active), UserStatus.expired),
        (and_(new_expire > current_time, User.status == UserStatus.expired), UserStatus.active),
    ]
    users = await _apply_to_locked_targets(
        db,
        locked,
        target_conditions,
        "expire",
        bulk_model.amount,
        strict=target_ids is not None,
        expire=new_expire,
        status=case(*status_cases, else_=User.status),
    )
    return users, len(locked)


async def update_users_datalimit(
    db: AsyncSession,
    bulk_model: BulkUser,
    allowed_group_ids: list[int] | None = None,
    *,
    target_ids: Sequence[int] | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> tuple[list[User], int] | tuple[list, int]:
    """
    Bulk update user data limits and return list of User objects where status changed.
    """
    target_conditions = (
        *_bulk_target_conditions(bulk_model, "data_limit"),
        _bulk_final_value_bounds(User.data_limit + bulk_model.amount, minimum, maximum),
    )
    await _hold_write_lock_without_row_locks(db)
    locked = await _lock_bulk_targets(
        db, _bulk_user_target_filter(bulk_model, "data_limit", allowed_group_ids), target_ids
    )
    if not locked:
        await db.commit()
        return [], 0
    await _reject_out_of_range_locked_targets(db, locked, "data_limit", bulk_model.amount)

    freed_holds = (
        *target_conditions,
        User.status == UserStatus.limited,
        User.data_limit + bulk_model.amount > User.used_traffic,
        User.expire.is_(None),
        User.on_hold_expire_duration.isnot(None),
    )
    for chunk in _id_chunks(sorted(locked)):
        held = on_primary_key(select(User.id, User.on_hold_expire_duration)).where(User.id.in_(chunk), *freed_holds)
        await start_held_plans(db, await read_committed_rows(db, held), still_matching=freed_holds)

    status_cases = [
        (
            and_(User.data_limit + bulk_model.amount <= User.used_traffic, User.status == UserStatus.active),
            UserStatus.limited,
        ),
        (
            and_(User.data_limit + bulk_model.amount > User.used_traffic, User.status == UserStatus.limited),
            UserStatus.active,
        ),
    ]
    users = await _apply_to_locked_targets(
        db,
        locked,
        target_conditions,
        "data_limit",
        bulk_model.amount,
        strict=target_ids is not None,
        data_limit=User.data_limit + bulk_model.amount,
        status=case(*status_cases, else_=User.status),
    )
    return users, len(locked)


async def update_users_proxy_settings(
    db: AsyncSession, bulk_model: BulkUsersProxy, allowed_group_ids: list[int] | None = None
) -> tuple[list, int] | tuple[list[User], int]:
    """
    Bulk update the `proxy_settings` JSON field for users and return updated rows.
    """
    final_filter = _create_final_filter(bulk_model, allowed_group_ids)

    # Capture target IDs without materializing users before the update.
    select_stmt = select(User.id).where(final_filter)
    result = await db.execute(select_stmt)
    updated_user_ids = result.scalars().all()
    count_effctive_users = len(updated_user_ids)

    if not updated_user_ids:
        return [], count_effctive_users

    dialect = db.bind.dialect.name

    # Prepare the update statement
    if dialect == "postgresql":
        proxy_settings_expr = cast(User.proxy_settings, JSONB)
        if bulk_model.method is not None:
            proxy_settings_expr = func.jsonb_set(
                proxy_settings_expr,
                text("'{shadowsocks,method}'"),
                cast(f"{bulk_model.method.value}", JSONB),
                True,
            )
    else:
        proxy_settings_expr = User.proxy_settings
        if bulk_model.method is not None:
            proxy_settings_expr = func.json_set(
                proxy_settings_expr, "$.shadowsocks.method", f"{bulk_model.method.value}"
            )

    # Perform the update
    update_stmt = update(User).where(final_filter).values(proxy_settings=proxy_settings_expr)
    await db.execute(update_stmt)
    await db.commit()

    # Reload the captured targets and preserve their original selection order.
    refreshed_users = await _reload_group_users(db, updated_user_ids)
    refreshed_users_map = {user.id: user for user in refreshed_users}
    ordered_refreshed_users = [refreshed_users_map[uid] for uid in updated_user_ids if uid in refreshed_users_map]

    return ordered_refreshed_users, count_effctive_users


from app.fork.crud.bulk import get_users_for_l2tp_activation  # noqa: F401
