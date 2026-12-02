import { describe, expect, it } from 'bun:test'
import { readFileSync } from 'node:fs'

import { isSupportedCoreEditorKind } from '../../features/core-editor/kit/core-kind'
import { isForkCoreKind } from '../stores/core-editor-types'

const readSource = (path: string) => readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8')

describe('the dashboard without the sing-box server core', () => {
  it('opens no sing-box core in the visual editor', () => {
    expect(isSupportedCoreEditorKind('singbox')).toBe(false)
    expect(isForkCoreKind('singbox')).toBe(false)
  })

  it('offers sing-box in neither core type picker', () => {
    for (const path of ['features/nodes/dialogs/core-config-modal.tsx', 'features/core-editor/routes/core-editor-page.tsx']) {
      expect({ path, offered: readSource(path).includes('<SelectItem value="singbox">') }).toEqual({ path, offered: false })
    }
  })

  it('still lets a node run OpenVPN, L2TP and WireGuard cores next to its primary core', () => {
    const nodeModal = readSource('features/nodes/dialogs/node-modal.tsx')
    expect(nodeModal).toContain("const MULTI_INSTANCE_CORE_TYPES = ['wg', 'openvpn', 'l2tp']")
  })
})
