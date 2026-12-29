'use client';

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
import { SearchField } from '@/app/components/ui/search-field';
import { Button } from '@/app/components/ui/button';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { McpServerTemplate } from '../../types';
import { offeredForPersonalServers } from '../../catalog-replacement';

interface McpAddServerDialogProps {
  open: boolean;
  templates: McpServerTemplate[];
  onOpenChange: (open: boolean) => void;
  onPickTemplate: (template: McpServerTemplate) => void;
  onPickCustom: () => void;
}

/** Picks what a user's own server is based on. Local-command (STDIO) servers are left out:
 * only an administrator may run a process on the server. */
export function McpAddServerDialog({
  open,
  templates,
  onOpenChange,
  onPickTemplate,
  onPickCustom,
}: McpAddServerDialogProps) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');

  useEffect(() => {
    if (open) setQuery('');
  }, [open]);

  const remoteTemplates = useMemo(() => {
    const q = query.trim().toLowerCase();
    return offeredForPersonalServers(templates)
      .filter(
        (tpl) =>
          !q ||
          tpl.displayName.toLowerCase().includes(q) ||
          tpl.description.toLowerCase().includes(q) ||
          tpl.tags.some((tag) => tag.toLowerCase().includes(q))
      )
      .sort((a, b) => a.displayName.localeCompare(b.displayName, undefined, { sensitivity: 'base' }));
  }, [templates, query]);

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('workspace.mcpServers.addDialog.title')}
      description={t('workspace.mcpServers.addDialog.description')}
      footer={
        <Button intent="secondary" type="button" onClick={() => onOpenChange(false)}>
          {t('common.cancel')}
        </Button>
      }
    >
      <Flex direction="column" gap="3">
        <SearchField
          placeholder={t('workspace.mcpServers.searchPlaceholder')}
          value={query}
          onChange={setQuery}
          autoFocus
        />

        <Flex direction="column" gap="1" style={{ maxHeight: 360, overflowY: 'auto' }}>
          <PickerRow
            icon={<MaterialIcon name="add_link" size={18} color="var(--accent-11)" />}
            title={t('workspace.mcpServers.addDialog.custom')}
            description={t('workspace.mcpServers.addDialog.customDescription')}
            onClick={onPickCustom}
          />
          {remoteTemplates.map((tpl) => (
            <PickerRow
              key={tpl.typeId}
              icon={
                tpl.icon ? <img src={tpl.icon} alt="" width={18} height={18} /> : <MaterialIcon name="hub" size={18} />
              }
              title={tpl.displayName}
              description={tpl.description}
              onClick={() => onPickTemplate(tpl)}
            />
          ))}
          {remoteTemplates.length === 0 && query.trim() && (
            <Text size="2" style={{ color: 'var(--text-secondary)', padding: 'var(--space-2)' }}>
              {t('workspace.mcpServers.noResults')}
            </Text>
          )}
        </Flex>
      </Flex>
    </AppDialog>
  );
}

function PickerRow({
  icon,
  title,
  description,
  onClick,
}: {
  icon: ReactNode;
  title: string;
  description: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="hover-row"
      style={{
        margin: 0,
        font: 'inherit',
        textAlign: 'left',
        display: 'flex',
        alignItems: 'center',
        gap: 'var(--space-3)',
        width: '100%',
        padding: 'var(--space-2)',
        borderRadius: 'var(--radius-2)',
        flexShrink: 0,
      }}
    >
      <IconTile>{icon}</IconTile>
      <Flex direction="column" gap="0" style={{ minWidth: 0 }}>
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {title}
        </Text>
        <Text size="1" truncate style={{ color: 'var(--text-secondary)' }}>
          {description}
        </Text>
      </Flex>
    </button>
  );
}
