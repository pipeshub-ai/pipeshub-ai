'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';

export interface SettingsSaveBarProps {
  /** Whether the bar is visible (form has unsaved changes) */
  visible: boolean;
  /** Called when the "Discard changes" button is clicked */
  onDiscard: () => void;
  /** Called when the "Save" button is clicked */
  onSave: () => void | Promise<void>;
  /** External loading state (e.g. from an API call in the parent) */
  isSaving?: boolean;
  /** Label for the save button — defaults to the translated "Save" */
  saveLabel?: string;
}

/**
 * The floating bar of a settings form with unsaved changes. Render it as a direct child of the page's
 * `position: relative; height: 100%; overflow-y: auto` wrapper and pass `visible={isDirty}`.
 */
export function SettingsSaveBar({
  visible,
  onDiscard,
  onSave,
  isSaving = false,
  saveLabel,
}: SettingsSaveBarProps) {
  const { t } = useTranslation();
  const [localSaving, setLocalSaving] = useState(false);

  const isActuallySaving = isSaving || localSaving;

  const handleSave = async () => {
    if (isActuallySaving) return;
    setLocalSaving(true);
    try {
      await onSave();
    } finally {
      setLocalSaving(false);
    }
  };

  return (
    <Flex
      align="center"
      gap="2"
      // Hidden is not enough: without inert, keyboard users could still tab to Save.
      inert={!visible}
      style={{
        position: 'fixed',
        bottom: 'var(--space-4)',
        left: '50%',
        translate: visible ? '-50% 0' : '-50% 16px',
        opacity: visible ? 1 : 0,
        pointerEvents: visible ? 'auto' : 'none',
        // Leaves faster than it arrives.
        transition: visible
          ? 'translate var(--motion-surface) var(--motion-ease-settle), opacity var(--motion-surface) var(--motion-ease)'
          : 'translate var(--motion-control) var(--motion-ease), opacity var(--motion-control) var(--motion-ease)',
        width: 'max-content',
        maxWidth: 'calc(100vw - var(--space-6))',
        background: 'var(--frost-bg-strong)',
        backdropFilter: 'var(--frost-filter)',
        border: '1px solid var(--border-default)',
        borderRadius: 'var(--radius-4)',
        padding: 'var(--space-2)',
        zIndex: 'var(--z-float)',
        boxShadow: 'var(--shadow-slab)',
        whiteSpace: 'nowrap',
      }}
    >
      <Box display={{ initial: 'none', sm: 'block' }} px="2">
        <Text size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('message.unsavedChanges')}
        </Text>
      </Box>
      <Button
        intent="secondary"
        onClick={onDiscard}
        disabled={isActuallySaving}
      >
        {t('common.discardChanges')}
      </Button>
      <Button
        onClick={handleSave}
        loading={isActuallySaving}
        loadingLabel={t('common.saving')}
      >
        {saveLabel ?? t('common.save')}
      </Button>
    </Flex>
  );
}
