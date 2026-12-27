'use client';

import { Flex, Select, Text } from '@radix-ui/themes';
import { FormFieldSelectTrigger } from './form-field';

// ========================================
// Types
// ========================================

export interface SelectOption {
  value: string;
  label: string;
  description?: string;
}

interface SelectDropdownProps {
  /** Currently selected value */
  value: string | null;
  /** Callback when value changes */
  onChange: (value: string) => void;
  /** Available options */
  options: SelectOption[];
  /** Placeholder when no value selected */
  placeholder?: string;
  /** Whether the dropdown is disabled */
  disabled?: boolean;
}

// ========================================
// Component
// ========================================

export function SelectDropdown({
  value,
  onChange,
  options,
  placeholder = 'Select an option',
  disabled = false,
}: SelectDropdownProps) {
  const selected = options.find((o) => o.value === value);

  return (
    <Select.Root value={selected?.value ?? ''} onValueChange={onChange} disabled={disabled}>
      <FormFieldSelectTrigger placeholder={placeholder} style={{ width: '100%' }}>
        {/* Only the name: the list shows the description too. */}
        {selected?.label}
      </FormFieldSelectTrigger>
      <Select.Content position="popper">
        {options.map((option) => (
          <Select.Item
            key={option.value}
            value={option.value}
            textValue={option.label}
            style={option.description ? { height: 'auto', paddingBlock: 'var(--space-2)' } : undefined}
          >
            <Flex direction="column">
              <Text size="2">{option.label}</Text>
              {option.description && (
                <Text size="1" className="select-option-description">
                  {option.description}
                </Text>
              )}
            </Flex>
          </Select.Item>
        ))}
      </Select.Content>
    </Select.Root>
  );
}

export type { SelectDropdownProps };
