import { describe, expect, it } from 'bun:test'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import i18next from 'i18next'
import { mergeForkLocale } from '@/fork/locales'
import '@/fork/pages/tabs'
import { extraNavItems } from '@/fork/registry'

const dashboardRoot = join(import.meta.dir, '..', '..', '..')
const speedDir = join(dashboardRoot, 'src', 'fork', 'speed')
const sources = [
  ...readdirSync(speedDir)
    .filter(name => /\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name))
    .map(name => join(speedDir, name)),
  join(dashboardRoot, 'src', 'fork', 'pages', 'speed-levels.tsx'),
  join(dashboardRoot, 'src', 'fork', 'pages', 'tabs.ts'),
  join(dashboardRoot, 'src', 'fork', 'users', 'user-speed-section.tsx'),
]
const code = sources.map(file => readFileSync(file, 'utf8')).join('\n')
const featureKeys = [...new Set([...code.matchAll(/'(settings\.speedLevels\.[A-Za-z0-9_.]+)'/g)].map(match => match[1]))]
const sharedKeys = [...new Set([...code.matchAll(/\bt\(\s*'([^']+)'/g)].map(match => match[1]))].filter(key => !key.startsWith('settings.speedLevels.'))
const options = { count: 2, used: 1, value: 1, max: 1, min: 1, core: 'x' }

const makeI18n = async (lng: string) => {
  const instance = i18next.createInstance()
  const translation = mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)
  await instance.init({ lng, resources: { [lng]: { translation } }, interpolation: { escapeValue: true } })
  return instance
}

const leaves = (tree: unknown): string[] => (typeof tree === 'string' ? [tree] : typeof tree === 'object' && tree !== null ? Object.values(tree).flatMap(leaves) : [])

describe('speed level translation keys', () => {
  it('the scan finds the feature keys and the shared upstream keys', () => {
    expect(featureKeys).toContain('settings.speedLevels.title')
    expect(featureKeys).toContain('settings.speedLevels.uncappedWarning')
    expect(featureKeys).toContain('settings.speedLevels.errors.inUse')
    expect(featureKeys.length).toBeGreaterThan(40)
    expect(sharedKeys).toEqual(expect.arrayContaining(['cancel', 'delete', 'edit', 'name', 'users', 'success', 'error', 'unlimited']))
  })

  for (const lng of ['en', 'fa']) {
    it(`every feature key resolves to its own string in ${lng}`, async () => {
      const i18n = await makeI18n(lng)
      expect(featureKeys.filter(key => !(i18n.exists(key) || i18n.exists(key, { count: 2 })))).toEqual([])
      for (const key of featureKeys) {
        const text = i18n.t(key, options)
        expect(typeof text).toBe('string')
        expect(text).not.toBe(key)
      }
    })

    it(`every shared upstream key the feature reuses exists in ${lng}`, async () => {
      const i18n = await makeI18n(lng)
      expect(sharedKeys.filter(key => !i18n.exists(key))).toEqual([])
    })
  }

  for (const lng of ['en', 'fa']) {
    it(`the settings header title of every fork settings tab resolves in ${lng}`, async () => {
      const i18n = await makeI18n(lng)
      const ids = extraNavItems('settings').map(item => item.id)
      expect(ids).toContain('speed-levels')
      expect(ids.filter(id => !i18n.exists(`settings.${id}.title`))).toEqual([])
    })
  }

  it('the Persian texts are Persian, not copies of the English ones', async () => {
    const en = await makeI18n('en')
    const fa = await makeI18n('fa')
    expect(featureKeys.filter(key => en.t(key, options) === fa.t(key, options))).toEqual([])
  })

  it('the Persian texts keep the upstream word for node and carry no Arabic diacritic marks', () => {
    const fa = JSON.parse(readFileSync(join(dashboardRoot, 'src', 'fork', 'locales', 'fa.json'), 'utf8')) as { settings?: { speedLevels?: unknown } }
    const texts = leaves(fa.settings?.speedLevels)
    expect(texts.length).toBeGreaterThan(40)
    for (const text of texts) {
      expect(text).not.toMatch(/[ً-ٰٟ]/)
      expect(text).not.toContain('نود')
    }
    expect(texts.some(text => text.includes('گره'))).toBe(true)
  })
})
