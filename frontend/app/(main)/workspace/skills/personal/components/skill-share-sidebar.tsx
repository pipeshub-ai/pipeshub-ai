'use client';

import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Select, Text } from '@radix-ui/themes';
import { ShareSidebar } from '@/app/components/share';
import { toastApiFailure } from '@/lib/api';
import { SkillsApi } from '../api';
import { changeSkillShares, createSkillShareAdapter } from '../share-adapter';
import type { SkillMetadata, SkillShareEntry } from '../types';

type OrgAccess = 'off' | SkillShareEntry['role'];

/** Whether everyone in the org may use the skill, and as what. */
function OrgShareRow({ name, onChanged }: { name: string; onChanged: () => void }) {
  const { t } = useTranslation();
  const [access, setAccess] = useState<OrgAccess | null>(null);
  // One change at a time: a failed change puts back what is saved, never another change's pending choice.
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let live = true;
    SkillsApi.getSkill(name)
      .then(({ shares = [] }) => live && setAccess(shares.find((s) => s.target === 'org')?.role ?? 'off'))
      .catch(() => live && setAccess(null));
    return () => {
      live = false;
    };
  }, [name]);

  const change = async (next: OrgAccess) => {
    const before = access;
    setAccess(next);
    setSaving(true);
    try {
      await changeSkillShares(name, (shares) => [
        ...shares.filter((s) => s.target !== 'org'),
        ...(next === 'off' ? [] : [{ target: 'org' as const, id: null, role: next }]),
      ]);
      onChanged();
    } catch (error) {
      setAccess(before);
      toastApiFailure(error, t('workspace.skills.sharing.orgError'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Flex align="center" justify="between" gap="3" style={{ padding: 'var(--space-2) 0' }}>
      <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
        <Text size="2" weight="medium">{t('workspace.skills.sharing.org')}</Text>
        <Text size="1" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.sharing.orgDescription')}</Text>
      </Flex>
      <Select.Root
        size="1"
        value={access ?? undefined}
        disabled={access === null || saving}
        onValueChange={(value) => void change(value as OrgAccess)}
      >
        <Select.Trigger aria-label={t('workspace.skills.sharing.org')} data-testid="skill-org-share" />
        <Select.Content>
          <Select.Item value="off">{t('workspace.skills.sharing.orgOff')}</Select.Item>
          <Select.Item value="viewer">{t('workspace.skills.sharing.viewer')}</Select.Item>
          <Select.Item value="editor">{t('workspace.skills.sharing.editor')}</Select.Item>
        </Select.Content>
      </Select.Root>
    </Flex>
  );
}

/** The owner's sharing panel for one skill; closed while `skill` is null. */
export function SkillShareSidebar({
  skill,
  onClose,
  onChanged,
}: {
  skill: SkillMetadata | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const adapter = useMemo(() => (skill ? createSkillShareAdapter(skill) : null), [skill]);
  if (!skill || !adapter) return null;
  return (
    <ShareSidebar
      open
      onOpenChange={(open) => !open && onClose()}
      adapter={adapter}
      onShareSuccess={onChanged}
      headerContent={<OrgShareRow name={skill.name} onChanged={onChanged} />}
    />
  );
}
