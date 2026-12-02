import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { LoaderButton } from '@/components/ui/loader-button'
import useDirDetection from '@/hooks/use-dir-detection'
import type { TFunction } from 'i18next'
import { AlertTriangle, Loader2 } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { canConfirmAbsorb, describeRuleError, type AbsorbResult, type Rule, type RuleError } from './speed-rule'
import { useAbsorbPreview, useAbsorbSpeedRule } from './speed-rules-client'
import { ruleErrorWithDetail } from './speed-messages'

interface AbsorbPreviewProps {
  preview: AbsorbResult | undefined
  isLoading: boolean
  failed: boolean
  reason?: string | null
}

export function AbsorbPreview({ preview, isLoading, failed, reason }: AbsorbPreviewProps) {
  const { t } = useTranslation()
  if (isLoading) {
    return (
      <p className="text-muted-foreground flex items-center gap-2 text-sm">
        <Loader2 className="h-4 w-4 animate-spin" />
        {t('settings.speedLevels.rules.absorb.counting')}
      </p>
    )
  }
  if (failed) {
    return (
      <Alert variant="destructive">
        <AlertDescription className="space-y-1 text-sm">
          <span className="block">{t('settings.speedLevels.rules.absorb.failed')}</span>
          {reason && <bdi className="block text-xs">{reason}</bdi>}
        </AlertDescription>
      </Alert>
    )
  }
  if (!preview) return null
  return (
    <div className="space-y-3">
      <dl className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1 rounded-md border p-3">
          <dt className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.absorb.matching')}</dt>
          <dd className="text-lg font-semibold">
            <span data-count="matching" className="tabular-nums">
              {preview.matching}
            </span>
          </dd>
        </div>
        <div className="space-y-1 rounded-md border p-3">
          <dt className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.absorb.differing')}</dt>
          <dd className="text-lg font-semibold">
            <span data-count="differing" className="tabular-nums">
              {preview.differing}
            </span>
          </dd>
        </div>
      </dl>
      {preview.matching === 0 && <p className="text-muted-foreground text-sm">{t('settings.speedLevels.rules.absorb.none')}</p>}
      {preview.uncapped_until_window_opens && (
        <Alert data-warning="uncapped_until_window_opens" className="border-amber-500/50 bg-amber-500/10">
          <AlertDescription className="flex items-start gap-2 text-sm">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
            <span>{t('settings.speedLevels.rules.absorb.inactiveWarning')}</span>
          </AlertDescription>
        </Alert>
      )}
    </div>
  )
}

interface AbsorbFooterProps {
  t: TFunction
  preview: AbsorbResult | undefined
  running: boolean
  onConfirm: () => void
  onCancel: () => void
}

export function AbsorbFooter({ t, preview, running, onConfirm, onCancel }: AbsorbFooterProps) {
  return (
    <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
      <Button type="button" variant="outline" data-action="cancel-absorb" disabled={running} onClick={onCancel}>
        {t('cancel')}
      </Button>
      <LoaderButton type="button" data-action="confirm-absorb" disabled={!canConfirmAbsorb(preview, running)} isLoading={running} onClick={onConfirm}>
        {preview ? t('settings.speedLevels.rules.absorb.confirm', { count: preview.matching }) : t('settings.speedLevels.rules.absorb.confirmNoCount')}
      </LoaderButton>
    </div>
  )
}

interface AbsorbHandlerOptions {
  ruleId: number
  apply: (request: { ruleId: number; dryRun: boolean }) => Promise<AbsorbResult>
  close: () => void
  onDone: (result: AbsorbResult) => void
  onFailed: (error: RuleError) => void
}

export function absorbHandlers({ ruleId, apply, close, onDone, onFailed }: AbsorbHandlerOptions) {
  return {
    confirm: async () => {
      let result: AbsorbResult
      try {
        result = await apply({ ruleId, dryRun: false })
      } catch (error) {
        onFailed(describeRuleError(error))
        return
      }
      onDone(result)
      close()
    },
    cancel: () => close(),
  }
}

interface AbsorbDialogProps {
  rule: Rule
  open: boolean
  onOpenChange: (open: boolean) => void
}

export function AbsorbDialog({ rule, open, onOpenChange }: AbsorbDialogProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const previewQuery = useAbsorbPreview(rule.id, open)
  const absorb = useAbsorbSpeedRule()
  const running = absorb.isPending
  const counting = previewQuery.isFetching
  const preview = counting ? undefined : previewQuery.data
  const failed = !counting && previewQuery.isError
  const reason = failed ? ruleErrorWithDetail(t, describeRuleError(previewQuery.error)) : null
  const handlers = absorbHandlers({
    ruleId: rule.id,
    apply: request => absorb.mutateAsync(request),
    close: () => onOpenChange(false),
    onDone: result => toast.success(t('success', { defaultValue: 'Success' }), { description: t('settings.speedLevels.rules.absorb.done', { count: result.moved }) }),
    onFailed: error => toast.error(t('error', { defaultValue: 'Error' }), { description: ruleErrorWithDetail(t, error) }),
  })

  return (
    <Dialog open={open} onOpenChange={next => !running && onOpenChange(next)}>
      <DialogContent dir={dir} className="sm:max-w-lg" onOpenAutoFocus={event => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle>{t('settings.speedLevels.rules.absorb.title')}</DialogTitle>
          <DialogDescription>{t('settings.speedLevels.rules.absorb.description')}</DialogDescription>
        </DialogHeader>
        <bdi className="block text-sm font-medium">{rule.name}</bdi>
        <AbsorbPreview preview={preview} isLoading={counting} failed={failed} reason={reason} />
        <AbsorbFooter t={t} preview={preview} running={running} onConfirm={() => void handlers.confirm()} onCancel={handlers.cancel} />
      </DialogContent>
    </Dialog>
  )
}
