'use client';

import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Select, Text } from '@radix-ui/themes';
import { ShareSidebar } from '@/app/components/share';
import { toastApiFailure } from '@/lib/api';
import { createSkillShareAdapter, skillSharesRead, type SkillSharesRead } from '../share-adapter';
import type { SkillMetadata, SkillShareEntry } from '../types';

type OrgAccess = 'off' | SkillShareEntry['role'];

/** Whether everyone in the org may use the skill, and as what. */
function OrgShareRow({ read, onChanged }: { read: SkillSharesRead; onChanged: () => void }) {
  const { t } = useTranslation();
  const [access, setAccess] = useState<OrgAccess | null>(null);
  // One change at a time: a failed change puts back what is saved, never another change's pending choice.
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let live = true;
    read
      .load()
      .then(({ shares }) => live && setAccess(shares.find((s) => s.target === 'org')?.role ?? 'off'))
      .catch(() => live && setAccess(null));
    return () => {
      live = false;
    };
  }, [read]);

  const change = async (next: OrgAccess) => {
    const before = access;
    setAccess(next);
    setSaving(true);
    try {
      await read.change((shares) => [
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
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('workspace.skills.sharing.orgDescription')}</Text>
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
  // Bumped after every change, refused as made to a list changed since (409) or saved: the panel reads it all again,
  // so what it shows and the save its next change is bound to match (`reads` is a dependency for that alone).
  const [reads, setReads] = useState(0);
  const read = useMemo(
    () => (skill ? skillSharesRead(skill.name, () => setReads((n) => n + 1)) : null),
    [skill, reads],
  );
  const adapter = useMemo(() => (skill && read ? createSkillShareAdapter(skill, read) : null), [skill, read]);
  if (!skill || !read || !adapter) return null;
  return (
    <ShareSidebar
      key={reads}
      open
      onOpenChange={(open) => !open && onClose()}
      adapter={adapter}
      onShareSuccess={onChanged}
      headerContent={<OrgShareRow read={read} onChanged={onChanged} />}
    />
  );
}
