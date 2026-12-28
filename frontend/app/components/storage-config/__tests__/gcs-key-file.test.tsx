import '@/lib/__tests__/test-i18n';
import React, { useEffect, useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { StorageConfigFields } from '../storage-config-fields';
import { isStorageFormValid, storageConfigBody } from '../storage-form';
import type { SavedStorage, StorageFormData } from '../types';

const saved = { providerType: 'gcs', gcsBucketName: 'files', gcsAuth: 'serviceAccountKey', hasGcsKey: true } as SavedStorage;

let form: StorageFormData;
function Harness() {
  const [state, setState] = useState<StorageFormData>({ providerType: 'gcs', gcsBucketName: 'files' });
  useEffect(() => {
    form = state;
  });
  return (
    <Theme>
      <StorageConfigFields
        form={state}
        saved={saved}
        providers={['gcs']}
        onChange={(field, value) => setState((prev) => ({ ...prev, [field]: value }))}
      />
    </Theme>
  );
}

/** A file whose content arrives when the test says so. */
function slowFile() {
  let resolve!: (text: string) => void;
  let reject!: (error: Error) => void;
  const read = new Promise<string>((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  const file = new File([], 'key.json');
  Object.defineProperty(file, 'text', { value: () => read });
  return { file, resolve, reject };
}

const choose = (file: File) =>
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files: [file] } });

afterEach(cleanup);

describe('choosing a replacement Google Cloud key', () => {
  it('cannot be saved until the file has been read, so the stored key is never kept instead', async () => {
    render(<Harness />);
    expect(isStorageFormValid(form, saved)).toBe(true);
    const { file, resolve } = slowFile();

    choose(file);
    expect(isStorageFormValid(form, saved)).toBe(false);

    await act(async () => resolve('{"new":true}'));
    expect(isStorageFormValid(form, saved)).toBe(true);
    expect(storageConfigBody(form, saved).gcsServiceAccountKey).toBe('{"new":true}');
  });

  it('ignores a read that finishes after another file was chosen', async () => {
    render(<Harness />);
    const first = slowFile();
    const second = slowFile();

    choose(first.file);
    choose(second.file);
    await act(async () => second.resolve('second'));
    await act(async () => first.resolve('first'));

    expect(form.gcsServiceAccountKey).toBe('second');
  });

  it('empties the input once it has the file, so choosing the same file again is noticed', async () => {
    render(<Harness />);
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    const emptied = vi.fn();
    Object.defineProperty(input, 'value', { configurable: true, get: () => '', set: emptied });
    const { file, resolve } = slowFile();

    choose(file);
    expect(emptied).toHaveBeenCalledWith('');

    await act(async () => resolve('{"new":true}'));
    expect(form.gcsServiceAccountKey).toBe('{"new":true}');
  });

  it('says so and stays unsaved when the file cannot be read', async () => {
    render(<Harness />);
    const { file, reject } = slowFile();

    choose(file);
    await act(async () => reject(new Error('NotReadableError')));

    expect(isStorageFormValid(form, saved)).toBe(false);
    expect(screen.getByRole('alert').textContent).toContain('could not be read');
  });
});

describe('a replacement key file with nothing in it', () => {
  for (const [name, content] of [['empty', ''], ['only white space', ' \n\t ']]) {
    it(`is refused when it is ${name}, rather than keeping the stored key`, async () => {
      render(<Harness />);
      const { file, resolve } = slowFile();

      choose(file);
      await act(async () => resolve(content));

      expect(isStorageFormValid(form, saved)).toBe(false);
      expect(screen.getByRole('alert').textContent).toContain('empty');
    });
  }
});
