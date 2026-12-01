import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { MoreVertical, Pencil, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { describeSpeedError, type SpeedLevel } from './speed-cap'
import { useDeleteSpeedLevel } from './speed-client'
import { deleteErrorDescription } from './speed-messages'

interface SpeedLevelActionsMenuProps {
  level: SpeedLevel
  canManage: boolean
  onEdit: (level: SpeedLevel) => void
  className?: string
}

const DeleteAlertDialog = ({ level, isOpen, onClose, onConfirm }: { level: SpeedLevel; isOpen: boolean; onClose: () => void; onConfirm: () => void }) => {
  const { t } = useTranslation()
  const dir = useDirDetection()

  return (
    <AlertDialog open={isOpen} onOpenChange={onClose}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{t('settings.speedLevels.deleteTitle')}</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div dir={dir} className="space-y-2">
              <p>
                {t('settings.speedLevels.deleteConfirm')} <bdi className="text-foreground font-medium">{level.name}</bdi>
              </p>
              {level.users_using > 0 && (
                <p className="text-destructive">
                  {t('settings.speedLevels.errors.inUse', { count: level.users_using })}. {t('settings.speedLevels.errors.inUseHint')}
                </p>
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel onClick={onClose}>{t('cancel')}</AlertDialogCancel>
          <AlertDialogAction variant="destructive" onClick={onConfirm}>
            {t('delete')}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

export function SpeedLevelActionsMenu({ level, canManage, onEdit, className }: SpeedLevelActionsMenuProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const [isDeleteDialogOpen, setDeleteDialogOpen] = useState(false)
  const removeLevelMutation = useDeleteSpeedLevel()

  const handleDeleteClick = (event: Event) => {
    event.stopPropagation()
    setDeleteDialogOpen(true)
  }

  const handleConfirmDelete = async () => {
    if (!canManage) return
    try {
      await removeLevelMutation.mutateAsync(level.id)
      toast.success(t('success', { defaultValue: 'Success' }), {
        description: t('settings.speedLevels.deleteSuccess'),
      })
      setDeleteDialogOpen(false)
    } catch (error) {
      toast.error(t('error', { defaultValue: 'Error' }), {
        description: deleteErrorDescription(t, describeSpeedError(error)),
      })
    }
  }

  if (!canManage) return null

  return (
    <div className={className} onClick={event => event.stopPropagation()}>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button type="button" variant="ghost" size="icon" className="h-7 w-7 sm:h-8 sm:w-8" aria-label={t('actions')}>
            <MoreVertical className="h-3.5 w-3.5 sm:h-4 sm:w-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align={dir === 'rtl' ? 'start' : 'end'}>
          <DropdownMenuItem
            onSelect={event => {
              event.stopPropagation()
              onEdit(level)
            }}
          >
            <Pencil className={cn('h-4 w-4 shrink-0', dir === 'rtl' ? 'ml-2' : 'mr-2')} />
            <span className="min-w-0 truncate">{t('edit')}</span>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem onSelect={handleDeleteClick} className="text-destructive">
            <Trash2 className={cn('h-4 w-4 shrink-0', dir === 'rtl' ? 'ml-2' : 'mr-2')} />
            <span className="min-w-0 truncate">{t('delete')}</span>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      <DeleteAlertDialog level={level} isOpen={isDeleteDialogOpen} onClose={() => setDeleteDialogOpen(false)} onConfirm={handleConfirmDelete} />
    </div>
  )
}
