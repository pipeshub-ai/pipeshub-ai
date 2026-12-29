'use client';

import React, { useMemo } from 'react';
import { Box, Button, Flex, RadioGroup, Select, Switch, Text, TextField } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { PickedModelExtraFields } from '@/config';
import type { AIModelProviderField, DiscoveredModel, PickedModel } from '../types';
import { NO_CREDENTIAL_AUTOFILL_PROPS } from '@/app/components/ui/secret-text-field';

export type PerModelFlag = 'isReasoning' | 'isMultimodal';

export interface PerModelFlagField {
  name: PerModelFlag;
  label: string;
  description?: string;
}

export interface PickedDefaults {
  isReasoning: boolean;
  isMultimodal: boolean;
  contextLength: number | null;
  configuration?: PickedModel['configuration'];
}

/** The select's own value for "no default set", saved as a blank: a select cannot offer a blank option. */
export const PLATFORM_DEFAULT_EFFORT = 'platform';

const EFFORT_LABEL_KEYS: Record<string, string> = {
  low: 'chat.reasoningEffort.low',
  medium: 'chat.reasoningEffort.medium',
  high: 'chat.reasoningEffort.high',
  max: 'chat.reasoningEffort.max',
};

/** The provider's default effort field in the user's language, the platform's own default as its first choice. */
export function localizedEffortField(field: AIModelProviderField, t: TFunction): AIModelProviderField {
  const platformDefault = t('chat.reasoningEffort.modelDefaultLabel', { level: t('chat.reasoningEffort.high') });
  return {
    ...field,
    displayName: t('agentBuilder.defaultReasoningEffortLabel'),
    description: t('agentBuilder.defaultReasoningEffortHint'),
    options: [
      { value: PLATFORM_DEFAULT_EFFORT, label: platformDefault },
      ...(field.options ?? []).map(({ value, label }) => ({
        value,
        label: EFFORT_LABEL_KEYS[value] ? t(EFFORT_LABEL_KEYS[value]) : label,
      })),
    ],
  };
}

/**
 * Prefilled context length stops here even when a model accepts more: bigger
 * windows cost more per call and rarely help retrieval. Typing a larger value still works.
 */
export const MAX_DEFAULT_CONTEXT_LENGTH = 300_000;

/** Provider metadata wins. A flag the provider did not report falls back to the form's value. */
export function pickedFromDiscovered(model: DiscoveredModel, defaults: PickedDefaults): PickedModel {
  return {
    id: model.id,
    modelFriendlyName: model.displayName !== model.id ? model.displayName : undefined,
    isMultimodal: model.isMultimodal ?? defaults.isMultimodal,
    isReasoning: model.isReasoning ?? defaults.isReasoning,
    contextLength: model.contextLength
      ? Math.min(model.contextLength, MAX_DEFAULT_CONTEXT_LENGTH)
      : defaults.contextLength,
    ...(defaults.configuration ? { configuration: defaults.configuration } : {}),
  };
}

export function customPicked(id: string, defaults: PickedDefaults): PickedModel {
  return {
    id,
    isMultimodal: defaults.isMultimodal,
    isReasoning: defaults.isReasoning,
    contextLength: defaults.contextLength,
    ...(defaults.configuration ? { configuration: defaults.configuration } : {}),
  };
}

interface PickedModelsListProps {
  picked: PickedModel[];
  models: DiscoveredModel[];
  onChange: (next: PickedModel[]) => void;
  /** Only the first model of a type may be made default here. */
  showDefault: boolean;
  defaultModelId: string | null;
  onDefaultChange: (modelId: string) => void;
  flagFields: PerModelFlagField[];
  contextLengthLabel?: string;
  /** From `localizedEffortField`, for rows with Reasoning on. */
  effortField?: AIModelProviderField;
  /** Names of the provider's form fields. */
  fieldNames?: readonly string[];
  disabled?: boolean;
}

/** Per-model settings, shown once more than one model is selected. */
export function PickedModelsList({
  picked,
  models,
  onChange,
  showDefault,
  defaultModelId,
  onDefaultChange,
  flagFields,
  contextLengthLabel,
  effortField,
  fieldNames = [],
  disabled = false,
}: PickedModelsListProps) {
  const { t } = useTranslation();
  const discoveredById = useMemo(() => new Map(models.map((model) => [model.id, model])), [models]);

  const updatePicked = (id: string, patch: Partial<PickedModel>) => {
    onChange(picked.map((item) => (item.id === id ? { ...item, ...patch } : item)));
  };

  return (
    <Flex direction="column" gap="2" data-testid="ai-picked-models">
      <Flex direction="column" gap="1">
        <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
          {t('workspace.aiModels.modelPickerSelected', { count: picked.length })}
        </Text>
        <Text size="1" style={{ color: 'var(--gray-11)' }}>
          {t('workspace.aiModels.modelPickerSelectedHint')}
        </Text>
      </Flex>
      <RadioGroup.Root
        value={defaultModelId ?? undefined}
        onValueChange={onDefaultChange}
        disabled={disabled}
      >
        <Flex direction="column" gap="2">
          {picked.map((item) => (
            <PickedModelRow
              key={item.id}
              item={item}
              discovered={discoveredById.get(item.id)}
              flagFields={flagFields}
              contextLengthLabel={contextLengthLabel}
              effortField={effortField}
              fieldNames={fieldNames}
              showDefault={showDefault}
              disabled={disabled}
              onChange={(patch) => updatePicked(item.id, patch)}
              onRemove={() => onChange(picked.filter((entry) => entry.id !== item.id))}
            />
          ))}
        </Flex>
      </RadioGroup.Root>
    </Flex>
  );
}

function PickedModelRow({
  item,
  discovered,
  flagFields,
  contextLengthLabel,
  effortField,
  fieldNames,
  showDefault,
  disabled,
  onChange,
  onRemove,
}: {
  item: PickedModel;
  discovered?: DiscoveredModel;
  flagFields: PerModelFlagField[];
  contextLengthLabel?: string;
  effortField?: AIModelProviderField;
  fieldNames: readonly string[];
  showDefault: boolean;
  disabled: boolean;
  onChange: (patch: Partial<PickedModel>) => void;
  onRemove: () => void;
}) {
  const { t } = useTranslation();
  const placeholder = discovered?.displayName || item.id;
  const setEffort = (effort: string) => {
    const configuration = { ...item.configuration };
    delete configuration.defaultReasoningEffort;
    if (effort !== PLATFORM_DEFAULT_EFFORT) configuration.defaultReasoningEffort = effort;
    onChange({ configuration });
  };
  return (
    <Box
      style={{
        border: '1px solid var(--gray-a5)',
        borderRadius: 'var(--radius-2)',
        padding: 10,
        backgroundColor: 'var(--color-surface)',
      }}
    >
      <Flex direction="column" gap="2">
        <Flex align="center" justify="between" gap="3">
          <Text size="2" weight="medium" truncate style={{ minWidth: 0 }}>
            {item.id}
          </Text>
          <Flex align="center" gap="3" style={{ flexShrink: 0 }}>
            {showDefault ? (
              <Text as="label" size="1">
                <Flex align="center" gap="1">
                  <RadioGroup.Item
                    value={item.id}
                    aria-label={t('workspace.aiModels.modelPickerDefaultFor', { model: item.id })}
                  />
                  {t('workspace.aiModels.modelPickerDefault')}
                </Flex>
              </Text>
            ) : null}
            <Button
              type="button"
              size="1"
              variant="ghost"
              color="gray"
              disabled={disabled}
              aria-label={t('workspace.aiModels.modelPickerRemoveFor', { model: item.id })}
              onClick={onRemove}
            >
              {t('workspace.aiModels.batchRemove')}
            </Button>
          </Flex>
        </Flex>
        <Flex gap="2" wrap="wrap">
          <TextField.Root
            {...NO_CREDENTIAL_AUTOFILL_PROPS}
            value={item.modelFriendlyName ?? ''}
            placeholder={placeholder}
            aria-label={t('workspace.aiModels.modelPickerFriendlyName', { model: item.id })}
            disabled={disabled}
            style={{ flex: '2 1 180px' }}
            onChange={(event) => onChange({ modelFriendlyName: event.target.value })}
          />
          {contextLengthLabel ? (
            <TextField.Root
              type="number"
              min={1}
              value={item.contextLength ?? ''}
              placeholder={contextLengthLabel}
              aria-label={t('workspace.aiModels.modelPickerFieldFor', {
                field: contextLengthLabel,
                model: item.id,
              })}
              disabled={disabled}
              style={{ flex: '1 1 120px' }}
              onChange={(event) => {
                const raw = event.target.value.trim();
                const parsed = Number(raw);
                onChange({
                  contextLength: raw === '' || !Number.isFinite(parsed) || parsed <= 0 ? null : Math.floor(parsed),
                });
              }}
            />
          ) : null}
        </Flex>
        <PickedModelExtraFields
          item={item}
          discovered={discovered}
          fieldNames={fieldNames}
          disabled={disabled}
          onChange={onChange}
        />
        {flagFields.length > 0 ? (
          <Flex gap="4" wrap="wrap">
            {flagFields.map((field) => (
              <Text as="label" size="2" key={field.name} title={field.description}>
                <Flex align="center" gap="2">
                  <Switch
                    size="1"
                    checked={item[field.name]}
                    disabled={disabled}
                    aria-label={t('workspace.aiModels.modelPickerFieldFor', {
                      field: field.label,
                      model: item.id,
                    })}
                    onCheckedChange={(checked) => onChange({ [field.name]: checked } as Partial<PickedModel>)}
                  />
                  {field.label}
                </Flex>
              </Text>
            ))}
          </Flex>
        ) : null}
        {effortField && item.isReasoning ? (
          <Flex align="center" gap="2" wrap="wrap" title={effortField.description}>
            <Text size="2">{effortField.displayName}</Text>
            <Select.Root
              size="1"
              value={String(item.configuration?.defaultReasoningEffort || PLATFORM_DEFAULT_EFFORT)}
              onValueChange={setEffort}
              disabled={disabled}
            >
              <Select.Trigger
                aria-label={t('workspace.aiModels.modelPickerFieldFor', {
                  field: effortField.displayName,
                  model: item.id,
                })}
              />
              <Select.Content>
                {effortField.options?.map((option) => (
                  <Select.Item key={option.value} value={option.value}>
                    {option.label}
                  </Select.Item>
                ))}
              </Select.Content>
            </Select.Root>
          </Flex>
        ) : null}
      </Flex>
    </Box>
  );
}
