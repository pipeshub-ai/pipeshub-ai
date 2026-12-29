'use client';

import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import { McpServerIcon } from '../../components/mcp-server-icon';

interface McpServerCardProps {
  title: string;
  description: string;
  iconUrl?: string | null;
  typeId?: string;
  /** The category's translated name, under the title. */
  categoryLabel?: string;
  /** The capability a search matched; shown in place of the description to say why it's listed. */
  matchedCapability?: string;
  /** How many servers this person already has from this entry; they can still add another. */
  addedCount?: number;
  /** Opens the entry's details; the title becomes its link. */
  onOpen?: () => void;
  onSetup: () => void;
}

/** A catalog entry that can be added. */
export function McpServerCard({
  title,
  description,
  iconUrl,
  typeId,
  categoryLabel,
  matchedCapability,
  addedCount = 0,
  onOpen,
  onSetup,
}: McpServerCardProps) {
  const { t } = useTranslation();

  return (
    <CatalogCard
      data-testid="mcp-catalog-card"
      logo={
        iconUrl ? (
          <img src={iconUrl} alt="" width={18} height={18} />
        ) : (
          <McpServerIcon typeId={typeId} name={title} size={18} color="var(--text-secondary)" />
        )
      }
      title={title}
      meta={categoryLabel}
      description={matchedCapability ? undefined : description}
      onOpen={onOpen}
      status={
        addedCount > 0 && (
          <Badge tone="success" icon="check">
            {t('workspace.mcpServers.catalog.added')}
          </Badge>
        )
      }
      action={
        <Button
          intent="secondary"
          size="sm"
          icon="add"
          onClick={(e) => {
            e.stopPropagation();
            onSetup();
          }}
        >
          {addedCount > 0 ? t('workspace.mcpServers.catalog.addAnother') : t('workspace.actions.cta.setup')}
        </Button>
      }
    >
      {matchedCapability && (
        <Flex align="start" gap="1" data-testid="mcp-catalog-match" style={{ color: 'var(--accent-11)' }}>
          <MaterialIcon name="check_circle" size={16} style={{ marginTop: 2 }} />
          <Text size="2" weight="medium">
            {matchedCapability}
          </Text>
        </Flex>
      )}
    </CatalogCard>
  );
}
