import { describe, expect, it } from 'bun:test'
import type { AdminDetails } from '@/service/api'
import {
  MAX_LEVEL_MBPS,
  MAX_SPEED_LEVELS,
  UNLIMITED_VALUE,
  capCounts,
  describeSpeedError,
  levelSelectValue,
  localizeReason,
  needsPolling,
  nodeCapTone,
  parseLevelSelectValue,
  speedPermissions,
  uncappedBackends,
  validateLevelForm,
  visibleTone,
  type NodeCapStatus,
} from './speed-cap'

const levels = [
  { id: 1, name: 'Bronze' },
  { id: 2, name: 'Gold' },
]

const node = (overrides: Partial<NodeCapStatus>): NodeCapStatus => ({
  node_id: 1,
  node_name: 'de-1',
  state: 'applied',
  reason: null,
  confirmed_at: null,
  uncapped_backends: [],
  ...overrides,
})

describe('validateLevelForm', () => {
  it('trims the name and turns an empty upload into an uncapped upload', () => {
    expect(validateLevelForm({ name: '  Silver ', down: '10', up: '' }, { levels })).toEqual({
      ok: true,
      payload: { name: 'Silver', down_mbps: 10, up_mbps: null },
    })
  })

  it('keeps an upload cap when one is given', () => {
    expect(validateLevelForm({ name: 'Silver', down: '20', up: '5' }, { levels })).toEqual({
      ok: true,
      payload: { name: 'Silver', down_mbps: 20, up_mbps: 5 },
    })
  })

  it('accepts the bounds 1 and 10000 for both directions', () => {
    expect(validateLevelForm({ name: 'a', down: '1', up: '1' }, { levels })).toMatchObject({ ok: true })
    expect(validateLevelForm({ name: 'a', down: String(MAX_LEVEL_MBPS), up: String(MAX_LEVEL_MBPS) }, { levels })).toMatchObject({ ok: true })
  })

  it('rejects a download cap outside 1..10000', () => {
    expect(validateLevelForm({ name: 'a', down: '0', up: '' }, { levels })).toEqual({ ok: false, errors: { down: 'mbps_out_of_range' } })
    expect(validateLevelForm({ name: 'a', down: '10001', up: '' }, { levels })).toEqual({ ok: false, errors: { down: 'mbps_out_of_range' } })
    expect(validateLevelForm({ name: 'a', down: '99999999999999999999', up: '' }, { levels })).toEqual({ ok: false, errors: { down: 'mbps_out_of_range' } })
  })

  it('requires a download cap', () => {
    expect(validateLevelForm({ name: 'a', down: '  ', up: '' }, { levels })).toEqual({ ok: false, errors: { down: 'mbps_required' } })
  })

  it('rejects anything that is not a whole number of Mbit/s', () => {
    for (const down of ['10.5', '1e3', '-5', '+5', '0x10', 'ten', '1 0']) {
      expect(validateLevelForm({ name: 'a', down, up: '' }, { levels })).toEqual({ ok: false, errors: { down: 'mbps_not_integer' } })
    }
  })

  it('rejects an upload cap outside 1..10000 or not whole', () => {
    expect(validateLevelForm({ name: 'a', down: '10', up: '0' }, { levels })).toEqual({ ok: false, errors: { up: 'mbps_out_of_range' } })
    expect(validateLevelForm({ name: 'a', down: '10', up: '10001' }, { levels })).toEqual({ ok: false, errors: { up: 'mbps_out_of_range' } })
    expect(validateLevelForm({ name: 'a', down: '10', up: '2.5' }, { levels })).toEqual({ ok: false, errors: { up: 'mbps_not_integer' } })
  })

  it('reads Persian and Arabic-Indic digits', () => {
    expect(validateLevelForm({ name: 'a', down: '۱۰', up: '٢٠' }, { levels })).toEqual({
      ok: true,
      payload: { name: 'a', down_mbps: 10, up_mbps: 20 },
    })
  })

  it('requires a name and caps it at 64 characters counted as the server counts them', () => {
    expect(validateLevelForm({ name: '   ', down: '10', up: '' }, { levels })).toEqual({ ok: false, errors: { name: 'name_required' } })
    expect(validateLevelForm({ name: 'x'.repeat(65), down: '10', up: '' }, { levels })).toEqual({ ok: false, errors: { name: 'name_too_long' } })
    expect(validateLevelForm({ name: 'x'.repeat(64), down: '10', up: '' }, { levels })).toMatchObject({ ok: true })
    expect(validateLevelForm({ name: '🚀'.repeat(64), down: '10', up: '' }, { levels })).toMatchObject({ ok: true })
  })

  it('refuses a name another level already has, ignoring case and spaces', () => {
    expect(validateLevelForm({ name: ' gold ', down: '10', up: '' }, { levels })).toEqual({ ok: false, errors: { name: 'name_taken' } })
  })

  it('lets a level keep its own name when it is edited', () => {
    expect(validateLevelForm({ name: 'GOLD', down: '30', up: '' }, { levels, editingId: 2 })).toEqual({
      ok: true,
      payload: { name: 'GOLD', down_mbps: 30, up_mbps: null },
    })
  })

  it('refuses a 33rd level but still allows editing at the limit', () => {
    const full = Array.from({ length: MAX_SPEED_LEVELS }, (_, index) => ({ id: index + 1, name: `L${index + 1}` }))
    expect(validateLevelForm({ name: 'new', down: '10', up: '' }, { levels: full })).toEqual({ ok: false, errors: { form: 'too_many_levels' } })
    expect(validateLevelForm({ name: 'L1', down: '15', up: '' }, { levels: full, editingId: 1 })).toMatchObject({ ok: true })
  })

  it('honours a smaller limit reported by the server', () => {
    expect(validateLevelForm({ name: 'new', down: '10', up: '' }, { levels, maxLevels: 2 })).toEqual({ ok: false, errors: { form: 'too_many_levels' } })
  })

  it('reports every field error at once', () => {
    expect(validateLevelForm({ name: '', down: 'x', up: '0' }, { levels })).toEqual({
      ok: false,
      errors: { name: 'name_required', down: 'mbps_not_integer', up: 'mbps_out_of_range' },
    })
  })
})

describe('describeSpeedError', () => {
  it('maps a 409 carrying users_using to the in-use count', () => {
    expect(describeSpeedError({ status: 409, data: { detail: 'The speed level is assigned to 3 user(s); move them to another level first', users_using: 3 } })).toEqual({
      kind: 'in_use',
      usersUsing: 3,
    })
  })

  it('reads the status from statusCode or the response as ofetch exposes it', () => {
    expect(describeSpeedError({ statusCode: 409, data: { users_using: 7 } })).toEqual({ kind: 'in_use', usersUsing: 7 })
    expect(describeSpeedError({ response: { status: 409 }, data: { users_using: 1 } })).toEqual({ kind: 'in_use', usersUsing: 1 })
  })

  it('maps the other 409 answers of the speed router', () => {
    expect(describeSpeedError({ status: 409, data: { detail: 'A speed level with this name already exists' } })).toEqual({ kind: 'name_taken' })
    expect(describeSpeedError({ status: 409, data: { detail: 'At most 32 speed levels can exist' } })).toEqual({ kind: 'too_many' })
    expect(describeSpeedError({ status: 409, data: { detail: 'The speed level was removed while it was being assigned' } })).toEqual({ kind: 'level_removed' })
    expect(describeSpeedError({ status: 409, data: { detail: 'something new' } })).toEqual({ kind: 'conflict', detail: 'something new' })
  })

  it('tells a missing level from a missing user', () => {
    expect(describeSpeedError({ status: 404, data: { detail: 'Speed level not found' } })).toEqual({ kind: 'not_found', what: 'level' })
    expect(describeSpeedError({ status: 404, data: { detail: 'User not found' } })).toEqual({ kind: 'not_found', what: 'user' })
    expect(describeSpeedError({ status: 404, data: {} })).toEqual({ kind: 'not_found', what: 'unknown' })
  })

  it('tells a missing server and an unknown entry point apart from other errors', () => {
    expect(describeSpeedError({ status: 404, data: { detail: 'Node 99 not found' } })).toEqual({ kind: 'not_found', what: 'node' })
    expect(describeSpeedError({ status: 400, data: { detail: "Unknown inbound tag 'vless-x'" } })).toEqual({ kind: 'unknown_tag', detail: "Unknown inbound tag 'vless-x'" })
    expect(describeSpeedError({ status: 400, data: { detail: 'something else' } })).toEqual({ kind: 'bad_request', detail: 'something else' })
  })

  it('maps 403, 422 and anything else', () => {
    expect(describeSpeedError({ status: 403, data: { detail: 'Permission denied' } })).toEqual({ kind: 'forbidden' })
    expect(describeSpeedError({ status: 422, data: { detail: [{ msg: 'Input should be less than or equal to 10000' }, { msg: 'Field required' }] } })).toEqual({
      kind: 'invalid',
      detail: 'Input should be less than or equal to 10000; Field required',
    })
    expect(describeSpeedError({ status: 500, data: { detail: 'boom' } })).toEqual({ kind: 'unknown', detail: 'boom' })
    expect(describeSpeedError(new Error('network down'))).toEqual({ kind: 'unknown', detail: 'network down' })
    expect(describeSpeedError(undefined)).toEqual({ kind: 'unknown', detail: null })
  })

  it('never reads a non-numeric users_using as a count', () => {
    expect(describeSpeedError({ status: 409, data: { users_using: 'many', detail: 'x' } })).toEqual({ kind: 'conflict', detail: 'x' })
  })
})

describe('per-node state', () => {
  it('shows applied only for the exact applied state', () => {
    expect(nodeCapTone('applied')).toBe('applied')
    expect(nodeCapTone('not_applied')).toBe('not_applied')
    expect(nodeCapTone('not_supported')).toBe('not_supported')
    expect(nodeCapTone('Applied')).toBe('not_applied')
    expect(nodeCapTone('')).toBe('not_applied')
  })

  it('counts nodes per state', () => {
    expect(capCounts([node({ state: 'applied' }), node({ state: 'not_applied' }), node({ state: 'not_supported' }), node({ state: 'weird' })])).toEqual({
      applied: 1,
      not_applied: 2,
      not_supported: 1,
    })
  })

  it('collects the uncapped backends of every node once, sorted', () => {
    expect(
      uncappedBackends([node({ uncapped_backends: ['wireguard', 'sing-box'] }), node({ node_id: 2, uncapped_backends: ['sing-box', 'l2tp'] }), node({ node_id: 3, uncapped_backends: [] })]),
    ).toEqual(['l2tp', 'sing-box', 'wireguard'])
    expect(uncappedBackends([node({})])).toEqual([])
    expect(uncappedBackends([])).toEqual([])
  })

  it('never polls or shows a state for a node whose details are hidden from the admin', () => {
    const hidden = node({ node_name: null, state: null, reason: null, confirmed_at: null, uncapped_backends: null })
    expect(visibleTone(hidden)).toBeNull()
    expect(visibleTone(node({ state: 'applied' }))).toBe('applied')
    expect(needsPolling({ username: 'u', level: null, down_mbps: null, up_mbps: null, cap_revision: null, per_node: [hidden] })).toBe(false)
    expect(capCounts([hidden, node({ state: 'applied' })])).toEqual({ applied: 1, not_applied: 0, not_supported: 0 })
    expect(uncappedBackends([hidden, node({ uncapped_backends: ['sing-box'] })])).toEqual(['sing-box'])
  })

  it('keeps polling only while some node has not applied the cap', () => {
    const speed = (per_node: NodeCapStatus[]) => ({ username: 'u', level: null, down_mbps: null, up_mbps: null, cap_revision: null, per_node })
    expect(needsPolling(undefined)).toBe(false)
    expect(needsPolling(speed([]))).toBe(false)
    expect(needsPolling(speed([node({ state: 'applied' }), node({ state: 'not_supported' })]))).toBe(false)
    expect(needsPolling(speed([node({ state: 'applied' }), node({ state: 'not_applied' })]))).toBe(true)
  })
})

describe('localizeReason', () => {
  it('names the known server reasons by key', () => {
    expect(localizeReason('the node is not connected')).toEqual({ key: 'settings.speedLevels.reason.nodeNotConnected' })
    expect(localizeReason('the node has not confirmed this cap yet')).toEqual({ key: 'settings.speedLevels.reason.notConfirmed' })
    expect(localizeReason('the cap removal has not reached this node yet')).toEqual({ key: 'settings.speedLevels.reason.removalPending' })
    expect(localizeReason("the node's main core is sing-box, which cannot enforce speed caps")).toEqual({
      key: 'settings.speedLevels.reason.mainCore',
      core: 'sing-box',
    })
  })

  it('leaves any other reason as the server wrote it', () => {
    expect(localizeReason('xray rejected the entry')).toEqual({ text: 'xray rejected the entry' })
    expect(localizeReason(null)).toBeNull()
    expect(localizeReason('')).toBeNull()
  })
})

describe('level selection', () => {
  it('round-trips a level id and the unlimited choice', () => {
    expect(levelSelectValue(null)).toBe(UNLIMITED_VALUE)
    expect(levelSelectValue(undefined)).toBe(UNLIMITED_VALUE)
    expect(levelSelectValue(7)).toBe('7')
    expect(parseLevelSelectValue(UNLIMITED_VALUE)).toBeNull()
    expect(parseLevelSelectValue('7')).toBe(7)
  })

  it('never reads an unknown value as unlimited', () => {
    for (const value of ['', '0', '-1', '1.5', 'abc']) {
      expect(parseLevelSelectValue(value)).toBeUndefined()
    }
  })
})

describe('speedPermissions', () => {
  const admin = (permissions: Record<string, Record<string, unknown>>, extra: Record<string, unknown> = {}) =>
    ({ username: 'a', role: { is_owner: false, permissions }, ...extra }) as unknown as AdminDetails

  const none = { canListLevels: false, canManageLevels: false, canReadUserSpeed: false, canAssignLevel: false, canPickServers: false, canPickConfigs: false }

  it('gives an owner everything', () => {
    expect(speedPermissions({ username: 'o', role: { is_owner: true, permissions: {} } } as unknown as AdminDetails)).toEqual({
      canListLevels: true,
      canManageLevels: true,
      canReadUserSpeed: true,
      canAssignLevel: true,
      canPickServers: true,
      canPickConfigs: true,
    })
  })

  it('lists levels with nodes.read or users.read and manages them only with nodes.update', () => {
    expect(speedPermissions(admin({ users: { read: true } }))).toEqual({ ...none, canListLevels: true, canReadUserSpeed: true })
    expect(speedPermissions(admin({ nodes: { read: true, update: true } }))).toEqual({ ...none, canListLevels: true, canManageLevels: true })
    expect(speedPermissions(admin({ users: { read: { scope: 1 }, update: { scope: 1 } } }))).toEqual({
      ...none,
      canListLevels: true,
      canReadUserSpeed: true,
      canAssignLevel: true,
    })
  })

  it('shows the server picker only with nodes.read_simple and the config picker only with hosts.read, like their endpoints', () => {
    expect(speedPermissions(admin({ users: { read: true, update: true }, nodes: { read_simple: true } }))).toEqual({
      ...none,
      canListLevels: true,
      canReadUserSpeed: true,
      canAssignLevel: true,
      canPickServers: true,
    })
    expect(speedPermissions(admin({ users: { read: true, update: true }, hosts: { read: true } }))).toEqual({
      ...none,
      canListLevels: true,
      canReadUserSpeed: true,
      canAssignLevel: true,
      canPickConfigs: true,
    })
    expect(speedPermissions(admin({ users: { read: true, update: true }, nodes: { read_simple: { scope: 0 } } })).canPickServers).toBe(false)
  })

  it('denies writes to a limited admin and everything to nobody', () => {
    expect(speedPermissions(admin({ nodes: { read: true, update: true, read_simple: true }, users: { read: true, update: true }, hosts: { read: true } }, { is_limited: true }))).toEqual({
      ...none,
      canListLevels: true,
      canReadUserSpeed: true,
      canPickServers: true,
      canPickConfigs: true,
    })
    expect(speedPermissions(null)).toEqual(none)
  })
})
