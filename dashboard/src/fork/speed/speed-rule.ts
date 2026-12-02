import type { AdminDetails } from '@/service/api'
import { hasPermission, hasScopeAll } from '@/utils/rbac'
import { detailText, errorData, errorStatus, speedPermissions, type SpeedSource, type UserSpeed } from './speed-cap'
import { EVERYWHERE, scopeDraftFrom, scopeError, scopePayload, type ScopeDraft, type ScopeError, type SpeedScope } from './speed-scope'

export type { UserRuleRef } from './speed-cap'

export const MAX_SPEED_RULES = 64
export const MAX_RULE_GROUPS = 100
export const MAX_RULE_NAME_LENGTH = 64
export const DEFAULT_ZONE = 'Asia/Tehran'
export const DAY_ORDER = ['sat', 'sun', 'mon', 'tue', 'wed', 'thu', 'fri'] as const

export type Day = (typeof DAY_ORDER)[number]
export type ScheduleMode = 'always' | 'window'

export interface RuleSchedule {
  mode: ScheduleMode
  start?: string | null
  end?: string | null
  days?: Day[] | null
  timezone?: string
}

export interface RuleLevel {
  id: number
  name: string
  down_mbps: number
  up_mbps: number | null
}

export interface RuleGroup {
  id: number
  name: string | null
}

export interface RuleWarning {
  kind: string
  rule_id?: number | null
  node_ids?: number[] | null
  tags?: string[] | null
}

export interface Rule {
  id: number
  name: string
  level: RuleLevel
  groups: RuleGroup[]
  scope: SpeedScope | null
  schedule: RuleSchedule
  enabled: boolean
  active_now: boolean | null
  active_applied: boolean
  next_change_at: string | null
  next_change_local: string | null
  zone_error: string | null
  members: number
  overridden_by_personal: number
  warnings: RuleWarning[]
  state_revision: number
  created_at: string
  updated_at: string
}

export interface RulePayload {
  name: string
  level_id: number
  group_ids: number[]
  scope: SpeedScope | null
  schedule: RuleSchedule
  enabled: boolean
}

export interface SpeedRulesResponse {
  rules: Rule[]
  max_rules: number
  panel_time: string | null
}

export interface AbsorbResult {
  matching: number
  differing: number
  rule_active_now: boolean
  uncapped_until_window_opens: boolean
  moved: number
}

export interface ScheduleDraft {
  mode: ScheduleMode
  start: string
  end: string
  days: Day[]
  timezone: string
}

export interface RuleDraft {
  name: string
  levelId: number | null
  groupIds: number[]
  scope: ScopeDraft
  schedule: ScheduleDraft
  enabled: boolean
}

export type RuleField = 'name' | 'level' | 'groups' | 'scope' | 'schedule' | 'form'

export type ScheduleError = 'schedule_bad_time' | 'schedule_same_start_end' | 'schedule_no_days' | 'schedule_no_zone'

export type RuleFormError = 'name_required' | 'name_too_long' | 'name_taken' | 'level_required' | 'groups_required' | 'too_many_groups' | 'too_many_rules' | ScopeError | ScheduleError

export type RuleFormErrors = Partial<Record<RuleField, RuleFormError>>

export interface RuleDraftContext {
  rules: readonly { id: number; name: string }[]
  editingId?: number | null
  maxRules?: number
}

export type RuleDraftResult = { ok: true; payload: RulePayload } | { ok: false; errors: RuleFormErrors }

export type RuleError =
  | { kind: 'name_taken' }
  | { kind: 'too_many' }
  | { kind: 'level_removed' }
  | { kind: 'not_found'; what: 'rule' | 'level' | 'group' | 'node' | 'unknown' }
  | { kind: 'unknown_tag'; detail: string | null }
  | { kind: 'bad_request'; detail: string | null }
  | { kind: 'forbidden'; detail: string | null }
  | { kind: 'invalid'; detail: string | null }
  | { kind: 'conflict'; detail: string | null }
  | { kind: 'unknown'; detail: string | null }

export type ToggleRefusal = 'no_groups' | 'no_servers' | 'no_configs' | 'zone_error'

export type SaveRule = (request: { ruleId: number | null; payload: RulePayload }) => Promise<Rule>

export type ToggleOutcome = { ok: true; rule: Rule } | { ok: false; reason: ToggleRefusal } | { ok: false; error: RuleError }

export type RemoveOutcome = { ok: true } | { ok: false; error: RuleError }

export type SubmitOutcome = { ok: true; rule: Rule } | { ok: false; formErrors: RuleFormErrors } | { ok: false; serverError: RuleError; field: RuleField }

export type RuleBadge = 'active' | 'inactive' | 'unknown'

export interface RulePermissions {
  canListRules: boolean
  canManageRules: boolean
  canPickGroups: boolean
  canAbsorb: boolean
  canPickServers: boolean
  canPickConfigs: boolean
}

export const DEFAULT_SCHEDULE: ScheduleDraft = { mode: 'always', start: '08:00', end: '20:00', days: [...DAY_ORDER], timezone: DEFAULT_ZONE }

export const EMPTY_RULE_DRAFT: RuleDraft = { name: '', levelId: null, groupIds: [], scope: EVERYWHERE, schedule: DEFAULT_SCHEDULE, enabled: true }

const twoDigits = (value: number) => String(value).padStart(2, '0')

export const HOURS: readonly string[] = Array.from({ length: 24 }, (_, hour) => twoDigits(hour))
export const MINUTES: readonly string[] = Array.from({ length: 60 }, (_, minute) => twoDigits(minute))

const HHMM = /^([01]\d|2[0-3]):([0-5]\d)$/
const DAY_SET: ReadonlySet<string> = new Set(DAY_ORDER)

export const isScheduleMode = (value: string): value is ScheduleMode => value === 'always' || value === 'window'

export const isDay = (value: string): value is Day => DAY_SET.has(value)

export function parseHhmm(text: string): number | null {
  const found = HHMM.exec(text)
  return found ? Number(found[1]) * 60 + Number(found[2]) : null
}

export function formatHhmm(minute: number): string {
  return `${twoDigits(Math.floor(minute / 60))}:${twoDigits(minute % 60)}`
}

export function timeParts(time: string): [string, string] {
  const minute = parseHhmm(time)
  if (minute === null) return ['00', '00']
  const text = formatHhmm(minute)
  return [text.slice(0, 2), text.slice(3)]
}

export const withHour = (time: string, hour: string) => `${hour}:${timeParts(time)[1]}`

export const withMinute = (time: string, minute: string) => `${timeParts(time)[0]}:${minute}`

export function sortDays(days: readonly string[] | null | undefined): Day[] {
  const chosen = new Set(days ?? [])
  return DAY_ORDER.filter(day => chosen.has(day))
}

export function toggleDay(draft: ScheduleDraft, day: Day): ScheduleDraft {
  const days = draft.days.includes(day) ? draft.days.filter(item => item !== day) : sortDays([...draft.days, day])
  return { ...draft, days }
}

export const everyDay = (draft: ScheduleDraft): ScheduleDraft => ({ ...draft, days: [...DAY_ORDER] })

export const isEveryDay = (days: readonly string[] | null | undefined) => sortDays(days).length === DAY_ORDER.length

export function scheduleError(draft: ScheduleDraft): ScheduleError | null {
  if (draft.mode !== 'window') return null
  const start = parseHhmm(draft.start)
  const end = parseHhmm(draft.end)
  if (start === null || end === null) return 'schedule_bad_time'
  if (start === end) return 'schedule_same_start_end'
  if (sortDays(draft.days).length === 0) return 'schedule_no_days'
  if (draft.timezone.trim() === '') return 'schedule_no_zone'
  return null
}

export function endsNextDay(draft: ScheduleDraft): boolean {
  if (draft.mode !== 'window') return false
  const start = parseHhmm(draft.start)
  const end = parseHhmm(draft.end)
  return start !== null && end !== null && end < start
}

export function schedulePayload(draft: ScheduleDraft): RuleSchedule {
  const timezone = draft.timezone.trim()
  if (draft.mode === 'always') return timezone ? { mode: 'always', timezone } : { mode: 'always' }
  return { mode: 'window', start: draft.start, end: draft.end, days: sortDays(draft.days), timezone }
}

export function scheduleDraftFrom(schedule: RuleSchedule | null | undefined): ScheduleDraft {
  if (!schedule) return DEFAULT_SCHEDULE
  const timezone = schedule.timezone ?? DEFAULT_ZONE
  if (schedule.mode !== 'window') return { ...DEFAULT_SCHEDULE, timezone }
  return {
    mode: 'window',
    start: schedule.start ?? DEFAULT_SCHEDULE.start,
    end: schedule.end ?? DEFAULT_SCHEDULE.end,
    days: schedule.days == null ? [...DAY_ORDER] : sortDays(schedule.days),
    timezone,
  }
}

const sortedIds = (ids: readonly number[]) => [...new Set(ids)].sort((a, b) => a - b)

export function toggleGroup(draft: RuleDraft, groupId: number): RuleDraft {
  const groupIds = draft.groupIds.includes(groupId) ? draft.groupIds.filter(id => id !== groupId) : sortedIds([...draft.groupIds, groupId])
  return { ...draft, groupIds }
}

export function ruleDraftFrom(rule: Rule | null | undefined): RuleDraft {
  if (!rule) return EMPTY_RULE_DRAFT
  return {
    name: rule.name,
    levelId: rule.level.id,
    groupIds: sortedIds(rule.groups.map(group => group.id)),
    scope: scopeDraftFrom(rule.scope),
    schedule: scheduleDraftFrom(rule.schedule),
    enabled: rule.enabled,
  }
}

export function rulePayload(draft: RuleDraft): RulePayload {
  return {
    name: draft.name.trim(),
    level_id: draft.levelId ?? 0,
    group_ids: sortedIds(draft.groupIds),
    scope: scopePayload(draft.scope) ?? null,
    schedule: schedulePayload(draft.schedule),
    enabled: draft.enabled,
  }
}

const foldName = (name: string) => name.trim().toLowerCase()

export function validateRuleDraft(draft: RuleDraft, context: RuleDraftContext): RuleDraftResult {
  const editingId = context.editingId ?? null
  const maxRules = context.maxRules ?? MAX_SPEED_RULES
  if (editingId === null && context.rules.length >= maxRules) return { ok: false, errors: { form: 'too_many_rules' } }
  const errors: RuleFormErrors = {}
  const name = draft.name.trim()
  if (name === '') errors.name = 'name_required'
  else if ([...name].length > MAX_RULE_NAME_LENGTH) errors.name = 'name_too_long'
  else if (context.rules.some(rule => rule.id !== editingId && foldName(rule.name) === foldName(name))) errors.name = 'name_taken'
  if (draft.levelId === null) errors.level = 'level_required'
  const groups = new Set(draft.groupIds).size
  if (groups === 0) errors.groups = 'groups_required'
  else if (groups > MAX_RULE_GROUPS) errors.groups = 'too_many_groups'
  const scope = scopeError(draft.scope)
  if (scope) errors.scope = scope
  const schedule = scheduleError(draft.schedule)
  if (schedule) errors.schedule = schedule
  if (Object.keys(errors).length > 0) return { ok: false, errors }
  return { ok: true, payload: rulePayload(draft) }
}

export function toggledRulePayload(rule: Rule): { ok: true; payload: RulePayload } | { ok: false; reason: ToggleRefusal } {
  if (rule.groups.length === 0) return { ok: false, reason: 'no_groups' }
  const draft = ruleDraftFrom(rule)
  const scope = scopeError(draft.scope)
  if (scope === 'scope_no_servers') return { ok: false, reason: 'no_servers' }
  if (scope !== null) return { ok: false, reason: 'no_configs' }
  if (rule.zone_error) return { ok: false, reason: 'zone_error' }
  return { ok: true, payload: rulePayload({ ...draft, enabled: !rule.enabled }) }
}

const RULE_NAME_TAKEN = 'A speed rule with this name already exists'
const RULE_TOO_MANY = /^At most \d+ speed rules can exist$/
const RULE_LEVEL_REMOVED = 'The speed level was removed while the rule was being saved'
const RULE_NOT_FOUND = 'Speed rule not found'
const LEVEL_NOT_FOUND = 'Speed level not found'
const GROUP_NOT_FOUND = /^Group not found\b/
const NODE_NOT_FOUND = /^Node not found\b/
const TAG_DETAIL = /\b(inbound|tags?)\b/i

export function describeRuleError(error: unknown): RuleError {
  const status = errorStatus(error)
  const detail = detailText(errorData(error)?.detail)
  if (status === 409) {
    if (detail === RULE_NAME_TAKEN) return { kind: 'name_taken' }
    if (detail !== null && RULE_TOO_MANY.test(detail)) return { kind: 'too_many' }
    if (detail === RULE_LEVEL_REMOVED) return { kind: 'level_removed' }
    return { kind: 'conflict', detail }
  }
  if (status === 404) {
    if (detail === RULE_NOT_FOUND) return { kind: 'not_found', what: 'rule' }
    if (detail === LEVEL_NOT_FOUND) return { kind: 'not_found', what: 'level' }
    if (detail !== null && GROUP_NOT_FOUND.test(detail)) return { kind: 'not_found', what: 'group' }
    if (detail !== null && NODE_NOT_FOUND.test(detail)) return { kind: 'not_found', what: 'node' }
    return { kind: 'not_found', what: 'unknown' }
  }
  if (status === 400) return detail !== null && TAG_DETAIL.test(detail) ? { kind: 'unknown_tag', detail } : { kind: 'bad_request', detail }
  if (status === 403) return { kind: 'forbidden', detail }
  if (status === 422) return { kind: 'invalid', detail }
  if (detail !== null) return { kind: 'unknown', detail }
  if (error instanceof Error && error.message) return { kind: 'unknown', detail: error.message }
  return { kind: 'unknown', detail: null }
}

export function ruleErrorField(error: RuleError): RuleField {
  switch (error.kind) {
    case 'name_taken':
      return 'name'
    case 'level_removed':
      return 'level'
    case 'unknown_tag':
      return 'scope'
    case 'not_found':
      if (error.what === 'level') return 'level'
      if (error.what === 'group') return 'groups'
      if (error.what === 'node') return 'scope'
      return 'form'
    default:
      return 'form'
  }
}

export async function submitRuleDraft(draft: RuleDraft, context: RuleDraftContext, save: SaveRule): Promise<SubmitOutcome> {
  const checked = validateRuleDraft(draft, context)
  if (!checked.ok) return { ok: false, formErrors: checked.errors }
  try {
    return { ok: true, rule: await save({ ruleId: context.editingId ?? null, payload: checked.payload }) }
  } catch (error) {
    const serverError = describeRuleError(error)
    return { ok: false, serverError, field: ruleErrorField(serverError) }
  }
}

export async function toggleRule(rule: Rule, save: SaveRule): Promise<ToggleOutcome> {
  const toggled = toggledRulePayload(rule)
  if (!toggled.ok) return toggled
  try {
    return { ok: true, rule: await save({ ruleId: rule.id, payload: toggled.payload }) }
  } catch (error) {
    return { ok: false, error: describeRuleError(error) }
  }
}

export async function removeRule(rule: Pick<Rule, 'id'>, remove: (ruleId: number) => Promise<unknown>): Promise<RemoveOutcome> {
  try {
    await remove(rule.id)
    return { ok: true }
  } catch (error) {
    return { ok: false, error: describeRuleError(error) }
  }
}

export function rulePermissions(admin: AdminDetails | null | undefined): RulePermissions {
  const speed = speedPermissions(admin)
  const canPickGroups = hasPermission(admin, 'groups', 'read_simple') || hasPermission(admin, 'groups', 'read')
  const canManageRules = hasPermission(admin, 'nodes', 'update') && canPickGroups
  return {
    canListRules: speed.canListLevels,
    canManageRules,
    canPickGroups,
    canAbsorb: canManageRules && hasScopeAll(admin, 'users', 'update'),
    canPickServers: speed.canPickServers,
    canPickConfigs: speed.canPickConfigs,
  }
}

export const ruleBadge = (activeNow: boolean | null | undefined): RuleBadge => (activeNow === true ? 'active' : activeNow === false ? 'inactive' : 'unknown')

export const isSwitching = (rule: { active_now: boolean | null; active_applied: boolean }) => typeof rule.active_now === 'boolean' && rule.active_now !== rule.active_applied

export const rulesNeedFastPolling = (rules: readonly { active_now: boolean | null; active_applied: boolean }[] | null | undefined) => !!rules && rules.some(isSwitching)

export function speedSource(speed: Pick<UserSpeed, 'level' | 'source'>): SpeedSource {
  if (speed.source === 'personal' || speed.source === 'group' || speed.source === 'none') return speed.source
  return speed.level ? 'personal' : 'none'
}

export const canConfirmAbsorb = (preview: AbsorbResult | undefined, running: boolean) => !running && !!preview && preview.matching > 0

const zoneFormatters = new Map<string, Intl.DateTimeFormat | null>()

function zoneFormatter(zone: string): Intl.DateTimeFormat | null {
  if (!zoneFormatters.has(zone)) {
    try {
      zoneFormatters.set(zone, new Intl.DateTimeFormat('en-US', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }))
    } catch {
      zoneFormatters.set(zone, null)
    }
  }
  return zoneFormatters.get(zone) ?? null
}

export function wallClock(instant: string | null | undefined, zone: string | null | undefined): string | null {
  if (!instant || !zone) return null
  const moment = new Date(instant)
  if (Number.isNaN(moment.getTime())) return null
  const formatter = zoneFormatter(zone)
  if (formatter === null) return null
  const parts = Object.fromEntries(formatter.formatToParts(moment).map(part => [part.type, part.value]))
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`
}

const LOCAL_TIME = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/

export function localWallClock(text: string | null | undefined): string | null {
  const found = text ? LOCAL_TIME.exec(text) : null
  return found ? `${found[1]} ${found[2]}:${found[3]}` : null
}

export function zoneOptions(ruleZone: string | null | undefined, browserZone: string | null | undefined): string[] {
  const zones = [DEFAULT_ZONE, 'UTC', browserZone, ruleZone].map(zone => (zone ?? '').trim()).filter(zone => zone !== '')
  return [...new Set(zones)]
}

export function browserTimeZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null
  } catch {
    return null
  }
}
