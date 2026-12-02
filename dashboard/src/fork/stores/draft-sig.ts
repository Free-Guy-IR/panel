import { isForkCoreKind } from './core-editor-types'

type DraftSigView = {
  kind: string
  ovDraft: unknown
  l2tpDraft: unknown
}

export function forkDraftSig(s: DraftSigView): string | null {
  if (!isForkCoreKind(s.kind)) return null
  if (s.kind === 'openvpn') return JSON.stringify(s.ovDraft)
  return JSON.stringify(s.l2tpDraft)
}
