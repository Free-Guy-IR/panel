import type { TFunction } from 'i18next'
import { MAX_LEVEL_MBPS, MAX_LEVEL_NAME_LENGTH, MAX_SPEED_LEVELS, MIN_LEVEL_MBPS, localizeReason, type LevelFormError, type NodeCapTone, type SpeedError } from './speed-cap'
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
      return t('settings.speedLevels.errors.inUse', { count: error.usersUsing })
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

export function deleteErrorDescription(t: TFunction, error: SpeedError): string {
  const message = speedErrorMessage(t, error)
  return error.kind === 'in_use' ? `${message}. ${t('settings.speedLevels.errors.inUseHint')}` : message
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
