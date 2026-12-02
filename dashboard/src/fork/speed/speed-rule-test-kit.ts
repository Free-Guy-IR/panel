import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import i18next from 'i18next'
import { isValidElement, type ReactElement, type ReactNode } from 'react'
import { mergeForkLocale } from '@/fork/locales'
import type { Rule, RulePayload } from './speed-rule'

export type TestLanguage = 'en' | 'fa' | 'ru' | 'zh'

export const dashboardRoot = join(import.meta.dir, '..', '..', '..')

export const loadLocale = (lng: TestLanguage) => mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)

export async function makeI18n(lng: TestLanguage) {
  const instance = i18next.createInstance()
  await instance.init({ lng, fallbackLng: false, resources: { [lng]: { translation: loadLocale(lng) } }, interpolation: { escapeValue: true } })
  return instance
}

export const CONTRACT_PAYLOAD: RulePayload = {
  name: 'namah day',
  level_id: 4,
  group_ids: [3],
  scope: { node_ids: [27], inbound_tags: ['vmess-xhttp-canada'] },
  schedule: { mode: 'window', start: '08:00', end: '01:00', days: ['sat', 'sun', 'mon', 'tue', 'wed', 'thu', 'fri'], timezone: 'Asia/Tehran' },
  enabled: true,
}

export function makeRule(overrides: Partial<Rule> = {}): Rule {
  return {
    id: 7,
    name: 'namah day',
    level: { id: 4, name: 'Gold', down_mbps: 50, up_mbps: null },
    groups: [{ id: 3, name: 'namah' }],
    scope: { node_ids: [27], inbound_tags: ['vmess-xhttp-canada'] },
    schedule: { mode: 'window', start: '08:00', end: '01:00', days: ['sat', 'sun', 'mon', 'tue', 'wed', 'thu', 'fri'], timezone: 'Asia/Tehran' },
    enabled: true,
    active_now: true,
    active_applied: true,
    next_change_at: '2026-12-02T21:30:00Z',
    next_change_local: '2026-12-03T01:00:00+03:30',
    zone_error: null,
    members: 1609,
    overridden_by_personal: 12,
    warnings: [],
    state_revision: 1764660000000001,
    created_at: '2026-12-02T12:00:00Z',
    updated_at: '2026-12-02T12:00:00Z',
    ...overrides,
  }
}

export interface SeenRequest {
  url: string
  method: string
  body: string | null
  authorization: string | null
}

export const jsonResponse = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

export const pathOf = (url: string) => new URL(url, 'http://panel.invalid').pathname

export function mockFetch() {
  const realFetch = globalThis.fetch
  const realLocalStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const state: { seen: SeenRequest[]; reply: () => Response } = { seen: [], reply: () => jsonResponse(200, {}) }

  const install = () => {
    state.seen = []
    state.reply = () => jsonResponse(200, {})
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
      state.seen.push({
        url: typeof input === 'string' ? input : input instanceof URL ? input.href : (fromRequest as Request).url,
        method: (init?.method ?? fromRequest?.method ?? 'GET').toUpperCase(),
        body: rawBody === null ? null : String(rawBody),
        authorization: headers.get('authorization'),
      })
      return state.reply()
    }) as typeof fetch
  }

  const restore = () => {
    globalThis.fetch = realFetch
    if (realLocalStorage) Object.defineProperty(globalThis, 'localStorage', realLocalStorage)
    else delete (globalThis as { localStorage?: Storage }).localStorage
  }

  return { state, install, restore }
}

export type AnyElement = ReactElement<Record<string, unknown>>

export function elementsOf(node: ReactNode): AnyElement[] {
  const found: AnyElement[] = []
  const visit = (child: ReactNode) => {
    if (Array.isArray(child)) {
      child.forEach(visit)
      return
    }
    if (!isValidElement(child)) return
    const element = child as AnyElement
    found.push(element)
    visit(element.props.children as ReactNode)
  }
  visit(node)
  return found
}

export function byAction(node: ReactNode, action: string): AnyElement {
  const element = elementsOf(node).find(candidate => candidate.props['data-action'] === action)
  if (!element) throw new Error(`no element with data-action ${action}`)
  return element
}

export function hasAction(node: ReactNode, action: string): boolean {
  return elementsOf(node).some(candidate => candidate.props['data-action'] === action)
}

export function textOf(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(textOf).join('')
  if (isValidElement(node)) return textOf((node.props as { children?: ReactNode }).children)
  return ''
}

export function fakeEvent() {
  const event = { stopped: 0, stopPropagation: () => void (event.stopped += 1) }
  return event
}
