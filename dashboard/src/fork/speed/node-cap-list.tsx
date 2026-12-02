import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { cn } from '@/lib/utils'
import dayjs from 'dayjs'
import { AlertTriangle, CheckCircle2, CircleSlash, Clock, type LucideIcon } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { uncappedBackends, visibleTone, type NodeCapStatus, type NodeCapTone, type UserRuleRef } from './speed-cap'
import { mbpsText, mergeWarningText, reasonText, stateLabel } from './speed-messages'

const TONE_CLASSES: Record<NodeCapTone, string> = {
  applied: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
  not_applied: 'border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-400',
  not_supported: 'border-destructive/40 bg-destructive/10 text-destructive',
}

const TONE_ICONS: Record<NodeCapTone, LucideIcon> = {
  applied: CheckCircle2,
  not_applied: Clock,
  not_supported: CircleSlash,
}

export function UncappedWarning({ backends }: { backends: string[] }) {
  const { t } = useTranslation()
  if (!backends.length) return null
  return (
    <Alert className="border-amber-500/50 bg-amber-500/10">
      <AlertTitle className="flex flex-wrap items-center gap-1.5 text-sm leading-relaxed">
        <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <span>{t('settings.speedLevels.uncappedWarning')}:</span>
        <bdi dir="ltr" className="font-mono text-xs">
          {backends.join(', ')}
        </bdi>
      </AlertTitle>
      <AlertDescription className="text-muted-foreground text-xs">{t('settings.speedLevels.uncappedHint')}</AlertDescription>
    </Alert>
  )
}

function EffectiveCapLine({ node, ruleNames }: { node: NodeCapStatus; ruleNames: ReadonlyMap<number, string> }) {
  const { t } = useTranslation()
  const cap = node.effective
  if (cap === undefined) return null
  if (cap === null) return <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.node.noCapHere')}</p>
  const tags = cap.inbound_tags ?? []
  const fromRules = node.from_rules ?? []
  const warnings = node.warnings ?? []
  return (
    <div data-effective={node.node_id} className="space-y-1 text-xs leading-relaxed">
      <p className="flex flex-wrap gap-x-2 gap-y-0.5">
        <span className="text-muted-foreground">{t('settings.speedLevels.rules.node.inForce')}:</span>
        <span>
          {t('settings.speedLevels.columns.download')} {mbpsText(t, cap.down_mbps)}
        </span>
        <span>
          {t('settings.speedLevels.columns.upload')} {mbpsText(t, cap.up_mbps)}
        </span>
        {tags.length > 0 ? (
          <bdi dir="ltr" className="font-mono">
            {tags.join(', ')}
          </bdi>
        ) : (
          <span>{t('settings.speedLevels.rules.node.allConfigs')}</span>
        )}
      </p>
      {fromRules.length > 0 && (
        <p className="flex flex-wrap gap-x-1.5">
          <span className="text-muted-foreground">{t('settings.speedLevels.rules.node.fromRules')}:</span>
          {fromRules.map((ruleId, index) => (
            <bdi key={ruleId}>
              {ruleNames.get(ruleId) ?? `#${ruleId}`}
              {index < fromRules.length - 1 ? ',' : ''}
            </bdi>
          ))}
        </p>
      )}
      {warnings.map(warning => (
        <p key={warning} data-merge-warning={warning} className="text-amber-700 dark:text-amber-400">
          {mergeWarningText(t, warning) ?? (
            <>
              {t('settings.speedLevels.rules.node.otherWarning')} <code>{warning}</code>
            </>
          )}
        </p>
      ))}
    </div>
  )
}

export function NodeCapList({ perNode, levelAssigned, rules = [] }: { perNode: NodeCapStatus[]; levelAssigned: boolean; rules?: readonly UserRuleRef[] }) {
  const { t } = useTranslation()
  const ruleNames = new Map(rules.map(rule => [rule.id, rule.name]))
  if (!perNode.length) {
    return levelAssigned ? <p className="text-muted-foreground text-xs">{t('settings.speedLevels.user.noNodes')}</p> : null
  }
  return (
    <div className="space-y-3">
      {levelAssigned ? <UncappedWarning backends={uncappedBackends(perNode)} /> : <p className="text-muted-foreground text-xs">{t('settings.speedLevels.user.removalPending')}</p>}
      <ul className="divide-y rounded-md border">
        {perNode.map(node => {
          const tone = visibleTone(node)
          const reason = tone === null ? null : reasonText(t, node.reason)
          const backends = node.uncapped_backends ?? []
          const Icon = tone === null ? null : TONE_ICONS[tone]
          return (
            <li key={node.node_id} className="flex flex-col gap-2 p-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0 space-y-1">
                <div className="flex items-center gap-2">
                  {node.node_name && <bdi className="truncate text-sm font-medium">{node.node_name}</bdi>}
                  <bdi className="text-muted-foreground/70 font-mono text-[10px]">#{node.node_id}</bdi>
                </div>
                {tone === null && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.user.detailsHidden')}</p>}
                {reason && (
                  <p className="text-muted-foreground text-xs leading-relaxed">
                    <bdi>{reason}</bdi>
                  </p>
                )}
                {tone !== null && <EffectiveCapLine node={node} ruleNames={ruleNames} />}
                {levelAssigned && backends.length > 0 && (
                  <p className="text-xs text-amber-700 dark:text-amber-400">
                    {t('settings.speedLevels.nodeUncapped')}:{' '}
                    <bdi dir="ltr" className="font-mono">
                      {backends.join(', ')}
                    </bdi>
                  </p>
                )}
              </div>
              {tone !== null && Icon && (
                <div className="flex shrink-0 flex-col items-start gap-1 sm:items-end">
                  <Badge variant="outline" className={cn('gap-1 font-medium', TONE_CLASSES[tone])}>
                    <Icon className="h-3 w-3" />
                    {stateLabel(t, tone)}
                  </Badge>
                  {node.confirmed_at && (
                    <span className="text-muted-foreground text-[10px]">
                      {t('settings.speedLevels.user.confirmedAt')}{' '}
                      <bdi dir="ltr" className="tabular-nums">
                        {dayjs(node.confirmed_at).format('YYYY-MM-DD HH:mm')}
                      </bdi>
                    </span>
                  )}
                </div>
              )}
            </li>
          )
        })}
      </ul>
    </div>
  )
}
