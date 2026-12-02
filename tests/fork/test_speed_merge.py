import pytest

from app.fork.speed_merge import SHARED, STRICTER, MergedCap, RuleCap, merge, warnings


def _rule(rule_id: int, down: int, up: int | None = None, tags: tuple[str, ...] | None = None) -> RuleCap:
    return RuleCap(rule_id, down, up, tags)


def test_no_active_rule_gives_no_cap():
    assert merge([]) is None
    assert warnings([], None) == ()


def test_one_rule_is_its_own_cap_without_warnings():
    rule = _rule(7, 50, None, ("vmess-xhttp-canada",))
    merged = merge([rule])
    assert merged == MergedCap(50, None, ("vmess-xhttp-canada",), (7,))
    assert warnings([rule], merged) == ()


def test_the_lowest_download_wins():
    merged = merge([_rule(1, 50, tags=("x",)), _rule(2, 20, tags=("x",)), _rule(3, 100, tags=("x",))])
    assert merged.down_mbps == 20
    assert merged.rule_ids == (1, 2, 3)


def test_the_lowest_defined_upload_wins_and_an_undefined_upload_never_lifts_it():
    merged = merge([_rule(1, 50, 10, ("x",)), _rule(2, 20, None, ("x",)), _rule(3, 30, 15, ("x",))])
    assert merged.up_mbps == 10
    assert merge([_rule(1, 50, None, ("x",)), _rule(2, 20, None, ("x",))]).up_mbps is None
    assert merge([_rule(1, 50, None, ("x",))]).up_mbps is None


def test_the_tags_are_the_union_and_every_inbound_absorbs_them():
    assert merge([_rule(1, 50, tags=("b", "a")), _rule(2, 20, tags=("c", "a"))]).inbound_tags == ("a", "b", "c")
    everywhere = merge([_rule(1, 50, tags=("a",)), _rule(2, 20, tags=None)])
    assert everywhere.inbound_tags == ()
    assert everywhere.everywhere is True


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ([_rule(1, 50, tags=("x",)), _rule(2, 20, tags=("x",))], ()),
        ([_rule(1, 50, tags=("x",)), _rule(2, 20, tags=("y",))], (STRICTER, SHARED)),
        ([_rule(1, 20, tags=("x",)), _rule(2, 20, tags=("y",))], (SHARED,)),
        ([_rule(1, 50, tags=None), _rule(2, 20, tags=("x",))], (STRICTER, SHARED)),
        ([_rule(1, 20, tags=None), _rule(2, 50, tags=("x",))], (SHARED,)),
        ([_rule(1, 20, tags=None), _rule(2, 20, tags=None)], ()),
        ([_rule(1, 50, None, ("x",)), _rule(2, 50, 10, ("y",))], (STRICTER, SHARED)),
        ([_rule(1, 50, 10, ("x",)), _rule(2, 50, 10, ("x", "y"))], (SHARED,)),
        ([_rule(1, 50, 10, ("x",)), _rule(2, 50, None, ("x",))], ()),
    ],
    ids=[
        "same config lower wins",
        "different configs get the lower cap",
        "equal caps share one budget",
        "every inbound tightened by a named config",
        "named config already covered by the lower everywhere rule",
        "two everywhere rules",
        "upload cap reaches a config without one",
        "overlapping tags share",
        "same config upload already its own",
    ],
)
def test_warnings_follow_the_contract_cases(rules, expected):
    assert warnings(rules, merge(rules)) == expected


def test_a_highest_wins_merge_would_leave_a_config_less_capped_than_its_own_rule():
    rules = [_rule(1, 50, 10, ("x",)), _rule(2, 20, None, ("x",))]
    merged = merge(rules)
    for rule in rules:
        assert merged.down_mbps <= rule.down_mbps
        if rule.up_mbps is not None:
            assert merged.up_mbps is not None and merged.up_mbps <= rule.up_mbps
