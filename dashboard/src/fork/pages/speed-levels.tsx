import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { useAdmin } from '@/hooks/use-admin'
import { Gauge, Plus, Search, UserRound, UsersRound } from 'lucide-react'
import { useCallback, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { MAX_SPEED_LEVELS, speedPermissions } from '../speed/speed-cap'
import { useSpeedLevels } from '../speed/speed-client'
import SpeedLevelsList from '../speed/speed-levels-list'
import { MAX_SPEED_RULES, rulePermissions } from '../speed/speed-rule'
import { useSpeedRules } from '../speed/speed-rules-client'
import SpeedRulesList from '../speed/speed-rules-list'
import { UserSpeedPanel } from '../speed/user-speed-panel'

function UserLookupCard() {
  const { t } = useTranslation()
  const [input, setInput] = useState('')
  const [username, setUsername] = useState<string | null>(null)

  const onSubmit = (event: FormEvent) => {
    event.preventDefault()
    const trimmed = input.trim()
    setUsername(trimmed === '' ? null : trimmed)
  }

  return (
    <Card>
      <CardHeader className="space-y-1.5 border-b">
        <CardTitle className="flex items-center gap-2 text-base sm:text-lg">
          <UserRound className="h-4 w-4" />
          {t('settings.speedLevels.user.title')}
        </CardTitle>
        <CardDescription className="text-xs sm:text-sm">{t('settings.speedLevels.user.description')}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4 pt-4">
        <form onSubmit={onSubmit} className="flex gap-2">
          <Input
            aria-label={t('username')}
            placeholder={t('settings.speedLevels.user.usernamePlaceholder')}
            value={input}
            dir="ltr"
            autoComplete="off"
            onChange={event => setInput(event.target.value)}
          />
          <Button type="submit" variant="outline" className="shrink-0 gap-1.5">
            <Search className="h-4 w-4" />
            {t('search')}
          </Button>
        </form>
        {username && (
          <div className="space-y-3">
            <bdi className="block text-sm font-medium">{username}</bdi>
            <UserSpeedPanel key={username} username={username} />
          </div>
        )}
      </CardContent>
    </Card>
  )
}

function GroupRulesCard() {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const permissions = rulePermissions(admin)
  const canCreate = permissions.canManageRules && permissions.canListRules
  const { data } = useSpeedRules(permissions.canListRules)
  const [isDialogOpen, setIsDialogOpen] = useState(false)
  const maxRules = data?.max_rules ?? MAX_SPEED_RULES
  const atLimit = (data?.rules.length ?? 0) >= maxRules

  const handleCreate = useCallback(() => {
    if (!canCreate || atLimit) return
    setIsDialogOpen(true)
  }, [canCreate, atLimit])

  return (
    <Card>
      <CardHeader className="flex flex-col gap-3 border-b sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-1.5">
          <CardTitle className="flex items-center gap-2 text-base sm:text-lg">
            <UsersRound className="h-4 w-4" />
            {t('settings.speedLevels.rules.title')}
          </CardTitle>
          <CardDescription className="space-y-1 text-xs sm:text-sm">
            <span className="block">{t('settings.speedLevels.rules.description')}</span>
            <span className="block">{t('settings.speedLevels.rules.personalWins')}</span>
          </CardDescription>
        </div>
        {canCreate && (
          <Button
            size="sm"
            className="h-8 shrink-0 gap-1.5"
            onClick={handleCreate}
            disabled={atLimit || !data}
            title={atLimit ? t('settings.speedLevels.rules.limitReached', { max: maxRules }) : undefined}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('settings.speedLevels.rules.create')}
          </Button>
        )}
      </CardHeader>
      <CardContent className="pt-4">
        <SpeedRulesList isDialogOpen={isDialogOpen} onOpenChange={setIsDialogOpen} />
      </CardContent>
    </Card>
  )
}

export default function SpeedLevelsPage() {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const permissions = speedPermissions(admin)
  const canCreate = permissions.canManageLevels && permissions.canListLevels
  const { data } = useSpeedLevels(permissions.canListLevels)
  const [isDialogOpen, setIsDialogOpen] = useState(false)
  const maxLevels = data?.max_levels ?? MAX_SPEED_LEVELS
  const atLimit = (data?.levels.length ?? 0) >= maxLevels

  const handleCreate = useCallback(() => {
    if (!canCreate || atLimit) return
    setIsDialogOpen(true)
  }, [canCreate, atLimit])

  return (
    <div className="w-full space-y-4 p-4 sm:py-6 lg:py-8">
      <Card>
        <CardHeader className="flex flex-col gap-3 border-b sm:flex-row sm:items-start sm:justify-between">
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2 text-base sm:text-lg">
              <Gauge className="h-4 w-4" />
              {t('settings.speedLevels.title')}
            </CardTitle>
            <CardDescription className="space-y-1 text-xs sm:text-sm">
              <span className="block">{t('settings.speedLevels.description')}</span>
              <span className="block">{t('settings.speedLevels.coverage')}</span>
              <span className="block">{t('settings.speedLevels.perNodeNote')}</span>
            </CardDescription>
          </div>
          {canCreate && (
            <Button
              size="sm"
              className="h-8 shrink-0 gap-1.5"
              onClick={handleCreate}
              disabled={atLimit || !data}
              title={atLimit ? t('settings.speedLevels.limitReached', { max: maxLevels }) : undefined}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('settings.speedLevels.create')}
            </Button>
          )}
        </CardHeader>
        <CardContent className="pt-4">
          <SpeedLevelsList isDialogOpen={isDialogOpen} onOpenChange={setIsDialogOpen} />
        </CardContent>
      </Card>

      <GroupRulesCard />

      <UserLookupCard />
    </div>
  )
}
