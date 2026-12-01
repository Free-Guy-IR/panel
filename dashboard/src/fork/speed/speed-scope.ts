import type { UserSpeed } from './speed-cap'

export interface SpeedScope {
  node_ids?: number[] | null
  inbound_tags?: string[] | null
}

export type ScopeMode = 'everywhere' | 'selected'

export interface ScopeDraft {
  mode: ScopeMode
  nodeIds: number[]
  inboundTags: string[]
  nodesRequired: boolean
  tagsRequired: boolean
}

export type ScopeError = 'scope_empty' | 'scope_no_servers' | 'scope_no_configs'

export interface ScopeHost {
  id?: number | null
  remark: string
  inbound_tag?: string | null
}

export interface HostOption {
  id: number
  remark: string
  inboundTag: string
  sharedWith: string[]
}

export interface AssignmentBody {
  level_id: number | null
  scope?: SpeedScope
}

export function isScopeMode(value: string): value is ScopeMode {
  return value === 'everywhere' || value === 'selected'
}

export const EVERYWHERE: ScopeDraft = { mode: 'everywhere', nodeIds: [], inboundTags: [], nodesRequired: false, tagsRequired: false }

const sortedNumbers = (values: readonly number[] | null | undefined) => [...new Set(values ?? [])].sort((a, b) => a - b)

const sortedTags = (values: readonly string[] | null | undefined) => [...new Set((values ?? []).filter(tag => tag !== ''))].sort()

export function scopeDraftFrom(scope: SpeedScope | null | undefined): ScopeDraft {
  const nodes = scope?.node_ids
  const tags = scope?.inbound_tags
  if (nodes == null && tags == null) return EVERYWHERE
  return {
    mode: 'selected',
    nodeIds: sortedNumbers(nodes),
    inboundTags: sortedTags(tags),
    nodesRequired: nodes != null && nodes.length === 0,
    tagsRequired: tags != null && tags.length === 0,
  }
}

export function scopeWarnings(scope: SpeedScope | null | undefined): { noServers: boolean; noConfigs: boolean } {
  return {
    noServers: Array.isArray(scope?.node_ids) && scope.node_ids.length === 0,
    noConfigs: Array.isArray(scope?.inbound_tags) && scope.inbound_tags.length === 0,
  }
}

export function scopePayload(draft: ScopeDraft): SpeedScope | undefined {
  if (draft.mode === 'everywhere') return undefined
  const payload: SpeedScope = {}
  const nodeIds = sortedNumbers(draft.nodeIds)
  const inboundTags = sortedTags(draft.inboundTags)
  if (nodeIds.length) payload.node_ids = nodeIds
  if (inboundTags.length) payload.inbound_tags = inboundTags
  return payload
}

export function scopeError(draft: ScopeDraft): ScopeError | null {
  if (draft.mode !== 'selected') return null
  if (draft.nodesRequired && !draft.nodeIds.length) return 'scope_no_servers'
  if (draft.tagsRequired && !draft.inboundTags.length) return 'scope_no_configs'
  if (!draft.nodeIds.length && !draft.inboundTags.length) return 'scope_empty'
  return null
}

export function toggleNode(draft: ScopeDraft, nodeId: number): ScopeDraft {
  const nodeIds = draft.nodeIds.includes(nodeId) ? draft.nodeIds.filter(id => id !== nodeId) : sortedNumbers([...draft.nodeIds, nodeId])
  return { ...draft, nodeIds }
}

export function toggleInboundTag(draft: ScopeDraft, tag: string): ScopeDraft {
  const inboundTags = draft.inboundTags.includes(tag) ? draft.inboundTags.filter(item => item !== tag) : sortedTags([...draft.inboundTags, tag])
  return { ...draft, inboundTags }
}

export function hostOptions(hosts: readonly ScopeHost[]): HostOption[] {
  const usable = hosts.filter((host): host is ScopeHost & { id: number; inbound_tag: string } => typeof host.id === 'number' && !!host.inbound_tag)
  return usable.map(host => ({
    id: host.id,
    remark: host.remark,
    inboundTag: host.inbound_tag,
    sharedWith: usable.filter(other => other.inbound_tag === host.inbound_tag && other.id !== host.id).map(other => other.remark),
  }))
}

export function assignmentBody(levelId: number | null, draft: ScopeDraft): AssignmentBody {
  if (levelId === null) return { level_id: null }
  const scope = scopePayload(draft)
  return scope === undefined ? { level_id: levelId } : { level_id: levelId, scope }
}

const meaning = (draft: ScopeDraft) => {
  if (draft.mode === 'everywhere') return 'all|all'
  const nodes = draft.nodeIds.length ? sortedNumbers(draft.nodeIds).join(',') : draft.nodesRequired ? 'none' : 'all'
  const tags = draft.inboundTags.length ? sortedTags(draft.inboundTags).join(',') : draft.tagsRequired ? 'none' : 'all'
  return `${nodes}|${tags}`
}

const sameDraft = (a: ScopeDraft, b: ScopeDraft) => meaning(a) === meaning(b)

export function assignmentChanged(current: UserSpeed, levelId: number | null, draft: ScopeDraft): boolean {
  const currentLevelId = current.level?.id ?? null
  if (currentLevelId !== levelId) return true
  if (levelId === null) return false
  return !sameDraft(scopeDraftFrom(current.scope), draft)
}
