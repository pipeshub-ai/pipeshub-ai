'use client';

import { useEffect, useState } from 'react';
import { Flex, RadioGroup, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import {
  getReindexMenuLabel,
  type ReindexMenuLabelKey,
} from '../../utils/reindex-label';
import { FOLDER_REINDEX_DEPTH, REINDEX_SELF_DEPTH } from '../../constants';

export type ReindexScopeChoice = 'self' | 'subtree';

const CHOICES: { value: ReindexScopeChoice; labelKey: string; defaultLabel: string }[] = [
  { value: 'self', labelKey: 'reindexScope.thisItemOnly', defaultLabel: 'This item only' },
  { value: 'subtree', labelKey: 'reindexScope.withChildren', defaultLabel: 'This item and all children' },
];

export interface ReindexScopeDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  itemName: string;
  primaryLabelKey: ReindexMenuLabelKey;
  onConfirm: (depth: number) => Promise<void>;
  isSubmitting?: boolean;
}

export function ReindexScopeDialog({
  open,
  onOpenChange,
  itemName,
  primaryLabelKey,
  onConfirm,
  isSubmitting = false,
}: ReindexScopeDialogProps) {
  const { t } = useTranslation();
  const [scope, setScope] = useState<ReindexScopeChoice>('subtree');

  useEffect(() => {
    if (!open) {
      setScope('subtree');
    }
  }, [open]);

  const primaryLabel = getReindexMenuLabel(
    { icon: 'refresh', labelKey: primaryLabelKey },
    t,
  );

  const handleConfirm = async () => {
    const depth = scope === 'self' ? REINDEX_SELF_DEPTH : FOLDER_REINDEX_DEPTH;
    await onConfirm(depth);
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      busy={isSubmitting}
      width="sm"
      title={primaryLabel}
      description={t('reindexScope.description', {
        name: itemName,
        defaultValue: 'Choose what to index for "{{name}}".',
      })}
      footer={
        <>
          <Button intent="secondary" disabled={isSubmitting} onClick={() => onOpenChange(false)}>
            {t('common.cancel', { defaultValue: 'Cancel' })}
          </Button>
          <Button loading={isSubmitting} onClick={() => void handleConfirm()}>
            {primaryLabel}
          </Button>
        </>
      }
    >
      <RadioGroup.Root
        aria-label={primaryLabel}
        value={scope}
        onValueChange={(v) => setScope(v as ReindexScopeChoice)}
      >
        {CHOICES.map(({ value, labelKey, defaultLabel }) => (
          <Text key={value} as="label" size="2" style={{ cursor: 'pointer' }}>
            <Flex align="center" gap="2" py="1">
              <RadioGroup.Item value={value} />
              {t(labelKey, { defaultValue: defaultLabel })}
            </Flex>
          </Text>
        ))}
      </RadioGroup.Root>
    </AppDialog>
  );
}
