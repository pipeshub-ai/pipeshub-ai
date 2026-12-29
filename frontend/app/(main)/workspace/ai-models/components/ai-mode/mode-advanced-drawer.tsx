'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { Flex, Select, Text, TextField } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import type { AiModeOverrides } from '../../ai-mode-types';
import { isValidOverrideValue, overridesForMode, shownOverrideSpecs, type AiModeOverrideSpec } from '../../ai-mode-contract';
import { aiModeLivenessTerm, aiModeName, aiModeSettingLabel, aiModeValueTerm } from '../../ai-mode-i18n';
import { AiModeRawId } from './ai-mode-term';

const DEFAULT_CHOICE = '__default';

export interface ModeAdvancedDrawerProps {
  open: boolean;
  mode: string;
  specs: readonly AiModeOverrideSpec[];
  storedOverrides: AiModeOverrides;
  /** True while the stored settings already differ from the mode's own: the card shows Custom. */
  custom: boolean;
  onClose: () => void;
  /** Opens the diff for `mode` with these overrides. */
  onReview: (overrides: AiModeOverrides) => void;
}

function sameOverrides(a: AiModeOverrides, b: AiModeOverrides): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const key of keys) if (a[key] !== b[key]) return false;
  return true;
}

export function ModeAdvancedDrawer({ open, mode, specs, storedOverrides, custom, onClose, onReview }: ModeAdvancedDrawerProps) {
  const { t } = useTranslation();
  const applicable = useMemo(() => shownOverrideSpecs(specs, mode), [specs, mode]);
  const initial = useMemo(() => overridesForMode(specs, mode, storedOverrides), [specs, mode, storedOverrides]);
  const [draft, setDraft] = useState<AiModeOverrides>(initial);
  const [intText, setIntText] = useState<Record<string, string>>({});

  useEffect(() => {
    if (!open) return;
    setDraft(initial);
    setIntText({});
  }, [open, initial]);

  const set = (key: string, value: unknown) =>
    setDraft((current) => {
      const next = { ...current };
      if (value === undefined) delete next[key];
      else next[key] = value;
      return next;
    });

  const invalidKeys = applicable
    .filter((spec) => spec.type === 'int' && intText[spec.key] !== undefined && intText[spec.key].trim() !== '')
    .filter((spec) => !isValidOverrideValue(spec, Number(intText[spec.key])))
    .map((spec) => spec.key);
  const changed = !sameOverrides(draft, initial);
  const showCustom = custom || Object.keys(draft).length > 0;

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={t('workspace.aiModels.aiMode.drawer.title')}
      primaryLabel={t('workspace.aiModels.aiMode.drawer.review')}
      secondaryLabel={t('workspace.aiModels.aiMode.dialog.cancel')}
      primaryDisabled={!changed || invalidKeys.length > 0}
      onPrimaryClick={() => onReview(draft)}
      onSecondaryClick={onClose}
    >
      <Flex direction="column" gap="4">
        <Flex align="center" gap="2" wrap="wrap">
          <Text size="2">{t('workspace.aiModels.aiMode.drawer.intro', { mode: aiModeName(t, mode) })}</Text>
          {showCustom ? <Badge tone="warning">{t('workspace.aiModels.aiMode.custom')}</Badge> : null}
        </Flex>
        <Text size="1" color="gray">{t('workspace.aiModels.aiMode.propagation')}</Text>

        {applicable.length === 0 ? (
          <Text size="2" color="gray">{t('workspace.aiModels.aiMode.drawer.empty')}</Text>
        ) : null}

        {applicable.map((spec) => {
          const labelTerm = aiModeSettingLabel(t, spec.key);
          const label = labelTerm.text;
          const liveness = aiModeLivenessTerm(t, spec.liveness, spec.rawLiveness);
          const value = draft[spec.key];
          const isSet = spec.key in draft;
          return (
            <Flex key={spec.key} direction="column" gap="1" data-testid={`ai-mode-override-${spec.key}`}>
              <Flex align="center" justify="between" gap="2" wrap="wrap">
                <Flex align="center" gap="2">
                  <Text size="2" weight="medium">{label}</Text>
                  <AiModeRawId term={labelTerm} />
                  <Badge>{liveness.text}</Badge>
                  <AiModeRawId term={liveness} />
                </Flex>
                {isSet ? (
                  <Button
                    intent="quiet"
                    size="sm"
                    type="button"
                    onClick={() => {
                      set(spec.key, undefined);
                      setIntText((current) => ({ ...current, [spec.key]: '' }));
                    }}
                  >
                    {t('workspace.aiModels.aiMode.drawer.reset')}
                  </Button>
                ) : null}
              </Flex>

              {spec.type === 'bool' || spec.type === 'enum' ? (
                <Select.Root
                  value={isSet ? String(value) : DEFAULT_CHOICE}
                  onValueChange={(choice) => {
                    if (choice === DEFAULT_CHOICE) set(spec.key, undefined);
                    else set(spec.key, spec.type === 'bool' ? choice === 'true' : choice);
                  }}
                >
                  <Select.Trigger aria-label={label} />
                  <Select.Content>
                    <Select.Item value={DEFAULT_CHOICE}>{t('workspace.aiModels.aiMode.drawer.default')}</Select.Item>
                    {spec.type === 'bool' ? (
                      <>
                        <Select.Item value="true">{aiModeValueTerm(t, spec.key, true).text}</Select.Item>
                        <Select.Item value="false">{aiModeValueTerm(t, spec.key, false).text}</Select.Item>
                      </>
                    ) : (
                      spec.values.map((choice) => {
                        const term = aiModeValueTerm(t, spec.key, choice);
                        return (
                          <Select.Item key={choice} value={choice}>
                            {term.rawId ? `${term.text} (${term.rawId})` : term.text}
                          </Select.Item>
                        );
                      })
                    )}
                  </Select.Content>
                </Select.Root>
              ) : null}

              {spec.type === 'int' ? (
                <>
                  <TextField.Root
                    aria-label={label}
                    inputMode="numeric"
                    placeholder={t('workspace.aiModels.aiMode.drawer.default')}
                    value={intText[spec.key] ?? (isSet ? String(value) : '')}
                    onChange={(event) => {
                      const text = event.target.value;
                      setIntText((current) => ({ ...current, [spec.key]: text }));
                      const parsed = Number(text);
                      if (text.trim() === '') set(spec.key, undefined);
                      else if (isValidOverrideValue(spec, parsed)) set(spec.key, parsed);
                    }}
                  />
                  {spec.min !== null || spec.max !== null ? (
                    <Text size="1" color={invalidKeys.includes(spec.key) ? 'red' : 'gray'}>
                      {t('workspace.aiModels.aiMode.drawer.range', { min: spec.min ?? '', max: spec.max ?? '' })}
                    </Text>
                  ) : null}
                </>
              ) : null}

              {spec.type === 'unavailable' ? (
                <Text size="1" color="gray">
                  {isSet ? aiModeValueTerm(t, spec.key, value).text : t('workspace.aiModels.aiMode.drawer.default')}
                </Text>
              ) : null}
            </Flex>
          );
        })}
      </Flex>
    </WorkspaceRightPanel>
  );
}
