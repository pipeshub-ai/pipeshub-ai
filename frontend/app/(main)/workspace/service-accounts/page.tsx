'use client';

import { ListTableSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { Suspense, useCallback, useEffect, useState } from 'react';
import { Badge, Button, Flex, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EntityEmptyState, ConfirmationDialog, EntityRowActionMenu } from '../components';
import { isOwnerHandoverRefusal } from '../components/owner-handover';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP, usePagePaddingTop } from '../components/settings-page-container';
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
  const isMobile = useIsMobile();
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);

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

  const isEmpty = !isLoading && !error && accounts.length === 0;

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        paddingInline: pagePaddingX(40),
        boxSizing: 'border-box',
        minWidth: 0,
      }}
    >
      <Flex
        justify="between"
        align="start"
        wrap="wrap"
        gap="3"
        style={{ paddingTop: pagePaddingTop, paddingBottom: 'var(--space-5)' }}
      >
        <Flex direction="column" gap="2" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('workspace.serviceAccounts.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {t('workspace.serviceAccounts.subtitle')}
          </Text>
        </Flex>
        <Button
          size="2"
          className="touch-hit"
          style={{ cursor: 'pointer' }}
          onClick={() => setCreatePanelOpen(true)}
        >
          <MaterialIcon name="add" size={16} color="white" />
          {t('workspace.serviceAccounts.newAccount')}
        </Button>
      </Flex>

      <Flex direction="column" style={{ flex: 1, minHeight: 0, width: '100%' }}>
        {isLoading && (
          <Flex direction="column" style={{ paddingTop: 'var(--space-2)', paddingBottom: 'var(--space-4)' }}>
            <ListTableSkeleton flex={[2, 3, 1]} rows={8} />
          </Flex>
        )}

        {!isLoading && error && (
          <Flex
            direction="column"
            align="center"
            justify="center"
            gap="3"
            style={{ flex: 1, padding: 'var(--space-6)' }}
          >
            <Text size="2" style={{ color: 'var(--red-11)', textAlign: 'center' }}>
              {error}
            </Text>
            <Button size="2" variant="soft" color="gray" onClick={() => void fetchAccounts()}>
              {t('workspace.serviceAccounts.retry')}
            </Button>
          </Flex>
        )}

        {isEmpty && (
          <Flex direction="column" style={{ flex: 1, minHeight: 'min(60vh, 560px)', width: '100%' }}>
            <EntityEmptyState
              icon="precision_manufacturing"
              title={t('workspace.serviceAccounts.emptyTitle')}
              description={t('workspace.serviceAccounts.emptyDescription')}
              ctaLabel={t('workspace.serviceAccounts.newAccount')}
              ctaIcon="add"
              onCtaClick={() => setCreatePanelOpen(true)}
            />
          </Flex>
        )}

        {!isLoading && !error && !isEmpty && (
          <Flex
            direction="column"
            style={{
              flex: 1,
              minHeight: 0,
              overflow: 'auto',
              paddingTop: 'var(--space-2)',
              paddingBottom: 'var(--space-4)',
            }}
          >
            <Flex
              direction="column"
              style={{
                border: '1px solid var(--olive-3)',
                borderRadius: 'var(--radius-3)',
                // Keeps its full height, so the box around it scrolls instead of this one cutting rows off.
                flexShrink: 0,
                overflow: 'hidden',
              }}
            >
              <Flex
                style={{
                  padding: 'var(--space-3) var(--space-4)',
                  backgroundColor: 'var(--olive-2)',
                  borderBottom: '1px solid var(--olive-3)',
                }}
              >
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 2 }}>
                  {t('workspace.serviceAccounts.columnName')}
                </Text>
                {!isMobile && (
                  <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 3 }}>
                    {t('workspace.serviceAccounts.columnDescription')}
                  </Text>
                )}
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 1 }}>
                  {t('workspace.serviceAccounts.columnStatus')}
                </Text>
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', width: 44, textAlign: 'right' }}>
                  {' '}
                </Text>
              </Flex>

              {accounts.map((account) => (
                <Flex
                  key={account.id}
                  align="center"
                  style={{
                    padding: 'var(--space-3) var(--space-4)',
                    borderBottom: '1px solid var(--olive-3)',
                  }}
                >
                  <Flex direction="column" gap="1" style={{ flex: 2, minWidth: 0 }}>
                    <Text size="2" weight="medium">
                      {account.fullName}
                    </Text>
                    <Text
                      size="1"
                      style={{
                        color: 'var(--slate-11)',
                        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                      }}
                    >
                      {account.slug}
                    </Text>
                  </Flex>
                  {!isMobile && (
                    <Text size="1" style={{ color: 'var(--slate-11)', flex: 3 }}>
                      {account.description ?? '—'}
                    </Text>
                  )}
                  <Flex style={{ flex: 1 }}>
                    <Badge color={account.isDisabled ? 'gray' : 'green'} size="1">
                      {account.isDisabled
                        ? t('workspace.serviceAccounts.statusDisabled')
                        : t('workspace.serviceAccounts.statusActive')}
                    </Badge>
                  </Flex>
                  <Flex justify="end" style={{ width: 44 }}>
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
                  </Flex>
                </Flex>
              ))}
            </Flex>
          </Flex>
        )}
      </Flex>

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
