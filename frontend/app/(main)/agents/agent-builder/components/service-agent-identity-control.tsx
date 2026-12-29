'use client';

import { useCallback, useEffect, useState } from 'react';
import { Box, Flex, Select, Text, Tooltip } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ServiceAccountsApi } from '../../../workspace/service-accounts/api';
import { isProcessedError } from '@/lib/api/api-error';
import { describeFailure } from '@/lib/api/error-description';

/** The Select cannot hold an empty string, so "no binding" needs a token. */
const CREATOR = '__creator__';

interface ServiceAccountOption {
  id: string;
  fullName: string;
  email: string;
  /** Only ever true for an account this agent is already bound to. */
  isDisabled?: boolean;
}

export interface ServiceAgentIdentityControlProps {
  /** The bound account's `userId`, or null when the agent searches as its creator. */
  value: string | null;
  onChange: (next: string | null) => void;
  /** The bound account, when the list has not been fetched yet. */
  boundLabel?: string | null;
  disabled?: boolean;
  /**
   * The viewer may read the binding but not change it. Admin-only, like every
   * other service-account choice, and the server refuses it either way.
   */
  permissionDenied?: boolean;
}

/**
 * Chooses the identity a service agent searches knowledge as.
 *
 * A service agent is shared with the whole organisation, so this is the one
 * setting that decides what everybody's questions can reach. Left alone it
 * searches as the person who made it — the older behaviour, kept because
 * ending it silently would cut off agents that work today. Binding it to a
 * service account replaces that with an identity an administrator grants
 * deliberately, usually through group membership.
 *
 * Shown as what it currently is rather than as a blank control, because the
 * answer matters more than the act of changing it.
 */
export function ServiceAgentIdentityControl({
  value,
  onChange,
  boundLabel,
  disabled,
  permissionDenied,
}: ServiceAgentIdentityControlProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [accounts, setAccounts] = useState<ServiceAccountOption[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<string>(value ?? CREATOR);

  useEffect(() => {
    // Listing service accounts is administrator-only, so asking as anyone else
    // earns a 403 and a toast saying so — on page load, for a bound agent,
    // without the viewer having touched anything. The button falls back to
    // `boundLabel`, which is what it shows before the list arrives anyway.
    if (permissionDenied) return;
    // Also when the agent is already bound and the dialog is shut: the closed
    // button names the account, and without the list it could only say "a
    // service account", which is the one thing an administrator already knows.
    if (!open && value === null) return;
    if (accounts !== null || loadError !== null) return;

    let cancelled = false;
    void (async () => {
      try {
        const { serviceAccounts } = await ServiceAccountsApi.list();
        if (cancelled) return;
        setAccounts(
          serviceAccounts
            // A disabled account is not offered. It would be refused anyway,
            // and offering it invites a binding that silently reads nothing.
            // One already bound is kept, so the button can still name it
            // rather than going vague about an agent that is bound right now.
            .filter((a) => !a.isDisabled || a.id === value)
            .map((a) => ({
              id: a.id,
              fullName: a.fullName,
              email: a.email,
              isDisabled: a.isDisabled,
            }))
        );
      } catch (err) {
        if (cancelled) return;
        const failed = t('agentBuilder.identityLoadError');
        const reason = isProcessedError(err) ? describeFailure(err) : '';
        setLoadError(reason ? `${failed} ${reason}` : failed);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, value, accounts, loadError, permissionDenied, t]);

  const openDialog = useCallback(() => {
    setChosen(value ?? CREATOR);
    setOpen(true);
  }, [value]);

  const confirm = useCallback(() => {
    onChange(chosen === CREATOR ? null : chosen);
    setOpen(false);
  }, [chosen, onChange]);

  const chosenAccount = accounts?.find((a) => a.id === value);
  const current =
    value === null
      ? t('agentBuilder.identityCreator')
      : (chosenAccount
          ? `${chosenAccount.fullName} (${chosenAccount.email})`
          : boundLabel) || t('agentBuilder.identityBoundUnknown');

  const trigger = (
    <Button
      type="button"
      intent="secondary"
      icon="badge"
      disabled={disabled}
      onClick={openDialog}
      style={{ flexShrink: 0, maxWidth: 260 }}
    >
      <Text truncate>{t('agentBuilder.identitySearchesAs', { identity: current })}</Text>
    </Button>
  );

  return (
    <>
      <Tooltip content={t('agentBuilder.identityTooltip')}>{trigger}</Tooltip>

      <AppDialog
        open={open}
        onOpenChange={setOpen}
        title={t('agentBuilder.identityDialogTitle')}
        description={t('agentBuilder.identityDialogBody')}
        footer={
          <>
            <Button intent="secondary" type="button" onClick={() => setOpen(false)}>
              {t(permissionDenied ? 'common.close' : 'common.cancel')}
            </Button>
            {permissionDenied ? null : (
              <Button type="button" onClick={confirm} disabled={accounts === null && loadError === null}>
                {t('agentBuilder.identityChoose')}
              </Button>
            )}
          </>
        }
      >
          {permissionDenied ? (
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
              {t('agentBuilder.identityAdminOnly')}
            </Text>
          ) : loadError !== null ? (
            <Flex align="center" gap="2">
              <Text size="2" color="red">
                {loadError}
              </Text>
              <Button
                size="sm"
                intent="secondary"
                type="button"
                onClick={() => {
                  setLoadError(null);
                  setAccounts(null);
                }}
              >
                {t('agentBuilder.identityRetry')}
              </Button>
            </Flex>
          ) : accounts === null ? (
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
              {t('agentBuilder.identityLoading')}
            </Text>
          ) : (
            <Box>
              <Select.Root value={chosen} onValueChange={setChosen}>
                <Select.Trigger
                  style={{ width: '100%' }}
                  aria-label={t('agentBuilder.identityDialogTitle')}
                />
                <Select.Content>
                  <Select.Item value={CREATOR}>
                    {t('agentBuilder.identityCreator')}
                  </Select.Item>
                  {accounts
                    .filter((a) => !a.isDisabled)
                    .map((a) => (
                      <Select.Item key={a.id} value={a.id}>
                        {a.fullName} ({a.email})
                      </Select.Item>
                    ))}
                </Select.Content>
              </Select.Root>
              {accounts.length === 0 ? (
                <Text size="1" style={{ color: 'var(--text-secondary)' }} as="p" mt="2">
                  {t('agentBuilder.identityNone')}
                </Text>
              ) : null}
            </Box>
          )}

      </AppDialog>
    </>
  );
}
