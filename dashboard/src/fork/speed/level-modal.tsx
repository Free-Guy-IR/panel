import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Form, FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { LoaderButton } from '@/components/ui/loader-button'
import useDynamicErrorHandler from '@/hooks/use-dynamic-errors'
import { Gauge, Pencil } from 'lucide-react'
import type { UseFormReturn } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { levelFormDefaultValues, toLevelPayload, type LevelFormValues } from './level-form'
import { describeSpeedError, type SpeedLevel } from './speed-cap'
import { useSaveSpeedLevel } from './speed-client'
import { speedErrorMessage } from './speed-messages'

interface LevelModalProps {
  isDialogOpen: boolean
  onOpenChange: (open: boolean) => void
  form: UseFormReturn<LevelFormValues>
  editingLevel: SpeedLevel | null
  levels: SpeedLevel[]
  maxLevels: number
}

const FORM_FIELDS = ['name', 'down_mbps', 'up_mbps']

export default function LevelModal({ isDialogOpen, onOpenChange, form, editingLevel, levels, maxLevels }: LevelModalProps) {
  const { t } = useTranslation()
  const handleError = useDynamicErrorHandler()
  const saveLevelMutation = useSaveSpeedLevel()
  const editing = editingLevel !== null
  const rootError = form.formState.errors.root?.message

  const onSubmit = async (values: LevelFormValues) => {
    const payload = toLevelPayload(values, { levels, editingId: editingLevel?.id ?? null, maxLevels })
    if (!payload) return
    try {
      await saveLevelMutation.mutateAsync({ levelId: editingLevel?.id ?? null, payload })
      toast.success(t('success', { defaultValue: 'Success' }), {
        description: editing ? t('settings.speedLevels.editSuccess') : t('settings.speedLevels.createSuccess'),
      })
      onOpenChange(false)
      form.reset(levelFormDefaultValues)
    } catch (error) {
      const described = describeSpeedError(error)
      if (described.kind === 'name_taken') {
        form.setError('name', { type: 'manual', message: speedErrorMessage(t, described) })
        return
      }
      if (described.kind === 'too_many' || described.kind === 'not_found' || described.kind === 'forbidden') {
        toast.error(t('error', { defaultValue: 'Error' }), { description: speedErrorMessage(t, described) })
        return
      }
      handleError({ error, fields: FORM_FIELDS, form, contextKey: 'settings.speedLevels' })
    }
  }

  return (
    <Dialog open={isDialogOpen} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md" onOpenAutoFocus={event => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {editing ? <Pencil className="h-5 w-5" /> : <Gauge className="h-5 w-5" />}
            <span>{editing ? t('settings.speedLevels.form.editTitle') : t('settings.speedLevels.form.createTitle')}</span>
          </DialogTitle>
          <DialogDescription className="sr-only">{t('settings.speedLevels.description')}</DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-4" noValidate>
            <FormField
              control={form.control}
              name="name"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('name')}</FormLabel>
                  <FormControl>
                    <Input isError={!!form.formState.errors.name} placeholder={t('settings.speedLevels.form.namePlaceholder')} {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <div className="grid gap-4 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="down_mbps"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('settings.speedLevels.form.download')}</FormLabel>
                    <FormControl>
                      <Input dir="ltr" inputMode="numeric" isError={!!form.formState.errors.down_mbps} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="up_mbps"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('settings.speedLevels.form.upload')}</FormLabel>
                    <FormControl>
                      <Input dir="ltr" inputMode="numeric" placeholder={t('unlimited')} isError={!!form.formState.errors.up_mbps} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>
            <p className="text-muted-foreground text-xs">{t('settings.speedLevels.form.uploadHint')}</p>
            {rootError && (
              <p role="alert" className="text-destructive text-sm font-medium">
                {rootError}
              </p>
            )}
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
                {t('cancel')}
              </Button>
              <LoaderButton type="submit" isLoading={saveLevelMutation.isPending} loadingText={editing ? t('modifying') : t('creating')} className="bg-primary hover:bg-primary/90">
                {editing ? t('edit') : t('create')}
              </LoaderButton>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}
