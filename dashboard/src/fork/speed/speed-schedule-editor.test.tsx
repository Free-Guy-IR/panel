import { describe, expect, it } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { DAY_ORDER, DEFAULT_SCHEDULE, type ScheduleDraft } from './speed-rule'
import { makeI18n, type TestLanguage } from './speed-rule-test-kit'
import { SpeedScheduleEditor } from './speed-schedule-editor'

const windowed = (overrides: Partial<ScheduleDraft> = {}): ScheduleDraft => ({ mode: 'window', start: '08:00', end: '01:00', days: [...DAY_ORDER], timezone: 'Asia/Tehran', ...overrides })

const render = async (lng: TestLanguage, draft: ScheduleDraft, browserZone: string | null = 'Europe/Berlin') => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <I18nextProvider i18n={i18n}>
      <SpeedScheduleEditor draft={draft} onChange={() => undefined} browserZone={browserZone} />
    </I18nextProvider>,
  )
}

const shown = (html: string, picker: string) => html.match(new RegExp(`data-picker="${picker}"[^>]*>(?:<[^>]+>)*([^<]+)`))?.[1]

const modeChecked = (html: string, mode: string) => new RegExp(`<button[^>]*(?:aria-checked="true"[^>]*data-mode="${mode}"|data-mode="${mode}"[^>]*aria-checked="true")`).test(html)

describe('schedule editor', () => {
  it('offers «همیشه» and «ساعتی» in Persian, with «همیشه» chosen for a new rule', async () => {
    const html = await render('fa', DEFAULT_SCHEDULE)
    expect(html).toContain('همیشه')
    expect(html).toContain('ساعتی')
    expect(modeChecked(html, 'always')).toBe(true)
    expect(modeChecked(html, 'window')).toBe(false)
  })

  it('shows no pickers, days or zone while the rule is always on', async () => {
    const html = await render('en', DEFAULT_SCHEDULE)
    expect(html).toContain('Always')
    expect(html).toContain('At set hours')
    expect(html).not.toContain('data-day=')
    expect(html).not.toContain('data-picker=')
  })

  it('shows 24-hour start and end pickers for an hourly rule', async () => {
    const html = await render('en', windowed({ start: '08:05', end: '23:30' }))
    expect(modeChecked(html, 'window')).toBe(true)
    expect(shown(html, 'start-hour')).toBe('08')
    expect(shown(html, 'start-minute')).toBe('05')
    expect(shown(html, 'end-hour')).toBe('23')
    expect(shown(html, 'end-minute')).toBe('30')
    expect(html).not.toMatch(/\b(AM|PM)\b/)
  })

  it('says a window that ends before it starts ends the next day', async () => {
    expect(await render('en', windowed({ start: '08:00', end: '01:00' }))).toContain('Ends the next day at 01:00.')
    expect(await render('fa', windowed({ start: '08:00', end: '01:00' }))).toContain('پایان، روز بعد ساعت 01:00.')
    expect(await render('en', windowed({ start: '08:00', end: '20:00' }))).not.toContain('Ends the next day')
  })

  it('lists the day chips from Saturday, «شنبه» first', async () => {
    const html = await render('fa', windowed())
    const days = [...html.matchAll(/data-day="([a-z]+)"/g)].map(match => match[1])
    expect(days).toEqual(['sat', 'sun', 'mon', 'tue', 'wed', 'thu', 'fri'])
    expect(html).toMatch(/data-day="sat"[^>]*>شنبه</)
    expect(html).toMatch(/data-day="fri"[^>]*>جمعه</)
  })

  it('marks the chosen days pressed and the others not', async () => {
    const html = await render('en', windowed({ days: ['sat', 'thu'] }))
    const pressed = [...html.matchAll(/<button[^>]*>/g)]
      .map(match => match[0])
      .filter(tag => tag.includes('data-day=') && tag.includes('aria-pressed="true"'))
      .map(tag => tag.match(/data-day="([a-z]+)"/)?.[1])
    expect(pressed).toEqual(['sat', 'thu'])
  })

  it('says why a window that starts and ends at the same minute cannot be saved', async () => {
    const html = await render('en', windowed({ start: '08:00', end: '08:00' }))
    expect(html).toContain('The start and the end cannot be the same. To cap all day, choose Always.')
    expect(html).toContain('role="alert"')
  })

  it('asks for at least one day', async () => {
    expect(await render('en', windowed({ days: [] }))).toContain('Choose at least one day.')
  })

  it('uses Asia/Tehran by default and shows any zone the API returns', async () => {
    expect(shown(await render('en', { ...DEFAULT_SCHEDULE, mode: 'window' }), 'timezone')).toBe('Asia/Tehran')
    expect(shown(await render('en', windowed({ timezone: 'America/Sao_Paulo' })), 'timezone')).toBe('America/Sao_Paulo')
  })

  it('explains that a window belongs to the day it starts on', async () => {
    expect(await render('en', windowed())).toContain('A window belongs to the day it starts on')
  })
})
