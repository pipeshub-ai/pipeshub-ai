'use client';

import React from 'react';
import type { TFunction } from 'i18next';
import { Flex, Select, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { AIModelProviderField } from '../types';

export const LEVEL_FIELD = 'defaultReasoningEffort';
export const CUSTOM_EFFORT_FIELD = 'customReasoningEffort';
export const EFFORT_FIELDS = [LEVEL_FIELD, CUSTOM_EFFORT_FIELD] as const;

/** The select's own values, never saved: a select cannot offer a blank option. */
const PLATFORM_DEFAULT = 'platform';
const CUSTOM = 'custom';

const LEVEL_LABEL_KEYS: Record<string, string> = {
  low: 'chat.reasoningEffort.low',
  medium: 'chat.reasoningEffort.medium',
  high: 'chat.reasoningEffort.high',
  max: 'chat.reasoningEffort.max',
};

/** A model has a level or a typed effort. `customReasoningEffort: null` is not typed; an empty text is still to be typed. */
export interface EffortValue {
  defaultReasoningEffort: string;
  customReasoningEffort: string | null;
}

export function effortValueFrom(values: Record<string, unknown> | undefined): EffortValue {
  const level = String(values?.[LEVEL_FIELD] ?? '').trim();
  const custom = values?.[CUSTOM_EFFORT_FIELD];
  return {
    defaultReasoningEffort: level,
    customReasoningEffort: !level && typeof custom === 'string' ? custom : null,
  };
}

/** A stored model's effort: a blank typed effort there means none is set. */
export function storedEffort(configuration: Record<string, unknown> | undefined): EffortValue {
  const value = effortValueFrom(configuration);
  return value.customReasoningEffort?.trim() ? value : { ...value, customReasoningEffort: null };
}

/**
 * Both keys, so that a save always replaces what was stored under the other. An unfinished typed effort, left behind
 * by turning Reasoning off, is dropped: the API refuses it.
 */
export function effortToSave(value: EffortValue): Record<string, string> {
  return {
    [LEVEL_FIELD]: value.defaultReasoningEffort,
    [CUSTOM_EFFORT_FIELD]: effortIsValid(value) ? (value.customReasoningEffort?.trim() ?? '') : '',
  };
}

/** The API holds the same rule. */
export function effortIsValid({ customReasoningEffort: custom }: EffortValue): boolean {
  if (custom === null) return true;
  const effort = custom.trim();
  return /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/.test(effort) && effort.toLowerCase() !== 'none';
}

function effortOptions(field: AIModelProviderField, custom: boolean, t: TFunction) {
  return [
    { value: PLATFORM_DEFAULT, label: t('workspace.aiModels.defaultEffortPlatform') },
    ...(field.options ?? []).map(({ value, label }) => ({
      value,
      label: LEVEL_LABEL_KEYS[value] ? t(LEVEL_LABEL_KEYS[value]) : label,
    })),
    ...(custom ? [{ value: CUSTOM, label: t('workspace.aiModels.customEffortOption') }] : []),
  ];
}

/** A model's own reasoning effort: a level, or one typed for a server that has others. */
export function EffortField({
  field,
  allowCustom,
  value,
  onChange,
  model,
  disabled,
  size = '2',
}: {
  field: AIModelProviderField;
  allowCustom: boolean;
  value: EffortValue;
  onChange: (value: EffortValue) => void;
  /** Names the model when several are shown. */
  model?: string;
  disabled: boolean;
  size?: '1' | '2';
}) {
  const { t } = useTranslation();
  const hintId = React.useId();
  const label = t('agentBuilder.defaultReasoningEffortLabel');
  const customLabel = t('workspace.aiModels.customEffortLabel');
  const nameFor = (name: string) =>
    model ? t('workspace.aiModels.modelPickerFieldFor', { field: name, model }) : name;
  const { customReasoningEffort: custom } = value;
  const invalid = Boolean(custom?.trim()) && !effortIsValid(value);
  const select = (chosen: string) =>
    onChange({
      defaultReasoningEffort: chosen === PLATFORM_DEFAULT || chosen === CUSTOM ? '' : chosen,
      customReasoningEffort: chosen === CUSTOM ? (custom ?? '') : null,
    });

  return (
    <Flex direction="column" gap="2">
      <Flex direction={size === '1' ? 'row' : 'column'} align={size === '1' ? 'center' : 'stretch'} gap="2" wrap="wrap">
        <Text size="2" weight={size === '1' ? 'regular' : 'medium'}>
          {label}
        </Text>
        <Select.Root
          size={size}
          value={custom !== null ? CUSTOM : value.defaultReasoningEffort || PLATFORM_DEFAULT}
          onValueChange={select}
          disabled={disabled}
        >
          <Select.Trigger aria-label={nameFor(label)} />
          <Select.Content>
            {effortOptions(field, allowCustom, t).map((option) => (
              <Select.Item key={option.value} value={option.value}>
                {option.label}
              </Select.Item>
            ))}
          </Select.Content>
        </Select.Root>
        {custom !== null ? (
          <TextField.Root
            size={size}
            value={custom}
            onChange={(event) => onChange({ defaultReasoningEffort: '', customReasoningEffort: event.target.value })}
            placeholder={t('workspace.aiModels.customEffortPlaceholder')}
            aria-label={nameFor(customLabel)}
            aria-describedby={hintId}
            aria-invalid={invalid}
            color={invalid ? 'red' : undefined}
            disabled={disabled}
            autoComplete="off"
            spellCheck={false}
          />
        ) : null}
      </Flex>
      {custom !== null || size === '2' ? (
        <Text id={hintId} size="1" color={invalid ? 'red' : 'gray'}>
          {custom === null
            ? t('workspace.aiModels.defaultEffortHint')
            : t(invalid ? 'workspace.aiModels.customEffortInvalid' : 'workspace.aiModels.customEffortHint')}
        </Text>
      ) : null}
    </Flex>
  );
}
