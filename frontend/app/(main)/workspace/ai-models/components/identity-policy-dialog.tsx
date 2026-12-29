'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { Flex, Select } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Fold } from '@/app/components/ui/fold';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';
import { FormField, FormFieldSelectTrigger, FormFieldTextArea, FormFieldTextField } from '../../components/form-field';
import { SwitchRow } from '../../components/settings-row';
import { useTranslation } from 'react-i18next';
import { toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { AIModelsApi } from '../api';
import type { IdentityPolicy } from '../types';

const MAX_GROUPS = 500;

interface IdentityPolicyDialogProps {
  open: boolean;
  onClose: () => void;
}

export function IdentityPolicyDialog({ open, onClose }: IdentityPolicyDialogProps) {
  const { t } = useTranslation();
  const [policy, setPolicy] = useState<IdentityPolicy | null>(null);
  const [allowList, setAllowList] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [damaged, setDamaged] = useState(false);

  const load = useCallback(async () => {
    // A policy from an earlier opening must not be savable while this load is pending.
    setPolicy(null);
    setDamaged(false);
    setError(null);
    try {
      const loaded = await AIModelsApi.getIdentityPolicy();
      setPolicy(loaded.policy);
      setDamaged(loaded.damaged);
      setAllowList(loaded.policy.groups.allowList.join('\n'));
    } catch (err: unknown) {
      setPolicy(null);
      setError(loadFailureText(t('workspace.aiModels.identityPolicy.loadFailed'), err));
    }
  }, [t]);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const update = (patch: Partial<IdentityPolicy>) =>
    setPolicy((current) => (current ? { ...current, ...patch } : current));

  const save = async () => {
    if (!policy) return;
    setSaving(true);
    setError(null);
    try {
      const ids = allowList
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean);
      await AIModelsApi.putIdentityPolicy({
        ...policy,
        groups: {
          ...policy.groups,
          allowList: ids,
          maxForwarded: Math.min(Math.max(Math.trunc(policy.groups.maxForwarded) || 1, 1), MAX_GROUPS),
        },
      });
      toast.success(t('workspace.aiModels.identityPolicy.saved'));
      onClose();
    } catch (err: unknown) {
      setError(getUserFacingErrorMessage(err, t('workspace.aiModels.identityPolicy.saveFailed')));
    } finally {
      setSaving(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={t('workspace.aiModels.identityPolicy.title')}
      description={t('workspace.aiModels.identityPolicy.hint')}
      width="lg"
      footer={
        <>
          <Button intent="secondary" type="button" onClick={onClose}>
            {t('workspace.aiModels.cancel')}
          </Button>
          <Button
            type="button"
            disabled={!policy || !policy.serviceIdentityPrefix.trim()}
            loading={saving}
            onClick={() => void save()}
          >
            {t('workspace.aiModels.identity.save')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="4">
        {!policy && !error && <ListSkeleton variant="two-line" count={4} />}

        {policy && (
          <Flex direction="column" gap="4" className="enter-fade">
            <FormField label={t('workspace.aiModels.identityPolicy.subjectSource')}>
              <Select.Root
                value={policy.subjectSource}
                onValueChange={(value) => update({ subjectSource: value as IdentityPolicy['subjectSource'] })}
              >
                <FormFieldSelectTrigger />
                <Select.Content>
                  <Select.Item value="userId">{t('workspace.aiModels.identityPolicy.subjectUserId')}</Select.Item>
                  <Select.Item value="email">{t('workspace.aiModels.identityPolicy.subjectEmail')}</Select.Item>
                  <Select.Item value="idpObjectId">{t('workspace.aiModels.identityPolicy.subjectIdp')}</Select.Item>
                </Select.Content>
              </Select.Root>
            </FormField>

            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.includeEmail')}
              checked={policy.includeEmail}
              onChange={(includeEmail) => update({ includeEmail })}
            />
            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.includeDisplayName')}
              checked={policy.includeDisplayName}
              onChange={(includeDisplayName) => update({ includeDisplayName })}
            />
            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.pseudonymize')}
              description={t('workspace.aiModels.identityPolicy.pseudonymizeHint')}
              checked={policy.pseudonymize}
              onChange={(pseudonymize) => update({ pseudonymize })}
            />
            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.groups')}
              description={t('workspace.aiModels.identityPolicy.groupsHint')}
              checked={policy.groups.enabled}
              onChange={(enabled) => update({ groups: { ...policy.groups, enabled } })}
            />

            <Fold open={policy.groups.enabled}>
              <Flex direction="column" gap="4">
                <FormField
                  label={t('workspace.aiModels.identityPolicy.allowList')}
                  description={t('workspace.aiModels.identityPolicy.allowListHint')}
                >
                  <FormFieldTextArea rows={3} value={allowList} onChange={(event) => setAllowList(event.target.value)} />
                </FormField>
                <FormField label={t('workspace.aiModels.identityPolicy.maxGroups')}>
                  <FormFieldTextField
                    type="number"
                    min={1}
                    max={MAX_GROUPS}
                    value={String(policy.groups.maxForwarded)}
                    onChange={(event) =>
                      update({ groups: { ...policy.groups, maxForwarded: Number(event.target.value) } })
                    }
                  />
                </FormField>
              </Flex>
            </Fold>

            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.blockMissing')}
              description={t('workspace.aiModels.identityPolicy.blockMissingHint')}
              checked={policy.onMissingIdentity === 'block'}
              onChange={(block) => update({ onMissingIdentity: block ? 'block' : 'service' })}
            />
            <SwitchRow
              label={t('workspace.aiModels.identityPolicy.embeddingAsService')}
              description={t('workspace.aiModels.identityPolicy.embeddingAsServiceHint')}
              checked={policy.queryEmbeddingIdentity === 'service'}
              onChange={(service) => update({ queryEmbeddingIdentity: service ? 'service' : 'user' })}
            />

            <FormField label={t('workspace.aiModels.identityPolicy.servicePrefix')}>
              <FormFieldTextField
                value={policy.serviceIdentityPrefix}
                maxLength={64}
                onChange={(event) => update({ serviceIdentityPrefix: event.target.value })}
              />
            </FormField>
          </Flex>
        )}

        {damaged && <Notice tone="warning">{t('workspace.aiModels.identityPolicy.damaged')}</Notice>}

        {error && (
          <Notice
            tone="danger"
            role="alert"
            action={
              !policy && (
                <Button intent="secondary" size="sm" type="button" onClick={() => void load()}>
                  {t('action.tryAgain')}
                </Button>
              )
            }
          >
            {error}
          </Notice>
        )}
      </Flex>
    </AppDialog>
  );
}
