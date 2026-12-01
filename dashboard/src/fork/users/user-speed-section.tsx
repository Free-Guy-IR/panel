import { AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion'
import { useAdmin } from '@/hooks/use-admin'
import { speedPermissions } from '@/fork/speed/speed-cap'
import { UserSpeedPanel } from '@/fork/speed/user-speed-panel'
import { Gauge } from 'lucide-react'
import { useTranslation } from 'react-i18next'

export function UserSpeedSection({ username }: { username?: string | null }) {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  if (!username || !speedPermissions(admin).canReadUserSpeed) return null

  return (
    <AccordionItem value="speed-level" className="bg-background mt-2 rounded-sm border px-2">
      <AccordionTrigger className="text-muted-foreground py-2 text-xs font-medium tracking-wide uppercase hover:no-underline">
        <span className="flex items-center gap-1.5">
          <Gauge className="h-3.5 w-3.5" />
          {t('settings.speedLevels.user.level')}
        </span>
      </AccordionTrigger>
      <AccordionContent className="pb-3">
        <UserSpeedPanel username={username} />
      </AccordionContent>
    </AccordionItem>
  )
}
