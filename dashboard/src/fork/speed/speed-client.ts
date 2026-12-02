import { fetcher } from '@/service/http'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { needsPolling, type SpeedLevel, type SpeedLevelPayload, type SpeedLevelsResponse, type UserSpeed } from './speed-cap'
import { rulesNeedFastPolling } from './speed-rule'
import type { SpeedScope } from './speed-scope'

export const SPEED_LEVELS_PATH = '/api/fork/speed-levels'
export const USER_SPEED_POLL_MS = 10_000

export const speedLevelsKey = [SPEED_LEVELS_PATH] as const
export const userSpeedKey = (username: string) => ['/api/fork/users', username, 'speed'] as const

const levelPath = (levelId: number) => `${SPEED_LEVELS_PATH}/${levelId}`
const userPath = (username: string) => `/api/fork/users/${encodeURIComponent(username)}`

export const listSpeedLevels = (signal?: AbortSignal) => fetcher<SpeedLevelsResponse>(SPEED_LEVELS_PATH, { method: 'GET', signal })

export const createSpeedLevel = (payload: SpeedLevelPayload) => fetcher<SpeedLevel>(SPEED_LEVELS_PATH, { method: 'POST', body: payload })

export const updateSpeedLevel = (levelId: number, payload: SpeedLevelPayload) => fetcher<SpeedLevel>(levelPath(levelId), { method: 'PUT', body: payload })

export const deleteSpeedLevel = (levelId: number) => fetcher<{ id: number }>(levelPath(levelId), { method: 'DELETE' })

export const getUserSpeed = (username: string, signal?: AbortSignal) => fetcher<UserSpeed>(`${userPath(username)}/speed`, { method: 'GET', signal })

export const assignUserSpeedLevel = (username: string, levelId: number | null, scope?: SpeedScope) =>
  fetcher<UserSpeed>(`${userPath(username)}/speed-level`, { method: 'PUT', body: scope === undefined ? { level_id: levelId } : { level_id: levelId, scope } })

export function useSpeedLevels(enabled: boolean) {
  return useQuery({
    queryKey: speedLevelsKey,
    queryFn: ({ signal }) => listSpeedLevels(signal),
    enabled,
    refetchOnWindowFocus: false,
  })
}

export function useUserSpeed(username: string | null, enabled: boolean) {
  return useQuery({
    queryKey: userSpeedKey(username ?? ''),
    queryFn: ({ signal }) => getUserSpeed(username as string, signal),
    enabled: enabled && !!username,
    retry: false,
    refetchOnWindowFocus: false,
    refetchInterval: query => (needsPolling(query.state.data) || rulesNeedFastPolling(query.state.data?.rules) ? USER_SPEED_POLL_MS : false),
  })
}

export function useSaveSpeedLevel() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ levelId, payload }: { levelId: number | null; payload: SpeedLevelPayload }) => (levelId === null ? createSpeedLevel(payload) : updateSpeedLevel(levelId, payload)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: speedLevelsKey })
      queryClient.invalidateQueries({ queryKey: ['/api/fork/users'] })
    },
  })
}

export function useDeleteSpeedLevel() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (levelId: number) => deleteSpeedLevel(levelId),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: speedLevelsKey })
    },
  })
}

export function useAssignUserSpeedLevel() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ username, levelId, scope }: { username: string; levelId: number | null; scope?: SpeedScope }) => assignUserSpeedLevel(username, levelId, scope),
    onSuccess: (speed, { username }) => {
      queryClient.setQueryData(userSpeedKey(username), speed)
      queryClient.invalidateQueries({ queryKey: speedLevelsKey })
    },
  })
}
