import type { ListColumn } from '@/components/common/list-generator'
import { cn } from '@/lib/utils'
import type { TFunction } from 'i18next'
import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { SpeedLevelActionsMenu } from './level-actions-menu'
import type { SpeedLevel } from './speed-cap'
import { mbpsText } from './speed-messages'

interface SpeedLevelColumnsOptions {
  canManage: boolean
  onEdit: (level: SpeedLevel) => void
}

export function buildSpeedLevelColumns(t: TFunction, { canManage, onEdit }: SpeedLevelColumnsOptions): ListColumn<SpeedLevel>[] {
  return [
    {
      id: 'name',
      header: t('name'),
      width: '3fr',
      cell: level => (
        <span className="truncate font-medium">
          <bdi>{level.name}</bdi>
        </span>
      ),
    },
    {
      id: 'download',
      header: t('settings.speedLevels.columns.download'),
      width: '2fr',
      cell: level => <span className="text-xs whitespace-nowrap tabular-nums">{mbpsText(t, level.down_mbps)}</span>,
    },
    {
      id: 'upload',
      header: t('settings.speedLevels.columns.upload'),
      width: '2fr',
      hideOnMobile: true,
      cell: level => <span className={cn('text-xs whitespace-nowrap tabular-nums', level.up_mbps == null && 'text-muted-foreground')}>{mbpsText(t, level.up_mbps)}</span>,
    },
    {
      id: 'users',
      header: t('users'),
      width: '1fr',
      cell: level => <span className="text-muted-foreground text-xs tabular-nums">{level.users_using}</span>,
    },
    ...(canManage
      ? [
          {
            id: 'actions',
            header: '',
            width: '64px',
            align: 'end' as const,
            hideOnMobile: true,
            cell: (level: SpeedLevel) => <SpeedLevelActionsMenu level={level} canManage={canManage} onEdit={onEdit} />,
          },
        ]
      : []),
  ]
}

export function useSpeedLevelsListColumns({ canManage, onEdit }: SpeedLevelColumnsOptions) {
  const { t } = useTranslation()
  return useMemo(() => buildSpeedLevelColumns(t, { canManage, onEdit }), [t, canManage, onEdit])
}
