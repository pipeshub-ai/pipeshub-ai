'use client';

import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, RadioGroup, Text } from '@radix-ui/themes';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { ConnectorsApi } from '../../api';
import { useConnectorsStore } from '../../store';
import { serverReason } from '../../utils/failure-messages';
import type { ConnectorInstance, RecordsWhenOff } from '../../types';

const CHOICES: RecordsWhenOff[] = ['keep', 'hide'];

function patchStore(connectorId: string, recordsWhenOff: RecordsWhenOff) {
  const patch = <T extends { _key?: string } | null>(i: T): T =>
    i && i._key === connectorId ? { ...i, recordsWhenOff } : i;
  useConnectorsStore.setState((s) => ({
    instances: s.instances.map(patch),
    activeConnectors: s.activeConnectors.map(patch),
    selectedInstance: patch(s.selectedInstance),
  }));
}

/**
 * What the connector's records do while it is off. The backend's gate decides it (`recordsWhenOff`): a connector made
 * before the setting has none and reads as `keep`. Who may turn the connector off may change it: an admin for a team
 * connector, its creator (the only one who sees it) for a personal one.
 */
export function RecordsWhenOffSection({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const uid = useId();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const canEdit = instance.scope === 'personal' || isAdmin;
  const stored: RecordsWhenOff = instance.recordsWhenOff === 'hide' ? 'hide' : 'keep';
  const [value, setValue] = useState<RecordsWhenOff>(stored);
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  // A change from elsewhere (another tab's save, a refresh) shows here; not while a save of ours is in flight.
  useEffect(() => {
    if (!saving) setValue(stored);
  }, [stored, saving]);
  const k = (key: string, o?: Record<string, unknown>) => t(`workspace.connectors.settingsTab.recordsWhenOff.${key}`, o);

  const choose = async (next: RecordsWhenOff) => {
    if (!instance._key || next === value) return;
    const previous = value;
    setValue(next);
    setSaving(true);
    setFailure(null);
    try {
      await ConnectorsApi.updateRecordsWhenOff(instance._key, next);
      patchStore(instance._key, next);
    } catch (e) {
      setValue(previous);
      setFailure(serverReason(e) || k('saveError'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Flex direction="column" gap="3">
      <Text size="2" id={`${uid}-help`} style={{ color: 'var(--gray-11)' }}>
        {k('intro')}
      </Text>
      <RadioGroup.Root
        value={value}
        onValueChange={(v) => void choose(v as RecordsWhenOff)}
        disabled={!canEdit || saving}
        aria-label={k('label')}
        aria-describedby={`${uid}-help`}
        aria-busy={saving}
      >
        <Flex direction="column" gap="3">
          {CHOICES.map((choice) => (
            <Text as="label" size="2" key={choice}>
              <Flex gap="2" align="start">
                <RadioGroup.Item value={choice} aria-describedby={`${uid}-${choice}`} />
                <Flex direction="column" gap="1">
                  <Text weight="medium" style={{ color: 'var(--gray-12)' }}>{k(`${choice}.label`)}</Text>
                  <Text id={`${uid}-${choice}`} style={{ color: 'var(--gray-11)' }}>
                    {k(`${choice}.description`, { source: instance.type })}
                  </Text>
                </Flex>
              </Flex>
            </Text>
          ))}
        </Flex>
      </RadioGroup.Root>
      {!canEdit && (
        <Text size="1" style={{ color: 'var(--gray-11)' }}>{k('adminOnly')}</Text>
      )}
      {failure && (
        <Text size="2" color="red" role="alert">{failure}</Text>
      )}
    </Flex>
  );
}
