import type { AdminDetails } from '@/service/api'
import { hasPermission } from '@/utils/rbac'
import type { SpeedScope } from './speed-scope'

export const MIN_LEVEL_MBPS = 1
export const MAX_LEVEL_MBPS = 10_000
export const MAX_SPEED_LEVELS = 32
export const MAX_LEVEL_NAME_LENGTH = 64
export const UNLIMITED_VALUE = 'unlimited'

export type NodeCapTone = 'applied' | 'not_applied' | 'not_supported'

export type SpeedSource = 'personal' | 'group' | 'none'

export interface SpeedLevel {
  id: number
  name: string
  down_mbps: number
  up_mbps: number | null
  users_using: number
  rules_using?: number
  created_at: string
  updated_at: string
}

export interface SpeedLevelsResponse {
  levels: SpeedLevel[]
  max_levels: number
}

export interface SpeedLevelPayload {
  name: string
  down_mbps: number
  up_mbps: number | null
}

export interface EffectiveCap {
  down_mbps: number
  up_mbps: number | null
  inbound_tags: string[] | null
}

export interface NodeCapStatus {
  node_id: number
  node_name: string | null
  state: string | null
  reason: string | null
  confirmed_at: string | null
  uncapped_backends: string[] | null
  effective?: EffectiveCap | null
  from_rules?: number[] | null
  warnings?: string[] | null
}

export interface UserRuleRef {
  id: number
  name: string
  active_now: boolean | null
  active_applied: boolean
  next_change_at: string | null
  overridden: boolean
}

export interface UserSpeed {
  username: string
  level: { id: number; name: string } | null
  down_mbps: number | null
  up_mbps: number | null
  cap_revision: number | null
  per_node: NodeCapStatus[]
  scope?: SpeedScope | null
  source?: SpeedSource
  rules?: UserRuleRef[]
}

export type LevelField = 'name' | 'down' | 'up' | 'form'

export type LevelFormError = 'name_required' | 'name_too_long' | 'name_taken' | 'mbps_required' | 'mbps_not_integer' | 'mbps_out_of_range' | 'too_many_levels'

export interface LevelFormInput {
  name: string
  down: string
  up: string
}

export interface LevelFormContext {
  levels: readonly { id: number; name: string }[]
  editingId?: number | null
  maxLevels?: number
}

export type LevelFormResult = { ok: true; payload: SpeedLevelPayload } | { ok: false; errors: Partial<Record<LevelField, LevelFormError>> }

export type SpeedError =
  | { kind: 'in_use'; usersUsing: number; rulesUsing?: number }
  | { kind: 'name_taken' }
  | { kind: 'too_many' }
  | { kind: 'level_removed' }
  | { kind: 'not_found'; what: 'level' | 'user' | 'node' | 'unknown' }
  | { kind: 'unknown_tag'; detail: string | null }
  | { kind: 'bad_request'; detail: string | null }
  | { kind: 'forbidden' }
  | { kind: 'invalid'; detail: string | null }
  | { kind: 'conflict'; detail: string | null }
  | { kind: 'unknown'; detail: string | null }

export type ReasonView = { key: string; core?: string } | { text: string }

export interface SpeedPermissions {
  canListLevels: boolean
  canManageLevels: boolean
  canReadUserSpeed: boolean
  canAssignLevel: boolean
  canPickServers: boolean
  canPickConfigs: boolean
}

const NAME_TAKEN_DETAIL = 'A speed level with this name already exists'
const TOO_MANY_DETAIL = /^At most \d+ speed levels can exist$/
const LEVEL_REMOVED_DETAIL = 'The speed level was removed while it was being assigned'
const LEVEL_NOT_FOUND_DETAIL = 'Speed level not found'
const USER_NOT_FOUND_DETAIL = 'User not found'
const NODE_DETAIL = /\bnodes?\b/i
const TAG_DETAIL = /\b(inbound|tags?)\b/i
const MAIN_CORE_REASON = /^the node's main core is (.+), which cannot enforce speed caps$/

const KNOWN_REASONS: Record<string, string> = {
  'the node is not connected': 'settings.speedLevels.reason.nodeNotConnected',
  'the node has not confirmed this cap yet': 'settings.speedLevels.reason.notConfirmed',
  'the cap removal has not reached this node yet': 'settings.speedLevels.reason.removalPending',
}

const PERSIAN_ZERO = 0x06f0
const ARABIC_INDIC_ZERO = 0x0660

function asciiDigits(value: string): string {
  return value.replace(/[۰-۹٠-٩]/g, digit => {
    const code = digit.charCodeAt(0)
    const zero = code >= PERSIAN_ZERO ? PERSIAN_ZERO : ARABIC_INDIC_ZERO
    return String(code - zero)
  })
}

function parseMbps(raw: string, required: boolean): { value: number | null } | { error: LevelFormError } {
  const text = asciiDigits(raw).trim()
  if (text === '') return required ? { error: 'mbps_required' } : { value: null }
  if (!/^\d+$/.test(text)) return { error: 'mbps_not_integer' }
  const value = Number(text)
  if (value < MIN_LEVEL_MBPS || value > MAX_LEVEL_MBPS) return { error: 'mbps_out_of_range' }
  return { value }
}

function foldName(name: string): string {
  return name.trim().toLowerCase()
}

export function validateLevelForm(input: LevelFormInput, context: LevelFormContext): LevelFormResult {
  const errors: Partial<Record<LevelField, LevelFormError>> = {}
  const editingId = context.editingId ?? null
  const maxLevels = context.maxLevels ?? MAX_SPEED_LEVELS
  if (editingId === null && context.levels.length >= maxLevels) {
    return { ok: false, errors: { form: 'too_many_levels' } }
  }
  const name = input.name.trim()
  if (name === '') errors.name = 'name_required'
  else if ([...name].length > MAX_LEVEL_NAME_LENGTH) errors.name = 'name_too_long'
  else if (context.levels.some(level => level.id !== editingId && foldName(level.name) === foldName(name))) errors.name = 'name_taken'
  const down = parseMbps(input.down, true)
  if ('error' in down) errors.down = down.error
  const up = parseMbps(input.up, false)
  if ('error' in up) errors.up = up.error
  if ('error' in down || 'error' in up || errors.name) return { ok: false, errors }
  return { ok: true, payload: { name, down_mbps: down.value as number, up_mbps: up.value } }
}

export function errorStatus(error: unknown): number | null {
  if (typeof error !== 'object' || error === null) return null
  const candidate = error as { status?: unknown; statusCode?: unknown; response?: { status?: unknown } }
  for (const value of [candidate.status, candidate.statusCode, candidate.response?.status]) {
    if (typeof value === 'number' && Number.isFinite(value)) return value
  }
  return null
}

export function errorData(error: unknown): Record<string, unknown> | null {
  if (typeof error !== 'object' || error === null) return null
  const data = (error as { data?: unknown }).data
  return typeof data === 'object' && data !== null ? (data as Record<string, unknown>) : null
}

export function detailText(detail: unknown): string | null {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    const messages = detail
      .map(item => (typeof item === 'object' && item !== null && typeof (item as { msg?: unknown }).msg === 'string' ? (item as { msg: string }).msg : null))
      .filter((message): message is string => message !== null)
    return messages.length ? messages.join('; ') : null
  }
  return null
}

const usageCount = (value: unknown): number | null => (typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null)

export function describeSpeedError(error: unknown): SpeedError {
  const status = errorStatus(error)
  const data = errorData(error)
  const detail = detailText(data?.detail)
  if (status === 409) {
    const usersUsing = usageCount(data?.users_using)
    const rulesUsing = usageCount(data?.rules_using)
    if (rulesUsing !== null) return { kind: 'in_use', usersUsing: usersUsing ?? 0, rulesUsing }
    if (usersUsing !== null) return { kind: 'in_use', usersUsing }
    if (detail === NAME_TAKEN_DETAIL) return { kind: 'name_taken' }
    if (detail !== null && TOO_MANY_DETAIL.test(detail)) return { kind: 'too_many' }
    if (detail === LEVEL_REMOVED_DETAIL) return { kind: 'level_removed' }
    return { kind: 'conflict', detail }
  }
  if (status === 404) {
    if (detail === LEVEL_NOT_FOUND_DETAIL) return { kind: 'not_found', what: 'level' }
    if (detail === USER_NOT_FOUND_DETAIL) return { kind: 'not_found', what: 'user' }
    if (detail !== null && NODE_DETAIL.test(detail)) return { kind: 'not_found', what: 'node' }
    return { kind: 'not_found', what: 'unknown' }
  }
  if (status === 400) {
    if (detail !== null && TAG_DETAIL.test(detail)) return { kind: 'unknown_tag', detail }
    return { kind: 'bad_request', detail }
  }
  if (status === 403) return { kind: 'forbidden' }
  if (status === 422) return { kind: 'invalid', detail }
  if (detail !== null) return { kind: 'unknown', detail }
  if (error instanceof Error && error.message) return { kind: 'unknown', detail: error.message }
  return { kind: 'unknown', detail: null }
}

export function nodeCapTone(state: string): NodeCapTone {
  if (state === 'applied') return 'applied'
  if (state === 'not_supported') return 'not_supported'
  return 'not_applied'
}

export function visibleTone(node: Pick<NodeCapStatus, 'state'>): NodeCapTone | null {
  return node.state == null ? null : nodeCapTone(node.state)
}

export function capCounts(perNode: readonly NodeCapStatus[]): Record<NodeCapTone, number> {
  const counts: Record<NodeCapTone, number> = { applied: 0, not_applied: 0, not_supported: 0 }
  for (const node of perNode) {
    const tone = visibleTone(node)
    if (tone !== null) counts[tone] += 1
  }
  return counts
}

export function uncappedBackends(perNode: readonly NodeCapStatus[]): string[] {
  return [...new Set(perNode.flatMap(node => node.uncapped_backends ?? []))].sort()
}

export function needsPolling(speed: UserSpeed | undefined | null): boolean {
  return !!speed && speed.per_node.some(node => visibleTone(node) === 'not_applied')
}

export function localizeReason(reason: string | null | undefined): ReasonView | null {
  if (!reason) return null
  const known = KNOWN_REASONS[reason]
  if (known) return { key: known }
  const mainCore = MAIN_CORE_REASON.exec(reason)
  if (mainCore) return { key: 'settings.speedLevels.reason.mainCore', core: mainCore[1] }
  return { text: reason }
}

export function levelSelectValue(levelId: number | null | undefined): string {
  return levelId == null ? UNLIMITED_VALUE : String(levelId)
}

export function parseLevelSelectValue(value: string): number | null | undefined {
  if (value === UNLIMITED_VALUE) return null
  if (!/^\d+$/.test(value)) return undefined
  const levelId = Number(value)
  return Number.isSafeInteger(levelId) && levelId >= 1 ? levelId : undefined
}

export function speedPermissions(admin: AdminDetails | null | undefined): SpeedPermissions {
  return {
    canListLevels: hasPermission(admin, 'nodes', 'read') || hasPermission(admin, 'users', 'read'),
    canManageLevels: hasPermission(admin, 'nodes', 'update'),
    canReadUserSpeed: hasPermission(admin, 'users', 'read'),
    canAssignLevel: hasPermission(admin, 'users', 'update'),
    canPickServers: hasPermission(admin, 'nodes', 'read_simple'),
    canPickConfigs: hasPermission(admin, 'hosts', 'read'),
  }
}
