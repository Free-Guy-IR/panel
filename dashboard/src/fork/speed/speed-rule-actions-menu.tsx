import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import type { TFunction } from 'i18next'
import { ArrowRightLeft, Loader2, MoreVertical, Pause, Pencil, Play, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { AbsorbDialog } from './absorb-dialog'
import { removeRule, toggleRule, type Rule } from './speed-rule'
import { useDeleteSpeedRule, useSaveSpeedRule } from './speed-rules-client'
import { ruleErrorWithDetail, toggleRefusalMessage } from './speed-messages'

interface SelectEvent {
  stopPropagation: () => void
}

interface ClickEvent {
  preventDefault: () => void
}

export interface RuleActionsViewProps {
  t: TFunction
  dir: string
  rule: Rule
  canAbsorb: boolean
  deleteOpen: boolean
  absorbOpen: boolean
  deleting: boolean
  onEdit: () => void
  onToggle: () => void
  onAskAbsorb: () => void
  onAskDelete: () => void
  onCloseDelete: () => void
  onConfirmDelete: () => void
  onAbsorbOpenChange: (open: boolean) => void
  className?: string
}

const selecting = (action: () => void) => (event: SelectEvent) => {
  event.stopPropagation()
  action()
}

export function RuleActionsView({
  t,
  dir,
  rule,
  canAbsorb,
  deleteOpen,
  absorbOpen,
  deleting,
  onEdit,
  onToggle,
  onAskAbsorb,
  onAskDelete,
  onCloseDelete,
  onConfirmDelete,
  onAbsorbOpenChange,
  className,
}: RuleActionsViewProps) {
  const iconClass = cn('h-4 w-4 shrink-0', dir === 'rtl' ? 'ml-2' : 'mr-2')
  return (
    <div className={className} onClick={event => event.stopPropagation()}>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button type="button" variant="ghost" size="icon" className="h-7 w-7 sm:h-8 sm:w-8" aria-label={t('actions')}>
            <MoreVertical className="h-3.5 w-3.5 sm:h-4 sm:w-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align={dir === 'rtl' ? 'start' : 'end'}>
          <DropdownMenuItem data-action="edit" onSelect={selecting(onEdit)}>
            <Pencil className={iconClass} />
            <span className="min-w-0 truncate">{t('edit')}</span>
          </DropdownMenuItem>
          {rule.enabled ? (
            <DropdownMenuItem data-action="pause" onSelect={selecting(onToggle)}>
              <Pause className={iconClass} />
              <span className="min-w-0 truncate">{t('settings.speedLevels.rules.actions.pause')}</span>
            </DropdownMenuItem>
          ) : (
            <DropdownMenuItem data-action="resume" onSelect={selecting(onToggle)}>
              <Play className={iconClass} />
              <span className="min-w-0 truncate">{t('settings.speedLevels.rules.actions.resume')}</span>
            </DropdownMenuItem>
          )}
          {canAbsorb && (
            <DropdownMenuItem data-action="absorb" onSelect={selecting(onAskAbsorb)}>
              <ArrowRightLeft className={iconClass} />
              <span className="min-w-0 truncate">{t('settings.speedLevels.rules.actions.absorb')}</span>
            </DropdownMenuItem>
          )}
          <DropdownMenuSeparator />
          <DropdownMenuItem data-action="delete" onSelect={selecting(onAskDelete)} className="text-destructive">
            <Trash2 className={iconClass} />
            <span className="min-w-0 truncate">{t('delete')}</span>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      <AlertDialog open={deleteOpen} onOpenChange={open => !open && !deleting && onCloseDelete()}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('settings.speedLevels.rules.actions.deleteTitle')}</AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div dir={dir} className="space-y-2">
                <p>
                  {t('settings.speedLevels.rules.actions.deleteConfirm')} <bdi className="text-foreground font-medium">{rule.name}</bdi>
                </p>
                <p>{t('settings.speedLevels.rules.actions.deleteHint')}</p>
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel data-action="cancel-delete" disabled={deleting} onClick={onCloseDelete}>
              {t('cancel')}
            </AlertDialogCancel>
            <AlertDialogAction
              data-action="confirm-delete"
              variant="destructive"
              disabled={deleting}
              onClick={(event?: ClickEvent) => {
                event?.preventDefault()
                onConfirmDelete()
              }}
            >
              {deleting && <Loader2 className="h-4 w-4 animate-spin" />}
              {t('delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {canAbsorb && <AbsorbDialog rule={rule} open={absorbOpen} onOpenChange={onAbsorbOpenChange} />}
    </div>
  )
}

interface SpeedRuleActionsMenuProps {
  rule: Rule
  canManage: boolean
  canAbsorb: boolean
  onEdit: (rule: Rule) => void
  className?: string
}

export function SpeedRuleActionsMenu({ rule, canManage, canAbsorb, onEdit, className }: SpeedRuleActionsMenuProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [absorbOpen, setAbsorbOpen] = useState(false)
  const saveRule = useSaveSpeedRule()
  const deleteRule = useDeleteSpeedRule()

  if (!canManage) return null

  const handleToggle = async () => {
    const outcome = await toggleRule(rule, request => saveRule.mutateAsync(request))
    if (outcome.ok) {
      toast.success(t('success', { defaultValue: 'Success' }), {
        description: outcome.rule.enabled ? t('settings.speedLevels.rules.actions.resumed') : t('settings.speedLevels.rules.actions.paused'),
      })
      return
    }
    toast.error(t('error', { defaultValue: 'Error' }), {
      description: 'reason' in outcome ? toggleRefusalMessage(t, outcome.reason) : ruleErrorWithDetail(t, outcome.error),
    })
  }

  const handleConfirmDelete = async () => {
    const outcome = await removeRule(rule, ruleId => deleteRule.mutateAsync(ruleId))
    if (outcome.ok) {
      toast.success(t('success', { defaultValue: 'Success' }), { description: t('settings.speedLevels.rules.actions.deleteSuccess') })
      setDeleteOpen(false)
      return
    }
    toast.error(t('error', { defaultValue: 'Error' }), { description: ruleErrorWithDetail(t, outcome.error) })
    if (outcome.error.kind === 'not_found') setDeleteOpen(false)
  }

  return (
    <RuleActionsView
      t={t}
      dir={dir}
      rule={rule}
      canAbsorb={canAbsorb}
      deleteOpen={deleteOpen}
      absorbOpen={absorbOpen}
      deleting={deleteRule.isPending}
      onEdit={() => onEdit(rule)}
      onToggle={() => void handleToggle()}
      onAskAbsorb={() => setAbsorbOpen(true)}
      onAskDelete={() => setDeleteOpen(true)}
      onCloseDelete={() => setDeleteOpen(false)}
      onConfirmDelete={() => void handleConfirmDelete()}
      onAbsorbOpenChange={setAbsorbOpen}
      className={className}
    />
  )
}
