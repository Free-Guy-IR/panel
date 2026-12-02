import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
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
import { UNLIMITED_VALUE, describeSpeedError, levelSelectValue, parseLevelSelectValue, speedPermissions, type SpeedLevel, type UserSpeed } from './speed-cap'
import { useAssignUserSpeedLevel, useSpeedLevels, useUserSpeed } from './speed-client'
import { mbpsText, sourceLabel, speedErrorMessage, speedErrorWithDetail } from './speed-messages'
import { DEFAULT_ZONE, speedSource, wallClock } from './speed-rule'
import { RuleStatusBadges } from './speed-rule-status'
import { SpeedScopeEditor } from './speed-scope-editor'
import { EVERYWHERE, assignmentBody, assignmentChanged, scopeDraftFrom, scopeError, scopeWarnings, type ScopeDraft } from './speed-scope'

type LevelOption = Pick<SpeedLevel, 'id' | 'name'> & { down_mbps: number | null; up_mbps: number | null }

function ScopeSummary({ speed }: { speed: UserSpeed }) {
  const { t } = useTranslation()
  const draft = scopeDraftFrom(speed.scope)
  const warnings = scopeWarnings(speed.scope)
  const names = new Map(speed.per_node.map(node => [node.node_id, node.node_name]))

  return (
    <div className="space-y-2">
      {warnings.noServers && (
        <Alert variant="destructive">
          <AlertDescription className="text-xs">{t('settings.speedLevels.scope.warningNoServers')}</AlertDescription>
        </Alert>
      )}
      {warnings.noConfigs && (
        <Alert variant="destructive">
          <AlertDescription className="text-xs">{t('settings.speedLevels.scope.warningNoConfigs')}</AlertDescription>
        </Alert>
      )}
      <div className="text-muted-foreground text-xs">
        {draft.mode === 'everywhere' ? (
          t('settings.speedLevels.scope.summaryEverywhere')
        ) : (
          <div className="flex flex-wrap gap-x-3 gap-y-1">
            <span>{t('settings.speedLevels.scope.summarySelected')}:</span>
            {draft.nodeIds.length > 0 && (
              <span>
                {t('settings.speedLevels.scope.servers')}: <bdi>{draft.nodeIds.map(nodeId => names.get(nodeId) ?? `#${nodeId}`).join(', ')}</bdi>
              </span>
            )}
            {draft.inboundTags.length > 0 && (
              <span>
                {t('settings.speedLevels.scope.entryPoints')}:{' '}
                <bdi dir="ltr" className="font-mono">
                  {draft.inboundTags.join(', ')}
                </bdi>
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

export function SpeedSourceSummary({ speed, zone }: { speed: UserSpeed; zone: string }) {
  const { t } = useTranslation()
  const source = speedSource(speed)
  const rules = speed.rules ?? []

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.user.source')}:</span>
        <span data-source={source} className="font-medium">
          {sourceLabel(t, source)}
        </span>
      </div>
      {source === 'personal' && rules.length > 0 && <p className="text-xs text-amber-700 dark:text-amber-400">{t('settings.speedLevels.rules.user.overrideNote')}</p>}
      {rules.length > 0 && (
        <ul className="divide-y rounded-md border">
          {rules.map(rule => {
            const nextChange = wallClock(rule.next_change_at, zone)
            return (
              <li key={rule.id} className="flex flex-col gap-1.5 p-2.5 sm:flex-row sm:items-center sm:justify-between">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <bdi className="truncate text-sm font-medium">{rule.name}</bdi>
                  <RuleStatusBadges rule={rule} />
                  {rule.overridden && (
                    <Badge variant="outline" data-overridden="true" className="font-normal">
                      {t('settings.speedLevels.rules.user.overridden')}
                    </Badge>
                  )}
                </div>
                <div className="text-muted-foreground flex flex-wrap items-center gap-x-1.5 text-xs">
                  {nextChange ? (
                    <>
                      <span>{t('settings.speedLevels.rules.fields.nextChange')}:</span>
                      <bdi data-time="next-change" dir="ltr" className="tabular-nums">
                        {nextChange}
                      </bdi>
                      <bdi dir="ltr" className="font-mono text-[11px]">
                        {zone}
                      </bdi>
                    </>
                  ) : (
                    <span>{t('settings.speedLevels.rules.user.noNextChange')}</span>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

export function UserSpeedPanel({ username }: { username: string }) {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const permissions = speedPermissions(admin)
  const speedQuery = useUserSpeed(username, permissions.canReadUserSpeed)
  const levelsQuery = useSpeedLevels(permissions.canListLevels && permissions.canAssignLevel)
  const assign = useAssignUserSpeedLevel()
  const speed = speedQuery.data
  const currentLevelId = speed?.level?.id ?? null
  const scopeKey = JSON.stringify(speed?.scope ?? null)
  const [selection, setSelection] = useState(levelSelectValue(currentLevelId))
  const [draft, setDraft] = useState<ScopeDraft>(EVERYWHERE)

  useEffect(() => {
    setSelection(levelSelectValue(currentLevelId))
  }, [currentLevelId, username])

  useEffect(() => {
    setDraft(scopeDraftFrom(JSON.parse(scopeKey)))
  }, [scopeKey, username])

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
  const levelAssigned = speed.level !== null
  const source = speedSource(speed)
  const capped = source !== 'none'
  const inRuledGroups = (speed.rules ?? []).length > 0
  const groupCapped = source === 'group'
  const blocked = chosen === undefined || (chosen !== null && scopeError(draft) !== null)
  const changed = chosen !== undefined && assignmentChanged(speed, chosen, draft)

  const onApply = async () => {
    if (chosen === undefined || blocked || !changed) return
    const body = assignmentBody(chosen, draft)
    try {
      await assign.mutateAsync({ username, levelId: body.level_id, scope: body.scope })
      toast.success(t('success', { defaultValue: 'Success' }), { description: t('settings.speedLevels.user.saved') })
    } catch (error) {
      toast.error(t('error', { defaultValue: 'Error' }), { description: speedErrorWithDetail(t, describeSpeedError(error)) })
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 space-y-1">
          <div className="text-muted-foreground text-xs">{groupCapped ? t('settings.speedLevels.rules.user.personalLevel') : t('settings.speedLevels.user.current')}</div>
          <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
            <Gauge className="h-4 w-4 shrink-0" />
            {levelAssigned ? (
              <bdi>{speed.level?.name}</bdi>
            ) : (
              <span>{groupCapped ? t('settings.speedLevels.rules.user.noPersonalLevel') : t('settings.speedLevels.user.noLimit')}</span>
            )}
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
        <Button type="button" variant="outline" size="sm" className="h-8 gap-1.5" onClick={() => void speedQuery.refetch()} disabled={speedQuery.isFetching}>
          <RefreshCw className={cn('h-3.5 w-3.5', speedQuery.isFetching && 'animate-spin')} />
          {t('autoRefresh.refreshNow')}
        </Button>
      </div>

      <SpeedSourceSummary speed={speed} zone={DEFAULT_ZONE} />

      {levelAssigned && <ScopeSummary speed={speed} />}

      {permissions.canAssignLevel ? (
        <div className="space-y-3">
          <div className="space-y-2">
            <Label>{t('settings.speedLevels.user.level')}</Label>
            <Select value={selection} onValueChange={value => parseLevelSelectValue(value) !== undefined && setSelection(value)}>
              <SelectTrigger aria-label={t('settings.speedLevels.user.level')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={UNLIMITED_VALUE}>{inRuledGroups ? t('settings.speedLevels.rules.user.useGroupRules') : t('settings.speedLevels.user.noLimit')}</SelectItem>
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
          {chosen != null && <SpeedScopeEditor draft={draft} onChange={setDraft} canPickServers={permissions.canPickServers} canPickConfigs={permissions.canPickConfigs} />}
          <div className="flex justify-end">
            <LoaderButton type="button" onClick={onApply} isLoading={assign.isPending} disabled={blocked || !changed}>
              {t('apply')}
            </LoaderButton>
          </div>
        </div>
      ) : (
        <p className="text-muted-foreground text-xs">{t('settings.speedLevels.user.noAssignPermission')}</p>
      )}

      {capped && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.perNodeNote')}</p>}

      {(capped || speed.per_node.length > 0) && (
        <div className="space-y-2">
          <div className="text-sm font-medium">{t('settings.speedLevels.user.nodes')}</div>
          <NodeCapList perNode={speed.per_node} levelAssigned={capped} rules={speed.rules ?? []} />
        </div>
      )}
    </div>
  )
}
