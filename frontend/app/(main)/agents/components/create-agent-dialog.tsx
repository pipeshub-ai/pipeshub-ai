'use client';

import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, RadioGroup, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { AgentsApi } from '@/app/(main)/agents/api';
import { AgentTypeOption } from '@/app/(main)/agents/components/agent-type-option';
import { FormField, LabeledTextField } from '@/workspace/components/form-field';
import { fieldErrorsOf, getUserFacingErrorMessage } from '@/lib/api/api-error';
import { AGENT_NAME_MAX_LENGTH } from '@/app/(main)/agents/agent-name-rules';
import { ServiceAccountConfirmDialog } from '@/app/(main)/agents/agent-builder/components/service-account-confirm-dialog';

type AgentType = 'user' | 'service';

export interface CreateAgentDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function CreateAgentDialog({ open, onOpenChange }: CreateAgentDialogProps) {
  const router = useRouter();
  const { t } = useTranslation();

  const [agentName, setAgentName] = useState('');
  const [agentType, setAgentType] = useState<AgentType>('user');
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nameError, setNameError] = useState<string | null>(null);

  const [showServiceConfirm, setShowServiceConfirm] = useState(false);
  const [serviceCreating, setServiceCreating] = useState(false);
  const [serviceError, setServiceError] = useState<string | null>(null);

  // Ref guards prevent duplicate submissions when the user double-clicks or
  // hammers Enter before React has re-rendered the button into its disabled state.
  const createRef = useRef(false);
  const serviceCreateRef = useRef(false);

  useEffect(() => {
    if (!open) {
      setAgentName('');
      setAgentType('user');
      setCreating(false);
      setError(null);
      setNameError(null);
      setShowServiceConfirm(false);
      setServiceCreating(false);
      setServiceError(null);
      createRef.current = false;
      serviceCreateRef.current = false;
    }
  }, [open]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next && (creating || serviceCreating)) return;
      onOpenChange(next);
    },
    [creating, serviceCreating, onOpenChange]
  );

  const handleCreate = useCallback(async () => {
    if (createRef.current) return;

    const trimmedName = agentName.trim();
    if (!trimmedName) {
      setNameError(t('agentBuilder.nameRequired'));
      return;
    }
    if (trimmedName.length > AGENT_NAME_MAX_LENGTH) {
      setNameError(t('agentBuilder.nameTooLong', { max: AGENT_NAME_MAX_LENGTH }));
      return;
    }
    setNameError(null);
    setError(null);

    if (agentType === 'service') {
      setShowServiceConfirm(true);
      return;
    }

    createRef.current = true;
    setCreating(true);
    let succeeded = false;
    try {
      const created = await AgentsApi.createAgent({
        name: trimmedName,
        description: '',
        startMessage: '',
        systemPrompt: '',
        models: [],
        tags: [],
        shareWithOrg: false,
        isServiceAccount: false,
      }, { suppressErrorToast: true });
      succeeded = true;
      // Keep creating=true / createRef=true while the navigation is in-flight so
      // the button stays disabled until this component unmounts.
      router.replace(`/agents/edit?agentKey=${encodeURIComponent(created._key)}`);
    } catch (e: unknown) {
      // The sentence for the name goes on the name; any other failure is the
      // callout. Neither is also a toast: the request suppresses it.
      const nameReason = fieldErrorsOf(e).name;
      if (nameReason) setNameError(nameReason);
      else setError(getUserFacingErrorMessage(e, t('agentBuilder.saveFailed')));
    } finally {
      // Only unlock on failure — on success we stay locked until unmount.
      if (!succeeded) {
        createRef.current = false;
        setCreating(false);
      }
    }
  }, [agentName, agentType, router, t]);

  const handleServiceAccountConfirm = useCallback(async () => {
    if (serviceCreateRef.current) return;

    const trimmedName = agentName.trim();
    if (!trimmedName) return;

    serviceCreateRef.current = true;
    setServiceCreating(true);
    setServiceError(null);
    let succeeded = false;
    try {
      const created = await AgentsApi.createAgent({
        name: trimmedName,
        description: '',
        startMessage: '',
        systemPrompt: '',
        models: [],
        tags: [],
        shareWithOrg: true,
        isServiceAccount: true,
      }, { suppressErrorToast: true });
      succeeded = true;
      router.replace(`/agents/edit?agentKey=${encodeURIComponent(created._key)}&sa=1`);
    } catch (e: unknown) {
      const nameReason = fieldErrorsOf(e).name;
      if (nameReason) {
        setShowServiceConfirm(false);
        setNameError(nameReason);
      } else {
        setServiceError(getUserFacingErrorMessage(e, t('agentBuilder.svcAcctEnableFailed')));
      }
    } finally {
      if (!succeeded) {
        serviceCreateRef.current = false;
        setServiceCreating(false);
      }
    }
  }, [agentName, router, t]);

  const mainDialogOpen = open && !showServiceConfirm;

  return (
    <>
      <AppDialog
        open={mainDialogOpen}
        onOpenChange={handleOpenChange}
        title={t('agentBuilder.createAgent')}
        description={t('agentBuilder.createAgentSubtitle')}
        onInteractOutside={(e) => e.preventDefault()}
        onEscapeKeyDown={(e) => e.preventDefault()}
        footer={
          <>
            <Button intent="secondary" type="button" onClick={() => onOpenChange(false)} disabled={creating}>
              {t('action.cancel')}
            </Button>
            <Button
              type="button"
              onClick={() => void handleCreate()}
              loading={creating}
              loadingLabel={t('action.creating')}
            >
              {agentType === 'service' ? t('common.continue') : t('agentBuilder.createAgent')}
            </Button>
          </>
        }
      >
        <Flex direction="column" gap="4">
          <FormField label={t('agentBuilder.agentName')} required error={nameError ?? undefined}>
            <LabeledTextField
              placeholder={t('agentBuilder.agentNamePlaceholder')}
              value={agentName}
              onChange={(e) => {
                setAgentName(e.target.value);
                if (nameError) setNameError(null);
                if (error) setError(null);
              }}
              disabled={creating}
              autoFocus
              onKeyDown={(e) => {
                if (e.key === 'Enter') void handleCreate();
              }}
            />
          </FormField>

          <Flex direction="column" gap="2">
            <Text id="create-agent-type" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('agentBuilder.agentType')}
            </Text>
            <RadioGroup.Root
              aria-labelledby="create-agent-type"
              value={agentType}
              onValueChange={(v) => setAgentType(v as AgentType)}
              disabled={creating}
            >
              <Flex direction="column" gap="2">
                <AgentTypeOption
                  value="user"
                  selected={agentType === 'user'}
                  icon="person"
                  title={t('agentBuilder.userAgent')}
                  description={t('agentBuilder.userAgentDesc')}
                />
                <AgentTypeOption
                  value="service"
                  selected={agentType === 'service'}
                  icon="admin_panel_settings"
                  title={t('agentBuilder.serviceAgent')}
                  description={t('agentBuilder.serviceAgentDesc')}
                />
              </Flex>
            </RadioGroup.Root>
          </Flex>

          {error && (
            <Notice tone="danger" role="alert">
              {error}
            </Notice>
          )}
        </Flex>
      </AppDialog>

      <ServiceAccountConfirmDialog
        open={showServiceConfirm}
        agentName={agentName}
        creating={serviceCreating}
        error={serviceError}
        onClose={() => {
          setShowServiceConfirm(false);
          setServiceError(null);
        }}
        onConfirm={handleServiceAccountConfirm}
      />
    </>
  );
}
