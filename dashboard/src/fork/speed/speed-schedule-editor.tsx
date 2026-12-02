import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { cn } from '@/lib/utils'
import { useTranslation } from 'react-i18next'
import { DAY_ORDER, HOURS, MINUTES, endsNextDay, everyDay, isScheduleMode, scheduleError, timeParts, toggleDay, withHour, withMinute, zoneOptions, type ScheduleDraft } from './speed-rule'
import { dayLabel, scheduleErrorMessage } from './speed-messages'

interface SpeedScheduleEditorProps {
  draft: ScheduleDraft
  onChange: (draft: ScheduleDraft) => void
  browserZone: string | null
}

interface TimePickerProps {
  label: string
  part: 'start' | 'end'
  value: string
  onChange: (value: string) => void
}

function TimePicker({ label, part, value, onChange }: TimePickerProps) {
  const { t } = useTranslation()
  const [hour, minute] = timeParts(value)
  const hourLabel = `${label}: ${t('settings.speedLevels.rules.schedule.hour')}`
  const minuteLabel = `${label}: ${t('settings.speedLevels.rules.schedule.minute')}`

  return (
    <div className="space-y-2">
      <Label>{label}</Label>
      <div dir="ltr" className="flex items-center gap-1.5">
        <Select value={hour} onValueChange={next => onChange(withHour(value, next))}>
          <SelectTrigger data-picker={`${part}-hour`} aria-label={hourLabel} className="w-20 tabular-nums">
            <SelectValue>{hour}</SelectValue>
          </SelectTrigger>
          <SelectContent className="max-h-64">
            {HOURS.map(item => (
              <SelectItem key={item} value={item} className="tabular-nums">
                {item}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-muted-foreground font-medium">:</span>
        <Select value={minute} onValueChange={next => onChange(withMinute(value, next))}>
          <SelectTrigger data-picker={`${part}-minute`} aria-label={minuteLabel} className="w-20 tabular-nums">
            <SelectValue>{minute}</SelectValue>
          </SelectTrigger>
          <SelectContent className="max-h-64">
            {MINUTES.map(item => (
              <SelectItem key={item} value={item} className="tabular-nums">
                {item}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    </div>
  )
}

export function SpeedScheduleEditor({ draft, onChange, browserZone }: SpeedScheduleEditorProps) {
  const { t } = useTranslation()
  const windowed = draft.mode === 'window'
  const error = scheduleError(draft)

  return (
    <div className="space-y-3">
      <Label>{t('settings.speedLevels.rules.schedule.title')}</Label>
      <ToggleGroup
        type="single"
        variant="outline"
        value={draft.mode}
        onValueChange={value => isScheduleMode(value) && onChange({ ...draft, mode: value })}
        className="justify-start"
        aria-label={t('settings.speedLevels.rules.schedule.title')}
      >
        <ToggleGroupItem value="always" data-mode="always" className="px-4">
          {t('settings.speedLevels.rules.schedule.always')}
        </ToggleGroupItem>
        <ToggleGroupItem value="window" data-mode="window" className="px-4">
          {t('settings.speedLevels.rules.schedule.window')}
        </ToggleGroupItem>
      </ToggleGroup>

      {windowed && (
        <div className="space-y-4 rounded-md border p-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <TimePicker label={t('settings.speedLevels.rules.schedule.start')} part="start" value={draft.start} onChange={start => onChange({ ...draft, start })} />
            <TimePicker label={t('settings.speedLevels.rules.schedule.end')} part="end" value={draft.end} onChange={end => onChange({ ...draft, end })} />
          </div>
          {endsNextDay(draft) && <p className="text-xs text-amber-700 dark:text-amber-400">{t('settings.speedLevels.rules.schedule.nextDayHint', { end: draft.end })}</p>}

          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <Label>{t('settings.speedLevels.rules.schedule.days')}</Label>
              <Button type="button" variant="link" size="sm" className="h-auto px-0 text-xs" onClick={() => onChange(everyDay(draft))}>
                {t('settings.speedLevels.rules.schedule.everyDay')}
              </Button>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {DAY_ORDER.map(day => {
                const chosen = draft.days.includes(day)
                return (
                  <Button
                    key={day}
                    type="button"
                    size="sm"
                    variant={chosen ? 'default' : 'outline'}
                    data-day={day}
                    aria-pressed={chosen}
                    className={cn('h-8 min-w-14 px-2.5 text-xs', !chosen && 'text-muted-foreground')}
                    onClick={() => onChange(toggleDay(draft, day))}
                  >
                    {dayLabel(t, day)}
                  </Button>
                )
              })}
            </div>
            <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.schedule.startDayHint')}</p>
          </div>

          <div className="space-y-2">
            <Label>{t('settings.speedLevels.rules.schedule.timezone')}</Label>
            <Select value={draft.timezone} onValueChange={timezone => onChange({ ...draft, timezone })}>
              <SelectTrigger data-picker="timezone" dir="ltr" aria-label={t('settings.speedLevels.rules.schedule.timezone')}>
                <SelectValue>{draft.timezone}</SelectValue>
              </SelectTrigger>
              <SelectContent>
                {zoneOptions(draft.timezone, browserZone).map(zone => (
                  <SelectItem key={zone} value={zone}>
                    <span dir="ltr">{zone}</span>
                    {zone === browserZone && <span className="text-muted-foreground ms-2 text-xs">{t('settings.speedLevels.rules.schedule.browserZone')}</span>}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <p className="text-muted-foreground text-xs">{t('settings.speedLevels.rules.schedule.zoneHint')}</p>
          </div>

          {error && (
            <p role="alert" className="text-destructive text-xs font-medium">
              {scheduleErrorMessage(t, error)}
            </p>
          )}
        </div>
      )}
    </div>
  )
}
