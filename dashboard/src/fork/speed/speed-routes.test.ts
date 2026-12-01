import { describe, expect, it } from 'bun:test'
import type { AdminDetails } from '@/service/api'
import '@/fork/pages/routes'
import '@/fork/pages/tabs'
import { extraNavItems, extraRoutes } from '@/fork/registry'
import { canAccessRoute } from '@/utils/rbac'

const admin = (permissions: Record<string, Record<string, unknown>>, isOwner = false) => ({ username: 'a', role: { is_owner: isOwner, permissions } }) as unknown as AdminDetails

describe('speed levels page wiring', () => {
  it('registers the page under the settings routes', () => {
    expect(extraRoutes('settings').map(route => route.path)).toContain('/settings/speed-levels')
  })

  it('adds a settings tab that points at the page', () => {
    const tab = extraNavItems('settings').find(item => item.id === 'speed-levels')
    expect(tab?.url).toBe('/settings/speed-levels')
    expect(tab?.label).toBe('settings.speedLevels.title')
  })

  it('opens for an owner and for an admin who may read and update settings', () => {
    expect(canAccessRoute(admin({}, true), '/settings/speed-levels')).toBe(true)
    expect(canAccessRoute(admin({ settings: { read: true, update: true } }), '/settings/speed-levels')).toBe(true)
  })

  it('stays closed to an admin with node or user rights but no settings rights, as every settings tab does', () => {
    expect(canAccessRoute(admin({ nodes: { read: true, update: true }, users: { read: true, update: true } }), '/settings/speed-levels')).toBe(false)
  })
})
