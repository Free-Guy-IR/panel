import { describe, expect, it } from 'bun:test'
import {
  EVERYWHERE,
  assignmentBody,
  assignmentChanged,
  hostOptions,
  isScopeMode,
  scopeDraftFrom,
  scopeError,
  scopePayload,
  scopeWarnings,
  toggleInboundTag,
  toggleNode,
  type ScopeDraft,
} from './speed-scope'
import type { UserSpeed } from './speed-cap'

const selected = (nodeIds: number[], inboundTags: string[], nodesRequired = false, tagsRequired = false): ScopeDraft => ({
  mode: 'selected',
  nodeIds,
  inboundTags,
  nodesRequired,
  tagsRequired,
})

const speed = (overrides: Partial<UserSpeed>): UserSpeed => ({
  username: 'alice',
  level: { id: 2, name: 'Gold' },
  down_mbps: 10,
  up_mbps: null,
  cap_revision: 7,
  per_node: [],
  scope: null,
  ...overrides,
})

describe('scope draft from the server answer', () => {
  it('reads no scope and null fields as every server and every config', () => {
    expect(scopeDraftFrom(undefined)).toEqual(EVERYWHERE)
    expect(scopeDraftFrom(null)).toEqual(EVERYWHERE)
    expect(scopeDraftFrom({})).toEqual(EVERYWHERE)
    expect(scopeDraftFrom({ node_ids: null, inbound_tags: null })).toEqual(EVERYWHERE)
  })

  it('reads an empty server list as no server at all, never as every server', () => {
    expect(scopeDraftFrom({ node_ids: [], inbound_tags: null })).toEqual(selected([], [], true, false))
    expect(scopeDraftFrom({ node_ids: [], inbound_tags: ['trojan'] })).toEqual(selected([], ['trojan'], true, false))
    expect(scopeDraftFrom({ node_ids: [], inbound_tags: [] })).toEqual(selected([], [], true, true))
  })

  it('warns when the scope caps on no server or no config', () => {
    expect(scopeWarnings({ node_ids: [], inbound_tags: null })).toEqual({ noServers: true, noConfigs: false })
    expect(scopeWarnings({ node_ids: null, inbound_tags: [] })).toEqual({ noServers: false, noConfigs: true })
    expect(scopeWarnings({ node_ids: [1], inbound_tags: ['a'] })).toEqual({ noServers: false, noConfigs: false })
    expect(scopeWarnings(null)).toEqual({ noServers: false, noConfigs: false })
  })

  it('reads chosen servers and entry points, sorted and without repeats', () => {
    expect(scopeDraftFrom({ node_ids: [3, 1, 3] })).toEqual(selected([1, 3], []))
    expect(scopeDraftFrom({ inbound_tags: ['vless-ws', 'trojan', 'vless-ws'] })).toEqual(selected([], ['trojan', 'vless-ws']))
    expect(scopeDraftFrom({ node_ids: [2], inbound_tags: ['trojan'] })).toEqual(selected([2], ['trojan']))
  })
})

describe('scope payload', () => {
  it('sends no scope for every server and every config', () => {
    expect(scopePayload(EVERYWHERE)).toBeUndefined()
    expect(scopePayload({ ...EVERYWHERE, nodeIds: [4], inboundTags: ['x'] })).toBeUndefined()
  })

  it('sends only the lists that were chosen, sorted and without repeats', () => {
    expect(scopePayload(selected([2, 1, 2], []))).toEqual({ node_ids: [1, 2] })
    expect(scopePayload(selected([], ['b', 'a']))).toEqual({ inbound_tags: ['a', 'b'] })
    expect(scopePayload(selected([5], ['a']))).toEqual({ node_ids: [5], inbound_tags: ['a'] })
  })

  it('never sends an empty list, which the panel answers with 422', () => {
    expect(scopePayload(selected([], ['a']))).toEqual({ inbound_tags: ['a'] })
    expect(JSON.stringify(scopePayload(selected([1], [])))).not.toContain('[]')
  })

  it('keeps an emptied server list blocked until servers are chosen or the cap goes everywhere', () => {
    expect(scopeError(selected([], ['trojan'], true, false))).toBe('scope_no_servers')
    expect(scopeError(selected([3], ['trojan'], true, false))).toBeNull()
    expect(scopeError(selected([3], [], false, true))).toBe('scope_no_configs')
    expect(scopeError({ ...selected([], [], true, true), mode: 'everywhere' })).toBeNull()
  })

  it('refuses a selected scope with nothing chosen', () => {
    expect(scopeError(selected([], []))).toBe('scope_empty')
    expect(scopeError(selected([1], []))).toBeNull()
    expect(scopeError(selected([], ['a']))).toBeNull()
    expect(scopeError(EVERYWHERE)).toBeNull()
  })
})

describe('toggling servers and entry points', () => {
  it('adds and removes a server', () => {
    const once = toggleNode(selected([], []), 3)
    expect(once.nodeIds).toEqual([3])
    expect(toggleNode(once, 3).nodeIds).toEqual([])
  })

  it('adds and removes an entry point', () => {
    const once = toggleInboundTag(selected([], []), 'vless-ws')
    expect(once.inboundTags).toEqual(['vless-ws'])
    expect(toggleInboundTag(once, 'vless-ws').inboundTags).toEqual([])
  })
})

describe('configs as entry points', () => {
  it('keeps every host that has an entry point and groups them by it', () => {
    const options = hostOptions([
      { id: 1, remark: 'DE ws', inbound_tag: 'vless-ws' },
      { id: 2, remark: 'DE ws CDN', inbound_tag: 'vless-ws' },
      { id: 3, remark: 'Trojan', inbound_tag: 'trojan' },
      { id: 4, remark: 'orphan', inbound_tag: null },
      { id: 5, remark: 'blank', inbound_tag: '' },
    ])
    expect(options.map(option => [option.id, option.inboundTag])).toEqual([
      [1, 'vless-ws'],
      [2, 'vless-ws'],
      [3, 'trojan'],
    ])
    expect(options[0].sharedWith).toEqual(['DE ws CDN'])
    expect(options[1].sharedWith).toEqual(['DE ws'])
    expect(options[2].sharedWith).toEqual([])
  })
})

describe('assignment body', () => {
  it('clearing the level sends level_id null and never a scope', () => {
    expect(assignmentBody(null, selected([1], ['a']))).toEqual({ level_id: null })
  })

  it('a level on every server and config sends no scope', () => {
    expect(assignmentBody(5, EVERYWHERE)).toEqual({ level_id: 5 })
  })

  it('a level on chosen servers and configs sends that scope', () => {
    expect(assignmentBody(5, selected([2], ['vless-ws']))).toEqual({ level_id: 5, scope: { node_ids: [2], inbound_tags: ['vless-ws'] } })
  })
})

describe('assignment changes', () => {
  it('sees no change for the same level and the same scope', () => {
    expect(assignmentChanged(speed({}), 2, EVERYWHERE)).toBe(false)
    expect(assignmentChanged(speed({ scope: { node_ids: [1] } }), 2, selected([1], []))).toBe(false)
  })

  it('sees a change of level or of scope', () => {
    expect(assignmentChanged(speed({}), 3, EVERYWHERE)).toBe(true)
    expect(assignmentChanged(speed({}), 2, selected([1], []))).toBe(true)
    expect(assignmentChanged(speed({ scope: { node_ids: [1] } }), 2, EVERYWHERE)).toBe(true)
  })

  it('does not widen an emptied server list on an untouched save, and sees a newly chosen server', () => {
    const orphan = speed({ scope: { node_ids: [], inbound_tags: ['trojan'] } })
    const draft = scopeDraftFrom(orphan.scope)
    expect(assignmentChanged(orphan, 2, draft)).toBe(false)
    expect(assignmentChanged(orphan, 2, toggleNode(draft, 4))).toBe(true)
    expect(assignmentChanged(orphan, 2, { ...draft, nodesRequired: false })).toBe(true)
  })

  it('ignores the scope when there is and stays no level', () => {
    expect(assignmentChanged(speed({ level: null, down_mbps: null }), null, selected([1], []))).toBe(false)
    expect(assignmentChanged(speed({}), null, EVERYWHERE)).toBe(true)
  })
})

describe('scope mode values from the select', () => {
  it('accepts only the two modes, never the empty value a form reset sends', () => {
    expect(isScopeMode('everywhere')).toBe(true)
    expect(isScopeMode('selected')).toBe(true)
    expect(isScopeMode('')).toBe(false)
    expect(isScopeMode('unlimited')).toBe(false)
  })
})
