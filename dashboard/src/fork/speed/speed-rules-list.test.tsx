import { describe, expect, it } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import type { Rule } from './speed-rule'
import { makeI18n, makeRule, type TestLanguage } from './speed-rule-test-kit'
import { RulesListView } from './speed-rules-list'

const render = async (lng: TestLanguage, rules: Rule[], options: { canManage?: boolean; panelTime?: string | null } = {}) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <I18nextProvider i18n={i18n}>
        <RulesListView
          rules={rules}
          panelTime={options.panelTime === undefined ? '2026-12-02T12:00:00+00:00' : options.panelTime}
          nodeNames={new Map([[27, 'Canada']])}
          canManage={options.canManage ?? false}
          canAbsorb={false}
          onEdit={() => undefined}
        />
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

const statusesOf = (html: string) => [...html.matchAll(/data-status="([a-z_]+)"/g)].map(match => match[1])

describe('group rule list', () => {
  it('shows the level with its caps, the groups, servers, configs, members and overridden members', async () => {
    const html = await render('en', [makeRule()])
    expect(html).toContain('namah day')
    expect(html).toContain('Gold')
    expect(html).toContain('50 Mbit/s')
    expect(html).toContain('Unlimited')
    expect(html).toContain('namah')
    expect(html).toContain('Canada')
    expect(html).toContain('vmess-xhttp-canada')
    expect(html).toMatch(/data-count="members"[^>]*>1609</)
    expect(html).toMatch(/data-count="overridden"[^>]*>12</)
    expect(html).toContain('Members with a personal level')
  })

  it('shows the window with the next day, the days and the zone', async () => {
    const html = await render('en', [makeRule()])
    expect(html).toContain('from 08:00 to 01:00 the next day')
    expect(html).toContain('Every day')
    expect(html).not.toContain('data-day=')
    expect(html).toContain('Asia/Tehran')
  })

  it('names the chosen days when the rule does not run every day', async () => {
    const html = await render('en', [makeRule({ schedule: { mode: 'window', start: '08:00', end: '20:00', days: ['sat', 'sun', 'mon', 'tue', 'wed'], timezone: 'Asia/Tehran' } })])
    expect(html).toContain('from 08:00 to 20:00')
    expect(html).not.toContain('the next day')
    expect([...html.matchAll(/data-day="([a-z]+)"/g)].map(match => match[1])).toEqual(['sat', 'sun', 'mon', 'tue', 'wed'])
    expect(html).toMatch(/data-day="sat"[^>]*>Sat</)
    expect(html).not.toContain('Every day')
  })

  it('marks an active rule «فعال است» and an inactive one «غیرفعال»', async () => {
    const html = await render('fa', [makeRule(), makeRule({ id: 8, name: 'night', active_now: false, active_applied: false })])
    expect(statusesOf(html)).toEqual(['active', 'inactive'])
    expect(html).toContain('فعال است')
    expect(html).toContain('غیرفعال')
    expect(html).not.toContain('در حال تغییر')
  })

  it('shows «در حال تغییر» while the panel is applying a boundary', async () => {
    const html = await render('fa', [makeRule({ active_now: false, active_applied: true })])
    expect(statusesOf(html)).toEqual(['inactive', 'switching'])
    expect(html).toContain('در حال تغییر')
  })

  it('shows the next change in the rule zone with the panel time in that zone beside it', async () => {
    const html = await render('en', [makeRule()])
    expect(html).toContain('Next change')
    expect(html).toMatch(/data-time="next-change"[^>]*>2026-12-03 01:00</)
    expect(html).toContain('Panel time now')
    expect(html).toMatch(/data-time="panel"[^>]*>2026-12-02 15:30</)
  })

  it('says a paused rule caps nobody, and shows no next change for it', async () => {
    const html = await render('en', [makeRule({ enabled: false, active_now: false, active_applied: false, next_change_at: null, next_change_local: null, warnings: [{ kind: 'paused' }] })])
    expect(statusesOf(html)).toEqual(['inactive', 'paused'])
    expect(html).toContain('Paused: the rule caps nobody until it is resumed.')
    expect(html).toContain('No change is scheduled')
  })

  it('says when the rule zone cannot be loaded and shows the state as unknown', async () => {
    const html = await render('en', [
      makeRule({
        active_now: null,
        next_change_at: null,
        next_change_local: null,
        zone_error: "the time zone 'Mars/Olympus' cannot be loaded",
        schedule: { mode: 'window', start: '08:00', end: '01:00', days: ['sat'], timezone: 'Mars/Olympus' },
        warnings: [{ kind: 'zone_error' }],
      }),
    ])
    expect(statusesOf(html)).toEqual(['unknown'])
    expect(html).toContain('Unknown')
    expect(html).toContain('The rule&#x27;s time zone cannot be loaded')
    expect(html).toContain('Mars/Olympus')
  })

  it('names the overlapping rule, deleted servers, unknown configs and empty groups in plain words', async () => {
    const html = await render('en', [
      makeRule({
        warnings: [
          { kind: 'overlaps', rule_id: 8, node_ids: [27], tags: ['vless-ws'] },
          { kind: 'no_servers' },
          { kind: 'unknown_tags', tags: ['gone-tag'] },
          { kind: 'no_groups' },
          { kind: 'no_members' },
        ],
      }),
      makeRule({ id: 8, name: 'namah night' }),
    ])
    expect(html).toContain('Overlaps with another rule; where both apply, the lower cap wins:')
    expect(html).toContain('namah night')
    expect(html).toContain('vless-ws')
    expect(html).toContain('Every server chosen for this rule was deleted, so it applies on no server.')
    expect(html).toContain('These configs are on no server now:')
    expect(html).toContain('gone-tag')
    expect(html).toContain('This rule has no group left, so it caps nobody.')
    expect(html).toContain('The rule&#x27;s groups have no members right now.')
  })

  it('shows Always and no next change for a rule without a window', async () => {
    const html = await render('fa', [makeRule({ schedule: { mode: 'always', timezone: 'Asia/Tehran' }, next_change_at: null, next_change_local: null })])
    expect(html).toContain('همیشه')
    expect(html).not.toContain('data-time="next-change"')
  })

  it('shows every server and config for a rule with no scope, and no server when every chosen one was deleted', async () => {
    expect(await render('en', [makeRule({ scope: null })])).toContain('All servers')
    expect(await render('en', [makeRule({ scope: null })])).toContain('All configs')
    expect(await render('en', [makeRule({ scope: { node_ids: [], inbound_tags: null } })])).toContain('No server')
  })

  it('shows a group whose name the admin may not read by its id, and a server without a known name by its id', async () => {
    const html = await render('en', [makeRule({ groups: [{ id: 5, name: null }], scope: { node_ids: [31], inbound_tags: null } })])
    expect(html).toContain('#5')
    expect(html).toContain('#31')
  })

  it('renders hostile names as text', async () => {
    const html = await render('en', [makeRule({ name: '<img src=x onerror=alert(1)>', groups: [{ id: 3, name: '<script>alert(2)</script>' }] })])
    expect(html).not.toContain('<img')
    expect(html).not.toContain('<script')
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;')
    expect(html).toContain('&lt;script&gt;alert(2)&lt;/script&gt;')
  })

  it('says there are no rules yet', async () => {
    expect(await render('en', [])).toContain('No group rules yet.')
    expect(await render('fa', [])).toContain('هنوز هیچ قانون گروهی تعریف نشده است.')
  })

  it('shows the actions only to an admin who may manage rules', async () => {
    expect(await render('en', [makeRule()], { canManage: false })).not.toContain('aria-label="Actions"')
    expect(await render('en', [makeRule()], { canManage: true })).toContain('aria-label="Actions"')
  })
})
