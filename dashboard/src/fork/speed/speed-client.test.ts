import { afterEach, beforeEach, describe, expect, it } from 'bun:test'
import { describeSpeedError } from './speed-cap'
import { assignUserSpeedLevel, createSpeedLevel, deleteSpeedLevel, getUserSpeed, listSpeedLevels, updateSpeedLevel } from './speed-client'

type Seen = { url: string; method: string; body: string | null; authorization: string | null }

const realFetch = globalThis.fetch
const realLocalStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
let seen: Seen[] = []
let reply: () => Response = () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })

beforeEach(() => {
  seen = []
  const store = new Map<string, string>()
  globalThis.localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, value),
    removeItem: (key: string) => void store.delete(key),
    clear: () => store.clear(),
    key: () => null,
    length: 0,
  } as Storage
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const fromRequest = input instanceof Request ? input : null
    const headers = new Headers(init?.headers ?? fromRequest?.headers)
    const rawBody = init?.body ?? null
    seen.push({
      url: typeof input === 'string' ? input : input instanceof URL ? input.href : (fromRequest as Request).url,
      method: (init?.method ?? fromRequest?.method ?? 'GET').toUpperCase(),
      body: rawBody === null ? null : String(rawBody),
      authorization: headers.get('authorization'),
    })
    return reply()
  }) as typeof fetch
})

afterEach(() => {
  globalThis.fetch = realFetch
  reply = () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })
  if (realLocalStorage) Object.defineProperty(globalThis, 'localStorage', realLocalStorage)
  else delete (globalThis as { localStorage?: Storage }).localStorage
})

const path = (url: string) => new URL(url, 'http://panel.invalid').pathname

describe('speed client wire format', () => {
  it('lists levels with a GET on the fork path', async () => {
    await listSpeedLevels()
    expect(seen).toHaveLength(1)
    expect(seen[0].method).toBe('GET')
    expect(path(seen[0].url)).toBe('/api/fork/speed-levels')
  })

  it('creates a level with the exact contract body, null upload included', async () => {
    await createSpeedLevel({ name: 'Gold', down_mbps: 10, up_mbps: null })
    expect(seen[0].method).toBe('POST')
    expect(path(seen[0].url)).toBe('/api/fork/speed-levels')
    expect(JSON.parse(seen[0].body as string)).toEqual({ name: 'Gold', down_mbps: 10, up_mbps: null })
  })

  it('edits and deletes a level by id', async () => {
    await updateSpeedLevel(4, { name: 'Gold', down_mbps: 20, up_mbps: 5 })
    await deleteSpeedLevel(4)
    expect(seen.map(entry => [entry.method, path(entry.url)])).toEqual([
      ['PUT', '/api/fork/speed-levels/4'],
      ['DELETE', '/api/fork/speed-levels/4'],
    ])
    expect(JSON.parse(seen[0].body as string)).toEqual({ name: 'Gold', down_mbps: 20, up_mbps: 5 })
  })

  it('assigns a level and clears it with level_id null', async () => {
    await assignUserSpeedLevel('alice', 3)
    await assignUserSpeedLevel('alice', null)
    expect(seen.map(entry => [entry.method, path(entry.url)])).toEqual([
      ['PUT', '/api/fork/users/alice/speed-level'],
      ['PUT', '/api/fork/users/alice/speed-level'],
    ])
    expect(JSON.parse(seen[0].body as string)).toEqual({ level_id: 3 })
    expect(JSON.parse(seen[1].body as string)).toEqual({ level_id: null })
  })

  it('assigns a level on chosen servers and configs with the scope in the body', async () => {
    await assignUserSpeedLevel('alice', 3, { node_ids: [1, 2], inbound_tags: ['vless-ws'] })
    expect(JSON.parse(seen[0].body as string)).toEqual({ level_id: 3, scope: { node_ids: [1, 2], inbound_tags: ['vless-ws'] } })
  })

  it('sends no scope key at all for every server and config', async () => {
    await assignUserSpeedLevel('alice', 3)
    expect(Object.keys(JSON.parse(seen[0].body as string))).toEqual(['level_id'])
  })

  it('reads a user speed with the username encoded', async () => {
    await getUserSpeed('a b/c')
    expect(seen[0].method).toBe('GET')
    expect(seen[0].url).toContain('/api/fork/users/a%20b%2Fc/speed')
  })

  it('sends the stored admin token', async () => {
    globalThis.localStorage.setItem('token', 'probe-token')
    await listSpeedLevels()
    expect(seen[0].authorization).toBe('Bearer probe-token')
  })
})

describe('a real 409 from the delete endpoint', () => {
  it('reaches the caller as the in-use count', async () => {
    reply = () =>
      new Response(JSON.stringify({ detail: 'The speed level is assigned to 5 user(s); move them to another level first', users_using: 5 }), {
        status: 409,
        headers: { 'content-type': 'application/json' },
      })
    let caught: unknown
    try {
      await deleteSpeedLevel(9)
    } catch (error) {
      caught = error
    }
    expect(caught).toBeDefined()
    expect(describeSpeedError(caught)).toEqual({ kind: 'in_use', usersUsing: 5 })
  })

  it('a duplicate name on create reaches the caller as name_taken', async () => {
    reply = () =>
      new Response(JSON.stringify({ detail: 'A speed level with this name already exists' }), {
        status: 409,
        headers: { 'content-type': 'application/json' },
      })
    let caught: unknown
    try {
      await createSpeedLevel({ name: 'Gold', down_mbps: 10, up_mbps: null })
    } catch (error) {
      caught = error
    }
    expect(describeSpeedError(caught)).toEqual({ kind: 'name_taken' })
  })
})
