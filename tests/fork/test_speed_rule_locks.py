import pytest
from fastapi import status

from app.fork.crud import speed as speed_crud
from app.fork.operation import speed_push
from app.fork.routers import speed as speed_router
from tests.fork.speed_helpers import assign
from tests.fork.speed_rule_helpers import RuleWorld


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda plans: None)


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


@pytest.mark.parametrize("cleared", [False, True], ids=["assign", "clear"])
def test_a_personal_level_change_takes_the_commit_counter_before_the_user_row(
    access_token, world, monkeypatch, cleared
):
    level = world.level()
    user = world.user()
    if cleared:
        assert assign(access_token, user["username"], level["id"]).status_code == status.HTTP_200_OK
    order: list[str] = []
    real_counter = speed_crud.lock_commit_counter
    real_user_rows = speed_router.lock_user_rows

    async def counter(db):
        order.append("counter")
        return await real_counter(db)

    async def user_rows(db, user_ids, **kwargs):
        order.append("user")
        return await real_user_rows(db, user_ids, **kwargs)

    monkeypatch.setattr(speed_crud, "lock_commit_counter", counter)
    monkeypatch.setattr(speed_router, "lock_user_rows", user_rows)

    changed = assign(access_token, user["username"], None if cleared else level["id"])

    assert changed.status_code == status.HTTP_200_OK, changed.text
    assert "user" in order and "counter" in order
    assert order.index("counter") < order.index("user"), order
