import { Badge } from '@/components/ui/badge'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem } from '@/components/ui/command'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { cn } from '@/lib/utils'
import { useGetHosts, useGetNodesSimple } from '@/service/api'
import { X } from 'lucide-react'
import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { hostOptions, isScopeMode, scopeError, toggleInboundTag, toggleNode, type ScopeDraft } from './speed-scope'
import { scopeErrorMessage } from './speed-messages'

interface SpeedScopeEditorProps {
  draft: ScopeDraft
  onChange: (draft: ScopeDraft) => void
  canPickServers: boolean
  canPickConfigs: boolean
}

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

export function SpeedScopeEditor({ draft, onChange, canPickServers, canPickConfigs }: SpeedScopeEditorProps) {
  const { t } = useTranslation()
  const selecting = draft.mode === 'selected'
  const { data: nodesResponse, isLoading: isLoadingNodes } = useGetNodesSimple({ all: true }, { query: { enabled: selecting && canPickServers } })
  const { data: hosts, isLoading: isLoadingHosts } = useGetHosts(undefined, { query: { enabled: selecting && canPickConfigs } })
  const nodes = useMemo(() => nodesResponse?.nodes ?? [], [nodesResponse])
  const options = useMemo(() => hostOptions(hosts ?? []), [hosts])
  const nodeNames = useMemo(() => new Map(nodes.map(node => [node.id, node.name])), [nodes])
  const error = scopeError(draft)

  return (
    <div className="space-y-3">
      <div className="space-y-2">
        <Label>{t('settings.speedLevels.scope.title')}</Label>
        <Select value={draft.mode} onValueChange={value => isScopeMode(value) && onChange({ ...draft, mode: value })}>
          <SelectTrigger aria-label={t('settings.speedLevels.scope.title')}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="everywhere">{t('settings.speedLevels.scope.everywhere')}</SelectItem>
            <SelectItem value="selected">{t('settings.speedLevels.scope.selected')}</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {selecting && (
        <div className="space-y-4 rounded-md border p-3">
          {canPickServers ? (
            <div className="space-y-2">
              <Label>{t('settings.speedLevels.scope.servers')}</Label>
              <Command className="rounded-md border">
                <CommandInput placeholder={t('settings.speedLevels.scope.searchServers')} disabled={isLoadingNodes} />
                {!isLoadingNodes && <CommandEmpty>{t('settings.speedLevels.scope.noServers')}</CommandEmpty>}
                <CommandGroup className="max-h-40 overflow-auto">
                  {isLoadingNodes ? (
                    <PickerSkeleton />
                  ) : (
                    nodes.map(node => (
                      <CommandItem key={node.id} value={`${node.name} #${node.id}`} onSelect={() => onChange(toggleNode(draft, node.id))}>
                        <Mark checked={draft.nodeIds.includes(node.id)} />
                        <bdi className="truncate">{node.name}</bdi>
                      </CommandItem>
                    ))
                  )}
                </CommandGroup>
              </Command>
              <div className="flex flex-wrap gap-2">
                {draft.nodeIds.map(nodeId => (
                  <Badge key={nodeId} variant="secondary" className="flex items-center gap-1">
                    <bdi>{nodeNames.get(nodeId) ?? `#${nodeId}`}</bdi>
                    <X className="h-3 w-3 cursor-pointer" onClick={() => onChange(toggleNode(draft, nodeId))} />
                  </Badge>
                ))}
              </div>
              <p className="text-muted-foreground text-xs">{t('settings.speedLevels.scope.serversHint')}</p>
            </div>
          ) : (
            draft.nodeIds.length > 0 && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.scope.hiddenServers', { count: draft.nodeIds.length })}</p>
          )}

          {canPickConfigs ? (
            <div className="space-y-2">
              <Label>{t('settings.speedLevels.scope.configs')}</Label>
              <Command className="rounded-md border">
                <CommandInput placeholder={t('settings.speedLevels.scope.searchConfigs')} disabled={isLoadingHosts} />
                {!isLoadingHosts && <CommandEmpty>{t('settings.speedLevels.scope.noConfigs')}</CommandEmpty>}
                <CommandGroup className="max-h-48 overflow-auto">
                  {isLoadingHosts ? (
                    <PickerSkeleton />
                  ) : (
                    options.map(option => (
                      <CommandItem key={option.id} value={`${option.remark} ${option.inboundTag} #${option.id}`} onSelect={() => onChange(toggleInboundTag(draft, option.inboundTag))}>
                        <Mark checked={draft.inboundTags.includes(option.inboundTag)} />
                        <div className="min-w-0">
                          <bdi className="block truncate">{option.remark}</bdi>
                          <bdi dir="ltr" className="text-muted-foreground block truncate font-mono text-[10px]">
                            {option.inboundTag}
                          </bdi>
                        </div>
                      </CommandItem>
                    ))
                  )}
                </CommandGroup>
              </Command>
              <div className="flex flex-wrap gap-2">
                {draft.inboundTags.map(tag => (
                  <Badge key={tag} variant="secondary" className="flex items-center gap-1">
                    <bdi dir="ltr" className="font-mono">
                      {tag}
                    </bdi>
                    <X className="h-3 w-3 cursor-pointer" onClick={() => onChange(toggleInboundTag(draft, tag))} />
                  </Badge>
                ))}
              </div>
              <p className="text-muted-foreground text-xs">{t('settings.speedLevels.scope.configsHint')}</p>
            </div>
          ) : (
            draft.inboundTags.length > 0 && <p className="text-muted-foreground text-xs">{t('settings.speedLevels.scope.hiddenConfigs', { count: draft.inboundTags.length })}</p>
          )}

          <p className="text-xs text-amber-700 dark:text-amber-400">{t('settings.speedLevels.scope.sharedEntryNote')}</p>
          {error && (
            <p role="alert" className="text-destructive text-xs font-medium">
              {scopeErrorMessage(t, error)}
            </p>
          )}
        </div>
      )}
    </div>
  )
}
