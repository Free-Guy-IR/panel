import type { TFunction } from 'i18next'
import { z } from 'zod'
import { validateLevelForm, type LevelField, type LevelFormContext, type SpeedLevel, type SpeedLevelPayload } from './speed-cap'
import { formErrorMessage } from './speed-messages'

export interface LevelFormValues {
  name: string
  down_mbps: string
  up_mbps: string
}

export const levelFormDefaultValues: LevelFormValues = {
  name: '',
  down_mbps: '',
  up_mbps: '',
}

const FIELD_PATHS: Record<LevelField, string> = {
  name: 'name',
  down: 'down_mbps',
  up: 'up_mbps',
  form: 'root',
}

const validate = (values: LevelFormValues, context: LevelFormContext) => validateLevelForm({ name: values.name, down: values.down_mbps, up: values.up_mbps }, context)

export function levelFormSchema(t: TFunction, context: LevelFormContext) {
  return z
    .object({
      name: z.string(),
      down_mbps: z.string(),
      up_mbps: z.string(),
    })
    .superRefine((values, ctx) => {
      const result = validate(values, context)
      if (result.ok) return
      for (const [field, error] of Object.entries(result.errors)) {
        if (!error) continue
        ctx.addIssue({ code: z.ZodIssueCode.custom, path: [FIELD_PATHS[field as LevelField]], message: formErrorMessage(t, error) })
      }
    })
}

export function levelFormValues(level: SpeedLevel | null): LevelFormValues {
  if (!level) return levelFormDefaultValues
  return {
    name: level.name,
    down_mbps: String(level.down_mbps),
    up_mbps: level.up_mbps == null ? '' : String(level.up_mbps),
  }
}

export function toLevelPayload(values: LevelFormValues, context: LevelFormContext): SpeedLevelPayload | null {
  const result = validate(values, context)
  return result.ok ? result.payload : null
}
