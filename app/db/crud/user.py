from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import (
    BigInteger,
    DateTime,
    Row,
    and_,
    bindparam,
    case,
    cast,
    delete,
    desc,
    func,
    insert,
    literal,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload, with_expression
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import coalesce

from app.db.compiles_types import DateDiff, ElapsedSeconds
from app.db.models import (
    Admin,
    AdminStatus,
    DataLimitResetStrategy,
    Group,
    NextPlan,
    Node,
    NodeUserUsage,
    NotificationReminder,
    ProxyInbound,
    ReminderType,
    User,
    UserHWID,
    UserStatus,
    UserStatusCreate,
    UserSubscriptionAccess,
    UserSubscriptionUpdate,
    UserUsageResetLogs,
    inbounds_groups_association,
    users_groups_association,
)
from app.fork.crud import node_removals
from app.fork.crud.group_scope import user_in_allowed_groups
from app.fork.crud.owner_traffic import lock_destination_admin, lock_owner_rows, shift_admin_traffic
from app.fork.crud.user_locks import (
    MODIFY_STATUS_KEYS,
    NextPlanUnavailable,
    refresh_next_plan_for_update,
    refresh_user_state_for_update,
)
from app.fork.models.connection import ConnectionRestriction, UserConnectionLimit, UserConnectionState
from app.fork.models.pending_user_resync import PendingUserResync
from app.fork.models.proxy_secret_claim import ProxySecretClaim
from app.fork.operation.usage_guard import execute_with_statement_timeout
from app.models.proxy import ProxyTable, VlessSettings
from app.models.stats import (
    Period,
    UserCountMetric,
    UserCountMetricStat,
    UserCountMetricStatsList,
    UserUsageStat,
    UserUsageStatsList,
    validate_user_count_metric_scope,
)
from app.models.user import (
    ExpiredUsersQuery,
    UserCreate,
    UserListQuery,
    UserModify,
    UserNotificationResponse,
    UserSimpleListQuery,
    UserSimpleSortField,
    UserSimpleSortOption,
    UserSortField,
    UserSortOption,
)
from app.models.validators import MAX_ON_HOLD_EXPIRE_DURATION_SECONDS
from app.subscription.sub_update_buffer import flush_before_read, queue_user_sub_update
from app.utils.jwt import next_revocation_instant

from .general import (
    _build_trunc_expression,
    attach_timezone_to_period_start,
    build_json_proxy_settings_search_condition,
    to_utc_for_filter,
)
from .group import get_groups_by_ids
from .wireguard import (
    LockedWireGuardPools,
    committed_tags_of_groups,
    lock_for_allocation_release,
    release_locked_allocations,
    release_users_allocations,
    sync_user_allocations,
    sync_users_allocations,
    with_stored_peer_ips,
)

_ONLINE_USERS_WINDOW = timedelta(minutes=2)


def _review_user_select_stmt(*, load_groups: bool = True) -> Select:
    """Load relations needed for status review jobs without materializing usage logs."""
    return _build_user_select_stmt(
        load_admin=True,
        load_admin_role=True,
        load_next_plan=True,
        load_usage_logs=False,
        load_groups=load_groups,
        load_lifetime_used_traffic=True,
    )


def _user_reset_traffic_subquery():
    return (
        select(func.coalesce(func.sum(UserUsageResetLogs.used_traffic_at_reset), 0))
        .where(UserUsageResetLogs.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )


def _snapshot_reseted_usage(users: list[User]) -> dict[int, int]:
    """Keep the already-loaded lifetime aggregate across bulk UPDATEs."""
    return {user.id: int(user.reseted_usage) for user in users}


def _restore_reseted_usage(users: list[User], reseted_usage: dict[int, int]) -> None:
    for user in users:
        if user.id in reseted_usage:
            user.__dict__["_reseted_usage_query"] = reseted_usage[user.id]


def _safe_on_hold_expire_duration(duration: int | None) -> int | None:
    if duration is None or duration <= 0:
        return None
    return min(duration, MAX_ON_HOLD_EXPIRE_DURATION_SECONDS)


def _resolve_enabled_user_status(user: User) -> UserStatus:
    now = datetime.now(UTC)
    if user.expire is not None and user.expire.replace(tzinfo=UTC) <= now:
        return UserStatus.expired
    if user.data_limit is not None and user.data_limit > 0 and user.used_traffic >= user.data_limit:
        return UserStatus.limited
    if user.on_hold_expire_duration is not None:
        return UserStatus.on_hold
    return UserStatus.active


def _explicit_ids(column, ids: Sequence[int]):
    """`column IN (...)` for ids taken from the request body. The ids are rendered into the statement at execution
    time instead of bound one by one, so a statement never exceeds asyncpg's 32767 bind parameters (a filter that is
    OR-combined with other conditions cannot be split into chunks)."""
    return column.in_(bindparam(None, list(ids), expanding=True, literal_execute=True))


DELETE_CHUNK_SIZE = 100
UsersDeletedCallback = Callable[[Sequence], Awaitable[None]]


def _build_user_select_stmt(
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_group_inbounds: bool = False,
    load_lifetime_used_traffic: bool = False,
) -> Select:
    """Build a user select statement with eager-load options."""
    stmt = select(User)
    options = []
    if load_admin:
        admin_loader = joinedload(User.admin)
        if load_admin_role:
            admin_loader = admin_loader.selectinload(Admin.role)
        options.append(admin_loader)
    if load_next_plan:
        options.append(joinedload(User.next_plan))
    if load_usage_logs:
        options.append(selectinload(User.usage_logs))
    if load_groups:
        if join_groups:
            groups_loader = joinedload(User.groups)
        else:
            groups_loader = selectinload(User.groups)
            if load_group_inbounds:
                groups_loader = groups_loader.selectinload(Group.inbounds)
        options.append(groups_loader)
    if options:
        stmt = stmt.options(*options)
    if load_lifetime_used_traffic:
        stmt = stmt.options(with_expression(User._reseted_usage_query, _user_reset_traffic_subquery()))
    return stmt


async def load_user_attrs(
    user: User,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
):
    if load_admin:
        await user.awaitable_attrs.admin
        if load_admin_role and user.admin is not None:
            await user.admin.awaitable_attrs.role
    if load_next_plan:
        await user.awaitable_attrs.next_plan
    if load_usage_logs:
        await user.awaitable_attrs.usage_logs
    if load_groups:
        await user.awaitable_attrs.groups


async def refresh_and_load_user(
    db: AsyncSession,
    user: User,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
):
    await db.refresh(user)
    await load_user_attrs(
        user,
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
    )


async def get_user(
    db: AsyncSession,
    username: str,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_lifetime_used_traffic: bool = False,
    admin_id: int | None = None,
) -> User | None:
    """
    Retrieves a user by username.

    Args:
        db (AsyncSession): Database session.
        username (str): The username of the user.
        admin_id: If provided, only return the user if they belong to this admin.

    Returns:
        Optional[User]: The user object if found, else None.
    """
    stmt = _build_user_select_stmt(
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
        join_groups=join_groups,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).where(User.username == username)

    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    return (await db.execute(stmt)).unique().scalar_one_or_none()


async def get_user_by_id(
    db: AsyncSession,
    user_id: int,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_lifetime_used_traffic: bool = False,
    admin_id: int | None = None,
) -> User | None:
    """
    Retrieves a user by user ID.

    Args:
        db (AsyncSession): Database session.
        user_id (int): The ID of the user.
        admin_id: If provided, only return the user if they belong to this admin.

    Returns:
        Optional[User]: The user object if found, else None.
    """
    stmt = _build_user_select_stmt(
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
        join_groups=join_groups,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).where(User.id == user_id)

    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    return (await db.execute(stmt)).unique().scalar_one_or_none()


async def get_wireguard_subscription_user(
    db: AsyncSession,
    user_id: int,
    *,
    load_admin_role: bool = True,
    admin_id: int | None = None,
) -> User | None:
    """Load only the ORM state required to render a WireGuard subscription."""
    stmt = _build_user_select_stmt(
        load_admin=True,
        load_admin_role=load_admin_role,
        load_next_plan=False,
        load_usage_logs=False,
        load_groups=False,
        load_lifetime_used_traffic=False,
    ).where(User.id == user_id)
    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    user = (await db.execute(stmt)).unique().scalar_one_or_none()
    if user is None:
        return None

    tags_stmt = (
        select(ProxyInbound.tag)
        .select_from(users_groups_association)
        .join(Group, users_groups_association.c.groups_id == Group.id)
        .join(inbounds_groups_association, Group.id == inbounds_groups_association.c.group_id)
        .join(ProxyInbound, inbounds_groups_association.c.inbound_id == ProxyInbound.id)
        .where(users_groups_association.c.user_id == user_id, Group.is_disabled.is_(False))
        .distinct()
    )
    user.__dict__["_wireguard_inbounds"] = list((await db.execute(tags_stmt)).scalars().all())
    return user


async def get_user_lifetime_used_traffic(db: AsyncSession, user_id: int) -> int:
    stmt = (
        select(
            func.coalesce(func.sum(UserUsageResetLogs.used_traffic_at_reset), 0) + func.coalesce(User.used_traffic, 0)
        )
        .select_from(User)
        .outerjoin(UserUsageResetLogs, UserUsageResetLogs.user_id == User.id)
        .where(User.id == user_id)
        .group_by(User.id)
    )
    result = await db.execute(stmt)
    value = result.scalar_one_or_none()
    return int(value or 0)


async def get_existing_usernames(db: AsyncSession, usernames: Sequence[str]) -> set[str]:
    """
    Returns the set of usernames that already exist in the database.
    """
    if not usernames:
        return set()

    stmt = select(User.username).where(User.username.in_(usernames))
    result = await db.execute(stmt)
    return set(result.scalars().all())


async def get_users_with_proxy_settings(
    db: AsyncSession,
    *,
    exclude_user_id: int | None = None,
) -> list[User]:
    """
    Retrieve users for proxy-settings related operations without eager-loading relations.
    """
    stmt = select(User)
    if exclude_user_id is not None:
        stmt = stmt.where(User.id != exclude_user_id)

    result = await db.execute(stmt)
    return list(result.scalars().all())


def _user_hwid_count_subquery():
    return select(func.count(UserHWID.id)).where(UserHWID.user_id == User.id).correlate(User).scalar_subquery()


async def get_admin_users_for_node_sync(
    db: AsyncSession,
    admin_id: int,
    *,
    statuses: Sequence[UserStatus] | None = None,
) -> list[User]:
    """Load an admin's users for node dispatch, without response-only fields or history."""
    return await _get_users_for_node_sync(db, User.admin_id == admin_id, statuses=statuses)


async def get_role_users_for_node_sync(
    db: AsyncSession,
    role_id: int,
    admin_statuses: Sequence[AdminStatus],
    *,
    after_user_id: int = 0,
    limit: int = 500,
) -> list[User]:
    """Load one ID-ordered batch of connectable users of affected admins in a role."""
    admin_ids = select(Admin.id).where(Admin.role_id == role_id, Admin.status.in_(admin_statuses))
    return await _get_users_for_node_sync(
        db,
        User.admin_id.in_(admin_ids),
        statuses=[UserStatus.active, UserStatus.on_hold],
        after_user_id=after_user_id,
        limit=limit,
    )


async def _get_users_for_node_sync(
    db: AsyncSession,
    admin_filter: ColumnElement[bool],
    *,
    statuses: Sequence[UserStatus] | None = None,
    after_user_id: int = 0,
    limit: int | None = None,
) -> list[User]:
    """Load node-dispatch state, optionally restricted to a bounded ID-ordered page."""
    stmt = (
        select(User)
        .where(admin_filter)
        .options(
            load_only(User.id, User.admin_id, User.status, User.proxy_settings, User.hwid_limit),
            joinedload(User.admin).joinedload(Admin.role),
            selectinload(User.groups).selectinload(Group.inbounds),
        )
    )
    if statuses is not None:
        stmt = stmt.where(User.status.in_(statuses))
    if limit is not None:
        stmt = stmt.where(User.id > after_user_id).order_by(User.id).limit(limit)
    return list((await db.scalars(stmt)).all())


def _build_user_sort_clause(sort_option: UserSortOption):
    if sort_option.field == UserSortField.hwid_count:
        count = _user_hwid_count_subquery()
        return count.desc() if sort_option.value.startswith("-") else count.asc()

    field_map = {
        UserSortField.username: User.username,
        UserSortField.used_traffic: User.used_traffic,
        UserSortField.data_limit: User.data_limit,
        UserSortField.expire: User.expire,
        UserSortField.created_at: User.created_at,
    }
    nullable_field_map = {
        UserSortField.edit_at: User.edit_at,
        UserSortField.online_at: User.online_at,
    }

    if sort_option.field in field_map:
        column = field_map[sort_option.field]
        return column.desc() if sort_option.value.startswith("-") else column.asc()

    column = nullable_field_map[sort_option.field]
    return (
        case((column.is_(None), 1), else_=0).asc(),
        column.desc() if sort_option.value.startswith("-") else column.asc(),
    )


def _build_user_simple_sort_clause(sort_option: UserSimpleSortOption):
    field_map = {
        UserSimpleSortField.id: User.id,
        UserSimpleSortField.username: User.username,
    }
    column = field_map[sort_option.field]
    return column.desc() if sort_option.value.startswith("-") else column.asc()


def _build_user_sort_clauses(sort_options: list[UserSortOption]) -> list[ColumnElement]:
    clauses = []
    for sort_option in sort_options:
        clause = _build_user_sort_clause(sort_option)
        if isinstance(clause, tuple):
            clauses.extend(clause)
        else:
            clauses.append(clause)

    if sort_options:
        # Keep offset pagination deterministic when multiple users share the
        # same value for the requested sort field. Matching the last direction
        # also lets the default created_at sort use (created_at, id) directly.
        last_sort_descending = sort_options[-1].value.startswith("-")
        clauses.append(User.id.desc() if last_sort_descending else User.id.asc())

    return clauses


def _build_user_count_stmt(stmt: Select) -> Select:
    """Count filtered users without carrying page ordering or wide user rows."""
    return stmt.with_only_columns(func.count(User.id)).order_by(None)


async def get_users(
    db: AsyncSession,
    query: UserListQuery,
    admin: Admin | None = None,
    return_with_count: bool = False,
    load_admin_role: bool = False,
    load_usage_logs: bool = True,
    load_lifetime_used_traffic: bool = False,
    load_group_inbounds: bool = False,
    load_hwid_count: bool = False,
) -> list[User] | tuple[list[User], int]:
    """
    Retrieves users based on various filters.

    Args:
        db: Database session.
        query: Structured user list query filters.
        admin: Admin filter.
        return_with_count: Whether to return total count.
        load_usage_logs: Whether to materialize reset-history rows.
        load_lifetime_used_traffic: Whether to calculate lifetime usage with an aggregate.
        load_group_inbounds: Whether to eager-load each user's groups' inbounds (avoids a query per user when
            serializing users for nodes).

    Returns:
        List of users or tuple with (users, count) if return_with_count is True.
    """
    admin_loader = selectinload(User.admin)
    if load_admin_role:
        admin_loader = admin_loader.selectinload(Admin.role)

    groups_loader = selectinload(User.groups)
    if load_group_inbounds:
        groups_loader = groups_loader.selectinload(Group.inbounds)

    options = [
        admin_loader,
        selectinload(User.next_plan),
        groups_loader,
    ]
    if load_usage_logs:
        options.append(selectinload(User.usage_logs))
    if load_lifetime_used_traffic:
        options.append(with_expression(User._reseted_usage_query, _user_reset_traffic_subquery()))
    stmt = select(User).options(*options)
    if load_lifetime_used_traffic:
        stmt = stmt.execution_options(populate_existing=True)
    if load_hwid_count:
        stmt = stmt.options(with_expression(User.hwid_count, _user_hwid_count_subquery()))
        stmt = stmt.execution_options(populate_existing=True)

    filters = []
    if query.ids:
        filters.append(_explicit_ids(User.id, query.ids))
    if query.username:
        filters.append(User.username.in_(query.username))
    if query.usernames:
        filters.append(User.username.in_(query.usernames))
    if query.search:
        filters.append(or_(User.username.ilike(f"%{query.search}%"), User.note.ilike(f"%{query.search}%")))

    if query.status:
        if isinstance(query.status, list):
            filters.append(User.status.in_(query.status))
        else:
            filters.append(User.status == query.status)
    if admin:
        filters.append(User.admin_id == admin.id)
    if query.owner or query.admin_ids:
        stmt = stmt.join(User.admin)
        if query.owner:
            filters.append(Admin.username.in_(query.owner))
        if query.admin_ids:
            filters.append(Admin.id.in_(query.admin_ids))
    if query.data_limit_reset_strategy:
        if isinstance(query.data_limit_reset_strategy, list):
            filters.append(User.data_limit_reset_strategy.in_(query.data_limit_reset_strategy))
        else:
            filters.append(User.data_limit_reset_strategy == query.data_limit_reset_strategy)
    if query.no_data_limit:
        filters.append(or_(User.data_limit.is_(None), User.data_limit == 0))
    else:
        if query.data_limit_min is not None:
            filters.append(
                and_(User.data_limit.is_not(None), User.data_limit > 0, User.data_limit >= query.data_limit_min)
            )
        if query.data_limit_max is not None:
            filters.append(
                and_(User.data_limit.is_not(None), User.data_limit > 0, User.data_limit <= query.data_limit_max)
            )
    if query.no_expire:
        filters.append(and_(User.expire.is_(None), User.status != UserStatus.on_hold))
    else:
        if query.expire_after is not None:
            filters.append(and_(User.expire.is_not(None), User.expire >= query.expire_after))
        if query.expire_before is not None:
            filters.append(and_(User.expire.is_not(None), User.expire <= query.expire_before))
    if query.online_after is not None:
        filters.append(and_(User.online_at.is_not(None), User.online_at >= query.online_after))
    if query.online_before is not None:
        filters.append(and_(User.online_at.is_not(None), User.online_at <= query.online_before))
    if query.online:
        filters.append(and_(User.online_at.is_not(None), User.online_at >= datetime.now(UTC) - _ONLINE_USERS_WINDOW))

    if query.group_ids:
        filters.append(User.groups.any(Group.id.in_(query.group_ids)))
    if query.no_group:
        filters.append(~User.groups.any())
    if query.proxy_id:
        filters.append(build_json_proxy_settings_search_condition(db, User.proxy_settings, query.proxy_id))

    if filters:
        stmt = stmt.where(and_(*filters))

    if query.sort:
        stmt = stmt.order_by(*_build_user_sort_clauses(query.sort))

    total = None
    if return_with_count:
        count_stmt = _build_user_count_stmt(stmt)
        result = await db.execute(count_stmt)
        total = result.scalar()

    if query.offset:
        stmt = stmt.offset(query.offset)
    if query.limit:
        stmt = stmt.limit(query.limit)

    result = await db.execute(stmt)
    users = list(result.unique().scalars().all())

    if return_with_count:
        return users, total
    return users


async def get_users_simple(
    db: AsyncSession,
    query: UserSimpleListQuery,
    admin: Admin | None = None,
    allowed_group_ids: list[int] | None = None,
) -> tuple[list[tuple[int, str]], int]:
    """
    Retrieves lightweight user data with only id and username.

    Args:
        db: Database session.
        query: Structured lightweight user list filters.
        admin: Admin filter (for scope-based authorization).
        allowed_group_ids: Restrict to users in these groups (None = no restriction).

    Returns:
        Tuple of (list of (id, username) tuples, total_count).
    """
    stmt = select(User.id, User.username)

    filters = []
    if query.ids:
        filters.append(User.id.in_(query.ids))
    if query.usernames:
        filters.append(User.username.in_(query.usernames))
    if query.search:
        filters.append(User.username.ilike(f"%{query.search}%"))
    if admin:
        filters.append(User.admin_id == admin.id)
    if allowed_group_ids is not None:
        filters.append(User.groups.any(Group.id.in_(allowed_group_ids)))

    if filters:
        stmt = stmt.where(and_(*filters))

    if query.sort:
        sort_list = []
        for sort_option in query.sort:
            clause = _build_user_simple_sort_clause(sort_option)
            if isinstance(clause, tuple):
                sort_list.extend(clause)
            else:
                sort_list.append(clause)
        stmt = stmt.order_by(*sort_list)

    # Get count BEFORE pagination (always)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar()

    # Apply pagination or safety limit
    if not query.all:
        if query.offset:
            stmt = stmt.offset(query.offset)
        if query.limit:
            stmt = stmt.limit(query.limit)
    else:
        stmt = stmt.limit(10000)  # Safety limit when all=true

    # Execute and return
    result = await db.execute(stmt)
    rows = result.all()

    return rows, total


async def get_expired_users(
    db: AsyncSession,
    query: ExpiredUsersQuery,
    admin_id: int | None = None,
    allowed_group_ids: list[int] | None = None,
):
    conditions = _cleanup_target_user_conditions(
        query.expired_after, query.expired_before, admin_id, query.target, allowed_group_ids
    )
    stmt = select(User).where(*conditions)

    return (await db.execute(stmt)).unique().scalars().all()


def _cleanup_target_user_conditions(
    expired_after: datetime | None = None,
    expired_before: datetime | None = None,
    admin_id: int | None = None,
    target: Literal["expired", "limited", "on_hold", "disabled", "inactive"] = "expired",
    allowed_group_ids: list[int] | None = None,
):
    if target == "expired":
        # Time-expired users: date range filters on the expiration date.
        conditions = [User.is_expired]
        if expired_after:
            conditions.append(User.expire >= to_utc_for_filter(expired_after))
        if expired_before:
            conditions.append(User.expire <= to_utc_for_filter(expired_before))
    elif target == "inactive":
        # Fall back to account creation for users that have never connected,
        # so newly created accounts are not treated as long-term inactive.
        activity_moments = (
            func.coalesce(User.online_at, User.created_at),
            func.coalesce(User.edit_at, User.created_at),
        )
        conditions = []
        if expired_after:
            after = to_utc_for_filter(expired_after)
            conditions.append(or_(*(moment >= after for moment in activity_moments)))
        if expired_before:
            before = to_utc_for_filter(expired_before)
            conditions.extend(moment <= before for moment in activity_moments)
    else:
        # For limited / on_hold / disabled: date range filters apply to
        # last_status_change (i.e. when the user entered that status).
        status_map = {
            "limited": UserStatus.limited,
            "on_hold": UserStatus.on_hold,
            "disabled": UserStatus.disabled,
        }
        conditions = [User.status == status_map[target]]
        if expired_after:
            conditions.append(User.last_status_change >= to_utc_for_filter(expired_after))
        if expired_before:
            conditions.append(User.last_status_change <= to_utc_for_filter(expired_before))

    if admin_id is not None:
        conditions.append(User.admin_id == admin_id)
    if allowed_group_ids is not None:
        conditions.append(user_in_allowed_groups(User.id, allowed_group_ids))

    return conditions


async def remove_expired_users(
    db: AsyncSession,
    expired_after: datetime | None = None,
    expired_before: datetime | None = None,
    admin_id: int | None = None,
    target: Literal["expired", "limited", "on_hold", "disabled", "inactive"] = "expired",
    dry_run: bool = False,
    *,
    on_chunk_deleted: UsersDeletedCallback | None = None,
    allowed_group_ids: list[int] | None = None,
) -> list[str]:
    conditions = _cleanup_target_user_conditions(expired_after, expired_before, admin_id, target, allowed_group_ids)

    rows = (await db.execute(select(User.id, User.username).where(*conditions).order_by(User.id))).all()
    if not rows:
        return []

    if dry_run:
        return [username for _, username in rows]

    user_ids = [user_id for user_id, _ in rows]
    deleted: list[str] = []

    for start in range(0, len(user_ids), DELETE_CHUNK_SIZE):
        chunk = user_ids[start : start + DELETE_CHUNK_SIZE]
        try:
            removed = await _delete_locked_users(db, chunk, *conditions)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        if removed and on_chunk_deleted is not None:
            await on_chunk_deleted(removed)
        deleted.extend(row.username for row in removed)

    return deleted


async def get_active_to_expire_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(User.status == UserStatus.active).where(User.is_expired)

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_active_to_limited_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(User.status == UserStatus.active).where(User.is_limited)

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_on_hold_to_active_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(User.status == UserStatus.on_hold).where(User.become_online)

    return list((await db.execute(stmt)).unique().scalars().all())


async def reload_review_users(db: AsyncSession, user_ids: list[int]) -> None:
    """Load users picked by a review query again in place, e.g. after a rollback expired them."""
    if not user_ids:
        return
    stmt = _review_user_select_stmt().where(_explicit_ids(User.id, user_ids))
    (await db.execute(stmt.execution_options(populate_existing=True))).unique().scalars().all()


async def get_users_to_reset_data_usage(db: AsyncSession) -> list[User]:
    """
    Retrieves users whose data usage needs to be reset based on their reset strategy.
    """
    last_reset_subq = (
        select(
            UserUsageResetLogs.user_id,
            func.max(UserUsageResetLogs.reset_at).label("last_reset_at"),
        )
        .group_by(UserUsageResetLogs.user_id)
        .subquery()
    )

    last_reset_time = coalesce(last_reset_subq.c.last_reset_at, User.created_at)

    reset_strategy_to_days = {
        DataLimitResetStrategy.day: 1,
        DataLimitResetStrategy.week: 7,
        DataLimitResetStrategy.month: 30,
        DataLimitResetStrategy.year: 365,
    }

    num_days_to_reset_case = case(
        *((User.data_limit_reset_strategy == strategy, days) for strategy, days in reset_strategy_to_days.items()),
        else_=None,
    )

    stmt = (
        _review_user_select_stmt()
        .outerjoin(last_reset_subq, User.id == last_reset_subq.c.user_id)
        .where(
            User.status.in_([UserStatus.active, UserStatus.limited]),
            User.data_limit_reset_strategy != DataLimitResetStrategy.no_reset,
            DateDiff(func.now(), last_reset_time) >= num_days_to_reset_case,
        )
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_usage_percentage_reached_users(db: AsyncSession, percentage: int) -> list[User]:
    """
    Get active users who have reached or exceeded the specified usage percentage threshold
    and don't have an existing notification reminder for this threshold.
    """
    # Subquery to check for existing notification reminders
    existing_reminder_subq = (
        select(NotificationReminder.user_id)
        .where(
            NotificationReminder.user_id == User.id,
            NotificationReminder.type == ReminderType.data_usage,
            NotificationReminder.threshold == percentage,
        )
        .exists()
    )

    stmt = (
        _review_user_select_stmt()
        .options(joinedload(User.notification_reminders))
        .where(User.status == UserStatus.active)
        .where(User.usage_percentage >= percentage)
        .where(not_(existing_reminder_subq))  # Only users without existing reminders
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_days_left_reached_users(db: AsyncSession, days: int) -> list[User]:
    """
    Get active users who have reached or exceeded the specified days left threshold
    and don't have an existing notification reminder for this threshold.
    """
    # Subquery to check for existing notification reminders
    existing_reminder_subq = (
        select(NotificationReminder.user_id)
        .where(
            NotificationReminder.user_id == User.id,
            NotificationReminder.type == ReminderType.expiration_date,
            NotificationReminder.threshold == days,
        )
        .exists()
    )

    stmt = (
        _review_user_select_stmt()
        .options(joinedload(User.notification_reminders))
        .where(User.status == UserStatus.active)
        .where(User.expire.isnot(None))
        .where(User.days_left == days)
        .where(not_(existing_reminder_subq))  # Only users without existing reminders
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_user_usages(
    db: AsyncSession,
    user_id: int,
    start: datetime,
    end: datetime,
    period: Period,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> UserUsageStatsList:
    """
    Retrieves user usages within a specified date range.
    Groups data by periods in the timezone of the start/end parameters.
    """
    # Build the appropriate truncation expression
    trunc_expr = _build_trunc_expression(db, period, NodeUserUsage.created_at, start)

    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeUserUsage.created_at >= start_utc,
        NodeUserUsage.created_at < end_utc,
        NodeUserUsage.user_id == user_id,
    ]

    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)
    else:
        node_id = -1

    dialect = db.bind.dialect.name
    if group_by_node:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(NodeUserUsage.node_id, 0).label("node_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .where(and_(*conditions))
            .group_by(trunc_expr, NodeUserUsage.node_id)
            .order_by(trunc_expr)
        )

    else:
        stmt = (
            select(trunc_expr.label("period_start"), func.sum(NodeUserUsage.used_traffic).label("total_traffic"))
            .where(and_(*conditions))
            .group_by(trunc_expr)
            .order_by(trunc_expr)
        )

    result = await execute_with_statement_timeout(db, stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        node_id_val = row_dict.pop("node_id", node_id)

        # Attach timezone info to period_start
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)

        if node_id_val not in stats:
            stats[node_id_val] = []
        stats[node_id_val].append(UserUsageStat(**row_dict))

    return UserUsageStatsList(period=period, start=start, end=end, stats=stats)


async def get_users_count_by_admin(db: AsyncSession, admin_id: int | None) -> int:
    """
    Gets the total count of users belonging to a specific admin.

    Args:
        db (AsyncSession): Database session.
        admin_id (int | None): Admin ID to filter by. If None, counts all users.

    Returns:
        int: Total count of users for the given admin.
    """
    stmt = select(func.count(User.id))
    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)
    return (await db.execute(stmt)).scalar_one() or 0


async def lock_admin_quota_row(db: AsyncSession, admin_id: int) -> None:
    """Lock an admin row before quota-sensitive user creation."""
    if db.bind.dialect.name == "sqlite":
        await db.execute(update(Admin).where(Admin.id == admin_id).values(id=Admin.id))
        return

    await db.execute(select(Admin.id).where(Admin.id == admin_id).with_for_update())


async def get_users_by_usernames(
    db: AsyncSession,
    usernames: Sequence[str],
    *,
    load_admin_role: bool = False,
) -> list[User]:
    if not usernames:
        return []

    result = await db.execute(
        _build_user_select_stmt(load_admin_role=load_admin_role).where(User.username.in_(usernames))
    )
    users_by_username = {user.username: user for user in result.unique().scalars().all()}
    return [users_by_username[username] for username in usernames if username in users_by_username]


async def get_users_by_ids(
    db: AsyncSession,
    user_ids: Sequence[int],
    *,
    load_admin_role: bool = False,
    load_group_inbounds: bool = False,
    load_usage_logs: bool = True,
    load_lifetime_used_traffic: bool = False,
    populate_existing: bool = False,
) -> list[User]:
    """Load users in request order with optional history, aggregates and refreshed state."""
    if not user_ids:
        return []

    stmt = _build_user_select_stmt(
        load_admin_role=load_admin_role,
        load_group_inbounds=load_group_inbounds,
        load_usage_logs=load_usage_logs,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).execution_options(populate_existing=populate_existing)
    result = await db.execute(stmt.where(_explicit_ids(User.id, user_ids)))
    users_by_id = {user.id: user for user in result.unique().scalars().all()}
    return [users_by_id[user_id] for user_id in user_ids if user_id in users_by_id]


async def get_users_count(db: AsyncSession, status: UserStatus = None, admin_id: int | None = None) -> int:
    """
    Gets the total count of users with optional filters.

    Args:
        db (AsyncSession): Database session.
        status (UserStatus, optional): Filter by user status.
        admin_id (int, optional): Filter by admin.
    Returns:
        int: Total count of users.
    """
    stmt = select(func.count(User.id))

    filters = []
    if status:
        filters.append(User.status == status)
    if admin_id:
        filters.append(User.admin_id == admin_id)

    if filters:
        stmt = stmt.where(and_(*filters))

    result = await db.execute(stmt)
    return result.scalar()


def _build_user_count_metrics_query(
    statuses: list[UserStatus],
    online_since: datetime,
    admin_id: int | None = None,
    allowed_group_ids: list[int] | None = None,
) -> Select:
    """Build one index-aware query for dashboard user counts."""
    visible = [] if allowed_group_ids is None else [user_in_allowed_groups(User.id, allowed_group_ids)]
    if admin_id is not None:
        status_columns = [
            select(func.count(User.id))
            .where(User.admin_id == admin_id, User.status == status, *visible)
            .scalar_subquery()
            .label(status.value)
            for status in statuses
        ]
        online_column = (
            select(func.count(User.id))
            .where(
                User.admin_id == admin_id,
                User.online_at.isnot(None),
                User.online_at >= online_since,
                *visible,
            )
            .scalar_subquery()
            .label("online")
        )
        return select(*status_columns, online_column)

    status_columns = [func.count(case((User.status == status, User.id))).label(status.value) for status in statuses]
    online_column = func.count(case((and_(User.online_at.isnot(None), User.online_at >= online_since), User.id))).label(
        "online"
    )
    stmt = select(*status_columns, online_column)
    if visible:
        stmt = stmt.select_from(User).where(*visible)
    return stmt


async def get_users_count_metrics(
    db: AsyncSession,
    statuses: list[UserStatus],
    online_window: timedelta,
    admin_id: int | None = None,
    allowed_group_ids: list[int] | None = None,
) -> tuple[dict[str, int], int]:
    """Return per-status, total, and recent-online user counts in one SELECT.

    The ``total`` value includes only the requested statuses. Pass every
    ``UserStatus`` value when a complete user count is required.
    """
    stmt = _build_user_count_metrics_query(statuses, datetime.now(UTC) - online_window, admin_id, allowed_group_ids)
    row = (await db.execute(stmt)).one()

    status_counts = {status.value: int(getattr(row, status.value) or 0) for status in statuses}
    status_counts["total"] = sum(status_counts.values())
    return status_counts, int(row.online or 0)


async def create_user(
    db: AsyncSession, new_user: UserCreate, groups: list[Group], admin: Admin, *, commit: bool = True
) -> User:
    """
    Creates a new user.

    Args:
        db (AsyncSession): Database session.
        new_user (UserCreate): User creation data.
        groups (list[Group]): Groups to assign to user.
        admin (Admin): Admin creating the user.

    Returns:
        User: Created user object.
    """
    db_user = User(
        **new_user.model_dump(exclude={"group_ids", "expire", "proxy_settings", "next_plan", "on_hold_timeout"})
    )
    db_user.admin = admin
    db_user.groups = groups
    db_user.expire = new_user.expire or None
    db_user.on_hold_timeout = new_user.on_hold_timeout or None

    if new_user.hwid_limit is not None:
        db_user.hwid_limit = new_user.hwid_limit

    db_user.proxy_settings = new_user.proxy_settings.dict()

    db.add(db_user)
    await db.flush()
    await sync_user_allocations(db, db_user, accessible_tags=await committed_tags_of_groups(db, groups))

    if new_user.next_plan:
        db_user.next_plan = NextPlan(user_id=db_user.id, **new_user.next_plan.model_dump())
        db.add(db_user.next_plan)
    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    return db_user


async def create_users_bulk(
    db: AsyncSession, new_users: list[UserCreate], groups: list[Group], admin: Admin, *, commit: bool = True
) -> list[User]:
    """
    Creates multiple users in a single commit for better performance.
    """
    if not new_users:
        return []

    db_users: list[User] = []
    for new_user in new_users:
        db_user = User(
            **new_user.model_dump(exclude={"group_ids", "expire", "proxy_settings", "next_plan", "on_hold_timeout"})
        )
        db_user.admin = admin
        db_user.groups = list(groups)
        db_user.expire = new_user.expire or None
        db_user.on_hold_timeout = new_user.on_hold_timeout or None
        db_user.hwid_limit = new_user.hwid_limit if new_user.hwid_limit is not None else None
        db_user.proxy_settings = new_user.proxy_settings.dict()
        db_users.append(db_user)

    db.add_all(db_users)
    await db.flush()
    group_tags = await committed_tags_of_groups(db, groups)
    await sync_users_allocations(db, db_users, tags_by_user={user.id: group_tags for user in db_users})

    next_plans: list[NextPlan] = []
    for db_user, new_user in zip(db_users, new_users):
        if new_user.next_plan:
            next_plans.append(NextPlan(user_id=db_user.id, **new_user.next_plan.model_dump()))

    if next_plans:
        db.add_all(next_plans)
        await db.flush()

    if commit:
        await db.commit()
        for user in db_users:
            await refresh_and_load_user(db, user)

    return db_users


_USER_DEPENDENT_MODELS = (
    NodeUserUsage,
    UserUsageResetLogs,
    UserSubscriptionUpdate,
    UserSubscriptionAccess,
    UserHWID,
    NextPlan,
    NotificationReminder,
    UserConnectionLimit,
    ConnectionRestriction,
    UserConnectionState,
    PendingUserResync,
)


async def _delete_user_dependencies(db: AsyncSession, user_ids: list[int]):
    """Remove all rows that reference the given user IDs."""
    if not user_ids:
        return

    await db.execute(
        users_groups_association.delete().where(_explicit_ids(users_groups_association.c.user_id, user_ids))
    )
    await node_removals.mark_node_removals(db, user_ids)

    if db.bind.dialect.name == "sqlite":
        for model in _USER_DEPENDENT_MODELS:
            await db.execute(delete(model).where(model.user_id.in_(user_ids)))
        await db.execute(update(ProxySecretClaim).where(ProxySecretClaim.user_id.in_(user_ids)).values(user_id=None))


async def _delete_locked_users(
    db: AsyncSession,
    user_ids: list[int],
    *predicates,
    extra_columns: Sequence = (),
    keep: Callable[[Row], bool] | None = None,
    pools: LockedWireGuardPools | None = None,
) -> list[Row]:
    if pools is None:
        pools = await lock_for_allocation_release(db)
    rows = (
        await db.execute(
            select(User.id, User.username, User.proxy_settings, User.hwid_limit, *extra_columns)
            .where(User.id.in_(user_ids), *predicates)
            .order_by(User.id)
            .with_for_update()
        )
    ).all()
    if keep is not None:
        rows = [row for row in rows if keep(row)]
    if not rows:
        return []
    await release_locked_allocations(db, pools, [row.proxy_settings for row in rows])
    locked_ids = [row.id for row in rows]
    await _delete_user_dependencies(db, locked_ids)
    await db.execute(delete(User).where(User.id.in_(locked_ids)))
    return rows


async def remove_user(db: AsyncSession, db_user: User) -> User:
    """
    Removes a user from the database.

    Args:
        db (AsyncSession): Database session.
        db_user (User): User to remove.

    Returns:
        User: Removed user object.
    """
    await release_users_allocations(db, [db_user])
    await _delete_user_dependencies(db, [db_user.id])
    await db.execute(delete(User).where(User.id == db_user.id))
    await db.commit()
    return db_user


async def remove_users(db: AsyncSession, db_users: list[User], *, on_chunk_deleted: UsersDeletedCallback | None = None):
    """
    Removes multiple users from the database.

    Args:
        db (AsyncSession): Database session.
        db_users (list[User]): List of user objects to be removed.
    """
    if not db_users:
        return

    seen: set[int] = set()
    unique_users: list[User] = []
    for user in sorted(db_users, key=lambda user: user.id):
        if user.id not in seen:
            seen.add(user.id)
            unique_users.append(user)

    for start in range(0, len(unique_users), DELETE_CHUNK_SIZE):
        chunk = unique_users[start : start + DELETE_CHUNK_SIZE]
        chunk_ids = [user.id for user in chunk]
        try:
            await release_users_allocations(db, chunk)
            await _delete_user_dependencies(db, chunk_ids)
            await db.execute(delete(User).where(_explicit_ids(User.id, chunk_ids)))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        if on_chunk_deleted is not None:
            await on_chunk_deleted(chunk)


async def modify_user(
    db: AsyncSession,
    db_user: User,
    modify: UserModify,
    *,
    groups: list[Group] | None = None,
    commit: bool = True,
) -> User:
    """
    Modify a user's information.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): User to update.
        modify (UserModify): Modified user data.

    Returns:
        User: Updated user object.
    """
    from app.fork.jobs.usage_limits import plan_never_started, start_on_hold_plans

    remove_usage_reminder = False
    remove_expiration_reminder = False

    if modify.proxy_settings is not None:
        db_user.proxy_settings = with_stored_peer_ips(modify.proxy_settings.dict(), db_user.proxy_settings)
    if modify.group_ids is not None:
        db_user.groups = groups or await get_groups_by_ids(db, modify.group_ids, load_users=False, load_inbounds=True)
        await sync_user_allocations(db, db_user, accessible_tags=await committed_tags_of_groups(db, db_user.groups))

    await refresh_user_state_for_update(db, db_user, MODIFY_STATUS_KEYS)

    status_once_the_plan_starts = None
    if modify.status is not None:
        if modify.status == UserStatus.active and db_user.status == UserStatus.disabled:
            db_user.status = _resolve_enabled_user_status(db_user)
            if db_user.status == UserStatus.limited and plan_never_started(db_user):
                db_user.status = UserStatus.on_hold
                status_once_the_plan_starts = UserStatus.limited
        else:
            db_user.status = modify.status

    if modify.status is UserStatus.on_hold:
        db_user.expire = None
        remove_expiration_reminder = True

    elif modify.expire == 0:
        db_user.expire = None
        remove_expiration_reminder = True
        if db_user.status is UserStatus.expired:
            db_user.status = UserStatus.active

    elif modify.expire is not None:
        db_user.expire = modify.expire
        if db_user.status in [UserStatus.active, UserStatus.expired]:
            if not db_user.expire or db_user.expire.replace(tzinfo=UTC) > datetime.now(UTC):
                db_user.status = UserStatus.active

                remove_expiration_reminder = True
            else:
                db_user.status = UserStatus.expired

    if modify.data_limit is not None:
        db_user.data_limit = modify.data_limit or None
        if db_user.status not in [UserStatus.expired, UserStatus.disabled]:
            if not db_user.data_limit or db_user.used_traffic < db_user.data_limit:
                status_once_the_plan_starts = None
                if db_user.status == UserStatus.limited and plan_never_started(db_user):
                    db_user.status = UserStatus.on_hold
                    status_once_the_plan_starts = UserStatus.active
                elif db_user.status != UserStatus.on_hold:
                    db_user.status = UserStatus.active

                remove_usage_reminder = True
            elif db_user.status == UserStatus.on_hold:
                status_once_the_plan_starts = UserStatus.limited
            else:
                db_user.status = UserStatus.limited

    if modify.note is not None:
        db_user.note = modify.note or None

    if modify.data_limit_reset_strategy is not None:
        db_user.data_limit_reset_strategy = modify.data_limit_reset_strategy

    if modify.on_hold_timeout == 0:
        db_user.on_hold_timeout = None
    elif modify.on_hold_timeout is not None:
        db_user.on_hold_timeout = modify.on_hold_timeout

    if modify.on_hold_expire_duration is not None:
        db_user.on_hold_expire_duration = modify.on_hold_expire_duration

    if status_once_the_plan_starts is not None:
        await start_on_hold_plans(db, [db_user])
        db_user.status = status_once_the_plan_starts

    if modify.hwid_limit is not None:
        db_user.hwid_limit = modify.hwid_limit

    if "next_plan" in modify.model_fields_set:
        if modify.next_plan is not None:
            db_user.next_plan = NextPlan(
                user_id=db_user.id,
                user_template_id=modify.next_plan.user_template_id,
                data_limit=modify.next_plan.data_limit,
                expire=modify.next_plan.expire,
                add_remaining_traffic=modify.next_plan.add_remaining_traffic,
            )
        elif db_user.next_plan is not None:
            await db.delete(db_user.next_plan)

    db_user.edit_at = datetime.now(UTC)

    if remove_usage_reminder or remove_expiration_reminder:
        id = db_user.id
        usage_percentage = db_user.usage_percentage
        days_left = db_user.days_left

    if remove_usage_reminder:
        await delete_user_passed_notification_reminders(db, id, ReminderType.data_usage, usage_percentage)
    if remove_expiration_reminder:
        await delete_user_passed_notification_reminders(db, id, ReminderType.expiration_date, days_left)

    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    return db_user


async def _reset_users_traffic_and_log(
    db: AsyncSession, user_ids: Sequence[int], *, clean_chart_data: bool = False
) -> None:
    """Log and zero the users' traffic, drop their next plans and passed data-usage reminders, and reactivate
    limited users, with the same few statements for any number of users.

    The traffic is logged from the row as the reset writes it, not from the copy loaded before: record_usages keeps
    adding to `used_traffic` meanwhile, and logging a stale value then writing 0 drops that traffic from both the
    new period and the lifetime total. The rows are locked first (PostgreSQL/MySQL); on SQLite the INSERT is the
    first write, so it takes the write lock before it reads them."""
    from app.fork.jobs.usage_limits import start_held_plans

    if not user_ids:
        return
    selected = _explicit_ids(User.id, user_ids)
    locked = await db.execute(
        select(User.id, User.status, User.expire, User.on_hold_expire_duration)
        .where(selected)
        .order_by(User.id)
        .with_for_update()
    )
    never_started_limited = (
        User.status == UserStatus.limited,
        User.expire.is_(None),
        User.on_hold_expire_duration.isnot(None),
    )
    await start_held_plans(
        db,
        [
            (user_id, duration)
            for user_id, status, expire, duration in locked.all()
            if status == UserStatus.limited and expire is None and duration is not None
        ],
        still_matching=never_started_limited,
    )

    reset_at = bindparam("reset_at", datetime.now(UTC), type_=UserUsageResetLogs.reset_at.type)
    await db.execute(
        insert(UserUsageResetLogs.__table__).from_select(
            ["user_id", "used_traffic_at_reset", "reset_at"],
            select(User.id, User.used_traffic, reset_at).where(selected),
        )
    )
    reset_status = case((User.status == UserStatus.limited, UserStatus.active), else_=User.status)
    await db.execute(
        update(User)
        .where(selected)
        .values(used_traffic=0, status=reset_status)
        .execution_options(synchronize_session=False)
    )
    await db.execute(delete(NextPlan).where(_explicit_ids(NextPlan.user_id, user_ids)))
    await db.execute(
        delete(NotificationReminder).where(
            _explicit_ids(NotificationReminder.user_id, user_ids),
            NotificationReminder.type == ReminderType.data_usage,
            NotificationReminder.threshold > 0,
        )
    )
    if clean_chart_data:
        await db.execute(delete(NodeUserUsage).where(_explicit_ids(NodeUserUsage.user_id, user_ids)))


async def clear_user_node_usages(db: AsyncSession, user_id: int, *, before: datetime | None = None) -> None:
    stmt = delete(NodeUserUsage).where(NodeUserUsage.user_id == user_id)
    if before is not None:
        stmt = stmt.where(NodeUserUsage.created_at <= before)
    await db.execute(stmt)


USAGE_EPOCH_BUMP_BATCH_SIZE = 500


async def bump_usage_epoch(db: AsyncSession, user_ids: Sequence[int]) -> None:
    ids = sorted({int(user_id) for user_id in user_ids if user_id is not None})
    for index in range(0, len(ids), USAGE_EPOCH_BUMP_BATCH_SIZE):
        chunk = ids[index : index + USAGE_EPOCH_BUMP_BATCH_SIZE]
        await db.execute(
            update(User)
            .where(User.id.in_(chunk))
            .values(usage_epoch=User.usage_epoch + 1)
            .execution_options(synchronize_session=False)
        )


async def reset_user_data_usage(
    db: AsyncSession, db_user: User, *, clean_chart_data: bool = False, commit: bool = True
) -> User:
    """
    Resets the data usage of a user and logs the reset.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): The user object whose data usage is to be reset.

    Returns:
        User: The updated user object.
    """
    await bump_usage_epoch(db, [db_user.id])
    await _reset_users_traffic_and_log(db, [db_user.id], clean_chart_data=clean_chart_data)

    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    else:
        # The reset ran in SQL: reload what it changed so the caller keeps editing an up-to-date user
        await db.refresh(db_user, attribute_names=["used_traffic", "status", "next_plan"])
    return db_user


async def bulk_reset_user_data_usage(
    db: AsyncSession, users: list[User], *, clean_chart_data: bool = False, commit: bool = True
) -> list[User]:
    """
    Resets the data usage for a list of users and logs the reset.

    The users are reloaded with `populate_existing`: with `commit=False`, pending in-memory changes on them are
    discarded, so flush them first.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): The list of user objects whose data usage is to be reset.

    Returns:
        list[User]: The updated list of user objects.
    """
    await bump_usage_epoch(db, [db_user.id for db_user in users])
    user_ids = [db_user.id for db_user in users]
    await _reset_users_traffic_and_log(db, user_ids, clean_chart_data=clean_chart_data)
    if commit:
        await db.commit()
    # One reload for all users (with the node-sync relations), without materializing their reset history
    return await get_users_by_ids(
        db,
        user_ids,
        load_admin_role=True,
        load_group_inbounds=True,
        load_usage_logs=False,
        load_lifetime_used_traffic=True,
        populate_existing=True,
    )


def build_revoked_proxy_settings(db_user: User) -> dict:
    proxy_settings = ProxyTable()
    proxy_settings.shadowsocks.method = db_user.proxy_settings.get("shadowsocks", {}).get(
        "method", "chacha20-ietf-poly1305"
    )
    proxy_settings.wireguard.peer_ips = db_user.proxy_settings.get("wireguard", {}).get("peer_ips", []) or []
    stored_flow = (db_user.proxy_settings.get("vless") or {}).get("flow")
    proxy_settings.vless.flow = VlessSettings.model_validate({"flow": stored_flow}).flow
    return proxy_settings.dict()


async def reset_user_by_next(db: AsyncSession, db_user: User, *, clean_chart_data: bool = False) -> User:
    """
    Resets the data usage of a user based on next user.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): The user object whose data usage is to be reset.

    Returns:
        User: The updated user object.
    """
    from app.fork.proxy_secrets.locks import acquire_proxy_secrets_lock

    await acquire_proxy_secrets_lock(db)
    await refresh_user_state_for_update(db, db_user)
    if await refresh_next_plan_for_update(db, db_user) is None:
        raise NextPlanUnavailable(db_user.id)

    now = datetime.now(UTC)
    previous_status = db_user.status
    db_user.status = UserStatus.active
    db_user.on_hold_expire_duration = None
    db_user.on_hold_timeout = None
    db_user.edit_at = now
    remaining_traffic = (db_user.data_limit or 0) - db_user.used_traffic
    if db_user.next_plan.user_template_id is None:
        db_user.data_limit = db_user.next_plan.data_limit + (
            0 if not db_user.next_plan.add_remaining_traffic else remaining_traffic
        )
        db_user.expire = now + timedelta(seconds=db_user.next_plan.expire) if db_user.next_plan.expire else None
    else:
        await db_user.next_plan.awaitable_attrs.user_template
        await db_user.next_plan.user_template.awaitable_attrs.groups
        db_user.groups = db_user.next_plan.user_template.groups
        await sync_user_allocations(db, db_user, accessible_tags=await committed_tags_of_groups(db, db_user.groups))
        from app.fork.proxy_secrets.entitled import grant_entitled_secrets_after_plan_change

        await grant_entitled_secrets_after_plan_change(db, db_user)
        db_user.data_limit = db_user.next_plan.user_template.data_limit + (
            0 if not db_user.next_plan.add_remaining_traffic else remaining_traffic
        )
        if db_user.next_plan.user_template.status is UserStatusCreate.on_hold:
            db_user.status = UserStatus.on_hold
            db_user.on_hold_expire_duration = db_user.next_plan.user_template.expire_duration
            db_user.on_hold_timeout = (
                now + timedelta(seconds=db_user.next_plan.user_template.on_hold_timeout)
                if db_user.next_plan.user_template.on_hold_timeout
                else None
            )
            # Only connections after renewal may start this plan.
            db_user.online_at = None
            db_user.expire = None
        else:
            db_user.expire = (
                now + timedelta(seconds=db_user.next_plan.user_template.expire_duration)
                if db_user.next_plan.user_template.expire_duration
                else None
            )

        if db_user.next_plan.user_template.extra_settings:
            proxy_settings = deepcopy(db_user.proxy_settings)
            proxy_settings["shadowsocks"]["method"] = (
                db_user.next_plan.user_template.extra_settings["method"]
                if db_user.next_plan.user_template.extra_settings["method"]
                else "chacha20-ietf-poly1305"
            )
            db_user.proxy_settings = proxy_settings
        db_user.data_limit_reset_strategy = db_user.next_plan.user_template.data_limit_reset_strategy

    if db_user.status != previous_status or db_user.status == UserStatus.on_hold:
        db_user.last_status_change = now
    await bump_usage_epoch(db, [db_user.id])
    await _reset_users_traffic_and_log(db, [db_user.id], clean_chart_data=clean_chart_data)
    await db.commit()

    await refresh_and_load_user(db, db_user)
    return db_user


async def revoke_user_sub(db: AsyncSession, db_user: User, *, proxy_settings: dict | None = None) -> User:
    """
    Revokes the subscription of a user and updates proxies settings.

    Args:
        db (AsyncSession): Database session.
        db_user (User): The user object whose subscription is to be revoked.

    Returns:
        User: The updated user object.
    """
    previous_revoked_at = (
        await db.execute(select(User.sub_revoked_at).where(User.id == db_user.id).with_for_update())
    ).scalar_one_or_none()
    db_user.sub_revoked_at = next_revocation_instant(previous_revoked_at)
    db_user.proxy_settings = proxy_settings if proxy_settings is not None else build_revoked_proxy_settings(db_user)
    await db.commit()
    await refresh_and_load_user(db, db_user)
    return db_user


async def bulk_revoke_user_sub(
    db: AsyncSession, users: list[User], *, proxy_settings_by_user_id: dict[int, dict] | None = None
) -> list[User]:
    """
    Revoke subscriptions for multiple users in a single transaction.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): Users whose subscriptions should be revoked.

    Returns:
        list[User]: The refreshed users.
    """
    previous_revoked_at = dict(
        (
            await db.execute(
                select(User.id, User.sub_revoked_at)
                .where(User.id.in_([user.id for user in users]))
                .order_by(User.id)
                .with_for_update()
            )
        ).all()
    )
    for user in users:
        user.sub_revoked_at = next_revocation_instant(previous_revoked_at.get(user.id))
        user.proxy_settings = (
            proxy_settings_by_user_id.get(user.id)
            if proxy_settings_by_user_id is not None and user.id in proxy_settings_by_user_id
            else build_revoked_proxy_settings(user)
        )

    await db.commit()
    for user in users:
        await refresh_and_load_user(db, user, load_admin_role=True)
    return users


@asynccontextmanager
async def _subscription_update_read_session(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Read committed updates without reusing the caller's pre-flush snapshot."""
    await flush_before_read()
    # MySQL/MariaDB REPEATABLE READ may already have a snapshot from the
    # authorization/user lookup. A separate session sees the flushed rows
    # without committing or rolling back any work owned by the caller.
    async with AsyncSession(bind=db.bind, expire_on_commit=False) as read_db:
        yield read_db


async def user_sub_update(
    db: AsyncSession, user_id: int, user_agent: str, ip: str | None = None, hwid: str | None = None
) -> None:
    """
    Queue a subscription-update row. The request session is unused; writes are
    flushed in the background so the public /sub path stays read-mostly.

    Args:
        db (AsyncSession): Database session (unused; kept for call-site compatibility).
        user_id (int): The user id whose subscription is to be updated.
        user_agent (str): The user agent string.
        ip (str | None): The client IP address.
        hwid (str | None): The hardware ID of the client.
    """
    _ = db
    await queue_user_sub_update(user_id, user_agent, ip=ip, hwid=hwid)


async def get_users_sub_update_list(
    db: AsyncSession, user_id: int, offset: int = 0, limit: int = 10
) -> tuple[Sequence[UserSubscriptionUpdate], int]:
    stmt = (
        select(UserSubscriptionUpdate)
        .where(UserSubscriptionUpdate.user_id == user_id)
        .order_by(desc(UserSubscriptionUpdate.created_at))
    )

    async with _subscription_update_read_session(db) as read_db:
        result = await read_db.execute(select(func.count()).select_from(stmt.subquery()))
        count = result.scalar() or 0

        if offset:
            stmt = stmt.offset(offset)
        if limit:
            stmt = stmt.limit(limit)

        result = (await read_db.execute(stmt)).unique().scalars().all()

    return result, count


def _subscription_update_from_clause(
    user_id: int | None = None,
    admin_id: int | None = None,
    allowed_group_ids: list[int] | None = None,
):
    conditions = []
    if user_id is not None:
        conditions.append(UserSubscriptionUpdate.user_id == user_id)
        from_clause = UserSubscriptionUpdate.__table__
    elif admin_id is not None:
        from_clause = UserSubscriptionUpdate.__table__.join(User, UserSubscriptionUpdate.user_id == User.id)
        conditions.append(User.admin_id == admin_id)
    else:
        # The owner-wide chart does not read any users columns. Keeping this
        # history-only lets the created_at index drive the global time range.
        from_clause = UserSubscriptionUpdate.__table__
    if user_id is None and allowed_group_ids is not None:
        conditions.append(user_in_allowed_groups(UserSubscriptionUpdate.user_id, allowed_group_ids))
    return from_clause, conditions


async def get_users_subscription_agent_counts(
    db: AsyncSession,
    user_id: int | None = None,
    admin_id: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    period: Period | None = None,
    allowed_group_ids: list[int] | None = None,
) -> list[tuple[str, int]]:
    stmt = select(UserSubscriptionUpdate.user_agent, func.count().label("count"))
    from_clause, conditions = _subscription_update_from_clause(
        user_id=user_id, admin_id=admin_id, allowed_group_ids=allowed_group_ids
    )

    if start is not None:
        start_utc = to_utc_for_filter(start)
        conditions.append(UserSubscriptionUpdate.created_at >= start_utc)
    if end is not None:
        conditions.append(UserSubscriptionUpdate.created_at < to_utc_for_filter(end))

    stmt = stmt.select_from(from_clause)
    if conditions:
        stmt = stmt.where(and_(*conditions))
    stmt = stmt.group_by(UserSubscriptionUpdate.user_agent)

    async with _subscription_update_read_session(db) as read_db:
        result = await execute_with_statement_timeout(read_db, stmt)
    return [(agent, count) for agent, count in result.all()]


async def get_users_subscription_agent_stats(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    user_id: int | None = None,
    admin_id: int | None = None,
    allowed_group_ids: list[int] | None = None,
) -> list[dict]:
    """Retrieve subscription update counts grouped by agent and period."""
    trunc_expr = _build_trunc_expression(db, period, UserSubscriptionUpdate.created_at, start)
    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    from_clause, conditions = _subscription_update_from_clause(
        user_id=user_id, admin_id=admin_id, allowed_group_ids=allowed_group_ids
    )
    conditions.extend(
        [
            UserSubscriptionUpdate.created_at >= start_utc,
            UserSubscriptionUpdate.created_at < end_utc,
        ]
    )

    stmt = (
        select(
            trunc_expr.label("period_start"),
            UserSubscriptionUpdate.user_agent.label("agent"),
            func.count().label("count"),
        )
        .select_from(from_clause)
        .where(and_(*conditions))
        .group_by(trunc_expr, UserSubscriptionUpdate.user_agent)
        .order_by(trunc_expr)
    )

    async with _subscription_update_read_session(db) as read_db:
        result = await execute_with_statement_timeout(read_db, stmt)
    dialect = db.bind.dialect.name
    rows = []
    for row in result.mappings():
        row_dict = dict(row)
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)
        rows.append(row_dict)
    return rows


AUTODELETE_BATCH_SIZE = 100
AUTODELETE_MAX_USERS_PER_RUN = 1000
AUTODELETE_MAX_RETRIES = 3


def _wireguard_settings(proxy_settings: dict | None):
    return (proxy_settings or {}).get("wireguard")


async def autodelete_expired_users(
    db: AsyncSession,
    include_limited_users: bool = False,
    default_autodelete_days: int | None = None,
    *,
    batch_size: int = AUTODELETE_BATCH_SIZE,
    max_users: int = AUTODELETE_MAX_USERS_PER_RUN,
    on_chunk_deleted: UsersDeletedCallback | None = None,
) -> list[UserNotificationResponse]:
    """
    Deletes expired (optionally also limited) users whose auto-delete time has passed.

    Args:
        db (AsyncSession): Database session
        include_limited_users (bool, optional): Whether to delete limited users as well.
            Defaults to False.
        default_autodelete_days (int | None): Fallback retention for users without
            an individual policy. ``None`` or a negative value keeps them.
        batch_size (int): Maximum users deleted in each transaction.
        max_users (int): Maximum users deleted during this invocation.

    Returns:
        list[UserNotificationResponse]: List of deleted users.
    """
    target_status = [UserStatus.expired] if not include_limited_users else [UserStatus.expired, UserStatus.limited]

    fallback_days = -1 if default_autodelete_days is None else default_autodelete_days
    if batch_size <= 0 or max_users <= 0:
        raise ValueError("batch_size and max_users must be positive")
    auto_delete = func.coalesce(User.auto_delete_in_days, literal(fallback_days))

    eligibility_conditions = (
        auto_delete >= 0,  # Negative values prevent auto-deletion
        User.status.in_(target_status),
        User.last_status_change.isnot(None),
        # Compare with the app's UTC time: NOW() on MySQL is the session time zone. The bind is time zone aware
        # so PostgreSQL does not read it in the session time zone either.
        ElapsedSeconds(literal(datetime.now(UTC), DateTime(timezone=True)), User.last_status_change)
        # 36,500 days in seconds does not fit a 32-bit integer
        >= cast(auto_delete, BigInteger) * 86_400,
    )
    candidate_query = select(User.id, User.proxy_settings).where(*eligibility_conditions).order_by(User.id)

    result: list[UserNotificationResponse] = []
    retries = 0
    while len(result) < max_users:
        current_batch_size = min(batch_size, max_users - len(result))
        candidates = (await db.execute(candidate_query.limit(current_batch_size))).all()
        if not candidates:
            break
        candidate_ids = [candidate.id for candidate in candidates]
        prelocked = {candidate.id: _wireguard_settings(candidate.proxy_settings) for candidate in candidates}
        # remove_users releases WireGuard peer IPs, which locks subnet rows: take them before the user rows
        pools = await lock_for_allocation_release(db)

        # Revalidate after candidate selection, then hold row locks until remove_users commits.
        # This prevents a concurrent status or retention-policy update from racing the delete.
        locked_query = (
            select(User)
            .where(User.id.in_(candidate_ids), *eligibility_conditions)
            .options(joinedload(User.admin))
            .order_by(User.id)
            .with_for_update(of=User, skip_locked=True)
        )
        expired_users = (await db.scalars(locked_query)).unique().all()
        if not expired_users:
            break
        if any(_wireguard_settings(user.proxy_settings) != prelocked[user.id] for user in expired_users):
            # A peer IP moved after the candidates were read, so its subnet row is not locked yet: start the batch over
            await db.rollback()
            retries += 1
            if retries > AUTODELETE_MAX_RETRIES:
                break
            continue

        responses: dict[int, UserNotificationResponse] = {}
        for user in expired_users:
            await load_user_attrs(user)
            responses[user.id] = UserNotificationResponse.model_validate(user)

        try:
            removed = await _delete_locked_users(db, list(responses), *eligibility_conditions, pools=pools)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        if removed and on_chunk_deleted is not None:
            await on_chunk_deleted(removed)
        result.extend(responses[row.id] for row in removed)

        if len(candidate_ids) < current_batch_size:
            break

    return result


async def get_all_users_usages(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    node_id: int | None = None,
    group_by_node: bool = False,
    core_id: int | None = None,
    group_by_admin: bool = False,
    allowed_group_ids: list[int] | None = None,
) -> UserUsageStatsList:
    """
    Retrieves aggregated usage data for all users of an admin within a specified time range,
    grouped by the specified time period.
    Groups data by periods in the timezone of the start/end parameters.

    Args:
        db (AsyncSession): Database session for querying.
        admins (Sequence[str] | None): Admin usernames to filter users by. If None/empty, include all admins.
        start (datetime): Start of the period (with timezone).
        end (datetime): End of the period (with timezone).
        period (Period): Time period to group by ('minute', 'hour', 'day', 'month').
        node_id (Optional[int]): Filter results by specific node ID if provided
        group_by_node (bool): Whether to group results by node.
        core_id (Optional[int]): Filter results by the nodes of a specific core config if provided
        group_by_admin (bool): Whether to group results by the users' admin (0 for users without admin).

    Returns:
        UserUsageStatsList: Aggregated usage data for each period.
    """
    admins_filter = admins or None

    # Build the appropriate truncation expression
    trunc_expr = _build_trunc_expression(db, period, NodeUserUsage.created_at, start)

    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeUserUsage.created_at >= start_utc,
        NodeUserUsage.created_at < end_utc,
    ]
    if admins_filter:
        conditions.append(Admin.username.in_(admins_filter))
    if allowed_group_ids is not None:
        conditions.append(user_in_allowed_groups(NodeUserUsage.user_id, allowed_group_ids))

    if core_id is not None:
        conditions.append(NodeUserUsage.node_id.in_(select(Node.id).where(Node.core_config_id == core_id)))

    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)
    else:
        node_id = -1

    dialect = db.bind.dialect.name
    from_clause = NodeUserUsage.__table__
    if _usage_history_needs_users_join(dialect, admins_filter, group_by_admin):
        from_clause = from_clause.join(User, User.id == NodeUserUsage.user_id)
    if admins_filter:
        from_clause = from_clause.join(Admin, Admin.id == User.admin_id)

    if group_by_node:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(NodeUserUsage.node_id, 0).label("node_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr, NodeUserUsage.node_id)
            .order_by(trunc_expr)
        )
    elif group_by_admin:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(User.admin_id, 0).label("admin_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr, User.admin_id)
            .order_by(trunc_expr)
        )
    else:
        stmt = (
            select(trunc_expr.label("period_start"), func.sum(NodeUserUsage.used_traffic).label("total_traffic"))
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr)
            .order_by(trunc_expr)
        )

    result = await execute_with_statement_timeout(db, stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        node_id_val = row_dict.pop("node_id", node_id)
        # Stats are keyed by admin id instead of node id when grouped by admin
        stats_key = row_dict.pop("admin_id", node_id_val)

        # Attach timezone info to period_start
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)

        if stats_key not in stats:
            stats[stats_key] = []
        stats[stats_key].append(UserUsageStat(**row_dict))

    return UserUsageStatsList(period=period, start=start, end=end, stats=stats)


def _usage_history_needs_users_join(dialect: str, admins_filter: Sequence[str] | None, group_by_admin: bool) -> bool:
    # PostgreSQL, MySQL and MariaDB delete a user's history rows through ON DELETE CASCADE, so joining every row to
    # users only matters for admin scoping. SQLite does not enforce foreign keys and keeps orphan rows to filter out.
    return bool(admins_filter) or group_by_admin or dialect == "sqlite"


async def get_user_count_metric_stats(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    metric: UserCountMetric = UserCountMetric.online,
    node_id: int | None = None,
    group_by_node: bool = False,
    allowed_group_ids: list[int] | None = None,
) -> UserCountMetricStatsList:
    """Retrieves one distinct user count metric from node_user_usages."""
    validate_user_count_metric_scope(metric, node_id=node_id, group_by_node=group_by_node)

    query_parts = _build_user_count_query_parts(db, admins, start, end, period, metric, node_id)
    if allowed_group_ids is not None:
        query_parts["conditions"].append(user_in_allowed_groups(NodeUserUsage.user_id, allowed_group_ids))
    count_expr = _build_user_count_metric_expression(metric).label("count")
    use_distinct_pairs = _user_count_buckets_from_distinct_pairs(query_parts["dialect"])

    if use_distinct_pairs:
        # One pass over the history rows: the bucket counts and the period total both come from the pairs
        stmt = _build_user_count_buckets_from_distinct_pairs(query_parts, metric, group_by_node)
    elif group_by_node:
        stmt = (
            select(
                query_parts["trunc_expr"].label("period_start"),
                func.coalesce(NodeUserUsage.node_id, 0).label("node_id"),
                count_expr,
            )
            .select_from(query_parts["from_clause"])
            .where(and_(*query_parts["conditions"]))
            .group_by(query_parts["trunc_expr"], NodeUserUsage.node_id)
            .order_by(query_parts["trunc_expr"], NodeUserUsage.node_id)
        )
    else:
        stmt = (
            select(query_parts["trunc_expr"].label("period_start"), count_expr)
            .select_from(query_parts["from_clause"])
            .where(and_(*query_parts["conditions"]))
            .group_by(query_parts["trunc_expr"])
            .order_by(query_parts["trunc_expr"])
        )

    count_during_period = 0
    if not use_distinct_pairs:
        total_stmt = select(count_expr).select_from(query_parts["from_clause"]).where(and_(*query_parts["conditions"]))
        count_during_period = (await execute_with_statement_timeout(db, total_stmt)).scalar_one() or 0
    result = await execute_with_statement_timeout(db, stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        if use_distinct_pairs:
            count_during_period = row_dict.pop("count_during_period") or 0
        node_id_val = row_dict.pop("node_id", query_parts["stats_key"])

        attach_timezone_to_period_start(row_dict, start.tzinfo, query_parts["dialect"])

        if node_id_val not in stats:
            stats[node_id_val] = []
        stats[node_id_val].append(UserCountMetricStat(**row_dict))

    return UserCountMetricStatsList(
        metric=metric,
        period=period,
        start=start,
        end=end,
        count_during_period=count_during_period,
        stats=stats,
    )


def _build_user_count_query_parts(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period,
    metric: UserCountMetric,
    node_id: int | None,
) -> dict:
    admins_filter = admins or None
    trunc_expr = _build_trunc_expression(db, period, NodeUserUsage.created_at, start)
    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeUserUsage.created_at >= start_utc,
        NodeUserUsage.created_at < end_utc,
    ]

    if admins_filter:
        conditions.append(Admin.username.in_(admins_filter))

    stats_key = node_id
    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)
    else:
        stats_key = -1

    # Online counts only read node_user_usages. Avoid joining every history row
    # to users unless a status metric or an admin scope actually needs it.
    from_clause = NodeUserUsage.__table__
    if metric != UserCountMetric.online or admins_filter:
        from_clause = from_clause.join(User, User.id == NodeUserUsage.user_id)
    if admins_filter:
        from_clause = from_clause.join(Admin, Admin.id == User.admin_id)

    return {
        "conditions": conditions,
        "dialect": db.bind.dialect.name,
        "from_clause": from_clause,
        "stats_key": stats_key,
        "trunc_expr": trunc_expr,
    }


def _build_user_count_metric_expression(metric: UserCountMetric):
    return func.count(func.distinct(_user_count_metric_user_id(metric)))


def _user_count_metric_user_id(metric: UserCountMetric):
    """The user id a history row counts for in this metric, NULL when the row does not count."""
    if metric == UserCountMetric.online:
        return NodeUserUsage.user_id
    if metric == UserCountMetric.expired:
        return case((User.status == UserStatus.expired, NodeUserUsage.user_id), else_=None)
    if metric == UserCountMetric.limited:
        return case((User.status == UserStatus.limited, NodeUserUsage.user_id), else_=None)
    raise ValueError(f"Unsupported user count metric: {metric}")


def _user_count_buckets_from_distinct_pairs(dialect: str) -> bool:
    # PostgreSQL cannot hash count(DISTINCT ...), so a per-bucket count sorts every history row in range.
    # MySQL and MariaDB are faster with plain count(DISTINCT ...).
    return dialect == "postgresql"


def _build_user_count_buckets_from_distinct_pairs(query_parts: dict, metric: UserCountMetric, group_by_node: bool):
    """Per-bucket distinct user counts as a count over DISTINCT (bucket, [node,] user) rows.

    Same result as count(DISTINCT ...) per bucket: a NULL user id (a row the metric does not count) is kept as
    one pair, so its bucket still appears, and count() skips it.

    Each row also carries count_during_period, the distinct users over the whole range. It is counted from the
    pairs (at most buckets x users rows) instead of a second scan that sorts every history row in range.
    PostgreSQL materializes the CTE because it is read twice, so the history rows are scanned once.
    """
    pair_columns = [query_parts["trunc_expr"].label("period_start")]
    if group_by_node:
        pair_columns.append(NodeUserUsage.node_id.label("node_id"))
    pairs = (
        select(*pair_columns, _user_count_metric_user_id(metric).label("user_id"))
        .select_from(query_parts["from_clause"])
        .where(and_(*query_parts["conditions"]))
        .distinct()
        .cte("user_count_pairs")
    )
    count_during_period = select(func.count(func.distinct(pairs.c.user_id))).scalar_subquery()

    group_columns = [pairs.c.period_start]
    output_columns = [pairs.c.period_start]
    if group_by_node:
        group_columns.append(pairs.c.node_id)
        output_columns.append(func.coalesce(pairs.c.node_id, 0).label("node_id"))
    return (
        select(
            *output_columns,
            func.count(pairs.c.user_id).label("count"),
            count_during_period.label("count_during_period"),
        )
        .group_by(*group_columns)
        .order_by(*group_columns)
    )


async def update_users_status(db: AsyncSession, users: list[User], status: UserStatus) -> list[User]:
    """
    Updates a users status and records the time of change.

    Args:
        db (AsyncSession): Database session.
        users list[User]: The users list to update.
        status (UserStatus): The new status.

    Returns:
        list[User]: The updated user objects.
    """
    if not users:
        return []

    user_ids = [user.id for user in users]
    changed_at = datetime.now(UTC)
    reseted_usage = _snapshot_reseted_usage(users)
    stmt = (
        update(User)
        .where(User.id.in_(user_ids))
        .values(status=status, last_status_change=changed_at)
        .execution_options(synchronize_session=False)
    )
    await db.execute(stmt)
    await db.commit()

    # These users were eager-loaded by the scheduled status queries. Keep their
    # relationships intact instead of refreshing every user after the bulk update.
    for user in users:
        set_committed_value(user, "status", status)
        set_committed_value(user, "last_status_change", changed_at)
    _restore_reseted_usage(users, reseted_usage)
    return users


async def set_owner(db: AsyncSession, db_user: User, admin: Admin) -> User:
    """
    Sets the owner (admin) of a user.

    Args:
        db (AsyncSession): Database session.
        db_user (User): The user object whose owner is to be set.
        admin (Admin): The admin to set as owner.

    Returns:
        User: The updated user object.
    """
    locked = await lock_owner_rows(db, [db_user])
    await lock_destination_admin(db, admin.id, locked)
    old_admin_id, used_traffic = locked.get(db_user.id, (db_user.admin_id, int(db_user.used_traffic or 0)))
    db_user.admin = admin

    # Update admin traffic counters
    if old_admin_id is not None and old_admin_id != admin.id:
        await shift_admin_traffic(db, {old_admin_id: -used_traffic, admin.id: used_traffic})

    await db.commit()
    await refresh_and_load_user(db, db_user)
    return db_user


async def bulk_set_owner(db: AsyncSession, users: list[User], admin: Admin) -> list[User]:
    """
    Set the same owner for multiple users in a single transaction.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): Users to update.
        admin (Admin): Admin that should become the owner.

    Returns:
        list[User]: The refreshed users.
    """
    # Group users by old admin to update traffic counters
    locked = await lock_owner_rows(db, users)
    await lock_destination_admin(db, admin.id, locked)
    admin_traffic_changes: dict[int, int] = {}

    for user in users:
        old_admin_id, used_traffic = locked.get(user.id, (user.admin_id, int(user.used_traffic or 0)))
        if old_admin_id is not None and old_admin_id == admin.id:
            continue
        # Only traffic that moves from another admin counts, like set_owner.
        if old_admin_id is not None:
            admin_traffic_changes[old_admin_id] = admin_traffic_changes.get(old_admin_id, 0) - used_traffic
            admin_traffic_changes[admin.id] = admin_traffic_changes.get(admin.id, 0) + used_traffic
        user.admin = admin

    # Update old admins' traffic
    # Update new admin's traffic
    await shift_admin_traffic(db, admin_traffic_changes)

    await db.commit()
    for user in users:
        await refresh_and_load_user(db, user)
    return users


async def start_users_expire(db: AsyncSession, users: list[User]) -> list[User]:
    """
    Starts the expiration timer for a user.

    Args:
        db (AsyncSession): Database session.
        users list[User]: The users list whose expiration timer is to be started.

    Returns:
        list[User]: The updated users list.
    """
    if not users:
        return []

    now = datetime.now(UTC)
    params = []
    # Core UPDATE expires mapped state, including query_expression. Keep the
    # already-loaded lifetime aggregate so later pydantic validation stays async-safe.
    reseted_usage = _snapshot_reseted_usage(users)
    for user in users:
        duration = _safe_on_hold_expire_duration(user.on_hold_expire_duration)
        expire_time = now + timedelta(seconds=duration) if duration is not None else None
        user.expire = expire_time
        user.on_hold_expire_duration = None
        user.on_hold_timeout = None
        user.status = UserStatus.active
        params.append({"u_id": user.id, "u_expire": expire_time})

    await db.execute(
        update(User.__table__)
        .where(User.__table__.c.id == bindparam("u_id"))
        .values(
            expire=bindparam("u_expire"),
            on_hold_expire_duration=None,
            on_hold_timeout=None,
            status=UserStatus.active,
        )
        .execution_options(synchronize_session=False),
        params,
    )
    await db.commit()
    _restore_reseted_usage(users, reseted_usage)
    return users


async def create_notification_reminder(
    db: AsyncSession, reminder_type: ReminderType, expires_at: datetime, user_id: int, threshold: int | None = None
) -> NotificationReminder:
    """
    Creates a new notification reminder.

    Args:
        db (AsyncSession): The database session.
        reminder_type (ReminderType): The type of reminder.
        expires_at (datetime): The expiration time of the reminder.
        user_id (int): The ID of the user associated with the reminder.
        threshold (Optional[int]): The threshold value to check for (e.g., days left or usage percent).

    Returns:
        NotificationReminder: The newly created NotificationReminder object.
    """
    reminder = NotificationReminder(type=reminder_type, expires_at=expires_at, user_id=user_id)
    if threshold is not None:
        reminder.threshold = threshold
    db.add(reminder)
    await db.commit()
    return reminder


async def bulk_create_notification_reminders(db: AsyncSession, reminder_data: list[dict]) -> None:
    """
    Bulk creates notification reminders.

    Args:
        db (AsyncSession): The database session.
        reminder_data (List[dict]): List of reminder data dicts with keys: user_id, type, threshold, expires_at
    """
    if not reminder_data:
        return

    reminders = []
    for data in reminder_data:
        reminder = NotificationReminder(
            type=data["type"], expires_at=data["expires_at"], user_id=data["user_id"], threshold=data.get("threshold")
        )
        reminders.append(reminder)

    db.add_all(reminders)
    await db.commit()


async def delete_user_passed_notification_reminders(
    db: AsyncSession, user_id: int, type: ReminderType, threshold: int
) -> None:
    """
    Deletes user reminders passed.

    Args:
        db (AsyncSession): The database session.
        user_id (int): The ID of the user.
        reminder_type (ReminderType): The type of reminder to delete.
        threshold (int): The threshold to delete (e.g., days left or usage percent).
    """
    conditions = [NotificationReminder.user_id == user_id, NotificationReminder.type == type]

    if type == ReminderType.data_usage:
        conditions.append(NotificationReminder.threshold > threshold)
    if type == ReminderType.expiration_date:
        conditions.append(NotificationReminder.threshold < threshold)

    stmt = delete(NotificationReminder).where(and_(*conditions))
    await db.execute(stmt)
