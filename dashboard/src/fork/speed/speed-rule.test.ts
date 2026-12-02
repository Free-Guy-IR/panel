import { describe, expect, it } from 'bun:test'
import type { AdminDetails } from '@/service/api'
import {
  DAY_ORDER,
  DEFAULT_SCHEDULE,
  DEFAULT_ZONE,
  EMPTY_RULE_DRAFT,
  MAX_RULE_GROUPS,
  MAX_SPEED_RULES,
  canConfirmAbsorb,
  describeRuleError,
  endsNextDay,
  everyDay,
  formatHhmm,
  isSwitching,
  localWallClock,
  parseHhmm,
  ruleBadge,
  ruleDraftFrom,
  ruleErrorField,
  rulePayload,
  rulePermissions,
  rulesNeedFastPolling,
  scheduleDraftFrom,
  scheduleError,
  schedulePayload,
  sortDays,
  speedSource,
  toggleDay,
  toggleGroup,
  toggledRulePayload,
  validateRuleDraft,
  wallClock,
  withHour,
  withMinute,
  zoneOptions,
  type RuleDraft,
  type ScheduleDraft,
} from './speed-rule'
import { CONTRACT_PAYLOAD, makeRule } from './speed-rule-test-kit'
import { EVERYWHERE, scopePayload, type ScopeDraft } from './speed-scope'

const selected = (nodeIds: number[], inboundTags: string[]): ScopeDraft => ({ mode: 'selected', nodeIds, inboundTags, nodesRequired: false, tagsRequired: false })

const windowed = (overrides: Partial<ScheduleDraft> = {}): ScheduleDraft => ({ mode: 'window', start: '08:00', end: '01:00', days: [...DAY_ORDER], timezone: 'Asia/Tehran', ...overrides })

const namahDraft: RuleDraft = {
  name: 'namah day',
  levelId: 4,
  groupIds: [3],
  scope: selected([27], ['vmess-xhttp-canada']),
  schedule: windowed(),
  enabled: true,
}

const others = [
  { id: 1, name: 'Arzan night' },
  { id: 2, name: 'namah weekend' },
]

describe('days and times', () => {
  it('orders the week from Saturday, as the API and the Persian week do', () => {
    expect([...DAY_ORDER]).toEqual(['sat', 'sun', 'mon', 'tue', 'wed', 'thu', 'fri'])
  })

  it('keeps only known days, once each, in Saturday order', () => {
    expect(sortDays(['fri', 'sat', 'mon', 'bogus', 'mon'])).toEqual(['sat', 'mon', 'fri'])
    expect(sortDays(null)).toEqual([])
  })

  it('reads HH:MM in 24-hour form exactly as the server does', () => {
    expect(parseHhmm('00:00')).toBe(0)
    expect(parseHhmm('08:30')).toBe(510)
    expect(parseHhmm('23:59')).toBe(1439)
    for (const bad of ['24:00', '8:00', '12:60', '08:00 ', '', 'ab:cd', '08:3']) {
      expect(parseHhmm(bad)).toBeNull()
    }
  })

  it('writes minutes back as HH:MM', () => {
    expect(formatHhmm(0)).toBe('00:00')
    expect(formatHhmm(510)).toBe('08:30')
    expect(formatHhmm(1439)).toBe('23:59')
  })

  it('sets the hour and the minute of a time separately', () => {
    expect(withHour('08:30', '23')).toBe('23:30')
    expect(withMinute('08:30', '05')).toBe('08:05')
  })

  it('turns a day on and off and keeps the Saturday order', () => {
    const monday = windowed({ days: ['mon'] })
    expect(toggleDay(monday, 'sat').days).toEqual(['sat', 'mon'])
    expect(toggleDay(toggleDay(monday, 'sat'), 'mon').days).toEqual(['sat'])
    expect(everyDay(windowed({ days: [] })).days).toEqual([...DAY_ORDER])
  })
})

describe('schedule', () => {
  it('starts as always in Asia/Tehran and sends only the mode and the zone', () => {
    expect(DEFAULT_ZONE).toBe('Asia/Tehran')
    expect(DEFAULT_SCHEDULE.mode).toBe('always')
    expect(DEFAULT_SCHEDULE.timezone).toBe('Asia/Tehran')
    const payload = schedulePayload(DEFAULT_SCHEDULE)
    expect(payload).toEqual({ mode: 'always', timezone: 'Asia/Tehran' })
    expect(Object.keys(payload).sort()).toEqual(['mode', 'timezone'])
  })

  it('sends a window with its days in Saturday order', () => {
    expect(schedulePayload(windowed({ days: ['fri', 'sat'] }))).toEqual({ mode: 'window', start: '08:00', end: '01:00', days: ['sat', 'fri'], timezone: 'Asia/Tehran' })
  })

  it('refuses a window that starts and ends at the same minute', () => {
    expect(scheduleError(windowed({ start: '08:00', end: '08:00' }))).toBe('schedule_same_start_end')
  })

  it('refuses a window with no day, a time that is not HH:MM and an empty zone', () => {
    expect(scheduleError(windowed({ days: [] }))).toBe('schedule_no_days')
    expect(scheduleError(windowed({ start: '8:00' }))).toBe('schedule_bad_time')
    expect(scheduleError(windowed({ timezone: ' ' }))).toBe('schedule_no_zone')
    expect(scheduleError(windowed())).toBeNull()
  })

  it('checks nothing about the window while the rule is always on', () => {
    expect(scheduleError({ ...DEFAULT_SCHEDULE, start: '08:00', end: '08:00', days: [] })).toBeNull()
  })

  it('says a window ends the next day only when the end comes before the start', () => {
    expect(endsNextDay(windowed({ start: '08:00', end: '01:00' }))).toBe(true)
    expect(endsNextDay(windowed({ start: '08:00', end: '20:00' }))).toBe(false)
    expect(endsNextDay({ ...DEFAULT_SCHEDULE, start: '08:00', end: '01:00' })).toBe(false)
  })

  it('reads a stored schedule back and keeps any zone the API returns', () => {
    expect(scheduleDraftFrom({ mode: 'window', start: '22:00', end: '06:00', days: ['thu', 'sat'], timezone: 'Europe/Berlin' })).toEqual({
      mode: 'window',
      start: '22:00',
      end: '06:00',
      days: ['sat', 'thu'],
      timezone: 'Europe/Berlin',
    })
    expect(scheduleDraftFrom({ mode: 'always', timezone: 'UTC' })).toEqual({ ...DEFAULT_SCHEDULE, timezone: 'UTC' })
    expect(scheduleDraftFrom(null)).toEqual(DEFAULT_SCHEDULE)
  })
})

describe('rule payload', () => {
  it('builds the contract example body', () => {
    expect(rulePayload(namahDraft)).toEqual(CONTRACT_PAYLOAD)
  })

  it('puts the scope through the 003 scope payload', () => {
    expect(rulePayload(namahDraft).scope).toEqual(scopePayload(namahDraft.scope) ?? null)
    expect(rulePayload({ ...namahDraft, scope: selected([27], []) }).scope).toEqual({ node_ids: [27] })
  })

  it('sends a null scope for every server and every config', () => {
    expect(rulePayload({ ...namahDraft, scope: EVERYWHERE }).scope).toBeNull()
  })

  it('trims the name and sends each group once, sorted', () => {
    const payload = rulePayload({ ...namahDraft, name: '  namah day ', groupIds: [5, 3, 5] })
    expect(payload.name).toBe('namah day')
    expect(payload.group_ids).toEqual([3, 5])
  })

  it('round-trips a stored rule into the same body', () => {
    expect(rulePayload(ruleDraftFrom(makeRule()))).toEqual(CONTRACT_PAYLOAD)
  })

  it('reads a rule on every server and config as everywhere', () => {
    expect(ruleDraftFrom(makeRule({ scope: null })).scope.mode).toBe('everywhere')
    expect(ruleDraftFrom(makeRule({ scope: { node_ids: null, inbound_tags: null } })).scope.mode).toBe('everywhere')
  })

  it('starts a new rule empty, always and running', () => {
    expect(ruleDraftFrom(null)).toEqual(EMPTY_RULE_DRAFT)
    expect(EMPTY_RULE_DRAFT.schedule.mode).toBe('always')
    expect(EMPTY_RULE_DRAFT.enabled).toBe(true)
  })

  it('adds and removes a group', () => {
    expect(toggleGroup(namahDraft, 1).groupIds).toEqual([1, 3])
    expect(toggleGroup(namahDraft, 3).groupIds).toEqual([])
  })
})

describe('validateRuleDraft', () => {
  it('accepts the namah rule', () => {
    expect(validateRuleDraft(namahDraft, { rules: others })).toEqual({ ok: true, payload: CONTRACT_PAYLOAD })
  })

  it('requires a name of at most 64 characters counted as the server counts them', () => {
    expect(validateRuleDraft({ ...namahDraft, name: '   ' }, { rules: [] })).toEqual({ ok: false, errors: { name: 'name_required' } })
    expect(validateRuleDraft({ ...namahDraft, name: 'x'.repeat(65) }, { rules: [] })).toEqual({ ok: false, errors: { name: 'name_too_long' } })
    expect(validateRuleDraft({ ...namahDraft, name: '🚀'.repeat(64) }, { rules: [] })).toMatchObject({ ok: true })
  })

  it('refuses a name another rule has, ignoring case and spaces, but lets a rule keep its own', () => {
    expect(validateRuleDraft({ ...namahDraft, name: ' NAMAH WEEKEND ' }, { rules: others })).toEqual({ ok: false, errors: { name: 'name_taken' } })
    expect(validateRuleDraft({ ...namahDraft, name: 'Namah Weekend' }, { rules: others, editingId: 2 })).toMatchObject({ ok: true })
  })

  it('requires a level and between one and 100 groups', () => {
    expect(validateRuleDraft({ ...namahDraft, levelId: null }, { rules: [] })).toEqual({ ok: false, errors: { level: 'level_required' } })
    expect(validateRuleDraft({ ...namahDraft, groupIds: [] }, { rules: [] })).toEqual({ ok: false, errors: { groups: 'groups_required' } })
    const tooMany = Array.from({ length: MAX_RULE_GROUPS + 1 }, (_, index) => index + 1)
    expect(validateRuleDraft({ ...namahDraft, groupIds: tooMany }, { rules: [] })).toEqual({ ok: false, errors: { groups: 'too_many_groups' } })
    expect(validateRuleDraft({ ...namahDraft, groupIds: tooMany.slice(1) }, { rules: [] })).toMatchObject({ ok: true })
  })

  it('refuses a 65th rule but still allows editing at the limit, and honours the server limit', () => {
    const full = Array.from({ length: MAX_SPEED_RULES }, (_, index) => ({ id: index + 1, name: `R${index + 1}` }))
    expect(validateRuleDraft(namahDraft, { rules: full })).toEqual({ ok: false, errors: { form: 'too_many_rules' } })
    expect(validateRuleDraft(namahDraft, { rules: full, editingId: 1 })).toMatchObject({ ok: true })
    expect(validateRuleDraft(namahDraft, { rules: others, maxRules: 2 })).toEqual({ ok: false, errors: { form: 'too_many_rules' } })
  })

  it('passes the scope and schedule problems through and reports every field at once', () => {
    expect(validateRuleDraft({ ...namahDraft, scope: selected([], []) }, { rules: [] })).toEqual({ ok: false, errors: { scope: 'scope_empty' } })
    expect(validateRuleDraft({ ...namahDraft, schedule: windowed({ end: '08:00' }) }, { rules: [] })).toEqual({ ok: false, errors: { schedule: 'schedule_same_start_end' } })
    expect(validateRuleDraft(EMPTY_RULE_DRAFT, { rules: [] })).toEqual({ ok: false, errors: { name: 'name_required', level: 'level_required', groups: 'groups_required' } })
  })
})

describe('pause and resume', () => {
  it('pauses with the full payload and only enabled changed', () => {
    expect(toggledRulePayload(makeRule())).toEqual({ ok: true, payload: { ...CONTRACT_PAYLOAD, enabled: false } })
  })

  it('resumes a paused rule', () => {
    expect(toggledRulePayload(makeRule({ enabled: false }))).toEqual({ ok: true, payload: CONTRACT_PAYLOAD })
  })

  it('keeps an always rule always, with its zone, on every server', () => {
    expect(toggledRulePayload(makeRule({ schedule: { mode: 'always', timezone: 'UTC' }, scope: null }))).toEqual({
      ok: true,
      payload: { ...CONTRACT_PAYLOAD, scope: null, schedule: { mode: 'always', timezone: 'UTC' }, enabled: false },
    })
  })

  it('refuses to turn a rule whose servers were all deleted into a rule on every server', () => {
    expect(toggledRulePayload(makeRule({ scope: { node_ids: [], inbound_tags: ['vmess-xhttp-canada'] } }))).toEqual({ ok: false, reason: 'no_servers' })
  })

  it('refuses to save a rule that has no group left', () => {
    expect(toggledRulePayload(makeRule({ groups: [] }))).toEqual({ ok: false, reason: 'no_groups' })
  })
})

describe('describeRuleError', () => {
  it('maps the 409 answers of the rule router', () => {
    expect(describeRuleError({ status: 409, data: { detail: 'A speed rule with this name already exists' } })).toEqual({ kind: 'name_taken' })
    expect(describeRuleError({ status: 409, data: { detail: 'At most 64 speed rules can exist' } })).toEqual({ kind: 'too_many' })
    expect(describeRuleError({ status: 409, data: { detail: 'The speed level was removed while the rule was being saved' } })).toEqual({ kind: 'level_removed' })
    expect(describeRuleError({ status: 409, data: { detail: 'something new' } })).toEqual({ kind: 'conflict', detail: 'something new' })
  })

  it('tells a missing rule, level, group and server apart', () => {
    expect(describeRuleError({ status: 404, data: { detail: 'Speed rule not found' } })).toEqual({ kind: 'not_found', what: 'rule' })
    expect(describeRuleError({ status: 404, data: { detail: 'Speed level not found' } })).toEqual({ kind: 'not_found', what: 'level' })
    expect(describeRuleError({ status: 404, data: { detail: 'Group not found: 5, 9' } })).toEqual({ kind: 'not_found', what: 'group' })
    expect(describeRuleError({ statusCode: 404, data: { detail: 'Node not found: 99' } })).toEqual({ kind: 'not_found', what: 'node' })
    expect(describeRuleError({ status: 404, data: {} })).toEqual({ kind: 'not_found', what: 'unknown' })
  })

  it('maps an unknown entry point, a refusal with its reason, validation and anything else', () => {
    expect(describeRuleError({ status: 400, data: { detail: 'Unknown inbound tag: vless-x' } })).toEqual({ kind: 'unknown_tag', detail: 'Unknown inbound tag: vless-x' })
    expect(describeRuleError({ status: 400, data: { detail: 'other' } })).toEqual({ kind: 'bad_request', detail: 'other' })
    expect(describeRuleError({ status: 403, data: { detail: 'Permission denied: a speed rule may only name groups this admin may manage' } })).toEqual({
      kind: 'forbidden',
      detail: 'Permission denied: a speed rule may only name groups this admin may manage',
    })
    expect(describeRuleError({ status: 422, data: { detail: [{ msg: 'String should have at most 64 characters' }, { msg: 'Field required' }] } })).toEqual({
      kind: 'invalid',
      detail: 'String should have at most 64 characters; Field required',
    })
    expect(describeRuleError({ status: 500, data: { detail: 'boom' } })).toEqual({ kind: 'unknown', detail: 'boom' })
    expect(describeRuleError(new Error('network down'))).toEqual({ kind: 'unknown', detail: 'network down' })
    expect(describeRuleError(undefined)).toEqual({ kind: 'unknown', detail: null })
  })

  it('puts each answer next to the field it is about', () => {
    expect(ruleErrorField({ kind: 'name_taken' })).toBe('name')
    expect(ruleErrorField({ kind: 'level_removed' })).toBe('level')
    expect(ruleErrorField({ kind: 'not_found', what: 'level' })).toBe('level')
    expect(ruleErrorField({ kind: 'not_found', what: 'group' })).toBe('groups')
    expect(ruleErrorField({ kind: 'not_found', what: 'node' })).toBe('scope')
    expect(ruleErrorField({ kind: 'unknown_tag', detail: null })).toBe('scope')
    expect(ruleErrorField({ kind: 'not_found', what: 'rule' })).toBe('form')
    expect(ruleErrorField({ kind: 'too_many' })).toBe('form')
    expect(ruleErrorField({ kind: 'forbidden', detail: null })).toBe('form')
  })
})

describe('rulePermissions', () => {
  const admin = (permissions: Record<string, Record<string, unknown>>, extra: Record<string, unknown> = {}) =>
    ({ username: 'a', role: { is_owner: false, permissions }, ...extra }) as unknown as AdminDetails

  const none = { canListRules: false, canManageRules: false, canPickGroups: false, canAbsorb: false, canPickServers: false, canPickConfigs: false }

  it('gives an owner everything', () => {
    expect(rulePermissions({ username: 'o', role: { is_owner: true, permissions: {} } } as unknown as AdminDetails)).toEqual({
      canListRules: true,
      canManageRules: true,
      canPickGroups: true,
      canAbsorb: true,
      canPickServers: true,
      canPickConfigs: true,
    })
  })

  it('lists rules with nodes.read or users.read, like the levels', () => {
    expect(rulePermissions(admin({ nodes: { read: true } })).canListRules).toBe(true)
    expect(rulePermissions(admin({ users: { read: true } })).canListRules).toBe(true)
    expect(rulePermissions(admin({ hosts: { read: true } })).canListRules).toBe(false)
  })

  it('manages rules only with nodes.update and permission to read groups', () => {
    expect(rulePermissions(admin({ nodes: { read: true, update: true } }))).toEqual({ ...none, canListRules: true })
    expect(rulePermissions(admin({ nodes: { read: true, update: true }, groups: { read_simple: true } }))).toEqual({ ...none, canListRules: true, canManageRules: true, canPickGroups: true })
    expect(rulePermissions(admin({ nodes: { read: true, update: true }, groups: { read: true } })).canManageRules).toBe(true)
    expect(rulePermissions(admin({ groups: { read: true } }))).toEqual({ ...none, canPickGroups: true })
  })

  it('moves personal levels only with users.update for all users', () => {
    const manager = { nodes: { read: true, update: true }, groups: { read: true } }
    expect(rulePermissions(admin({ ...manager, users: { update: true } })).canAbsorb).toBe(true)
    expect(rulePermissions(admin({ ...manager, users: { update: { scope: 2 } } })).canAbsorb).toBe(true)
    expect(rulePermissions(admin({ ...manager, users: { update: { scope: 1 } } })).canAbsorb).toBe(false)
    expect(rulePermissions(admin({ users: { update: true } })).canAbsorb).toBe(false)
  })

  it('denies writes to a limited admin and everything to nobody', () => {
    expect(rulePermissions(admin({ nodes: { read: true, update: true }, groups: { read: true }, users: { update: true } }, { is_limited: true }))).toEqual({
      ...none,
      canListRules: true,
      canPickGroups: true,
    })
    expect(rulePermissions(null)).toEqual(none)
  })
})

describe('status from the panel clock', () => {
  it('names the badge from active_now', () => {
    expect(ruleBadge(true)).toBe('active')
    expect(ruleBadge(false)).toBe('inactive')
    expect(ruleBadge(null)).toBe('unknown')
  })

  it('is switching only while the stored flag differs from the schedule', () => {
    expect(isSwitching({ active_now: true, active_applied: false })).toBe(true)
    expect(isSwitching({ active_now: false, active_applied: true })).toBe(true)
    expect(isSwitching({ active_now: true, active_applied: true })).toBe(false)
    expect(isSwitching({ active_now: null, active_applied: true })).toBe(false)
    expect(rulesNeedFastPolling([makeRule(), makeRule({ active_now: false })])).toBe(true)
    expect(rulesNeedFastPolling([makeRule()])).toBe(false)
    expect(rulesNeedFastPolling(undefined)).toBe(false)
  })

  it('tells where a user cap comes from, also from a server without the field', () => {
    expect(speedSource({ source: 'group', level: null })).toBe('group')
    expect(speedSource({ level: { id: 1, name: 'Gold' } })).toBe('personal')
    expect(speedSource({ level: null })).toBe('none')
  })

  it('confirms a move only when the preview found members and nothing is running', () => {
    const preview = { matching: 3, differing: 1, rule_active_now: true, uncapped_until_window_opens: false, moved: 0 }
    expect(canConfirmAbsorb(preview, false)).toBe(true)
    expect(canConfirmAbsorb(preview, true)).toBe(false)
    expect(canConfirmAbsorb({ ...preview, matching: 0 }, false)).toBe(false)
    expect(canConfirmAbsorb(undefined, false)).toBe(false)
  })
})

describe('clock text', () => {
  it('shows an instant in the rule zone in 24-hour form', () => {
    expect(wallClock('2026-12-02T12:00:00Z', 'Asia/Tehran')).toBe('2026-12-02 15:30')
    expect(wallClock('2026-12-02T12:00:00+00:00', 'UTC')).toBe('2026-12-02 12:00')
    expect(wallClock('2026-12-02T20:30:00Z', 'Asia/Tehran')).toBe('2026-12-03 00:00')
    expect(wallClock('2026-12-02T10:15:00Z', 'Asia/Tehran')).toBe('2026-12-02 13:45')
  })

  it('gives nothing for a zone or an instant it cannot read', () => {
    expect(wallClock('2026-12-02T12:00:00Z', 'Mars/Olympus')).toBeNull()
    expect(wallClock('not a time', 'UTC')).toBeNull()
    expect(wallClock(null, 'UTC')).toBeNull()
  })

  it('reads the local time the API wrote in the rule zone as it is', () => {
    expect(localWallClock('2026-12-03T01:00:00+03:30')).toBe('2026-12-03 01:00')
    expect(localWallClock(null)).toBeNull()
    expect(localWallClock('tomorrow')).toBeNull()
  })

  it('offers Asia/Tehran, UTC, the browser zone and the rule zone once each', () => {
    expect(zoneOptions('Europe/Berlin', 'America/New_York')).toEqual(['Asia/Tehran', 'UTC', 'America/New_York', 'Europe/Berlin'])
    expect(zoneOptions('Asia/Tehran', 'Asia/Tehran')).toEqual(['Asia/Tehran', 'UTC'])
    expect(zoneOptions('', null)).toEqual(['Asia/Tehran', 'UTC'])
  })
})
