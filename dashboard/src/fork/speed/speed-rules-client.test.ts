import { afterEach, beforeEach, describe, expect, it } from 'bun:test'
import { MutationObserver, QueryClient, type QueryKey } from '@tanstack/react-query'
import { describeSpeedError } from './speed-cap'
import { deleteSpeedLevel, speedLevelsKey, userSpeedKey } from './speed-client'
import { describeRuleError } from './speed-rule'
import { CONTRACT_PAYLOAD, jsonResponse, makeRule, mockFetch, pathOf } from './speed-rule-test-kit'
import {
  RULES_POLL_MS,
  RULES_SWITCHING_POLL_MS,
  absorbRuleMutation,
  absorbSpeedRule,
  createSpeedRule,
  deleteRuleMutation,
  deleteSpeedRule,
  getSpeedRule,
  listSpeedRules,
  rulesRefetchInterval,
  saveRuleMutation,
  saveSpeedRule,
  speedRulesKey,
  updateSpeedRule,
} from './speed-rules-client'

const fetchMock = mockFetch()
beforeEach(fetchMock.install)
afterEach(fetchMock.restore)

const calls = () => fetchMock.state.seen.map(entry => [entry.method, pathOf(entry.url)])
const bodyOf = (index: number) => JSON.parse(fetchMock.state.seen[index].body as string)

const seededClient = () => {
  const client = new QueryClient()
  client.setQueryData(speedRulesKey, { rules: [], max_rules: 64, panel_time: '2026-12-02T12:00:00+00:00' })
  client.setQueryData(speedLevelsKey, { levels: [], max_levels: 32 })
  client.setQueryData(userSpeedKey('alice'), { username: 'alice', level: null, down_mbps: null, up_mbps: null, cap_revision: null, per_node: [] })
  client.setQueryData(['/api/nodes'], [])
  return client
}

const invalidated = (client: QueryClient, key: QueryKey) => client.getQueryState(key)?.isInvalidated === true

describe('rule client wire format', () => {
  it('lists the rules with a GET on the fork path', async () => {
    await listSpeedRules()
    expect(calls()).toEqual([['GET', '/api/fork/speed-rules']])
  })

  it('reads one rule by id', async () => {
    await getSpeedRule(7)
    expect(calls()).toEqual([['GET', '/api/fork/speed-rules/7']])
  })

  it('creates a rule with exactly the contract body', async () => {
    await createSpeedRule(CONTRACT_PAYLOAD)
    expect(calls()).toEqual([['POST', '/api/fork/speed-rules']])
    expect(bodyOf(0)).toEqual(CONTRACT_PAYLOAD)
  })

  it('replaces a rule with a PUT of the full body and deletes it by id', async () => {
    await updateSpeedRule(7, { ...CONTRACT_PAYLOAD, enabled: false })
    await deleteSpeedRule(7)
    expect(calls()).toEqual([
      ['PUT', '/api/fork/speed-rules/7'],
      ['DELETE', '/api/fork/speed-rules/7'],
    ])
    expect(bodyOf(0)).toEqual({ ...CONTRACT_PAYLOAD, enabled: false })
  })

  it('previews and runs a move with dry_run', async () => {
    await absorbSpeedRule(7, true)
    await absorbSpeedRule(7, false)
    expect(calls()).toEqual([
      ['POST', '/api/fork/speed-rules/7/absorb'],
      ['POST', '/api/fork/speed-rules/7/absorb'],
    ])
    expect(bodyOf(0)).toEqual({ dry_run: true })
    expect(bodyOf(1)).toEqual({ dry_run: false })
  })

  it('saves a new rule with POST and an existing one with PUT', async () => {
    await saveSpeedRule({ ruleId: null, payload: CONTRACT_PAYLOAD })
    await saveSpeedRule({ ruleId: 9, payload: CONTRACT_PAYLOAD })
    expect(calls()).toEqual([
      ['POST', '/api/fork/speed-rules'],
      ['PUT', '/api/fork/speed-rules/9'],
    ])
  })

  it('sends the stored admin token', async () => {
    globalThis.localStorage.setItem('token', 'probe-token')
    await listSpeedRules()
    expect(fetchMock.state.seen[0].authorization).toBe('Bearer probe-token')
  })
})

describe('what a write refreshes', () => {
  it('a save refreshes the rule list, the levels and every user speed view, and nothing else', async () => {
    fetchMock.state.reply = () => jsonResponse(201, makeRule())
    const client = seededClient()
    await new MutationObserver(client, saveRuleMutation(client)).mutate({ ruleId: null, payload: CONTRACT_PAYLOAD })
    expect(invalidated(client, speedRulesKey)).toBe(true)
    expect(invalidated(client, speedLevelsKey)).toBe(true)
    expect(invalidated(client, userSpeedKey('alice'))).toBe(true)
    expect(invalidated(client, ['/api/nodes'])).toBe(false)
  })

  it('a failed save refreshes nothing', async () => {
    fetchMock.state.reply = () => jsonResponse(409, { detail: 'A speed rule with this name already exists' })
    const client = seededClient()
    await expect(new MutationObserver(client, saveRuleMutation(client)).mutate({ ruleId: null, payload: CONTRACT_PAYLOAD })).rejects.toBeDefined()
    expect(invalidated(client, speedRulesKey)).toBe(false)
  })

  it('a delete refreshes the lists even when the rule was already gone', async () => {
    fetchMock.state.reply = () => jsonResponse(404, { detail: 'Speed rule not found' })
    const client = seededClient()
    await expect(new MutationObserver(client, deleteRuleMutation(client)).mutate(7)).rejects.toBeDefined()
    expect(invalidated(client, speedRulesKey)).toBe(true)
    expect(invalidated(client, speedLevelsKey)).toBe(true)
    expect(invalidated(client, userSpeedKey('alice'))).toBe(true)
  })

  it('a real move refreshes the lists and a dry run refreshes nothing', async () => {
    fetchMock.state.reply = () => jsonResponse(200, { matching: 3, differing: 0, rule_active_now: true, uncapped_until_window_opens: false, moved: 0 })
    const previewClient = seededClient()
    await new MutationObserver(previewClient, absorbRuleMutation(previewClient)).mutate({ ruleId: 7, dryRun: true })
    expect(invalidated(previewClient, speedRulesKey)).toBe(false)
    expect(invalidated(previewClient, userSpeedKey('alice'))).toBe(false)

    const runClient = seededClient()
    await new MutationObserver(runClient, absorbRuleMutation(runClient)).mutate({ ruleId: 7, dryRun: false })
    expect(invalidated(runClient, speedRulesKey)).toBe(true)
    expect(invalidated(runClient, speedLevelsKey)).toBe(true)
    expect(invalidated(runClient, userSpeedKey('alice'))).toBe(true)
    expect(bodyOf(1)).toEqual({ dry_run: false })
  })

  it('polls every 30 seconds, and every 5 while a rule is switching', () => {
    expect(RULES_POLL_MS).toBe(30_000)
    expect(RULES_SWITCHING_POLL_MS).toBe(5_000)
    expect(rulesRefetchInterval(undefined)).toBe(RULES_POLL_MS)
    expect(rulesRefetchInterval({ rules: [makeRule()], max_rules: 64, panel_time: null })).toBe(RULES_POLL_MS)
    expect(rulesRefetchInterval({ rules: [makeRule({ active_now: false })], max_rules: 64, panel_time: null })).toBe(RULES_SWITCHING_POLL_MS)
  })
})

describe('real error answers', () => {
  it('a duplicate name on create reaches the caller as name_taken', async () => {
    fetchMock.state.reply = () => jsonResponse(409, { detail: 'A speed rule with this name already exists' })
    const caught = await createSpeedRule(CONTRACT_PAYLOAD).catch((error: unknown) => error)
    expect(describeRuleError(caught)).toEqual({ kind: 'name_taken' })
  })

  it('a missing group on create reaches the caller as a missing group', async () => {
    fetchMock.state.reply = () => jsonResponse(404, { detail: 'Group not found: 3' })
    const caught = await createSpeedRule(CONTRACT_PAYLOAD).catch((error: unknown) => error)
    expect(describeRuleError(caught)).toEqual({ kind: 'not_found', what: 'group' })
  })

  it('a level delete refused for users and rules carries both counts', async () => {
    fetchMock.state.reply = () => jsonResponse(409, { detail: 'The speed level is in use', users_using: 5, rules_using: 2 })
    const caught = await deleteSpeedLevel(9).catch((error: unknown) => error)
    expect(describeSpeedError(caught)).toEqual({ kind: 'in_use', usersUsing: 5, rulesUsing: 2 })
  })
})
