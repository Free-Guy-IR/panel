import { afterEach, beforeEach, describe, expect, it } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { getGetGroupsSimpleQueryKey } from '@/service/api'
import { ruleErrorMessage, ruleFormErrorMessages } from './speed-messages'
import { DAY_ORDER, EMPTY_RULE_DRAFT, submitRuleDraft, type RuleDraft } from './speed-rule'
import { RuleFormFields, type RuleFormFieldsProps } from './speed-rule-modal'
import { CONTRACT_PAYLOAD, jsonResponse, makeI18n, makeRule, mockFetch, pathOf, type TestLanguage } from './speed-rule-test-kit'
import { saveSpeedRule } from './speed-rules-client'

const fetchMock = mockFetch()
beforeEach(fetchMock.install)
afterEach(fetchMock.restore)

const levels = [
  { id: 4, name: 'Gold', down_mbps: 50, up_mbps: null },
  { id: 5, name: 'Silver', down_mbps: 20, up_mbps: 5 },
]

const namahDraft: RuleDraft = {
  name: 'namah day',
  levelId: 4,
  groupIds: [3],
  scope: { mode: 'selected', nodeIds: [27], inboundTags: ['vmess-xhttp-canada'], nodesRequired: false, tagsRequired: false },
  schedule: { mode: 'window', start: '08:00', end: '01:00', days: [...DAY_ORDER], timezone: 'Asia/Tehran' },
  enabled: true,
}

const renderFields = async (lng: TestLanguage, props: Partial<RuleFormFieldsProps> = {}) => {
  const i18n = await makeI18n(lng)
  const client = new QueryClient()
  client.setQueryData(getGetGroupsSimpleQueryKey({ all: true }), {
    groups: [
      { id: 3, name: 'namah' },
      { id: 4, name: 'arzan' },
    ],
    total: 2,
  })
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <I18nextProvider i18n={i18n}>
        <RuleFormFields draft={EMPTY_RULE_DRAFT} onChange={() => undefined} levels={levels} canPickGroups canPickServers canPickConfigs browserZone="Europe/Berlin" {...props} />
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

const calls = () => fetchMock.state.seen.map(entry => [entry.method, pathOf(entry.url)])

describe('rule editor fields', () => {
  it('has the name, the level, the groups, where the cap applies, the schedule and the running switch', async () => {
    const html = await renderFields('en')
    expect(html).toContain('Rule name')
    expect(html).toContain('Speed level')
    expect(html).toContain('Search groups')
    expect(html).toContain('namah')
    expect(html).toContain('arzan')
    expect(html).toContain('Where the cap applies')
    expect(html).toContain('When the rule applies')
    expect(html).toContain('Rule is running')
    expect(html).toContain('role="switch"')
  })

  it('hides the groups picker from an admin without groups.read_simple or groups.read', async () => {
    const html = await renderFields('en', { canPickGroups: false })
    expect(html).not.toContain('Search groups')
    expect(html).not.toContain('arzan')
    expect(html).toContain('Choosing groups needs permission to read groups.')
  })

  it('shows the chosen level by name and the chosen groups by name', async () => {
    const html = await renderFields('en', { draft: namahDraft })
    expect(html).toMatch(/data-picker="level"[^>]*>(?:<[^>]+>)*Gold</)
    expect(html).toMatch(/data-group="3"[^>]*>(?:<[^>]+>)*namah</)
  })

  it('names a chosen group missing from the list from the rule it came with', async () => {
    const html = await renderFields('en', { draft: { ...namahDraft, groupIds: [9] }, knownGroups: [{ id: 9, name: 'old-group' }] })
    expect(html).toMatch(/data-group="9"[^>]*>(?:<[^>]+>)*old-group</)
  })

  it('shows the message of each field next to it', async () => {
    const html = await renderFields('en', {
      draft: namahDraft,
      errors: { name: 'Another rule already has this name.', groups: 'One of the chosen groups no longer exists.', form: 'At most 64 group rules can exist.' },
    })
    expect(html).toContain('Another rule already has this name.')
    expect(html).toContain('One of the chosen groups no longer exists.')
    expect(html).toContain('At most 64 group rules can exist.')
  })

  it('leaves scope and schedule problems to their own editors, which already show them', async () => {
    const en = (await makeI18n('en')).t
    expect(ruleFormErrorMessages(en, { name: 'name_required', groups: 'too_many_groups', scope: 'scope_empty', schedule: 'schedule_no_days', form: 'too_many_rules' }, 64)).toEqual({
      name: 'Enter a name for the rule.',
      groups: 'A rule can name at most 100 groups.',
      form: 'At most 64 group rules can exist.',
    })
  })

  it('shows the editor in Persian', async () => {
    const html = await renderFields('fa', { draft: namahDraft })
    expect(html).toContain('نام قانون')
    expect(html).toContain('جستجوی گروه')
    expect(html).toContain('ساعتی')
  })
})

describe('creating and editing a rule', () => {
  it('creates the namah rule with exactly the contract body', async () => {
    fetchMock.state.reply = () => jsonResponse(201, makeRule())
    const outcome = await submitRuleDraft(namahDraft, { rules: [] }, saveSpeedRule)
    expect(calls()).toEqual([['POST', '/api/fork/speed-rules']])
    expect(JSON.parse(fetchMock.state.seen[0].body as string)).toEqual(CONTRACT_PAYLOAD)
    expect(outcome).toMatchObject({ ok: true, rule: { id: 7, name: 'namah day' } })
  })

  it('sends nothing while the form has errors', async () => {
    const outcome = await submitRuleDraft(EMPTY_RULE_DRAFT, { rules: [] }, saveSpeedRule)
    expect(fetchMock.state.seen).toHaveLength(0)
    expect(outcome).toEqual({ ok: false, formErrors: { name: 'name_required', level: 'level_required', groups: 'groups_required' } })
  })

  it('edits a rule with a PUT of the full payload', async () => {
    fetchMock.state.reply = () => jsonResponse(200, makeRule({ name: 'namah daytime' }))
    const outcome = await submitRuleDraft({ ...namahDraft, name: 'namah daytime' }, { rules: [makeRule()], editingId: 7 }, saveSpeedRule)
    expect(calls()).toEqual([['PUT', '/api/fork/speed-rules/7']])
    expect(JSON.parse(fetchMock.state.seen[0].body as string)).toEqual({ ...CONTRACT_PAYLOAD, name: 'namah daytime' })
    expect(outcome).toMatchObject({ ok: true })
  })

  it('puts a taken name on the name field, in English and Persian', async () => {
    fetchMock.state.reply = () => jsonResponse(409, { detail: 'A speed rule with this name already exists' })
    const outcome = await submitRuleDraft(namahDraft, { rules: [] }, saveSpeedRule)
    expect(outcome).toEqual({ ok: false, serverError: { kind: 'name_taken' }, field: 'name' })
    if (outcome.ok || !('serverError' in outcome)) throw new Error('expected a server error')
    expect(ruleErrorMessage((await makeI18n('en')).t, outcome.serverError)).toBe('Another rule already has this name.')
    expect(ruleErrorMessage((await makeI18n('fa')).t, outcome.serverError)).toBe('قانون دیگری همین نام را دارد.')
  })

  it('reports the rule limit as a form error that names the limit', async () => {
    fetchMock.state.reply = () => jsonResponse(409, { detail: 'At most 64 speed rules can exist' })
    const outcome = await submitRuleDraft(namahDraft, { rules: [] }, saveSpeedRule)
    expect(outcome).toEqual({ ok: false, serverError: { kind: 'too_many' }, field: 'form' })
    expect(ruleErrorMessage((await makeI18n('en')).t, { kind: 'too_many' }, 64)).toBe('At most 64 group rules can exist.')
  })

  it('says which thing a 404 is about: a deleted group, level or rule', async () => {
    const en = (await makeI18n('en')).t
    const cases = [
      { detail: 'Group not found: 3', field: 'groups', text: 'One of the chosen groups no longer exists. Refresh and choose again.' },
      { detail: 'Speed level not found', field: 'level', text: 'The chosen speed level no longer exists. Choose another one.' },
      { detail: 'Speed rule not found', field: 'form', text: 'This rule no longer exists. Refresh the list.' },
      { detail: 'Node not found: 27', field: 'scope', text: 'One of the chosen servers no longer exists. Refresh and choose again.' },
    ]
    for (const entry of cases) {
      fetchMock.state.reply = () => jsonResponse(404, { detail: entry.detail })
      const outcome = await submitRuleDraft(namahDraft, { rules: [] }, saveSpeedRule)
      if (outcome.ok || !('serverError' in outcome)) throw new Error('expected a server error')
      expect(outcome.field).toBe(entry.field as typeof outcome.field)
      expect(ruleErrorMessage(en, outcome.serverError)).toBe(entry.text)
    }
  })

  it('puts an unknown entry point on the scope', async () => {
    fetchMock.state.reply = () => jsonResponse(400, { detail: 'Unknown inbound tag: vmess-xhttp-canada' })
    const outcome = await submitRuleDraft(namahDraft, { rules: [] }, saveSpeedRule)
    expect(outcome).toMatchObject({ ok: false, field: 'scope', serverError: { kind: 'unknown_tag' } })
  })
})
