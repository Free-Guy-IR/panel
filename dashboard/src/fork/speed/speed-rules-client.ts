import { fetcher } from '@/service/http'
import { useMutation, useQuery, useQueryClient, type QueryClient, type QueryKey } from '@tanstack/react-query'
import { speedLevelsKey } from './speed-client'
import { rulesNeedFastPolling, type AbsorbResult, type Rule, type RulePayload, type SpeedRulesResponse } from './speed-rule'

export const SPEED_RULES_PATH = '/api/fork/speed-rules'
export const RULES_POLL_MS = 30_000
export const RULES_SWITCHING_POLL_MS = 5_000

export const speedRulesKey = [SPEED_RULES_PATH] as const
export const absorbPreviewKey = (ruleId: number) => [`${SPEED_RULES_PATH}/absorb-preview`, ruleId] as const

const rulePath = (ruleId: number) => `${SPEED_RULES_PATH}/${ruleId}`

export const listSpeedRules = (signal?: AbortSignal) => fetcher<SpeedRulesResponse>(SPEED_RULES_PATH, { method: 'GET', signal })

export const getSpeedRule = (ruleId: number, signal?: AbortSignal) => fetcher<Rule>(rulePath(ruleId), { method: 'GET', signal })

export const createSpeedRule = (payload: RulePayload) => fetcher<Rule>(SPEED_RULES_PATH, { method: 'POST', body: payload })

export const updateSpeedRule = (ruleId: number, payload: RulePayload) => fetcher<Rule>(rulePath(ruleId), { method: 'PUT', body: payload })

export const deleteSpeedRule = (ruleId: number) => fetcher<{ id: number }>(rulePath(ruleId), { method: 'DELETE' })

export const absorbSpeedRule = (ruleId: number, dryRun: boolean) => fetcher<AbsorbResult>(`${rulePath(ruleId)}/absorb`, { method: 'POST', body: { dry_run: dryRun } })

export const saveSpeedRule = ({ ruleId, payload }: { ruleId: number | null; payload: RulePayload }) => (ruleId === null ? createSpeedRule(payload) : updateSpeedRule(ruleId, payload))

export const rulesRefetchInterval = (data: SpeedRulesResponse | undefined) => (rulesNeedFastPolling(data?.rules) ? RULES_SWITCHING_POLL_MS : RULES_POLL_MS)

const isUserSpeedKey = (key: QueryKey) => key[0] === '/api/fork/users' && key[2] === 'speed'

function refreshAfterWrite(client: QueryClient) {
  return Promise.all([
    client.invalidateQueries({ queryKey: speedRulesKey }),
    client.invalidateQueries({ queryKey: speedLevelsKey }),
    client.invalidateQueries({ predicate: query => isUserSpeedKey(query.queryKey) }),
  ])
}

export const saveRuleMutation = (client: QueryClient) => ({
  mutationFn: saveSpeedRule,
  onSuccess: () => refreshAfterWrite(client),
})

export const deleteRuleMutation = (client: QueryClient) => ({
  mutationFn: deleteSpeedRule,
  onSettled: () => refreshAfterWrite(client),
})

export const absorbRuleMutation = (client: QueryClient) => ({
  mutationFn: ({ ruleId, dryRun }: { ruleId: number; dryRun: boolean }) => absorbSpeedRule(ruleId, dryRun),
  onSuccess: (_result: AbsorbResult, { dryRun }: { ruleId: number; dryRun: boolean }) => (dryRun ? undefined : refreshAfterWrite(client)),
})

export function useSpeedRules(enabled: boolean) {
  return useQuery({
    queryKey: speedRulesKey,
    queryFn: ({ signal }) => listSpeedRules(signal),
    enabled,
    refetchOnWindowFocus: false,
    refetchInterval: query => rulesRefetchInterval(query.state.data),
  })
}

export function useAbsorbPreview(ruleId: number, enabled: boolean) {
  return useQuery({
    queryKey: absorbPreviewKey(ruleId),
    queryFn: () => absorbSpeedRule(ruleId, true),
    enabled,
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
}

export function useSaveSpeedRule() {
  const queryClient = useQueryClient()
  return useMutation(saveRuleMutation(queryClient))
}

export function useDeleteSpeedRule() {
  const queryClient = useQueryClient()
  return useMutation(deleteRuleMutation(queryClient))
}

export function useAbsorbSpeedRule() {
  const queryClient = useQueryClient()
  return useMutation(absorbRuleMutation(queryClient))
}
