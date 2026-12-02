import { describe, expect, it } from 'bun:test'
import type { TFunction } from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { describeSpeedError, type SpeedLevel } from './speed-cap'
import { deleteErrorDescription, levelInUseWarning, speedErrorMessage } from './speed-messages'
import { makeI18n } from './speed-rule-test-kit'
import { buildSpeedLevelColumns } from './use-speed-levels-list-columns'

const gold: SpeedLevel = {
  id: 2,
  name: 'Gold',
  down_mbps: 10,
  up_mbps: null,
  users_using: 3,
  rules_using: 2,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
}

const noop = () => undefined

describe('levels used by group rules', () => {
  it('adds a rules column after the users column when the server reports rules_using', async () => {
    const t = (await makeI18n('en')).t as TFunction
    expect(buildSpeedLevelColumns(t, { canManage: false, onEdit: noop, showRules: true }).map(column => column.id)).toEqual(['name', 'download', 'upload', 'users', 'rules'])
    expect(buildSpeedLevelColumns(t, { canManage: true, onEdit: noop, showRules: true }).map(column => column.id)).toEqual(['name', 'download', 'upload', 'users', 'rules', 'actions'])
    expect(buildSpeedLevelColumns(t, { canManage: false, onEdit: noop }).map(column => column.id)).toEqual(['name', 'download', 'upload', 'users'])
  })

  it('shows how many rules use each level', async () => {
    const i18n = await makeI18n('en')
    const rules = buildSpeedLevelColumns(i18n.t as TFunction, { canManage: false, onEdit: noop, showRules: true }).find(column => column.id === 'rules')
    expect(rules?.header).toBe('Rules')
    const html = renderToStaticMarkup(<I18nextProvider i18n={i18n}>{rules?.cell(gold)}</I18nextProvider>)
    expect(html).toMatch(/data-count="rules"[^>]*>2</)
    const fa = await makeI18n('fa')
    expect(buildSpeedLevelColumns(fa.t as TFunction, { canManage: false, onEdit: noop, showRules: true }).find(column => column.id === 'rules')?.header).toBe('قوانین')
  })

  it('reads both counts from a refused level delete', () => {
    expect(describeSpeedError({ status: 409, data: { detail: 'in use', users_using: 3, rules_using: 2 } })).toEqual({ kind: 'in_use', usersUsing: 3, rulesUsing: 2 })
    expect(describeSpeedError({ status: 409, data: { detail: 'in use', users_using: 0, rules_using: 2 } })).toEqual({ kind: 'in_use', usersUsing: 0, rulesUsing: 2 })
    expect(describeSpeedError({ status: 409, data: { detail: 'in use', rules_using: 1 } })).toEqual({ kind: 'in_use', usersUsing: 0, rulesUsing: 1 })
    expect(describeSpeedError({ status: 409, data: { detail: 'in use', users_using: 3 } })).toEqual({ kind: 'in_use', usersUsing: 3 })
    expect(describeSpeedError({ status: 409, data: { detail: 'x', rules_using: 'many' } })).toEqual({ kind: 'conflict', detail: 'x' })
  })

  it('says how many users and rules use a level, in English and Persian', async () => {
    const en = (await makeI18n('en')).t as TFunction
    const fa = (await makeI18n('fa')).t as TFunction
    expect(speedErrorMessage(en, { kind: 'in_use', usersUsing: 3, rulesUsing: 2 })).toBe('Used by 3 users and 2 group rules')
    expect(speedErrorMessage(en, { kind: 'in_use', usersUsing: 1, rulesUsing: 1 })).toBe('Used by 1 user and 1 group rule')
    expect(speedErrorMessage(en, { kind: 'in_use', usersUsing: 0, rulesUsing: 2 })).toBe('2 group rules use this level')
    expect(speedErrorMessage(en, { kind: 'in_use', usersUsing: 3, rulesUsing: 0 })).toBe('3 users use this level')
    expect(speedErrorMessage(fa, { kind: 'in_use', usersUsing: 3, rulesUsing: 2 })).toBe('3 کاربر و 2 قانون گروهی از این سطح استفاده می‌کنند')
  })

  it('tells the admin what to do before a level used by rules can be removed', async () => {
    const en = (await makeI18n('en')).t as TFunction
    expect(deleteErrorDescription(en, { kind: 'in_use', usersUsing: 3, rulesUsing: 2 })).toBe(
      'Used by 3 users and 2 group rules. Move the users to another level or to no limit, and change or remove the rules that use it, first.',
    )
    expect(deleteErrorDescription(en, { kind: 'in_use', usersUsing: 3 })).toBe('3 users use this level. Move them to another level or to no limit first.')
  })

  it('warns in the delete question when users or rules still use the level', async () => {
    const en = (await makeI18n('en')).t as TFunction
    expect(levelInUseWarning(en, gold)).toBe('Used by 3 users and 2 group rules. Move the users to another level or to no limit, and change or remove the rules that use it, first.')
    expect(levelInUseWarning(en, { ...gold, rules_using: 0 })).toBe('3 users use this level. Move them to another level or to no limit first.')
    expect(levelInUseWarning(en, { ...gold, rules_using: undefined })).toBe('3 users use this level. Move them to another level or to no limit first.')
    expect(levelInUseWarning(en, { ...gold, users_using: 0, rules_using: 0 })).toBeNull()
  })
})
