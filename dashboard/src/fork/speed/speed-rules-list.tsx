import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { useGetNodesSimple } from '@/service/api'
import { RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'
import { useCallback, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { DEFAULT_ZONE, MAX_SPEED_RULES, describeRuleError, endsNextDay, isEveryDay, localWallClock, rulePermissions, scheduleDraftFrom, wallClock, type Rule } from './speed-rule'
import { SpeedRuleActionsMenu } from './speed-rule-actions-menu'
import SpeedRuleModal from './speed-rule-modal'
import { RuleStatusBadges, RuleWarningList } from './speed-rule-status'
import { useSpeedRules } from './speed-rules-client'
import { dayLabel, mbpsText, ruleErrorMessage } from './speed-messages'

export interface RulesListViewProps {
  rules: readonly Rule[]
  panelTime: string | null
  nodeNames: ReadonlyMap<number, string>
  canManage: boolean
  canAbsorb: boolean
  onEdit: (rule: Rule) => void
}

const Detail = ({ label, children }: { label: string; children: ReactNode }) => (
  <div className="min-w-0 space-y-0.5">
    <dt className="text-muted-foreground">{label}</dt>
    <dd className="min-w-0 break-words">{children}</dd>
  </div>
)

function ScheduleText({ rule }: { rule: Rule }) {
  const { t } = useTranslation()
  const schedule = scheduleDraftFrom(rule.schedule)
  if (schedule.mode !== 'window') return <span>{t('settings.speedLevels.rules.schedule.always')}</span>
  const range = endsNextDay(schedule)
    ? t('settings.speedLevels.rules.schedule.rangeNextDay', { start: schedule.start, end: schedule.end })
    : t('settings.speedLevels.rules.schedule.range', { start: schedule.start, end: schedule.end })
  return (
    <span className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
      <span>
        {t('settings.speedLevels.rules.schedule.window')}: {range}
      </span>
      {isEveryDay(schedule.days) ? (
        <span>{t('settings.speedLevels.rules.schedule.everyDay')}</span>
      ) : (
        schedule.days.map(day => (
          <span key={day} data-day={day} className="bg-muted rounded px-1.5 py-0.5 text-[11px]">
            {dayLabel(t, day)}
          </span>
        ))
      )}
      <bdi dir="ltr" className="text-muted-foreground font-mono text-[11px]">
        {schedule.timezone}
      </bdi>
    </span>
  )
}

function RuleTimes({ rule, panelTime }: { rule: Rule; panelTime: string | null }) {
  const { t } = useTranslation()
  const zone = rule.schedule.timezone ?? DEFAULT_ZONE
  const nextChange = localWallClock(rule.next_change_local) ?? wallClock(rule.next_change_at, zone)
  const panelNow = wallClock(panelTime, zone)
  return (
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
      {nextChange ? (
        <bdi data-time="next-change" dir="ltr" className="font-medium tabular-nums">
          {nextChange}
        </bdi>
      ) : (
        <span>{t('settings.speedLevels.rules.schedule.noNextChange')}</span>
      )}
      {panelNow && (
        <span className="text-muted-foreground">
          {t('settings.speedLevels.rules.schedule.panelTime')}:{' '}
          <bdi data-time="panel" dir="ltr" className="tabular-nums">
            {panelNow}
          </bdi>
        </span>
      )}
    </span>
  )
}

function ServersText({ rule, nodeNames }: { rule: Rule; nodeNames: ReadonlyMap<number, string> }) {
  const { t } = useTranslation()
  const nodeIds = rule.scope?.node_ids
  if (nodeIds == null) return <span>{t('settings.speedLevels.rules.fields.allServers')}</span>
  if (nodeIds.length === 0) return <span className="text-destructive">{t('settings.speedLevels.rules.fields.noServer')}</span>
  return <bdi>{nodeIds.map(nodeId => nodeNames.get(nodeId) ?? `#${nodeId}`).join(', ')}</bdi>
}

function ConfigsText({ rule }: { rule: Rule }) {
  const { t } = useTranslation()
  const tags = rule.scope?.inbound_tags
  if (tags == null) return <span>{t('settings.speedLevels.rules.fields.allConfigs')}</span>
  if (tags.length === 0) return <span className="text-destructive">{t('settings.speedLevels.rules.fields.noConfig')}</span>
  return (
    <bdi dir="ltr" className="font-mono">
      {tags.join(', ')}
    </bdi>
  )
}

interface RuleRowProps extends Omit<RulesListViewProps, 'rules'> {
  rule: Rule
  ruleNames: ReadonlyMap<number, string>
}

function RuleRow({ rule, ruleNames, panelTime, nodeNames, canManage, canAbsorb, onEdit }: RuleRowProps) {
  const { t } = useTranslation()
  return (
    <li
      className={cn('space-y-3 rounded-lg border p-3 sm:p-4', canManage && 'hover:bg-accent/40 cursor-pointer transition-colors')}
      onClick={canManage ? () => onEdit(rule) : undefined}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 space-y-1.5">
          <bdi className="block truncate text-sm font-medium sm:text-base">{rule.name}</bdi>
          <RuleStatusBadges rule={rule} />
        </div>
        {canManage && <SpeedRuleActionsMenu rule={rule} canManage={canManage} canAbsorb={canAbsorb} onEdit={onEdit} className="shrink-0" />}
      </div>
      <dl className="grid gap-x-6 gap-y-2.5 text-xs sm:grid-cols-2">
        <Detail label={t('settings.speedLevels.rules.fields.level')}>
          <span className="flex flex-wrap gap-x-2">
            <bdi className="font-medium">{rule.level.name}</bdi>
            <span>
              {t('settings.speedLevels.columns.download')} {mbpsText(t, rule.level.down_mbps)}
            </span>
            <span>
              {t('settings.speedLevels.columns.upload')} {mbpsText(t, rule.level.up_mbps)}
            </span>
          </span>
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.groups')}>
          {rule.groups.length ? (
            <span className="flex flex-wrap gap-1">
              {rule.groups.map(group => (
                <Badge key={group.id} variant="secondary" className="font-normal">
                  <bdi>{group.name ?? `#${group.id}`}</bdi>
                </Badge>
              ))}
            </span>
          ) : (
            <span className="text-destructive">{t('settings.speedLevels.rules.fields.noGroup')}</span>
          )}
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.servers')}>
          <ServersText rule={rule} nodeNames={nodeNames} />
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.configs')}>
          <ConfigsText rule={rule} />
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.schedule')}>
          <ScheduleText rule={rule} />
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.nextChange')}>
          <RuleTimes rule={rule} panelTime={panelTime} />
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.members')}>
          <span data-count="members" className="tabular-nums">
            {rule.members}
          </span>
        </Detail>
        <Detail label={t('settings.speedLevels.rules.fields.overridden')}>
          <span data-count="overridden" className="tabular-nums">
            {rule.overridden_by_personal}
          </span>
        </Detail>
      </dl>
      <RuleWarningList warnings={rule.warnings} zone={rule.schedule.timezone} ruleNames={ruleNames} nodeNames={nodeNames} />
    </li>
  )
}

export function RulesListView({ rules, panelTime, nodeNames, canManage, canAbsorb, onEdit }: RulesListViewProps) {
  const { t } = useTranslation()
  const ruleNames = useMemo(() => new Map(rules.map(rule => [rule.id, rule.name])), [rules])
  if (!rules.length) {
    return (
      <Card>
        <CardContent className="p-8 text-center">
          <p className="text-muted-foreground text-sm">{t('settings.speedLevels.rules.empty')}</p>
        </CardContent>
      </Card>
    )
  }
  return (
    <ul className="space-y-3">
      {rules.map(rule => (
        <RuleRow key={rule.id} rule={rule} ruleNames={ruleNames} panelTime={panelTime} nodeNames={nodeNames} canManage={canManage} canAbsorb={canAbsorb} onEdit={onEdit} />
      ))}
    </ul>
  )
}

interface SpeedRulesListProps {
  isDialogOpen: boolean
  onOpenChange: (open: boolean) => void
}

const EMPTY_RULES: Rule[] = []

export default function SpeedRulesList({ isDialogOpen, onOpenChange }: SpeedRulesListProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin } = useAdmin()
  const permissions = rulePermissions(admin)
  const canManage = permissions.canManageRules
  const { data, isLoading, isFetching, error, refetch } = useSpeedRules(permissions.canListRules)
  const nodesQuery = useGetNodesSimple({ all: true }, { query: { enabled: permissions.canListRules && permissions.canPickServers } })
  const [editingRule, setEditingRule] = useState<Rule | null>(null)
  const rules = data?.rules ?? EMPTY_RULES
  const maxRules = data?.max_rules ?? MAX_SPEED_RULES
  const nodeNames = useMemo(() => new Map((nodesQuery.data?.nodes ?? []).map(node => [node.id, node.name])), [nodesQuery.data])

  const handleEdit = useCallback(
    (rule: Rule) => {
      if (!canManage) return
      setEditingRule(rule)
      onOpenChange(true)
    },
    [canManage, onOpenChange],
  )

  if (!permissions.canListRules) {
    return <p className="text-muted-foreground text-sm">{t('settings.speedLevels.rules.noListPermission')}</p>
  }

  const loading = isLoading || (isFetching && !data)

  return (
    <div dir={dir} className="w-full space-y-4">
      <div className="flex items-center justify-between gap-2">
        <Badge variant="outline" className="tabular-nums">
          {t('settings.speedLevels.rules.count', { used: rules.length, max: maxRules })}
        </Badge>
        <Button
          type="button"
          size="icon-md"
          variant="ghost"
          onClick={() => void refetch()}
          className={cn('h-9 w-9 rounded-lg border', isFetching && 'opacity-70')}
          aria-label={t('autoRefresh.refreshNow')}
          title={t('autoRefresh.refreshNow')}
        >
          <RefreshCw className={cn('h-4 w-4', isFetching && 'animate-spin')} />
        </Button>
      </div>

      {error ? (
        <Alert variant="destructive">
          <AlertDescription className="text-sm">
            {t('settings.speedLevels.rules.loadError')} {ruleErrorMessage(t, describeRuleError(error), maxRules)}
          </AlertDescription>
        </Alert>
      ) : loading ? (
        <div className="space-y-3">
          {Array.from({ length: 2 }).map((_, index) => (
            <Skeleton key={index} className="h-40 w-full rounded-lg" />
          ))}
        </div>
      ) : (
        <RulesListView rules={rules} panelTime={data?.panel_time ?? null} nodeNames={nodeNames} canManage={canManage} canAbsorb={permissions.canAbsorb} onEdit={handleEdit} />
      )}

      {canManage && (
        <SpeedRuleModal
          open={isDialogOpen}
          onOpenChange={open => {
            if (!open) setEditingRule(null)
            onOpenChange(open)
          }}
          editingRule={editingRule}
          rules={rules}
          maxRules={maxRules}
          nodeNames={nodeNames}
        />
      )}
    </div>
  )
}
