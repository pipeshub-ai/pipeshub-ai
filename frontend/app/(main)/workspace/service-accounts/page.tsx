'use client';

import React, { Suspense, useCallback, useEffect, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import {
  ConfirmationDialog,
  EntityDataTable,
  EntityEmptyState,
  EntityPageHeader,
  EntityRowActionMenu,
  EntityTableFrame,
  type ColumnConfig,
} from '../components';
import { LoadFailed } from '../components/load-failed';
import { isOwnerHandoverRefusal } from '../components/owner-handover';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP } from '../components/settings-page-container';
import { DelegationsApi, ServiceAccountsApi } from './api';
import type { ServiceAccount } from './types';
import { CreateServiceAccountPanel } from './components/create-service-account-panel';
import { ServiceAccountTokensPanel } from './components/service-account-tokens-panel';
import { ServiceAccountDelegationsPanel } from './components/service-account-delegations-panel';

function ServiceAccountsPageContent() {
  const { t } = useTranslation();
  const router = useRouter();
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const addToast = useToastStore((s) => s.addToast);

  const [accounts, setAccounts] = useState<ServiceAccount[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [createPanelOpen, setCreatePanelOpen] = useState(false);
  const [tokensFor, setTokensFor] = useState<ServiceAccount | null>(null);
  /**
   * Whether this deployment can delegate at all.
   *
   * Asked once, because it is a property of the build rather than of any one
   * account. `null` until the answer arrives; the panel treats that as "yes"
   * so the usual path never flickers through the explanatory state.
   */
  const [delegationAvailable, setDelegationAvailable] = useState<
    boolean | null
  >(null);
  const [delegationsFor, setDelegationsFor] = useState<ServiceAccount | null>(
    null
  );
  const [deleteTarget, setDeleteTarget] = useState<ServiceAccount | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  // Disabling is asked about first, because it stops every token the account
  // already holds, immediately. Enabling is harmless and stays one click.
  const [disableTarget, setDisableTarget] = useState<ServiceAccount | null>(null);
  const [isDisabling, setIsDisabling] = useState(false);

  const fetchAccounts = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      const data = await ServiceAccountsApi.list();
      setAccounts(data.serviceAccounts ?? []);
    } catch (err: unknown) {
      setError(loadFailureText(t('workspace.serviceAccounts.errorGeneric'), err));
    } finally {
      setIsLoading(false);
    }
  }, [t]);

  // Only an admin may see and change these; anybody else goes to General (as Bots does).
  useEffect(() => {
    if (!isProfileInitialized) return;
    if (isAdmin) void fetchAccounts();
    else router.replace('/workspace/general');
  }, [isProfileInitialized, isAdmin, router, fetchAccounts]);

  useEffect(() => {
    if (!isProfileInitialized || !isAdmin) return;
    let cancelled = false;
    void (async () => {
      try {
        const { available } = await DelegationsApi.capability();
        if (!cancelled) setDelegationAvailable(available === true);
      } catch {
        // A probe that does not come back is not an edition answer, so this
        // stays quiet rather than raising a toast about a capability nobody
        // has asked for yet. Left as unavailable: offering a control that
        // cannot work is worse than withholding one that could.
        if (!cancelled) setDelegationAvailable(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isProfileInitialized, isAdmin]);

  const toggleDisabled = useCallback(
    async (account: ServiceAccount) => {
      setIsDisabling(true);
      try {
        await ServiceAccountsApi.update(account.id, {
          isDisabled: !account.isDisabled,
        });
        addToast({
          variant: 'success',
          title: account.isDisabled
            ? t('workspace.serviceAccounts.enabledTitle')
            : t('workspace.serviceAccounts.disabledTitle'),
          description: account.isDisabled
            ? undefined
            : t('workspace.serviceAccounts.disabledBody'),
          duration: 4000,
        });
        setDisableTarget(null);
        void fetchAccounts();
      } catch (err: unknown) {
        toastApiFailure(err, t('workspace.serviceAccounts.updateErrorTitle'));
      } finally {
        setIsDisabling(false);
      }
    },
    [addToast, t, fetchAccounts]
  );

  const handleDelete = useCallback(async () => {
    if (!deleteTarget) return;
    setIsDeleting(true);
    try {
      await ServiceAccountsApi.remove(deleteTarget.id);
      addToast({
        variant: 'success',
        title: t('workspace.serviceAccounts.deleteSuccessTitle'),
        duration: 3000,
      });
      setDeleteTarget(null);
      void fetchAccounts();
    } catch (err: unknown) {
      if (isOwnerHandoverRefusal(err)) {
        addToast({
          variant: 'error',
          title: t('workspace.serviceAccounts.deleteErrorTitle'),
          description: t('workspace.serviceAccounts.deleteNoAdminForHandover'),
          duration: 8000,
        });
      } else {
        toastApiFailure(err, t('workspace.serviceAccounts.deleteErrorTitle'));
      }
    } finally {
      setIsDeleting(false);
    }
  }, [deleteTarget, addToast, t, fetchAccounts]);

  if (!isProfileInitialized || !isAdmin) return null;

  const columns: ColumnConfig<ServiceAccount>[] = [
    {
      key: 'name',
      label: t('workspace.serviceAccounts.columnName'),
      minWidth: '200px',
      render: (account) => (
        <Flex direction="column" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" truncate title={account.fullName} style={{ color: 'var(--text-primary)' }}>
            {account.fullName}
          </Text>
          <Text size="1" truncate title={account.slug} style={{ color: 'var(--text-secondary)', fontFamily: 'var(--code-font-family)' }}>
            {account.slug}
          </Text>
        </Flex>
      ),
    },
    {
      key: 'description',
      label: t('workspace.serviceAccounts.columnDescription'),
      width: '45%',
      hideOnMobile: true,
      render: (account) => (
        <Text size="2" truncate title={account.description} style={{ color: 'var(--text-secondary)' }}>
          {account.description ?? '—'}
        </Text>
      ),
    },
    {
      key: 'status',
      label: t('workspace.serviceAccounts.columnStatus'),
      width: '140px',
      render: (account) =>
        account.isDisabled ? (
          <Badge>{t('workspace.serviceAccounts.statusDisabled')}</Badge>
        ) : (
          <Badge tone="success">{t('workspace.serviceAccounts.statusActive')}</Badge>
        ),
    },
  ];

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        paddingInline: PAGE_INSET,
        // Same gap below the table frame as above the page title
        paddingBottom: PAGE_PADDING_TOP,
        boxSizing: 'border-box',
        minWidth: 0,
      }}
    >
      <EntityPageHeader
        title={t('workspace.serviceAccounts.title')}
        subtitle={t('workspace.serviceAccounts.subtitle')}
        ctaLabel={t('workspace.serviceAccounts.newAccount')}
        ctaIcon="add"
        onCtaClick={() => setCreatePanelOpen(true)}
      />

      {!isLoading && error ? (
        <LoadFailed title={error} onRetry={() => void fetchAccounts()} />
      ) : !isLoading && accounts.length === 0 ? (
        <EntityEmptyState
          icon="precision_manufacturing"
          title={t('workspace.serviceAccounts.emptyTitle')}
          description={t('workspace.serviceAccounts.emptyDescription')}
          ctaLabel={t('workspace.serviceAccounts.newAccount')}
          ctaIcon="add"
          onCtaClick={() => setCreatePanelOpen(true)}
        />
      ) : (
        <EntityTableFrame fit>
          <EntityDataTable<ServiceAccount>
            columns={columns}
            data={accounts}
            getItemId={(account) => account.id}
            selectable={false}
            isLoading={isLoading}
            ariaLabel={t('workspace.serviceAccounts.title')}
            renderRowActions={(account) => (
              <EntityRowActionMenu
                actions={[
                  { icon: 'key', label: t('workspace.serviceAccounts.manageTokens'), onClick: () => setTokensFor(account) },
                  { icon: 'switch_account', label: t('workspace.serviceAccounts.manageDelegations'), onClick: () => setDelegationsFor(account) },
                  {
                    icon: account.isDisabled ? 'play_arrow' : 'pause',
                    label: account.isDisabled ? t('workspace.serviceAccounts.enable') : t('workspace.serviceAccounts.disable'),
                    onClick: () => {
                      if (account.isDisabled) void toggleDisabled(account);
                      else setDisableTarget(account);
                    },
                  },
                  { icon: 'delete', label: t('workspace.serviceAccounts.delete'), variant: 'danger', onClick: () => setDeleteTarget(account) },
                ]}
              />
            )}
          />
        </EntityTableFrame>
      )}

      <CreateServiceAccountPanel
        open={createPanelOpen}
        onOpenChange={setCreatePanelOpen}
        onCreated={() => void fetchAccounts()}
      />

      <ServiceAccountDelegationsPanel
        available={delegationAvailable}
        open={delegationsFor !== null}
        onOpenChange={(open) => {
          if (!open) setDelegationsFor(null);
        }}
        account={delegationsFor}
      />

      <ServiceAccountTokensPanel
        open={tokensFor !== null}
        onOpenChange={(open) => {
          if (!open) setTokensFor(null);
        }}
        account={tokensFor}
      />

      <ConfirmationDialog
        open={disableTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDisableTarget(null);
        }}
        title={t('workspace.serviceAccounts.disableTitle')}
        message={t('workspace.serviceAccounts.disableDescription', {
          name: disableTarget?.fullName ?? '',
        })}
        confirmLabel={t('workspace.serviceAccounts.disableConfirm')}
        cancelLabel={t('common.cancel')}
        confirmVariant="danger"
        isLoading={isDisabling}
        onConfirm={() => {
          if (disableTarget) void toggleDisabled(disableTarget);
        }}
      />

      <ConfirmationDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title={t('workspace.serviceAccounts.deleteTitle')}
        message={t('workspace.serviceAccounts.deleteDescription', {
          name: deleteTarget?.fullName ?? '',
        })}
        confirmLabel={t('workspace.serviceAccounts.delete')}
        cancelLabel={t('common.cancel')}
        confirmVariant="danger"
        isLoading={isDeleting}
        onConfirm={() => void handleDelete()}
      />
    </Flex>
  );
}

export default function ServiceAccountsPage() {
  return (
    <Suspense fallback={null}>
      <ServiceAccountsPageContent />
    </Suspense>
  );
}
