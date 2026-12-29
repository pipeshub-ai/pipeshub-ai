'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useFeatureFlagsStore, selectApiToolsetsEnabled } from '@/lib/store/feature-flags-store';
import { ConfirmationDialog } from '../../components';
import { CatalogGrid } from '../../components/catalog-card';
import { ApiToolsetsApi } from '../api';
import { useApiToolsetsStore } from '../store';
import { matchesSearch, type ApiActionFilter } from '../toolset-form';
import { ApiActionCard } from './api-action-card';
import { ApiActionConnectionPanel } from './api-action-connection-panel';
import { ApiToolsetEditorPanel } from './api-toolset-editor-panel';

interface ApiActionsSectionProps {
  /** The team page: admins add, edit and delete here, and set shared credentials. */
  manage: boolean;
  searchQuery: string;
  filter: ApiActionFilter;
}

/** The org's API actions inside an Actions catalog page, above the app actions. */
export function ApiActionsSection({ manage, searchQuery, filter }: ApiActionsSectionProps) {
  const { t } = useTranslation();
  const enabled = useFeatureFlagsStore(selectApiToolsetsEnabled);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const canManage = manage && isAdmin;
  const store = useApiToolsetsStore();
  const [loaded, setLoaded] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);

  // Only the latest of overlapping loads applies.
  const loadRequestIdRef = useRef(0);
  const load = useCallback(async () => {
    const requestId = ++loadRequestIdRef.current;
    try {
      const instances = await ApiToolsetsApi.listInstances();
      if (requestId === loadRequestIdRef.current) useApiToolsetsStore.getState().setInstances(instances);
    } catch (err: unknown) {
      if (requestId === loadRequestIdRef.current) toastApiFailure(err, t('workspace.apiToolsets.toasts.loadError'));
    } finally {
      if (requestId === loadRequestIdRef.current) setLoaded(true);
    }
  }, [t]);

  useEffect(() => {
    if (!enabled) return;
    void load();
    return () => useApiToolsetsStore.getState().reset();
  }, [enabled, load]);

  const visible = useMemo(
    () => store.instances.filter((i) => matchesSearch(i, searchQuery) && filter(i)),
    [store.instances, searchQuery, filter],
  );

  const handleConfirmDelete = useCallback(async () => {
    const target = store.deleteTarget;
    if (!target) return;
    setIsDeleting(true);
    try {
      await ApiToolsetsApi.deleteInstance(target.id);
      toast.success(t('workspace.apiToolsets.toasts.deleted'));
      store.setDeleteTarget(null);
      void load();
    } catch (e) {
      toastApiFailure(e, t('workspace.apiToolsets.toasts.deleteError'));
    } finally {
      setIsDeleting(false);
    }
  }, [store, load, t]);

  // Members only see the section once there is something in it; admins always see where to add one.
  const filtering = Boolean(searchQuery.trim());
  if (!enabled || !loaded || (visible.length === 0 && (!canManage || filtering || store.instances.length > 0))) {
    return null;
  }

  return (
    <Flex direction="column" gap="3" style={{ width: '100%' }}>
      <Flex align="end" justify="between" gap="3" wrap="wrap">
        <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 240 }}>
          <Flex align="center" gap="2">
            <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.apiToolsets.sectionTitle')}
            </Text>
            <Badge>
              {visible.length}
            </Badge>
            <BetaBadge />
          </Flex>
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t(canManage ? 'workspace.apiToolsets.subtitleAdmin' : 'workspace.apiToolsets.subtitle')}
          </Text>
        </Flex>
        {canManage ? (
          <Button intent="accent" icon="add" onClick={store.openCreate}>
            {t('workspace.apiToolsets.cta.add')}
          </Button>
        ) : null}
      </Flex>

      <CatalogGrid>
        {visible.map((toolset) => (
          <ApiActionCard
            key={toolset.id}
            toolset={toolset}
            isAdmin={canManage}
            onOpen={() => store.setConnectTarget(toolset)}
            onEdit={canManage ? () => store.openEdit(toolset) : undefined}
            onDelete={canManage ? () => store.setDeleteTarget(toolset) : undefined}
          />
        ))}
        {visible.length === 0 ? <AddApiActionCard onAdd={store.openCreate} /> : null}
      </CatalogGrid>

      {canManage ? (
        <ApiToolsetEditorPanel
          open={store.editor.open}
          editingId={store.editor.editingId}
          onOpenChange={(open) => {
            if (!open) store.closeEditor();
          }}
          onSaved={() => void load()}
        />
      ) : null}

      {store.connectTarget ? (
        <ApiActionConnectionPanel
          toolset={store.connectTarget}
          isAdmin={canManage}
          onOpenChange={(open) => {
            if (!open) store.setConnectTarget(null);
          }}
          onChanged={() => void load()}
        />
      ) : null}

      <ConfirmationDialog
        open={store.deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) store.setDeleteTarget(null);
        }}
        title={t('workspace.apiToolsets.deleteDialog.title')}
        message={t('workspace.apiToolsets.deleteDialog.body', { name: store.deleteTarget?.name ?? '' })}
        confirmLabel={t('workspace.apiToolsets.cta.delete')}
        confirmVariant="danger"
        isLoading={isDeleting}
        confirmLoadingLabel={t('action.deleting')}
        onConfirm={() => void handleConfirmDelete()}
      />
    </Flex>
  );
}

/** The admin's first step when the org has no API actions yet. */
function AddApiActionCard({ onAdd }: { onAdd: () => void }) {
  const { t } = useTranslation();
  return (
    <Card onPress={onAdd} style={{ borderStyle: 'dashed', borderColor: 'var(--accent-8)' }}>
      <Flex align="start" gap="3">
        <IconTile icon="add_link" tone="accent" />
        <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.apiToolsets.emptyTitle')}
          </Text>
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.apiToolsets.emptyAdmin')}
          </Text>
        </Flex>
      </Flex>
    </Card>
  );
}
