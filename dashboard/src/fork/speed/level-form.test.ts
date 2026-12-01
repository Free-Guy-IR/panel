import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { zodResolver } from '@hookform/resolvers/zod'
import i18next from 'i18next'
import { mergeForkLocale } from '@/fork/locales'
import { levelFormDefaultValues, levelFormSchema, levelFormValues, toLevelPayload, type LevelFormValues } from './level-form'
import type { SpeedLevel } from './speed-cap'

const dashboardRoot = join(import.meta.dir, '..', '..', '..')

const makeI18n = async (lng: 'en' | 'fa') => {
  const instance = i18next.createInstance()
  const translation = mergeForkLocale(JSON.parse(readFileSync(join(dashboardRoot, 'public', 'statics', 'locales', `${lng}.json`), 'utf8')), lng)
  await instance.init({ lng, fallbackLng: 'en', resources: { [lng]: { translation } }, interpolation: { escapeValue: true } })
  return instance
}

const level = (overrides: Partial<SpeedLevel>): SpeedLevel => ({
  id: 1,
  name: 'Gold',
  down_mbps: 10,
  up_mbps: null,
  users_using: 0,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  ...overrides,
})

const levels = [level({ id: 1, name: 'Bronze' }), level({ id: 2, name: 'Gold' })]

const resolve = async (lng: 'en' | 'fa', values: LevelFormValues, context: Parameters<typeof levelFormSchema>[1]) => {
  const i18n = await makeI18n(lng)
  const resolver = zodResolver(levelFormSchema(i18n.t, context))
  return resolver(values, undefined, { fields: {}, shouldUseNativeValidation: false })
}

describe('level form schema through the react-hook-form resolver', () => {
  it('accepts a valid level and leaves no errors', async () => {
    const result = await resolve('en', { name: 'Silver', down_mbps: '20', up_mbps: '' }, { levels })
    expect(result.errors).toEqual({})
  })

  it('puts a localized duplicate-name error on the name field', async () => {
    const en = await resolve('en', { name: 'gold', down_mbps: '20', up_mbps: '' }, { levels })
    expect(en.errors.name?.message).toBe('Another level already has this name.')
    const fa = await resolve('fa', { name: 'gold', down_mbps: '20', up_mbps: '' }, { levels })
    expect(fa.errors.name?.message).toBe('سطح دیگری همین نام را دارد.')
  })

  it('puts range and whole-number errors on the API field names', async () => {
    const result = await resolve('en', { name: 'Silver', down_mbps: '0', up_mbps: '2.5' }, { levels })
    expect(result.errors.down_mbps?.message).toBe('Enter a value from 1 to 10000 Mbit/s.')
    expect(result.errors.up_mbps?.message).toBe('Enter a whole number of Mbit/s.')
    expect(result.errors.name).toBeUndefined()
  })

  it('refuses a new level past the limit as a form-wide error', async () => {
    const full = Array.from({ length: 32 }, (_, index) => level({ id: index + 1, name: `L${index + 1}` }))
    const result = await resolve('en', { name: 'new', down_mbps: '10', up_mbps: '' }, { levels: full })
    expect((result.errors as Record<string, { message?: string }>).root?.message).toBe('At most 32 speed levels can exist.')
  })

  it('lets a level be edited at the limit', async () => {
    const full = Array.from({ length: 32 }, (_, index) => level({ id: index + 1, name: `L${index + 1}` }))
    const result = await resolve('en', { name: 'L1', down_mbps: '15', up_mbps: '' }, { levels: full, editingId: 1 })
    expect(result.errors).toEqual({})
  })
})

describe('level form values', () => {
  it('fills the form from a level, an empty upload meaning unlimited', () => {
    expect(levelFormValues(level({ name: 'Gold', down_mbps: 10, up_mbps: null }))).toEqual({ name: 'Gold', down_mbps: '10', up_mbps: '' })
    expect(levelFormValues(level({ name: 'Gold', down_mbps: 10, up_mbps: 4 }))).toEqual({ name: 'Gold', down_mbps: '10', up_mbps: '4' })
    expect(levelFormValues(null)).toEqual(levelFormDefaultValues)
  })

  it('turns valid form values into the contract payload', () => {
    expect(toLevelPayload({ name: ' Silver ', down_mbps: '۲۰', up_mbps: '' }, { levels })).toEqual({ name: 'Silver', down_mbps: 20, up_mbps: null })
    expect(toLevelPayload({ name: 'Silver', down_mbps: '20', up_mbps: '5' }, { levels })).toEqual({ name: 'Silver', down_mbps: 20, up_mbps: 5 })
    expect(toLevelPayload({ name: '', down_mbps: '20', up_mbps: '' }, { levels })).toBeNull()
  })
})
