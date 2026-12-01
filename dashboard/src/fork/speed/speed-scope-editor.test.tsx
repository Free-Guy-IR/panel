import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import i18next from 'i18next'
import { renderToStaticMarkup } from 'react-dom/server'
import { I18nextProvider } from 'react-i18next'
import { mergeForkLocale } from '@/fork/locales'
import { EVERYWHERE, type ScopeDraft } from './speed-scope'
import { SpeedScopeEditor } from './speed-scope-editor'

const dashboardRoot = join(import.meta.dir, '..', '..', '..')

const makeI18n = async (lng: 'en' | 'fa') => {
  const instance = i18next.createInstance()
  const translation = mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)
  await instance.init({ lng, fallbackLng: 'en', resources: { [lng]: { translation } }, interpolation: { escapeValue: true } })
  return instance
}

const selected = (nodeIds: number[], inboundTags: string[], nodesRequired = false): ScopeDraft => ({
  mode: 'selected',
  nodeIds,
  inboundTags,
  nodesRequired,
  tagsRequired: false,
})

const render = async (lng: 'en' | 'fa', draft: ScopeDraft, canPickServers: boolean, canPickConfigs: boolean) => {
  const i18n = await makeI18n(lng)
  return renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <I18nextProvider i18n={i18n}>
        <SpeedScopeEditor draft={draft} onChange={() => undefined} canPickServers={canPickServers} canPickConfigs={canPickConfigs} />
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

describe('speed scope editor', () => {
  it('shows only the choice of where the cap applies when it applies everywhere', async () => {
    const html = await render('en', EVERYWHERE, true, true)
    expect(html).toContain('Where the cap applies')
    expect(html).not.toContain('Search servers')
    expect(html).not.toContain('Search configs')
    expect(html).not.toContain('capped together')
  })

  it('shows both pickers and the shared entry point note for an admin who may see servers and configs', async () => {
    const html = await render('en', selected([1], []), true, true)
    expect(html).toContain('Search servers')
    expect(html).toContain('Search configs')
    expect(html).toContain('Configs that come in through one entry point on one server cannot be told apart and are capped together.')
  })

  it('hides the server picker from an admin without nodes.read_simple and keeps the chosen servers counted', async () => {
    const html = await render('en', selected([1, 2], ['vless-ws']), false, true)
    expect(html).not.toContain('Search servers')
    expect(html).toContain('Limited to 2 servers')
    expect(html).toContain('Search configs')
  })

  it('hides the config picker from an admin without hosts.read', async () => {
    const html = await render('en', selected([1], ['a', 'b']), true, false)
    expect(html).toContain('Search servers')
    expect(html).not.toContain('Search configs')
    expect(html).toContain('Limited to 2 entry points')
  })

  it('blocks a selection with nothing chosen and an emptied server list', async () => {
    expect(await render('en', selected([], []), true, true)).toContain('Choose at least one server or config.')
    expect(await render('en', selected([], ['trojan'], true), true, true)).toContain('Choose at least one server, or put the cap on all servers and all configs.')
  })

  it('says in Persian that configs on one entry point are capped together', async () => {
    const html = await render('fa', selected([1], []), true, true)
    expect(html).toContain('کانفیگ‌هایی که از یک ورودی روی یک سرور می‌آیند جدا نمی‌شوند و با هم سقف می‌گیرند')
    expect(html).toContain('جستجوی سرور')
  })
})
