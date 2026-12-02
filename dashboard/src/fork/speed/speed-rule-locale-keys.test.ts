import { describe, expect, it } from 'bun:test'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { dashboardRoot, makeI18n, type TestLanguage } from './speed-rule-test-kit'

const speedDir = join(dashboardRoot, 'src', 'fork', 'speed')
const sources = [
  ...readdirSync(speedDir)
    .filter(name => /\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name))
    .map(name => join(speedDir, name)),
  join(dashboardRoot, 'src', 'fork', 'pages', 'speed-levels.tsx'),
  join(dashboardRoot, 'src', 'fork', 'users', 'user-speed-section.tsx'),
]
const code = sources.map(file => readFileSync(file, 'utf8')).join('\n')
const ruleKeys = [...new Set([...code.matchAll(/'(settings\.speedLevels\.rules\.[A-Za-z0-9_.]+)'/g)].map(match => match[1]))]
const options = { count: 2, used: 1, max: 1, start: '08:00', end: '01:00', users: 'u', rules: 'r' }
const languages: TestLanguage[] = ['en', 'fa', 'ru', 'zh']
const pluralForms: Record<TestLanguage, string[]> = { en: ['one', 'other'], fa: ['one', 'other'], ru: ['one', 'few', 'many', 'other'], zh: ['other'] }

const overlay = (lng: TestLanguage) => JSON.parse(readFileSync(join(dashboardRoot, 'src', 'fork', 'locales', `${lng}.json`), 'utf8')) as { settings?: { speedLevels?: { rules?: unknown } } }

const flatten = (tree: unknown, prefix = ''): Record<string, string> => {
  if (typeof tree === 'string') return { [prefix]: tree }
  if (typeof tree !== 'object' || tree === null) return {}
  return Object.assign({}, ...Object.entries(tree).map(([key, value]) => flatten(value, prefix ? `${prefix}.${key}` : key)))
}

const pluralBase = (key: string) => key.replace(/_(zero|one|two|few|many|other)$/, '')

describe('group rule translation keys', () => {
  it('the scan finds the rule keys the code uses', () => {
    expect(ruleKeys).toContain('settings.speedLevels.rules.title')
    expect(ruleKeys).toContain('settings.speedLevels.rules.status.switching')
    expect(ruleKeys).toContain('settings.speedLevels.rules.schedule.window')
    expect(ruleKeys).toContain('settings.speedLevels.rules.days.sat')
    expect(ruleKeys).toContain('settings.speedLevels.rules.absorb.inactiveWarning')
    expect(ruleKeys.length).toBeGreaterThan(100)
  })

  for (const lng of languages) {
    it(`every rule key the code uses resolves to its own string in ${lng}`, async () => {
      const i18n = await makeI18n(lng)
      expect(ruleKeys.filter(key => !(i18n.exists(key) || i18n.exists(key, { count: 2 })))).toEqual([])
      for (const key of ruleKeys) {
        const text = i18n.t(key, options)
        expect(typeof text).toBe('string')
        expect(text).not.toBe(key)
        expect(text.trim().length).toBeGreaterThan(0)
      }
    })
  }

  for (const lng of ['fa', 'ru', 'zh'] as const) {
    it(`the ${lng} rule texts are translations, not copies of the English ones`, async () => {
      const en = await makeI18n('en')
      const other = await makeI18n(lng)
      expect(ruleKeys.filter(key => en.t(key, options) === other.t(key, options))).toEqual([])
    })
  }

  it('the four languages define the same rule keys, with the plural forms each language needs', () => {
    const bases = languages.map(lng => [...new Set(Object.keys(flatten(overlay(lng).settings?.speedLevels?.rules)).map(pluralBase))].sort())
    for (const keys of bases.slice(1)) expect(keys).toEqual(bases[0])
    for (const lng of languages) {
      const keys = Object.keys(flatten(overlay(lng).settings?.speedLevels?.rules))
      const plural = [...new Set(keys.filter(key => pluralBase(key) !== key).map(pluralBase))]
      for (const base of plural) {
        expect(pluralForms[lng].filter(form => !keys.includes(`${base}_${form}`))).toEqual([])
      }
    }
  })

  it('the Persian rule texts carry no Arabic diacritic marks and keep the upstream word for node', () => {
    const texts = Object.values(flatten(overlay('fa').settings?.speedLevels?.rules))
    expect(texts.length).toBeGreaterThan(100)
    for (const text of texts) {
      expect(text).not.toMatch(/[ً-ٰٟ]/)
      expect(text).not.toContain('نود')
    }
  })

  it('the Persian texts use the owner words for the card, the switch and the state', () => {
    const fa = flatten(overlay('fa').settings?.speedLevels?.rules)
    expect(fa.title).toBe('قوانین گروهی')
    expect(fa['schedule.always']).toBe('همیشه')
    expect(fa['schedule.window']).toBe('ساعتی')
    expect(fa['status.active']).toBe('فعال است')
    expect(fa['status.inactive']).toBe('غیرفعال')
    expect(fa['status.switching']).toBe('در حال تغییر')
    expect(fa['days.sat']).toBe('شنبه')
  })
})
