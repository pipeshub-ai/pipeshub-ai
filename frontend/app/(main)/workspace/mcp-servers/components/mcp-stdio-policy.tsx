'use client';

import { useTranslation } from 'react-i18next';
import { Tooltip } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Notice } from '@/app/components/ui/notice';
import type { McpServerInstance } from '../types';
import { MCP_CUSTOM_STDIO_FLAG } from '../types';

export function isMcpInstanceDisabled(instance: Pick<McpServerInstance, 'disabledReason'> | null | undefined): boolean {
  return Boolean(instance?.disabledReason);
}

/** Shown in place of the status badge on instances the deployment won't run. */
export function McpDisabledBadge({ instance }: { instance: Pick<McpServerInstance, 'disabledReason'> }) {
  const { t } = useTranslation();
  if (!isMcpInstanceDisabled(instance)) return null;
  return (
    <Tooltip content={t('workspace.mcpServers.stdioPolicy.disabledDescription', { flag: MCP_CUSTOM_STDIO_FLAG })}>
      <Badge tone="danger">
        {t('workspace.mcpServers.status.disabled')}
      </Badge>
    </Tooltip>
  );
}

export function McpDisabledCallout({ instance }: { instance: Pick<McpServerInstance, 'disabledReason'> | null | undefined }) {
  const { t } = useTranslation();
  if (!isMcpInstanceDisabled(instance)) return null;
  return (
    <Notice tone="danger" icon="block" title={t('workspace.mcpServers.stdioPolicy.disabledTitle')}>
      {t('workspace.mcpServers.stdioPolicy.disabledDescription', { flag: MCP_CUSTOM_STDIO_FLAG })}
    </Notice>
  );
}
