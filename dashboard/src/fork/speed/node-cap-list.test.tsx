import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import i18next from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { mergeForkLocale } from '@/fork/locales'
import { NodeCapList } from './node-cap-list'
import type { NodeCapStatus } from './speed-cap'
import { deleteErrorDescription, formErrorMessage, speedErrorMessage } from './speed-messages'

const dashboardRoot = join(import.meta.dir, '..', '..', '..')

const makeI18n = async (lng: 'en' | 'fa') => {
  const instance = i18next.createInstance()
  const translation = mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)
  await instance.init({ lng, fallbackLng: 'en', resources: { [lng]: { translation } }, interpolation: { escapeValue: true } })
  return instance
}

const node = (overrides: Partial<NodeCapStatus>): NodeCapStatus => ({
  node_id: 1,
  node_name: 'de-1',
  state: 'applied',
  reason: null,
  confirmed_at: null,
  uncapped_backends: [],
  ...overrides,
})

const render = async (lng: 'en' | 'fa', perNode: NodeCapStatus[], levelAssigned = true) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <I18nextProvider i18n={i18n}>
      <NodeCapList perNode={perNode} levelAssigned={levelAssigned} />
    </I18nextProvider>,
  )
}

const mixed = [
  node({ node_id: 1, node_name: 'de-1', state: 'applied', uncapped_backends: [] }),
  node({ node_id: 2, node_name: 'nl-2', state: 'not_applied', reason: 'the node is not connected', uncapped_backends: ['wireguard'] }),
  node({
    node_id: 3,
    node_name: 'tr-3',
    state: 'not_supported',
    reason: "the node's main core is sing-box, which cannot enforce speed caps",
    uncapped_backends: ['sing-box'],
  }),
]

describe('per-node cap status', () => {
  it('shows each node with its state and the reason in English', async () => {
    const html = await render('en', mixed)
    expect(html).toContain('de-1')
    expect(html).toContain('nl-2')
    expect(html).toContain('tr-3')
    expect(html).toContain('Applied')
    expect(html).toContain('Not applied')
    expect(html).toContain('Not supported')
    expect(html).toContain('The node is not connected')
    expect(html).toContain('sing-box')
  })

  it('warns plainly which cores a cap does not reach', async () => {
    const html = await render('en', mixed)
    expect(html).toContain('Caps are not enforced on these cores')
    expect(html).toContain('sing-box, wireguard')
  })

  it('warns in Persian with the wording the owner asked for', async () => {
    const html = await render('fa', mixed)
    expect(html).toContain('روی این هسته‌ها سقف اعمال نمی‌شود')
    expect(html).toContain('sing-box, wireguard')
    expect(html).toContain('اعمال شده')
    expect(html).toContain('اعمال نشده')
    expect(html).toContain('پشتیبانی نمی‌شود')
  })

  it('shows no core warning when every node caps all of the user', async () => {
    const html = await render('en', [node({}), node({ node_id: 2, node_name: 'nl-2' })])
    expect(html).not.toContain('Caps are not enforced on these cores')
  })

  it('renders a hostile node name and reason as text', async () => {
    const html = await render('en', [node({ node_name: '<img src=x onerror=alert(1)>', state: 'not_applied', reason: '<script>alert(2)</script>' })])
    expect(html).not.toContain('<img')
    expect(html).not.toContain('<script')
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;')
    expect(html).toContain('&lt;script&gt;alert(2)&lt;/script&gt;')
  })

  it('says the cap removal is still on its way when no level is set', async () => {
    const html = await render('en', [node({ state: 'not_applied', reason: 'the cap removal has not reached this node yet' })], false)
    expect(html).toContain('The cap was removed')
  })

  it('shows a node whose details are hidden by its id and says the details are not visible', async () => {
    const html = await render('en', [node({ node_id: 7, node_name: null, state: null, reason: null, confirmed_at: null, uncapped_backends: null })])
    expect(html).toContain('#7')
    expect(html).toContain('Node details are not visible to you')
    expect(html).not.toContain('Not applied')
    expect(html).not.toContain('Applied')
  })

  it('says there are no nodes when the list is empty', async () => {
    const html = await render('en', [])
    expect(html).toContain('There are no nodes')
  })
})

describe('speed error messages', () => {
  it('says how many users still use a level, in English', async () => {
    const i18n = await makeI18n('en')
    expect(speedErrorMessage(i18n.t, { kind: 'in_use', usersUsing: 3 })).toBe('3 users use this level')
    expect(speedErrorMessage(i18n.t, { kind: 'in_use', usersUsing: 1 })).toBe('1 user uses this level')
  })

  it('says how many users still use a level, in Persian', async () => {
    const i18n = await makeI18n('fa')
    expect(speedErrorMessage(i18n.t, { kind: 'in_use', usersUsing: 3 })).toBe('3 کاربر از این سطح استفاده می‌کنند')
    expect(speedErrorMessage(i18n.t, { kind: 'in_use', usersUsing: 1 })).toBe('1 کاربر از این سطح استفاده می‌کنند')
  })

  it('turns a 409 on delete into the in-use count and what to do next', async () => {
    const en = await makeI18n('en')
    expect(deleteErrorDescription(en.t, { kind: 'in_use', usersUsing: 3 })).toBe('3 users use this level. Move them to another level or to no limit first.')
    const fa = await makeI18n('fa')
    expect(deleteErrorDescription(fa.t, { kind: 'in_use', usersUsing: 3 })).toBe('3 کاربر از این سطح استفاده می‌کنند. اول آن‌ها را به سطح دیگری یا «بدون محدودیت» منتقل کنید.')
    expect(deleteErrorDescription(en.t, { kind: 'not_found', what: 'level' })).toBe('This speed level no longer exists.')
  })

  it('gives every error kind a real sentence in both languages', async () => {
    for (const lng of ['en', 'fa'] as const) {
      const i18n = await makeI18n(lng)
      const kinds = [
        { kind: 'name_taken' },
        { kind: 'too_many' },
        { kind: 'level_removed' },
        { kind: 'not_found', what: 'level' },
        { kind: 'not_found', what: 'user' },
        { kind: 'not_found', what: 'unknown' },
        { kind: 'not_found', what: 'node' },
        { kind: 'unknown_tag', detail: null },
        { kind: 'bad_request', detail: null },
        { kind: 'forbidden' },
        { kind: 'invalid', detail: null },
        { kind: 'conflict', detail: null },
        { kind: 'unknown', detail: null },
      ] as const
      for (const error of kinds) {
        const text = speedErrorMessage(i18n.t, error)
        expect(text.length).toBeGreaterThan(0)
        expect(text).not.toContain('settings.speedLevels')
      }
    }
  })

  it('names the limits in the form errors', async () => {
    const i18n = await makeI18n('en')
    expect(formErrorMessage(i18n.t, 'mbps_out_of_range')).toBe('Enter a value from 1 to 10000 Mbit/s.')
    expect(formErrorMessage(i18n.t, 'too_many_levels')).toBe('At most 32 speed levels can exist.')
    expect(formErrorMessage(i18n.t, 'name_too_long')).toBe('The name can be at most 64 characters.')
  })
})
