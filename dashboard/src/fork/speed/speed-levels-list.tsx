import { ListGenerator } from '@/components/common/list-generator'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { zodResolver } from '@hookform/resolvers/zod'
import { RefreshCw } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { useForm } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { levelFormDefaultValues, levelFormSchema, levelFormValues, type LevelFormValues } from './level-form'
import LevelModal from './level-modal'
import { MAX_SPEED_LEVELS, describeSpeedError, speedPermissions, type SpeedLevel } from './speed-cap'
import { useSpeedLevels } from './speed-client'
import { speedErrorMessage } from './speed-messages'
import { useSpeedLevelsListColumns } from './use-speed-levels-list-columns'

interface SpeedLevelsListProps {
  isDialogOpen: boolean
  onOpenChange: (open: boolean) => void
}

const EMPTY_LEVELS: SpeedLevel[] = []

export default function SpeedLevelsList({ isDialogOpen, onOpenChange }: SpeedLevelsListProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin } = useAdmin()
  const permissions = speedPermissions(admin)
  const canManage = permissions.canManageLevels
  const { data, isLoading, isFetching, error, refetch } = useSpeedLevels(permissions.canListLevels)
  const [editingLevel, setEditingLevel] = useState<SpeedLevel | null>(null)
  const levels = data?.levels ?? EMPTY_LEVELS
  const maxLevels = data?.max_levels ?? MAX_SPEED_LEVELS

  const resolver = useMemo(() => zodResolver(levelFormSchema(t, { levels, editingId: editingLevel?.id ?? null, maxLevels })), [t, levels, editingLevel, maxLevels])
  const form = useForm<LevelFormValues>({ resolver, defaultValues: levelFormDefaultValues })

  const handleEdit = useCallback(
    (level: SpeedLevel) => {
      if (!canManage) return
      setEditingLevel(level)
      form.reset(levelFormValues(level))
      onOpenChange(true)
    },
    [canManage, form, onOpenChange],
  )

  const showRules = levels.some(level => typeof level.rules_using === 'number')
  const columns = useSpeedLevelsListColumns({ canManage, onEdit: handleEdit, showRules })

  if (!permissions.canListLevels) {
    return <p className="text-muted-foreground text-sm">{t('settings.speedLevels.noListPermission')}</p>
  }

  const isCurrentlyLoading = isLoading || (isFetching && !data)
  const isEmpty = !isCurrentlyLoading && !error && levels.length === 0

  return (
    <div className={cn('w-full space-y-4', dir === 'rtl' && 'rtl')}>
      <div dir={dir} className="flex items-center justify-between gap-2">
        <Badge variant="outline" className="tabular-nums">
          {t('settings.speedLevels.count', { used: levels.length, max: maxLevels })}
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
            {t('settings.speedLevels.loadError')} {speedErrorMessage(t, describeSpeedError(error))}
          </AlertDescription>
        </Alert>
      ) : isEmpty ? (
        <Card>
          <CardContent className="p-8 text-center">
            <p className="text-muted-foreground text-sm">{t('settings.speedLevels.empty')}</p>
          </CardContent>
        </Card>
      ) : (
        <ListGenerator
          data={levels}
          columns={columns}
          getRowId={level => level.id}
          isLoading={isCurrentlyLoading}
          loadingRows={3}
          className="gap-3"
          onRowClick={canManage ? handleEdit : undefined}
          showEmptyState={false}
        />
      )}

      {canManage && (
        <LevelModal
          isDialogOpen={isDialogOpen}
          onOpenChange={(open: boolean) => {
            if (!open) {
              setEditingLevel(null)
              form.reset(levelFormDefaultValues)
            }
            onOpenChange(open)
          }}
          form={form}
          editingLevel={editingLevel}
          levels={levels}
          maxLevels={maxLevels}
        />
      )}
    </div>
  )
}
