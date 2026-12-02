import { afterEach, beforeEach, describe, expect, it } from 'bun:test'
import type { TFunction } from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { AbsorbFooter, AbsorbPreview, absorbHandlers } from './absorb-dialog'
import type { AbsorbResult, RuleError } from './speed-rule'
import { byAction, jsonResponse, makeI18n, mockFetch, pathOf, type TestLanguage } from './speed-rule-test-kit'
import { absorbSpeedRule } from './speed-rules-client'

const fetchMock = mockFetch()
beforeEach(fetchMock.install)
afterEach(fetchMock.restore)

const preview = (overrides: Partial<AbsorbResult> = {}): AbsorbResult => ({ matching: 1609, differing: 3, rule_active_now: true, uncapped_until_window_opens: false, moved: 0, ...overrides })

const renderPreview = async (lng: TestLanguage, result: AbsorbResult | undefined, state: { isLoading?: boolean; failed?: boolean } = {}) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <I18nextProvider i18n={i18n}>
      <AbsorbPreview preview={result} isLoading={state.isLoading ?? false} failed={state.failed ?? false} />
    </I18nextProvider>,
  )
}

describe('absorb preview', () => {
  it('shows how many members move and how many keep a different personal level', async () => {
    const html = await renderPreview('en', preview())
    expect(html).toContain('Members that will move')
    expect(html).toMatch(/data-count="matching"[^>]*>1609</)
    expect(html).toContain('Members with a different personal level, left unchanged')
    expect(html).toMatch(/data-count="differing"[^>]*>3</)
    expect(html).not.toContain('data-warning="uncapped_until_window_opens"')
  })

  it('warns that moved members stay uncapped until the window opens when the rule is inactive', async () => {
    const html = await renderPreview('en', preview({ rule_active_now: false, uncapped_until_window_opens: true }))
    expect(html).toContain('data-warning="uncapped_until_window_opens"')
    expect(html).toContain('stay uncapped until the rule&#x27;s window opens')
    const fa = await renderPreview('fa', preview({ rule_active_now: false, uncapped_until_window_opens: true }))
    expect(fa).toContain('تا باز شدن بازه زمانی قانون بدون سقف می‌مانند')
  })

  it('says when no member has a matching personal level', async () => {
    expect(await renderPreview('en', preview({ matching: 0 }))).toContain('No member has a personal level that matches this rule.')
  })

  it('says it is counting while the dry run runs, and says so when it failed', async () => {
    expect(await renderPreview('en', undefined, { isLoading: true })).toContain('Counting the matching members')
    expect(await renderPreview('en', undefined, { failed: true })).toContain('Could not count the matching members.')
  })
})

describe('absorb confirm and cancel', () => {
  const footer = async (result: AbsorbResult | undefined, running = false) => {
    const i18n = await makeI18n('en')
    const log: string[] = []
    const tree = AbsorbFooter({ t: i18n.t as TFunction, preview: result, running, onConfirm: () => log.push('confirm'), onCancel: () => log.push('cancel') })
    return { tree, log }
  }

  it('the confirm button confirms and names the count, the cancel button cancels', async () => {
    const { tree, log } = await footer(preview())
    const confirm = byAction(tree, 'confirm-absorb')
    expect(confirm.props.disabled).toBe(false)
    ;(confirm.props.onClick as () => void)()
    ;(byAction(tree, 'cancel-absorb').props.onClick as () => void)()
    expect(log).toEqual(['confirm', 'cancel'])
    expect(renderToStaticMarkup(tree)).toContain('Move 1609 members')
  })

  it('cannot confirm a move of nobody or while the move runs', async () => {
    expect(byAction((await footer(preview({ matching: 0 }))).tree, 'confirm-absorb').props.disabled).toBe(true)
    expect(byAction((await footer(preview(), true)).tree, 'confirm-absorb').props.disabled).toBe(true)
    expect(byAction((await footer(undefined)).tree, 'confirm-absorb').props.disabled).toBe(true)
  })

  it('confirm runs the real move once, reports it and closes', async () => {
    fetchMock.state.reply = () => jsonResponse(200, preview({ moved: 1609 }))
    const log: string[] = []
    const handlers = absorbHandlers({
      ruleId: 7,
      apply: ({ ruleId, dryRun }) => absorbSpeedRule(ruleId, dryRun),
      close: () => log.push('close'),
      onDone: result => log.push(`done:${result.moved}`),
      onFailed: () => log.push('failed'),
    })
    await handlers.confirm()
    expect(fetchMock.state.seen.map(entry => [entry.method, pathOf(entry.url)])).toEqual([['POST', '/api/fork/speed-rules/7/absorb']])
    expect(JSON.parse(fetchMock.state.seen[0].body as string)).toEqual({ dry_run: false })
    expect(log).toEqual(['done:1609', 'close'])
  })

  it('cancel sends nothing and closes', async () => {
    const log: string[] = []
    const handlers = absorbHandlers({
      ruleId: 7,
      apply: ({ ruleId, dryRun }) => absorbSpeedRule(ruleId, dryRun),
      close: () => log.push('close'),
      onDone: () => log.push('done'),
      onFailed: () => log.push('failed'),
    })
    handlers.cancel()
    expect(fetchMock.state.seen).toHaveLength(0)
    expect(log).toEqual(['close'])
  })

  it('a refused move stays open and reports why', async () => {
    fetchMock.state.reply = () => jsonResponse(403, { detail: 'Permission denied: moving personal levels onto a rule needs users.update for all users' })
    const failures: RuleError[] = []
    let closed = false
    const handlers = absorbHandlers({
      ruleId: 7,
      apply: ({ ruleId, dryRun }) => absorbSpeedRule(ruleId, dryRun),
      close: () => {
        closed = true
      },
      onDone: () => undefined,
      onFailed: error => failures.push(error),
    })
    await handlers.confirm()
    expect(closed).toBe(false)
    expect(failures).toEqual([{ kind: 'forbidden', detail: 'Permission denied: moving personal levels onto a rule needs users.update for all users' }])
  })
})
