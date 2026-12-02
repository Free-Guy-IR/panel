import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import i18next from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { mergeForkLocale } from '@/fork/locales'
import { NodeCapList } from './node-cap-list'
import type { NodeCapStatus } from './speed-cap'
import type { UserRuleRef } from './speed-rule'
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
    reason: "the node's main core is openvpn, which cannot enforce speed caps",
    uncapped_backends: ['openvpn'],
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
    expect(html).toContain('openvpn')
  })

  it('warns plainly which cores a cap does not reach', async () => {
    const html = await render('en', mixed)
    expect(html).toContain('Caps are not enforced on these cores')
    expect(html).toContain('openvpn, wireguard')
  })

  it('warns in Persian with the wording the owner asked for', async () => {
    const html = await render('fa', mixed)
    expect(html).toContain('روی این هسته‌ها سقف اعمال نمی‌شود')
    expect(html).toContain('openvpn, wireguard')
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

const governing: UserRuleRef[] = [
  { id: 7, name: 'namah day', active_now: true, active_applied: true, next_change_at: null, overridden: false },
  { id: 8, name: 'arzan all day', active_now: true, active_applied: true, next_change_at: null, overridden: false },
]

const renderWithRules = async (lng: 'en' | 'fa', perNode: NodeCapStatus[]) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <I18nextProvider i18n={i18n}>
      <NodeCapList perNode={perNode} levelAssigned rules={governing} />
    </I18nextProvider>,
  )
}

const combined = node({
  node_id: 27,
  node_name: 'Canada',
  effective: { down_mbps: 20, up_mbps: null, inbound_tags: ['vless-ws', 'vmess-xhttp-canada'] },
  from_rules: [7, 8],
  warnings: ['stricter', 'shared'],
})

describe('the cap in force on each node from group rules', () => {
  it('shows the effective cap, its configs and the rules it comes from', async () => {
    const html = await renderWithRules('en', [combined])
    expect(html).toContain('In force here')
    expect(html).toMatch(/data-effective="27"[^>]*>/)
    expect(html).toContain('20 Mbit/s')
    expect(html).toContain('Unlimited')
    expect(html).toContain('vless-ws, vmess-xhttp-canada')
    expect(html).toContain('From rules')
    expect(html).toContain('namah day')
    expect(html).toContain('arzan all day')
  })

  it('warns plainly when the node combined rules more strictly and when configs share one cap', async () => {
    const en = await renderWithRules('en', [combined])
    expect(en).toContain('data-merge-warning="stricter"')
    expect(en).toContain('Stricter than one of the rules')
    expect(en).toContain('data-merge-warning="shared"')
    expect(en).toContain('these configs share one cap')
    const fa = await renderWithRules('fa', [combined])
    expect(fa).toContain('سخت‌تر از یکی از قوانین')
    expect(fa).toContain('یک سقف مشترک دارند')
  })

  it('says every config when the cap covers every entry point', async () => {
    const html = await renderWithRules('en', [node({ effective: { down_mbps: 50, up_mbps: 10, inbound_tags: [] }, from_rules: [7], warnings: [] })])
    expect(html).toContain('all configs')
    expect(html).toContain('10 Mbit/s')
    expect(html).not.toContain('data-merge-warning')
  })

  it('says there is no cap here when no active rule covers the node now', async () => {
    const html = await renderWithRules('en', [node({ effective: null, from_rules: [], warnings: [] })])
    expect(html).toContain('No cap here right now')
    expect(html).not.toContain('In force here')
  })

  it('shows no cap line for a node whose details are hidden', async () => {
    const html = await renderWithRules('en', [node({ node_id: 7, node_name: null, state: null, reason: null, confirmed_at: null, uncapped_backends: null, effective: null, from_rules: null, warnings: null })])
    expect(html).not.toContain('No cap here right now')
    expect(html).not.toContain('In force here')
  })

  it('shows a rule it cannot name by its id', async () => {
    const html = await renderWithRules('en', [node({ effective: { down_mbps: 20, up_mbps: null, inbound_tags: null }, from_rules: [99], warnings: [] })])
    expect(html).toContain('#99')
  })
})
