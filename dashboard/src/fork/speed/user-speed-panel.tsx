import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { LoaderButton } from '@/components/ui/loader-button'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { useAdmin } from '@/hooks/use-admin'
import { cn } from '@/lib/utils'
import { Gauge, RefreshCw } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { NodeCapList } from './node-cap-list'
import { UNLIMITED_VALUE, describeSpeedError, levelSelectValue, parseLevelSelectValue, speedPermissions, type SpeedLevel } from './speed-cap'
import { useAssignUserSpeedLevel, useSpeedLevels, useUserSpeed } from './speed-client'
import { mbpsText, speedErrorMessage } from './speed-messages'

type LevelOption = Pick<SpeedLevel, 'id' | 'name'> & { down_mbps: number | null; up_mbps: number | null }

export function UserSpeedPanel({ username }: { username: string }) {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const permissions = speedPermissions(admin)
  const speedQuery = useUserSpeed(username, permissions.canReadUserSpeed)
  const levelsQuery = useSpeedLevels(permissions.canListLevels && permissions.canAssignLevel)
  const assign = useAssignUserSpeedLevel()
  const speed = speedQuery.data
  const currentLevelId = speed?.level?.id ?? null
  const [selection, setSelection] = useState(levelSelectValue(currentLevelId))

  useEffect(() => {
    setSelection(levelSelectValue(currentLevelId))
  }, [currentLevelId, username])

  const options = useMemo<LevelOption[]>(() => {
    const listed: LevelOption[] = levelsQuery.data?.levels ?? []
    if (speed?.level && !listed.some(level => level.id === speed.level?.id)) {
      return [...listed, { id: speed.level.id, name: speed.level.name, down_mbps: speed.down_mbps, up_mbps: speed.up_mbps }]
    }
    return listed
  }, [levelsQuery.data, speed])

  if (!permissions.canReadUserSpeed) {
    return <p className="text-muted-foreground text-sm">{t('settings.speedLevels.user.noReadPermission')}</p>
  }

  if (speedQuery.isLoading) {
    return (
      <div className="space-y-2">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-16 w-full" />
      </div>
    )
  }

  if (speedQuery.error || !speed) {
    return (
      <Alert variant="destructive">
        <AlertDescription className="text-sm">{speedErrorMessage(t, describeSpeedError(speedQuery.error))}</AlertDescription>
      </Alert>
    )
  }

  const chosen = parseLevelSelectValue(selection)
  const unchanged = chosen === currentLevelId
  const levelAssigned = speed.level !== null

  const onApply = async () => {
    if (chosen === undefined || unchanged) return
    try {
      await assign.mutateAsync({ username, levelId: chosen })
      toast.success(t('success', { defaultValue: 'Success' }), { description: t('settings.speedLevels.user.saved') })
    } catch (error) {
      toast.error(t('error', { defaultValue: 'Error' }), { description: speedErrorMessage(t, describeSpeedError(error)) })
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 space-y-1">
          <div className="text-muted-foreground text-xs">{t('settings.speedLevels.user.current')}</div>
          <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
            <Gauge className="h-4 w-4 shrink-0" />
            {levelAssigned ? <bdi>{speed.level?.name}</bdi> : <span>{t('settings.speedLevels.user.noLimit')}</span>}
          </div>
          {levelAssigned && (
            <div className="text-muted-foreground flex flex-wrap gap-x-3 text-xs">
              <span>
                {t('settings.speedLevels.columns.download')}: {mbpsText(t, speed.down_mbps)}
              </span>
              <span>
                {t('settings.speedLevels.columns.upload')}: {mbpsText(t, speed.up_mbps)}
              </span>
            </div>
          )}
        </div>
        <Button variant="outline" size="sm" className="h-8 gap-1.5" onClick={() => void speedQuery.refetch()} disabled={speedQuery.isFetching}>
          <RefreshCw className={cn('h-3.5 w-3.5', speedQuery.isFetching && 'animate-spin')} />
          {t('autoRefresh.refreshNow')}
        </Button>
      </div>

      {permissions.canAssignLevel ? (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
          <div className="flex-1 space-y-2">
            <Label>{t('settings.speedLevels.user.level')}</Label>
            <Select value={selection} onValueChange={setSelection}>
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={UNLIMITED_VALUE}>{t('settings.speedLevels.user.noLimit')}</SelectItem>
                {options.map(level => (
                  <SelectItem key={level.id} value={levelSelectValue(level.id)}>
                    <bdi>{level.name}</bdi>
                    <span className="text-muted-foreground ms-2 text-xs">
                      {mbpsText(t, level.down_mbps)} / {mbpsText(t, level.up_mbps)}
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <LoaderButton onClick={onApply} isLoading={assign.isPending} disabled={chosen === undefined || unchanged}>
            {t('apply')}
          </LoaderButton>
        </div>
      ) : (
        <p className="text-muted-foreground text-xs">{t('settings.speedLevels.user.noAssignPermission')}</p>
      )}

      {levelAssigned && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.perNodeNote')}</p>}

      {(levelAssigned || speed.per_node.length > 0) && (
        <div className="space-y-2">
          <div className="text-sm font-medium">{t('settings.speedLevels.user.nodes')}</div>
          <NodeCapList perNode={speed.per_node} levelAssigned={levelAssigned} />
        </div>
      )}
    </div>
  )
}
