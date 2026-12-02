import type { TFunction } from 'i18next'
import { MAX_LEVEL_MBPS, MAX_LEVEL_NAME_LENGTH, MAX_SPEED_LEVELS, MIN_LEVEL_MBPS, localizeReason, type LevelFormError, type NodeCapTone, type SpeedError, type SpeedLevel, type SpeedSource } from './speed-cap'
import {
  MAX_RULE_GROUPS,
  MAX_RULE_NAME_LENGTH,
  MAX_SPEED_RULES,
  type Day,
  type RuleBadge,
  type RuleError,
  type RuleField,
  type RuleFormError,
  type RuleFormErrors,
  type ScheduleError,
  type ToggleRefusal,
} from './speed-rule'
import type { ScopeError } from './speed-scope'

const STATE_KEYS: Record<NodeCapTone, string> = {
  applied: 'settings.speedLevels.state.applied',
  not_applied: 'settings.speedLevels.state.notApplied',
  not_supported: 'settings.speedLevels.state.notSupported',
}

const FORM_ERROR_KEYS: Record<LevelFormError, string> = {
  name_required: 'settings.speedLevels.errors.nameRequired',
  name_too_long: 'settings.speedLevels.errors.nameTooLong',
  name_taken: 'settings.speedLevels.errors.nameTaken',
  mbps_required: 'settings.speedLevels.errors.mbpsRequired',
  mbps_not_integer: 'settings.speedLevels.errors.mbpsNotInteger',
  mbps_out_of_range: 'settings.speedLevels.errors.mbpsOutOfRange',
  too_many_levels: 'settings.speedLevels.errors.tooManyLevels',
}

const LIMITS = { min: MIN_LEVEL_MBPS, max: MAX_LEVEL_MBPS }

export function stateLabel(t: TFunction, tone: NodeCapTone): string {
  return t(STATE_KEYS[tone])
}

export function formErrorMessage(t: TFunction, error: LevelFormError): string {
  if (error === 'name_too_long') return t(FORM_ERROR_KEYS[error], { max: MAX_LEVEL_NAME_LENGTH })
  if (error === 'too_many_levels') return t(FORM_ERROR_KEYS[error], { max: MAX_SPEED_LEVELS })
  if (error === 'mbps_out_of_range') return t(FORM_ERROR_KEYS[error], LIMITS)
  return t(FORM_ERROR_KEYS[error])
}

export function speedErrorMessage(t: TFunction, error: SpeedError): string {
  switch (error.kind) {
    case 'in_use':
      return levelUseText(t, error.usersUsing, error.rulesUsing ?? 0)
    case 'name_taken':
      return t('settings.speedLevels.errors.nameTaken')
    case 'too_many':
      return t('settings.speedLevels.errors.tooManyLevels', { max: MAX_SPEED_LEVELS })
    case 'level_removed':
      return t('settings.speedLevels.errors.levelRemoved')
    case 'not_found':
      if (error.what === 'level') return t('settings.speedLevels.errors.levelNotFound')
      if (error.what === 'user') return t('settings.speedLevels.errors.userNotFound')
      if (error.what === 'node') return t('settings.speedLevels.errors.nodeNotFound')
      return t('settings.speedLevels.errors.notFound')
    case 'unknown_tag':
      return t('settings.speedLevels.errors.unknownTag')
    case 'bad_request':
      return t('settings.speedLevels.errors.badRequest')
    case 'forbidden':
      return t('settings.speedLevels.errors.forbidden')
    case 'invalid':
      return t('settings.speedLevels.errors.invalid')
    case 'conflict':
      return t('settings.speedLevels.errors.conflict')
    default:
      return t('settings.speedLevels.errors.unknown')
  }
}

export function speedErrorDetail(error: SpeedError): string | null {
  return 'detail' in error ? error.detail : null
}

export function reasonText(t: TFunction, reason: string | null | undefined): string | null {
  const view = localizeReason(reason)
  if (view === null) return null
  if ('text' in view) return view.text
  return view.core === undefined ? t(view.key) : t(view.key, { core: view.core })
}

export function mbpsText(t: TFunction, value: number | null | undefined): string {
  return value == null ? t('unlimited') : t('settings.speedLevels.mbps', { value })
}

function levelUseText(t: TFunction, usersUsing: number, rulesUsing: number): string {
  if (rulesUsing > 0 && usersUsing > 0) {
    return t('settings.speedLevels.rules.levelUse.both', {
      users: t('settings.speedLevels.rules.levelUse.users', { count: usersUsing }),
      rules: t('settings.speedLevels.rules.levelUse.rules', { count: rulesUsing }),
    })
  }
  if (rulesUsing > 0) return t('settings.speedLevels.rules.levelUse.rulesOnly', { count: rulesUsing })
  return t('settings.speedLevels.errors.inUse', { count: usersUsing })
}

function levelUseHint(t: TFunction, usersUsing: number, rulesUsing: number): string {
  if (rulesUsing > 0 && usersUsing > 0) return t('settings.speedLevels.rules.levelUse.bothHint')
  if (rulesUsing > 0) return t('settings.speedLevels.rules.levelUse.rulesHint')
  return t('settings.speedLevels.errors.inUseHint')
}

export function deleteErrorDescription(t: TFunction, error: SpeedError): string {
  const message = speedErrorMessage(t, error)
  return error.kind === 'in_use' ? `${message}. ${levelUseHint(t, error.usersUsing, error.rulesUsing ?? 0)}` : message
}

export function levelInUseWarning(t: TFunction, level: Pick<SpeedLevel, 'users_using' | 'rules_using'>): string | null {
  const rulesUsing = level.rules_using ?? 0
  if (level.users_using <= 0 && rulesUsing <= 0) return null
  return deleteErrorDescription(t, { kind: 'in_use', usersUsing: level.users_using, rulesUsing })
}

const SCOPE_ERROR_KEYS: Record<ScopeError, string> = {
  scope_empty: 'settings.speedLevels.scope.empty',
  scope_no_servers: 'settings.speedLevels.scope.noServersChosen',
  scope_no_configs: 'settings.speedLevels.scope.noConfigsChosen',
}

export function scopeErrorMessage(t: TFunction, error: ScopeError): string {
  return t(SCOPE_ERROR_KEYS[error])
}

export function speedErrorWithDetail(t: TFunction, error: SpeedError): string {
  const message = speedErrorMessage(t, error)
  const detail = speedErrorDetail(error)
  return detail ? `${message} (${detail})` : message
}

const RULE_NOT_FOUND_KEYS: Record<Extract<RuleError, { kind: 'not_found' }>['what'], string> = {
  rule: 'settings.speedLevels.rules.errors.ruleNotFound',
  level: 'settings.speedLevels.rules.errors.levelNotFound',
  group: 'settings.speedLevels.rules.errors.groupNotFound',
  node: 'settings.speedLevels.rules.errors.nodeNotFound',
  unknown: 'settings.speedLevels.rules.errors.notFound',
}

export function ruleErrorMessage(t: TFunction, error: RuleError, maxRules: number = MAX_SPEED_RULES): string {
  switch (error.kind) {
    case 'name_taken':
      return t('settings.speedLevels.rules.errors.nameTaken')
    case 'too_many':
      return t('settings.speedLevels.rules.errors.tooManyRules', { max: maxRules })
    case 'level_removed':
      return t('settings.speedLevels.rules.errors.levelRemoved')
    case 'not_found':
      return t(RULE_NOT_FOUND_KEYS[error.what])
    case 'unknown_tag':
      return t('settings.speedLevels.rules.errors.unknownTag')
    case 'bad_request':
      return t('settings.speedLevels.rules.errors.badRequest')
    case 'forbidden':
      return t('settings.speedLevels.rules.errors.forbidden')
    case 'invalid':
      return t('settings.speedLevels.rules.errors.invalid')
    case 'conflict':
      return t('settings.speedLevels.rules.errors.conflict')
    default:
      return t('settings.speedLevels.rules.errors.unknown')
  }
}

export function ruleErrorWithDetail(t: TFunction, error: RuleError, maxRules: number = MAX_SPEED_RULES): string {
  const message = ruleErrorMessage(t, error, maxRules)
  const detail = 'detail' in error ? error.detail : null
  return detail ? `${message} (${detail})` : message
}

const SCHEDULE_ERROR_KEYS: Record<ScheduleError, string> = {
  schedule_bad_time: 'settings.speedLevels.rules.errors.badTime',
  schedule_same_start_end: 'settings.speedLevels.rules.errors.sameStartEnd',
  schedule_no_days: 'settings.speedLevels.rules.errors.noDays',
  schedule_no_zone: 'settings.speedLevels.rules.errors.noZone',
}

export function scheduleErrorMessage(t: TFunction, error: ScheduleError): string {
  return t(SCHEDULE_ERROR_KEYS[error])
}

const isScheduleError = (error: RuleFormError): error is ScheduleError => error in SCHEDULE_ERROR_KEYS

const isScopeError = (error: RuleFormError): error is ScopeError => error in SCOPE_ERROR_KEYS

export function ruleFormErrorMessage(t: TFunction, error: RuleFormError, maxRules: number = MAX_SPEED_RULES): string {
  if (isScheduleError(error)) return scheduleErrorMessage(t, error)
  if (isScopeError(error)) return scopeErrorMessage(t, error)
  switch (error) {
    case 'name_required':
      return t('settings.speedLevels.rules.errors.nameRequired')
    case 'name_too_long':
      return t('settings.speedLevels.rules.errors.nameTooLong', { max: MAX_RULE_NAME_LENGTH })
    case 'name_taken':
      return t('settings.speedLevels.rules.errors.nameTaken')
    case 'level_required':
      return t('settings.speedLevels.rules.errors.levelRequired')
    case 'groups_required':
      return t('settings.speedLevels.rules.errors.groupsRequired')
    case 'too_many_groups':
      return t('settings.speedLevels.rules.errors.tooManyGroups', { max: MAX_RULE_GROUPS })
    default:
      return t('settings.speedLevels.rules.errors.tooManyRules', { max: maxRules })
  }
}

const SHOWN_BY_EDITORS: ReadonlySet<RuleField> = new Set(['scope', 'schedule'])

export function ruleFormErrorMessages(t: TFunction, errors: RuleFormErrors, maxRules: number = MAX_SPEED_RULES): Partial<Record<RuleField, string>> {
  const messages: Partial<Record<RuleField, string>> = {}
  for (const [field, error] of Object.entries(errors) as [RuleField, RuleFormError | undefined][]) {
    if (error && !SHOWN_BY_EDITORS.has(field)) messages[field] = ruleFormErrorMessage(t, error, maxRules)
  }
  return messages
}

const TOGGLE_REFUSAL_KEYS: Record<ToggleRefusal, string> = {
  no_groups: 'settings.speedLevels.rules.actions.refusedNoGroups',
  no_servers: 'settings.speedLevels.rules.actions.refusedNoServers',
  no_configs: 'settings.speedLevels.rules.actions.refusedNoConfigs',
  zone_error: 'settings.speedLevels.rules.actions.refusedZone',
}

export function toggleRefusalMessage(t: TFunction, reason: ToggleRefusal): string {
  return t(TOGGLE_REFUSAL_KEYS[reason])
}

const DAY_KEYS: Record<Day, string> = {
  sat: 'settings.speedLevels.rules.days.sat',
  sun: 'settings.speedLevels.rules.days.sun',
  mon: 'settings.speedLevels.rules.days.mon',
  tue: 'settings.speedLevels.rules.days.tue',
  wed: 'settings.speedLevels.rules.days.wed',
  thu: 'settings.speedLevels.rules.days.thu',
  fri: 'settings.speedLevels.rules.days.fri',
}

export function dayLabel(t: TFunction, day: Day): string {
  return t(DAY_KEYS[day])
}

const BADGE_KEYS: Record<RuleBadge, string> = {
  active: 'settings.speedLevels.rules.status.active',
  inactive: 'settings.speedLevels.rules.status.inactive',
  unknown: 'settings.speedLevels.rules.status.unknown',
}

export function ruleBadgeLabel(t: TFunction, badge: RuleBadge): string {
  return t(BADGE_KEYS[badge])
}

const SOURCE_KEYS: Record<SpeedSource, string> = {
  group: 'settings.speedLevels.rules.user.sourceGroup',
  personal: 'settings.speedLevels.rules.user.sourcePersonal',
  none: 'settings.speedLevels.rules.user.sourceNone',
}

export function sourceLabel(t: TFunction, source: SpeedSource): string {
  return t(SOURCE_KEYS[source])
}

const MERGE_WARNING_KEYS: ReadonlyMap<string, string> = new Map([
  ['stricter', 'settings.speedLevels.rules.node.stricter'],
  ['shared', 'settings.speedLevels.rules.node.shared'],
])

export function mergeWarningText(t: TFunction, warning: string): string | null {
  const key = MERGE_WARNING_KEYS.get(warning)
  return key ? t(key) : null
}
