/** A field whose blank means its default is neither labelled optional nor marked required, and never blocks a save. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

import { SchemaFormField } from '../schema-form-field';
import { validateSyncCustomField } from '../../utils/sync-custom-fields-validation';
import { installDomShims, renderInTheme } from '../../__tests__/fixtures';
import type { SyncCustomField } from '../../types';

const field: SyncCustomField = {
  name: 'accessMode',
  displayName: 'Who can see synced pages',
  fieldType: 'SELECT',
  required: false,
  hideOptional: true,
  defaultValue: 'workspace',
  options: ['workspace', 'per_user'],
};

beforeEach(() => installDomShims());
afterEach(() => cleanup());

describe('SchemaFormField: hideOptional', () => {
  it('shows neither "(optional)" nor a required marker', () => {
    renderInTheme(<SchemaFormField field={field} value="workspace" onChange={() => {}} />);

    expect(screen.getByText('Who can see synced pages')).toBeTruthy();
    expect(screen.queryByText(/optional/i)).toBeNull();
    expect(screen.queryByText('*')).toBeNull();
    expect(screen.getByRole('combobox').getAttribute('aria-required')).not.toBe('true');
  });

  it('still labels an ordinary non-required field optional', () => {
    renderInTheme(<SchemaFormField field={{ ...field, hideOptional: false }} value="workspace" onChange={() => {}} />);

    expect(screen.getByText(/optional/i)).toBeTruthy();
  });

  it('lets a configuration with a blank saved value be saved', () => {
    expect(validateSyncCustomField(field, '')).toBeNull();
  });
});
