import { describe, expect, it } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import type { UserSpeed } from './speed-cap'
import type { UserRuleRef } from './speed-rule'
import { makeI18n, type TestLanguage } from './speed-rule-test-kit'
import { SpeedSourceSummary } from './user-speed-panel'

const dayRule: UserRuleRef = { id: 7, name: 'namah day', active_now: true, active_applied: true, next_change_at: '2026-12-02T21:30:00Z', overridden: false }
const nightRule: UserRuleRef = { id: 8, name: 'namah night', active_now: false, active_applied: false, next_change_at: '2026-12-02T21:30:00Z', overridden: false }

const speed = (overrides: Partial<UserSpeed> = {}): UserSpeed => ({
  username: 'alice',
  level: null,
  down_mbps: null,
  up_mbps: null,
  cap_revision: 5,
  scope: null,
  per_node: [],
  source: 'group',
  rules: [dayRule, nightRule],
  ...overrides,
})

const render = async (lng: TestLanguage, value: UserSpeed) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <I18nextProvider i18n={i18n}>
      <SpeedSourceSummary speed={value} zone="Asia/Tehran" />
    </I18nextProvider>,
  )
}

const statusesOf = (html: string) => [...html.matchAll(/data-status="([a-z_]+)"/g)].map(match => match[1])

describe('where a user cap comes from', () => {
  it('says the cap comes from group rules and lists them with their state and next change', async () => {
    const html = await render('en', speed())
    expect(html).toContain('Cap comes from')
    expect(html).toMatch(/data-source="group"[^>]*>Group rules</)
    expect(html).toContain('namah day')
    expect(html).toContain('namah night')
    expect(statusesOf(html)).toEqual(['active', 'inactive'])
    expect(html).toContain('Next change')
    expect(html).toMatch(/data-time="next-change"[^>]*>2026-12-03 01:00</)
    expect(html).toContain('Asia/Tehran')
  })

  it('says it in Persian with «فعال است» and «غیرفعال»', async () => {
    const html = await render('fa', speed())
    expect(html).toMatch(/data-source="group"[^>]*>قوانین گروهی</)
    expect(html).toContain('فعال است')
    expect(html).toContain('غیرفعال')
  })

  it('marks a rule the panel is still switching', async () => {
    const html = await render('en', speed({ rules: [{ ...dayRule, active_now: false, active_applied: true }] }))
    expect(statusesOf(html)).toEqual(['inactive', 'switching'])
    expect(html).toContain('Switching')
  })

  it('says the personal level overrides the group rules', async () => {
    const html = await render('en', speed({ source: 'personal', level: { id: 2, name: 'Gold' }, rules: [{ ...dayRule, overridden: true }] }))
    expect(html).toMatch(/data-source="personal"[^>]*>Personal level</)
    expect(html).toContain('This user&#x27;s personal level wins over every group rule below.')
    expect(html).toContain('Overridden')
  })

  it('shows no override note for a personal level when no rule governs the user', async () => {
    const html = await render('en', speed({ source: 'personal', level: { id: 2, name: 'Gold' }, rules: [] }))
    expect(html).not.toContain('wins over every group rule')
  })

  it('says there is no cap, also for a server that does not send the source', async () => {
    expect(await render('en', speed({ source: 'none', rules: [] }))).toMatch(/data-source="none"[^>]*>No cap</)
    expect(await render('en', speed({ source: undefined, rules: undefined }))).toMatch(/data-source="none"[^>]*>No cap</)
  })

  it('says when a rule has no scheduled change', async () => {
    const html = await render('en', speed({ rules: [{ ...dayRule, next_change_at: null }] }))
    expect(html).toContain('No scheduled change')
  })

  it('renders a hostile rule name as text', async () => {
    const html = await render('en', speed({ rules: [{ ...dayRule, name: '<img src=x onerror=alert(1)>' }] }))
    expect(html).not.toContain('<img')
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;')
  })
})
