import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem } from '@/components/ui/command'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { LoaderButton } from '@/components/ui/loader-button'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { useGetGroupsSimple } from '@/service/api'
import { Gauge, Pencil, X } from 'lucide-react'
import { useId, useMemo, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { parseLevelSelectValue, speedPermissions } from './speed-cap'
import { useSpeedLevels } from './speed-client'
import { browserTimeZone, ruleDraftFrom, rulePermissions, submitRuleDraft, toggleGroup, type Rule, type RuleDraft, type RuleField, type RuleGroup, type RuleLevel } from './speed-rule'
import { RuleWarningList } from './speed-rule-status'
import { useSaveSpeedRule } from './speed-rules-client'
import { mbpsText, ruleErrorWithDetail, ruleFormErrorMessages } from './speed-messages'
import { SpeedScheduleEditor } from './speed-schedule-editor'
import { SpeedScopeEditor } from './speed-scope-editor'

export type RuleFormMessages = Partial<Record<RuleField, string>>

export interface RuleFormFieldsProps {
  draft: RuleDraft
  onChange: (draft: RuleDraft) => void
  levels: readonly RuleLevel[]
  canPickGroups: boolean
  canPickServers: boolean
  canPickConfigs: boolean
  browserZone: string | null
  knownGroups?: readonly RuleGroup[]
  errors?: RuleFormMessages
}

const NO_GROUPS: readonly RuleGroup[] = []
const NO_ERRORS: RuleFormMessages = {}

const FieldError = ({ message }: { message?: string }) =>
  message ? (
    <p role="alert" className="text-destructive text-xs font-medium">
      {message}
    </p>
  ) : null

const PickerSkeleton = () => (
  <div className="space-y-2 px-2 py-3">
    {Array.from({ length: 3 }).map((_, index) => (
      <div key={index} className="flex items-center gap-2">
        <Skeleton className="h-4 w-4 rounded-sm" />
        <Skeleton className="h-4 w-full max-w-[220px]" />
      </div>
    ))}
  </div>
)

const Mark = ({ checked }: { checked: boolean }) => <div className={cn('me-2 h-4 w-4 shrink-0 rounded-sm border', checked ? 'border-primary bg-primary' : 'border-muted')} />

function LevelSummary({ level }: { level: RuleLevel }) {
  const { t } = useTranslation()
  return (
    <>
      <bdi>{level.name}</bdi>
      <span className="text-muted-foreground ms-2 text-xs">
        {mbpsText(t, level.down_mbps)} / {mbpsText(t, level.up_mbps)}
      </span>
    </>
  )
}

export function RuleFormFields({ draft, onChange, levels, canPickGroups, canPickServers, canPickConfigs, browserZone, knownGroups = NO_GROUPS, errors = NO_ERRORS }: RuleFormFieldsProps) {
  const { t } = useTranslation()
  const nameId = useId()
  const enabledId = useId()
  const groupsQuery = useGetGroupsSimple({ all: true }, { query: { enabled: canPickGroups } })
  const listedGroups = useMemo(() => (canPickGroups ? (groupsQuery.data?.groups ?? []) : []), [canPickGroups, groupsQuery.data])
  const groupNames = useMemo(() => {
    const names = new Map<number, string>()
    for (const group of knownGroups) if (group.name) names.set(group.id, group.name)
    for (const group of listedGroups) names.set(group.id, group.name)
    return names
  }, [knownGroups, listedGroups])
  const chosenLevel = levels.find(level => level.id === draft.levelId)
  const loadingGroups = groupsQuery.isLoading

  return (
    <div className="space-y-5">
      <div className="space-y-2">
        <Label htmlFor={nameId}>{t('settings.speedLevels.rules.form.name')}</Label>
        <Input
          id={nameId}
          value={draft.name}
          isError={!!errors.name}
          placeholder={t('settings.speedLevels.rules.form.namePlaceholder')}
          autoComplete="off"
          onChange={event => onChange({ ...draft, name: event.target.value })}
        />
        <FieldError message={errors.name} />
      </div>

      <div className="space-y-2">
        <Label>{t('settings.speedLevels.rules.form.level')}</Label>
        <Select
          value={draft.levelId === null ? '' : String(draft.levelId)}
          onValueChange={value => {
            const levelId = parseLevelSelectValue(value)
            if (typeof levelId === 'number') onChange({ ...draft, levelId })
          }}
        >
          <SelectTrigger data-picker="level" aria-label={t('settings.speedLevels.rules.form.level')} className={cn(errors.level && 'border-destructive')}>
            <SelectValue placeholder={t('settings.speedLevels.rules.form.chooseLevel')}>
              {draft.levelId === null ? undefined : chosenLevel ? <LevelSummary level={chosenLevel} /> : `#${draft.levelId}`}
            </SelectValue>
          </SelectTrigger>
          <SelectContent>
            {levels.map(level => (
              <SelectItem key={level.id} value={String(level.id)}>
                <LevelSummary level={level} />
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {levels.length === 0 && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.form.noLevels')}</p>}
        <FieldError message={errors.level} />
      </div>

      <div className="space-y-2">
        <Label>{t('settings.speedLevels.rules.form.groups')}</Label>
        {canPickGroups ? (
          <Command className="rounded-md border">
            <CommandInput placeholder={t('settings.speedLevels.rules.form.searchGroups')} disabled={loadingGroups} />
            {!loadingGroups && <CommandEmpty>{t('settings.speedLevels.rules.form.noGroupsFound')}</CommandEmpty>}
            <CommandGroup className="max-h-40 overflow-auto">
              {loadingGroups ? (
                <PickerSkeleton />
              ) : (
                listedGroups.map(group => (
                  <CommandItem key={group.id} value={`${group.name} #${group.id}`} onSelect={() => onChange(toggleGroup(draft, group.id))}>
                    <Mark checked={draft.groupIds.includes(group.id)} />
                    <bdi className="truncate">{group.name}</bdi>
                  </CommandItem>
                ))
              )}
            </CommandGroup>
          </Command>
        ) : (
          <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.form.noGroupPermission')}</p>
        )}
        {draft.groupIds.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {draft.groupIds.map(groupId => (
              <Badge key={groupId} variant="secondary" data-group={groupId} className="flex items-center gap-1">
                <bdi>{groupNames.get(groupId) ?? `#${groupId}`}</bdi>
                {canPickGroups && (
                  <button
                    type="button"
                    className="hover:text-destructive rounded-sm"
                    aria-label={t('settings.speedLevels.rules.form.removeGroup')}
                    onClick={() => onChange(toggleGroup(draft, groupId))}
                  >
                    <X className="h-3 w-3" />
                  </button>
                )}
              </Badge>
            ))}
          </div>
        )}
        <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.form.groupsHint')}</p>
        <FieldError message={errors.groups} />
      </div>

      <div className="space-y-2">
        <SpeedScopeEditor draft={draft.scope} onChange={scope => onChange({ ...draft, scope })} canPickServers={canPickServers} canPickConfigs={canPickConfigs} />
        <FieldError message={errors.scope} />
      </div>

      <div className="space-y-2">
        <SpeedScheduleEditor draft={draft.schedule} onChange={schedule => onChange({ ...draft, schedule })} browserZone={browserZone} />
        <FieldError message={errors.schedule} />
      </div>

      <div className="flex items-center justify-between gap-3 rounded-md border p-3">
        <div className="min-w-0 space-y-1">
          <Label htmlFor={enabledId}>{t('settings.speedLevels.rules.form.enabled')}</Label>
          <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.form.enabledHint')}</p>
        </div>
        <Switch id={enabledId} checked={draft.enabled} onCheckedChange={enabled => onChange({ ...draft, enabled })} />
      </div>

      <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.personalWins')}</p>
      <FieldError message={errors.form} />
    </div>
  )
}

interface RuleEditorProps {
  editingRule: Rule | null
  rules: readonly Rule[]
  maxRules: number
  nodeNames: ReadonlyMap<number, string>
  onDone: () => void
}

function RuleEditor({ editingRule, rules, maxRules, nodeNames, onDone }: RuleEditorProps) {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const permissions = rulePermissions(admin)
  const levelsQuery = useSpeedLevels(speedPermissions(admin).canListLevels)
  const saveRule = useSaveSpeedRule()
  const [draft, setDraft] = useState<RuleDraft>(() => ruleDraftFrom(editingRule))
  const [errors, setErrors] = useState<RuleFormMessages>({})
  const [browserZone] = useState(browserTimeZone)
  const editing = editingRule !== null
  const current = editing ? (rules.find(rule => rule.id === editingRule.id) ?? editingRule) : null
  const ruleNames = useMemo(() => new Map(rules.map(rule => [rule.id, rule.name])), [rules])

  const levels = useMemo<RuleLevel[]>(() => {
    const listed: RuleLevel[] = levelsQuery.data?.levels ?? []
    const own = editingRule?.level
    return own && !listed.some(level => level.id === own.id) ? [...listed, own] : listed
  }, [levelsQuery.data, editingRule])

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault()
    const outcome = await submitRuleDraft(draft, { rules, editingId: editingRule?.id ?? null, maxRules }, request => saveRule.mutateAsync(request))
    if (outcome.ok) {
      toast.success(t('success', { defaultValue: 'Success' }), {
        description: editing ? t('settings.speedLevels.rules.form.editSuccess') : t('settings.speedLevels.rules.form.createSuccess'),
      })
      if (outcome.rule.warnings.length > 0) toast.warning(t('settings.speedLevels.rules.form.savedWithWarnings'))
      onDone()
      return
    }
    if ('formErrors' in outcome) {
      setErrors(ruleFormErrorMessages(t, outcome.formErrors, maxRules))
      return
    }
    setErrors({ [outcome.field]: ruleErrorWithDetail(t, outcome.serverError, maxRules) })
  }

  return (
    <form onSubmit={onSubmit} className="space-y-5" noValidate>
      <RuleFormFields
        draft={draft}
        onChange={next => {
          setDraft(next)
          setErrors({})
        }}
        levels={levels}
        canPickGroups={permissions.canPickGroups}
        canPickServers={permissions.canPickServers}
        canPickConfigs={permissions.canPickConfigs}
        browserZone={browserZone}
        knownGroups={editingRule?.groups}
        errors={errors}
      />
      {current && (
        <RuleWarningList
          warnings={current.warnings}
          zone={current.schedule.timezone}
          ruleNames={ruleNames}
          nodeNames={nodeNames}
          title={<p className="text-sm font-medium">{t('settings.speedLevels.rules.form.currentWarnings')}</p>}
        />
      )}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onDone}>
          {t('cancel')}
        </Button>
        <LoaderButton type="submit" isLoading={saveRule.isPending} loadingText={editing ? t('modifying') : t('creating')}>
          {editing ? t('edit') : t('create')}
        </LoaderButton>
      </DialogFooter>
    </form>
  )
}

interface SpeedRuleModalProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  editingRule: Rule | null
  rules: readonly Rule[]
  maxRules: number
  nodeNames: ReadonlyMap<number, string>
}

export default function SpeedRuleModal({ open, onOpenChange, editingRule, rules, maxRules, nodeNames }: SpeedRuleModalProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const editing = editingRule !== null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent dir={dir} className="max-h-[90dvh] overflow-y-auto sm:max-w-2xl" onOpenAutoFocus={event => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {editing ? <Pencil className="h-5 w-5" /> : <Gauge className="h-5 w-5" />}
            <span>{editing ? t('settings.speedLevels.rules.form.editTitle') : t('settings.speedLevels.rules.form.createTitle')}</span>
          </DialogTitle>
          <DialogDescription className="sr-only">{t('settings.speedLevels.rules.form.description')}</DialogDescription>
        </DialogHeader>
        <RuleEditor key={editingRule?.id ?? 'new'} editingRule={editingRule} rules={rules} maxRules={maxRules} nodeNames={nodeNames} onDone={() => onOpenChange(false)} />
      </DialogContent>
    </Dialog>
  )
}
