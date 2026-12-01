import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import i18next from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { mergeForkLocale } from '@/fork/locales'
import { SpeedLevelActionsMenu } from './level-actions-menu'
import type { SpeedLevel } from './speed-cap'
import { buildSpeedLevelColumns } from './use-speed-levels-list-columns'

const dashboardRoot = join(import.meta.dir, '..', '..', '..')

const makeI18n = async (lng: 'en' | 'fa') => {
  const instance = i18next.createInstance()
  const translation = mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)
  await instance.init({ lng, fallbackLng: 'en', resources: { [lng]: { translation } }, interpolation: { escapeValue: true } })
  return instance
}

const gold: SpeedLevel = {
  id: 2,
  name: 'Gold <b>x</b>',
  down_mbps: 10,
  up_mbps: null,
  users_using: 3,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
}

const noop = () => undefined

describe('speed level list columns', () => {
  it('has no actions column for an admin who may not change levels', async () => {
    const i18n = await makeI18n('en')
    const ids = buildSpeedLevelColumns(i18n.t, { canManage: false, onEdit: noop }).map(column => column.id)
    expect(ids).toEqual(['name', 'download', 'upload', 'users'])
  })

  it('adds the actions column for an admin with nodes.update', async () => {
    const i18n = await makeI18n('en')
    const ids = buildSpeedLevelColumns(i18n.t, { canManage: true, onEdit: noop }).map(column => column.id)
    expect(ids).toEqual(['name', 'download', 'upload', 'users', 'actions'])
  })

  it('shows the caps, an unlimited upload and the user count of a level', async () => {
    const i18n = await makeI18n('en')
    const columns = buildSpeedLevelColumns(i18n.t, { canManage: false, onEdit: noop })
    const html = renderToStaticMarkup(
      <I18nextProvider i18n={i18n}>
        <div>
          {columns.map(column => (
            <span key={column.id}>{column.cell(gold)}</span>
          ))}
        </div>
      </I18nextProvider>,
    )
    expect(html).toContain('10 Mbit/s')
    expect(html).toContain('Unlimited')
    expect(html).toContain('>3<')
    expect(html).toContain('Gold &lt;b&gt;x&lt;/b&gt;')
    expect(html).not.toContain('<b>x</b>')
  })
})

describe('speed level actions menu', () => {
  it('renders nothing for an admin who may not change levels', async () => {
    const i18n = await makeI18n('en')
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <I18nextProvider i18n={i18n}>
          <SpeedLevelActionsMenu level={gold} canManage={false} onEdit={noop} />
        </I18nextProvider>
      </QueryClientProvider>,
    )
    expect(html).toBe('')
  })

  it('renders the menu trigger for an admin with nodes.update', async () => {
    const i18n = await makeI18n('en')
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <I18nextProvider i18n={i18n}>
          <SpeedLevelActionsMenu level={gold} canManage onEdit={noop} />
        </I18nextProvider>
      </QueryClientProvider>,
    )
    expect(html).toContain('<button')
  })
})
