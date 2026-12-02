import { afterEach, beforeEach, describe, expect, it } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { TFunction } from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { removeRule, toggleRule, type Rule } from './speed-rule'
import { RuleActionsView, SpeedRuleActionsMenu, type RuleActionsViewProps } from './speed-rule-actions-menu'
import { CONTRACT_PAYLOAD, byAction, fakeEvent, hasAction, jsonResponse, makeI18n, makeRule, mockFetch, pathOf, textOf } from './speed-rule-test-kit'
import { deleteSpeedRule, saveSpeedRule } from './speed-rules-client'

const fetchMock = mockFetch()
beforeEach(fetchMock.install)
afterEach(fetchMock.restore)

const calls = () => fetchMock.state.seen.map(entry => [entry.method, pathOf(entry.url)])

const viewOf = async (rule: Rule, overrides: Partial<RuleActionsViewProps> = {}) => {
  const i18n = await makeI18n('en')
  const log: string[] = []
  const props: RuleActionsViewProps = {
    t: i18n.t as TFunction,
    dir: 'ltr',
    rule,
    canAbsorb: false,
    deleteOpen: false,
    absorbOpen: false,
    deleting: false,
    onEdit: () => log.push('edit'),
    onToggle: () => log.push('toggle'),
    onAskAbsorb: () => log.push('ask-absorb'),
    onAskDelete: () => log.push('ask-delete'),
    onCloseDelete: () => log.push('close-delete'),
    onConfirmDelete: () => log.push('confirm-delete'),
    onAbsorbOpenChange: open => log.push(`absorb-open:${open}`),
    ...overrides,
  }
  return { tree: RuleActionsView(props), log }
}

describe('rule actions menu', () => {
  it('stops a click anywhere inside the menu and its dialogs from reaching the row', async () => {
    const { tree } = await viewOf(makeRule())
    const event = fakeEvent()
    ;(tree.props as { onClick: (event: unknown) => void }).onClick(event)
    expect(event.stopped).toBe(1)
  })

  it('edit stops the event and opens the editor', async () => {
    const { tree, log } = await viewOf(makeRule())
    const event = fakeEvent()
    ;(byAction(tree, 'edit').props.onSelect as (event: unknown) => void)(event)
    expect(event.stopped).toBe(1)
    expect(log).toEqual(['edit'])
  })

  it('offers pause for a running rule and resume for a paused one', async () => {
    const running = await viewOf(makeRule())
    expect(hasAction(running.tree, 'pause')).toBe(true)
    expect(hasAction(running.tree, 'resume')).toBe(false)
    expect(textOf(byAction(running.tree, 'pause'))).toContain('Pause')
    const event = fakeEvent()
    ;(byAction(running.tree, 'pause').props.onSelect as (event: unknown) => void)(event)
    expect(event.stopped).toBe(1)
    expect(running.log).toEqual(['toggle'])

    const paused = await viewOf(makeRule({ enabled: false }))
    expect(hasAction(paused.tree, 'resume')).toBe(true)
    expect(hasAction(paused.tree, 'pause')).toBe(false)
    expect(textOf(byAction(paused.tree, 'resume'))).toContain('Resume')
  })

  it('delete only asks, and only the confirm button deletes', async () => {
    const { tree, log } = await viewOf(makeRule())
    const event = fakeEvent()
    ;(byAction(tree, 'delete').props.onSelect as (event: unknown) => void)(event)
    expect(event.stopped).toBe(1)
    expect(log).toEqual(['ask-delete'])
    ;(byAction(tree, 'confirm-delete').props.onClick as () => void)()
    expect(log).toEqual(['ask-delete', 'confirm-delete'])
    ;(byAction(tree, 'cancel-delete').props.onClick as () => void)()
    expect(log).toEqual(['ask-delete', 'confirm-delete', 'close-delete'])
  })

  it('names the rule in the delete question', async () => {
    const { tree } = await viewOf(makeRule({ name: 'namah night' }))
    expect(textOf(tree)).toContain('namah night')
  })

  it('offers the move of personal levels only with permission to edit all users', async () => {
    expect(hasAction((await viewOf(makeRule())).tree, 'absorb')).toBe(false)
    const allowed = await viewOf(makeRule(), { canAbsorb: true })
    const event = fakeEvent()
    ;(byAction(allowed.tree, 'absorb').props.onSelect as (event: unknown) => void)(event)
    expect(event.stopped).toBe(1)
    expect(allowed.log).toEqual(['ask-absorb'])
  })

  it('renders nothing for an admin who may not manage rules and the trigger for one who may', async () => {
    const i18n = await makeI18n('en')
    const render = (canManage: boolean) =>
      renderToStaticMarkup(
        <QueryClientProvider client={new QueryClient()}>
          <I18nextProvider i18n={i18n}>
            <SpeedRuleActionsMenu rule={makeRule()} canManage={canManage} canAbsorb={false} onEdit={() => undefined} />
          </I18nextProvider>
        </QueryClientProvider>,
      )
    expect(render(false)).toBe('')
    expect(render(true)).toContain('aria-label="Actions"')
  })
})

describe('what the actions send', () => {
  it('pause sends the whole rule with enabled off', async () => {
    fetchMock.state.reply = () => jsonResponse(200, makeRule({ enabled: false }))
    const outcome = await toggleRule(makeRule(), saveSpeedRule)
    expect(calls()).toEqual([['PUT', '/api/fork/speed-rules/7']])
    expect(JSON.parse(fetchMock.state.seen[0].body as string)).toEqual({ ...CONTRACT_PAYLOAD, enabled: false })
    expect(outcome).toMatchObject({ ok: true })
  })

  it('resume sends the whole rule with enabled on', async () => {
    fetchMock.state.reply = () => jsonResponse(200, makeRule())
    await toggleRule(makeRule({ enabled: false }), saveSpeedRule)
    expect(JSON.parse(fetchMock.state.seen[0].body as string)).toEqual(CONTRACT_PAYLOAD)
  })

  it('refuses, without a request, to pause a rule whose servers were all deleted or that has no group', async () => {
    expect(await toggleRule(makeRule({ scope: { node_ids: [], inbound_tags: null } }), saveSpeedRule)).toEqual({ ok: false, reason: 'no_servers' })
    expect(await toggleRule(makeRule({ groups: [] }), saveSpeedRule)).toEqual({ ok: false, reason: 'no_groups' })
    expect(fetchMock.state.seen).toHaveLength(0)
  })

  it('reports a refused pause with the reason', async () => {
    fetchMock.state.reply = () => jsonResponse(400, { detail: 'Unknown inbound tag: vmess-xhttp-canada' })
    expect(await toggleRule(makeRule(), saveSpeedRule)).toEqual({ ok: false, error: { kind: 'unknown_tag', detail: 'Unknown inbound tag: vmess-xhttp-canada' } })
  })

  it('delete removes the rule by id and reports a rule that was already gone', async () => {
    fetchMock.state.reply = () => jsonResponse(200, { id: 7 })
    expect(await removeRule(makeRule(), deleteSpeedRule)).toEqual({ ok: true })
    expect(calls()).toEqual([['DELETE', '/api/fork/speed-rules/7']])
    fetchMock.state.reply = () => jsonResponse(404, { detail: 'Speed rule not found' })
    expect(await removeRule(makeRule(), deleteSpeedRule)).toEqual({ ok: false, error: { kind: 'not_found', what: 'rule' } })
  })
})
