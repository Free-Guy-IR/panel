import { Badge } from '@/components/ui/badge'
import { cn } from '@/lib/utils'
import { AlertTriangle } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { DEFAULT_ZONE, isSwitching, ruleBadge, type RuleBadge, type RuleWarning } from './speed-rule'
import { ruleBadgeLabel } from './speed-messages'

const BADGE_CLASSES: Record<RuleBadge, string> = {
  active: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
  inactive: 'border-muted-foreground/30 bg-muted text-muted-foreground',
  unknown: 'border-destructive/40 bg-destructive/10 text-destructive',
}

interface StatusSubject {
  active_now: boolean | null
  active_applied: boolean
  enabled?: boolean
}

export function RuleStatusBadges({ rule }: { rule: StatusSubject }) {
  const { t } = useTranslation()
  const badge = ruleBadge(rule.active_now)
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <Badge variant="outline" data-status={badge} className={cn('font-medium', BADGE_CLASSES[badge])}>
        {ruleBadgeLabel(t, badge)}
      </Badge>
      {isSwitching(rule) && (
        <Badge variant="outline" data-status="switching" className="border-amber-500/40 bg-amber-500/10 font-medium text-amber-700 dark:text-amber-400">
          {t('settings.speedLevels.rules.status.switching')}
        </Badge>
      )}
      {rule.enabled === false && (
        <Badge variant="outline" data-status="paused" className="font-medium">
          {t('settings.speedLevels.rules.status.paused')}
        </Badge>
      )}
    </div>
  )
}

interface WarningContext {
  zone: string | null | undefined
  ruleNames: ReadonlyMap<number, string>
  nodeNames: ReadonlyMap<number, string>
}

function namedNodes(nodeIds: readonly number[], nodeNames: ReadonlyMap<number, string>): string {
  return nodeIds.map(nodeId => nodeNames.get(nodeId) ?? `#${nodeId}`).join(', ')
}

function WarningText({ warning, context }: { warning: RuleWarning; context: WarningContext }) {
  const { t } = useTranslation()
  const tags = warning.tags ?? []
  const nodeIds = warning.node_ids ?? []
  const tagList = tags.length > 0 && (
    <bdi dir="ltr" className="font-mono">
      {tags.join(', ')}
    </bdi>
  )
  switch (warning.kind) {
    case 'overlaps':
      return (
        <>
          {t('settings.speedLevels.rules.warnings.overlaps')}{' '}
          {warning.rule_id != null && <bdi className="font-medium">{context.ruleNames.get(warning.rule_id) ?? `#${warning.rule_id}`}</bdi>}
          {nodeIds.length > 0 && (
            <>
              {' · '}
              {t('settings.speedLevels.rules.fields.servers')}: <bdi>{namedNodes(nodeIds, context.nodeNames)}</bdi>
            </>
          )}
          {tagList && (
            <>
              {' · '}
              {t('settings.speedLevels.rules.fields.configs')}: {tagList}
            </>
          )}
        </>
      )
    case 'no_groups':
      return <>{t('settings.speedLevels.rules.warnings.noGroups')}</>
    case 'no_members':
      return <>{t('settings.speedLevels.rules.warnings.noMembers')}</>
    case 'no_servers':
      return <>{t('settings.speedLevels.rules.warnings.noServers')}</>
    case 'unknown_tags':
      return (
        <>
          {t('settings.speedLevels.rules.warnings.unknownTags')} {tagList}
        </>
      )
    case 'paused':
      return <>{t('settings.speedLevels.rules.warnings.paused')}</>
    case 'zone_error':
      return (
        <>
          {t('settings.speedLevels.rules.warnings.zoneError')}{' '}
          <bdi dir="ltr" className="font-mono">
            {context.zone ?? DEFAULT_ZONE}
          </bdi>
        </>
      )
    default:
      return (
        <>
          {t('settings.speedLevels.rules.warnings.other')} <code>{warning.kind}</code>
        </>
      )
  }
}

export function RuleWarningList({ warnings, zone, ruleNames, nodeNames, title }: WarningContext & { warnings: readonly RuleWarning[]; title?: ReactNode }) {
  if (!warnings.length) return null
  return (
    <div className="space-y-1.5">
      {title}
      <ul className="space-y-1.5">
        {warnings.map((warning, index) => (
          <li key={`${warning.kind}-${index}`} data-rule-warning={warning.kind} className="flex items-start gap-1.5 text-xs leading-relaxed text-amber-700 dark:text-amber-400">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span className="min-w-0">
              <WarningText warning={warning} context={{ zone, ruleNames, nodeNames }} />
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}
