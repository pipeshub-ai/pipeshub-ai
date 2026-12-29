'use client';

import { useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SearchField } from '@/app/components/ui/search-field';
import { lower } from '@/lib/utils/safe';
import { CatalogGridSkeleton } from '@/app/(main)/workspace/components/catalog-card';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import type { McpMyServerEntry, McpServerTemplate } from '../types';
import { McpCatalogDetails } from './mcp-catalog-details';
import { McpDiscover } from './mcp-discover';
import { McpPopularRow } from './mcp-popular-row';
import { McpServerList } from './mcp-server-list';

interface McpServersLayoutProps {
  title: string;
  subtitle: string;
  /** Add server, Refresh and the like, at the end of the header. */
  actions: ReactNode;
  isLoading: boolean;
  searchQuery: string;
  onSearchChange: (q: string) => void;
  instances: McpMyServerEntry[];
  /** The whole catalog, to name the service each server was made from. */
  templates: McpServerTemplate[];
  /** The catalog entries this person may add. */
  catalog: McpServerTemplate[];
  catalogDescription: string;
  emptyTitle: string;
  emptyDescription: string;
  isAdmin: boolean;
  busyInstanceId: string | null;
  onOpen: (instance: McpMyServerEntry) => void;
  onConnect: (instance: McpMyServerEntry) => void;
  onReconnect: (instance: McpMyServerEntry) => void;
  onEdit?: (instance: McpMyServerEntry) => void;
  onAdd: (template: McpServerTemplate) => void;
  footer?: ReactNode;
  /** Notes under the header, such as why the list could not be read. */
  notice?: ReactNode;
  /** The list could not be read: no "no servers yet", which would claim there are none. */
  listUnavailable?: boolean;
  /** Set when the list failed to load for any other reason. */
  onRetry?: () => void;
}

/** The servers this person has, with their status, then the catalog to discover more in. */
export function McpServersLayout({
  title,
  subtitle,
  actions,
  isLoading,
  searchQuery,
  onSearchChange,
  instances,
  templates,
  catalog,
  catalogDescription,
  emptyTitle,
  emptyDescription,
  isAdmin,
  busyInstanceId,
  onOpen,
  onConnect,
  onReconnect,
  onEdit,
  onAdd,
  footer,
  notice,
  listUnavailable = false,
  onRetry,
}: McpServersLayoutProps) {
  const { t } = useTranslation();
  const q = searchQuery.trim().toLowerCase();
  const [details, setDetails] = useState<McpServerTemplate | null>(null);

  const shownServers = useMemo(
    () => (q ? instances.filter((i) => lower(i.name).includes(q) || lower(i.description).includes(q)) : instances),
    [instances, q]
  );

  return (
    <SettingsPageContainer>
      <SettingsPageHeader title={title} subtitle={subtitle} actions={actions} />
      <Flex direction="column" gap="6">
        {notice}

        {isLoading ? (
          <CatalogGridSkeleton label={t('workspace.mcpServers.loading')} />
        ) : (
          <>
            {instances.length > 0 ? (
              <McpServerList
                search={
                  <SearchField
                    placeholder={t('workspace.mcpServers.searchYourServers')}
                    value={searchQuery}
                    onChange={onSearchChange}
                  />
                }
                instances={shownServers}
                templates={templates}
                isAdmin={isAdmin}
                busyInstanceId={busyInstanceId}
                onOpen={onOpen}
                onConnect={onConnect}
                onReconnect={onReconnect}
                onEdit={onEdit}
              />
            ) : listUnavailable ? null : onRetry ? (
              <LoadFailed onRetry={onRetry} />
            ) : (
              <Card padding="none" surface="subtle">
                <EmptyState
                  icon={<MaterialIcon name="hub" size={32} color="var(--text-secondary)" />}
                  title={emptyTitle}
                  description={emptyDescription}
                />
              </Card>
            )}

            {catalog.length > 0 && (
              <McpDiscover
                catalog={catalog}
                instances={instances}
                description={catalogDescription}
                highlights={<McpPopularRow catalog={catalog} onOpen={setDetails} />}
                onOpen={setDetails}
                onAdd={onAdd}
              />
            )}
          </>
        )}

        {!isLoading && footer}
      </Flex>

      <McpCatalogDetails
        template={details}
        addedCount={details ? instances.filter((i) => i.typeId === details.typeId).length : 0}
        isAdmin={isAdmin}
        onClose={() => setDetails(null)}
        onAdd={(tpl) => {
          setDetails(null);
          onAdd(tpl);
        }}
      />
    </SettingsPageContainer>
  );
}
