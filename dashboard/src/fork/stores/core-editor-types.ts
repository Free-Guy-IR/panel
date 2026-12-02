import type { OpenVPNCoreDraft } from '@pasarguard/openvpn-config-kit'
import type { L2TPCoreDraft } from '@pasarguard/l2tp-config-kit'

export type OvCoreSection = 'instances' | 'pki' | 'advanced'

export type L2tpCoreSection = 'settings' | 'advanced'

export type ForkCoreSection = OvCoreSection | L2tpCoreSection

export type ForkCoreKind = 'openvpn' | 'l2tp'

export type ForkPersistedFields = {
  ovDraft: OpenVPNCoreDraft | null
  l2tpDraft: L2TPCoreDraft | null
}

export interface ForkCoreEditorSlice extends ForkPersistedFields {
  ovBaseline: OpenVPNCoreDraft | null
  l2tpBaseline: L2TPCoreDraft | null
  setOvDraft: (d: OpenVPNCoreDraft) => void
  updateOvDraft: (updater: (d: OpenVPNCoreDraft) => OpenVPNCoreDraft) => void
  setL2tpDraft: (d: L2TPCoreDraft) => void
  updateL2tpDraft: (updater: (d: L2TPCoreDraft) => L2TPCoreDraft) => void
}

export function isForkCoreKind(kind: string): kind is ForkCoreKind {
  return kind === 'openvpn' || kind === 'l2tp'
}
