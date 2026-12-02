from collections.abc import Iterable
from dataclasses import dataclass

STRICTER = "stricter"
SHARED = "shared"
EVERY_OTHER_INBOUND = None


@dataclass(frozen=True)
class RuleCap:
    rule_id: int
    down_mbps: int
    up_mbps: int | None
    inbound_tags: tuple[str, ...] | None


@dataclass(frozen=True)
class MergedCap:
    down_mbps: int
    up_mbps: int | None
    inbound_tags: tuple[str, ...]
    rule_ids: tuple[int, ...]

    @property
    def everywhere(self) -> bool:
        return not self.inbound_tags


def _lowest_upload(rules: Iterable[RuleCap]) -> int | None:
    defined = [rule.up_mbps for rule in rules if rule.up_mbps is not None]
    return min(defined) if defined else None


def merge(rules: Iterable[RuleCap]) -> MergedCap | None:
    listed = sorted(rules, key=lambda rule: rule.rule_id)
    if not listed:
        return None
    if any(rule.inbound_tags is None for rule in listed):
        tags: tuple[str, ...] = ()
    else:
        tags = tuple(sorted({tag for rule in listed for tag in rule.inbound_tags}))
    return MergedCap(
        down_mbps=min(rule.down_mbps for rule in listed),
        up_mbps=_lowest_upload(listed),
        inbound_tags=tags,
        rule_ids=tuple(rule.rule_id for rule in listed),
    )


def _covering(rules: list[RuleCap], tag: str | None) -> list[RuleCap]:
    if tag is EVERY_OTHER_INBOUND:
        return [rule for rule in rules if rule.inbound_tags is None]
    return [rule for rule in rules if rule.inbound_tags is None or tag in rule.inbound_tags]


def _tighter_upload(merged: int | None, own: int | None) -> bool:
    if merged is None:
        return False
    return own is None or merged < own


def warnings(rules: Iterable[RuleCap], merged: MergedCap | None) -> tuple[str, ...]:
    listed = list(rules)
    if merged is None or not listed:
        return ()
    found = []
    named = sorted({tag for rule in listed if rule.inbound_tags is not None for tag in rule.inbound_tags})
    targets: list[str | None] = list(named)
    if any(rule.inbound_tags is None for rule in listed):
        targets.append(EVERY_OTHER_INBOUND)
    for tag in targets:
        own = _covering(listed, tag)
        if not own:
            continue
        own_down = min(rule.down_mbps for rule in own)
        if merged.down_mbps < own_down or _tighter_upload(merged.up_mbps, _lowest_upload(own)):
            found.append(STRICTER)
            break
    tag_sets = {None if rule.inbound_tags is None else frozenset(rule.inbound_tags) for rule in listed}
    if len(listed) >= 2 and len(tag_sets) >= 2:
        found.append(SHARED)
    return tuple(found)
