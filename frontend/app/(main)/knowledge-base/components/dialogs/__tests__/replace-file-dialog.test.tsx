import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import testI18n from '@/lib/__tests__/test-i18n';
import { installBrowserShims } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { KnowledgeHubNode } from '../../../types';

const MB = 1024 * 1024;
const limits = vi.hoisted(() => ({ maxFileSizeBytes: 0, maxFileSizeMB: 0 }));
vi.mock('@/lib/hooks/use-upload-limits', () => ({ useUploadLimits: () => ({ ...limits }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/file-icon', () => ({ FileIcon: () => null }));

import { ReplaceFileDialog } from '../replace-file-dialog';

const ITEM = { id: 'r1', name: 'Report', extension: 'pdf', sizeInBytes: 10 } as unknown as KnowledgeHubNode;
const onReplace = vi.fn();

function setLimit(mb: number) {
  limits.maxFileSizeMB = mb;
  limits.maxFileSizeBytes = mb * MB;
}

const dialog = (item = ITEM) => (
  <Theme>
    <ReplaceFileDialog open onOpenChange={() => {}} item={item} onReplace={onReplace} />
  </Theme>
);

function file(name: string, type: string, size: number) {
  const f = new File(['x'], name, { type });
  Object.defineProperty(f, 'size', { value: size });
  return f;
}

const input = () => document.querySelector('input[type="file"]') as HTMLInputElement;
const pick = (f: File) => fireEvent.change(input(), { target: { files: [f] } });
const drop = (f: File) => fireEvent.drop(input().parentElement!, { dataTransfer: { files: [f] } });
const save = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
const tooBig = (name: string, maxMb: number) => testI18n.t('chat.attachments.fileTooLarge', { names: name, maxMb });

beforeEach(() => {
  installBrowserShims();
  onReplace.mockClear();
  setLimit(30);
});
afterEach(cleanup);

describe.each([
  ['picking', pick],
  ['dropping', drop],
])('ReplaceFileDialog: %s a file', (_label, choose) => {
  it('says why a file over the limit is ignored', () => {
    render(dialog());
    choose(file('big.pdf', 'application/pdf', 31 * MB));

    expect(screen.getByRole('alert').textContent).toBe(tooBig('big.pdf', 30));
    expect(save().disabled).toBe(true);
  });

  it('says why a file of another type is ignored', () => {
    render(dialog());
    choose(file('notes.docx', 'application/msword', 1));

    expect(screen.getByRole('alert').textContent).toBe(testI18n.t('kb.replaceFileWrongType', { extension: 'pdf' }));
    expect(save().disabled).toBe(true);
  });

  it('takes only its own extension for a type with no list of its own, not a PDF', () => {
    render(dialog({ ...ITEM, extension: 'xml' } as KnowledgeHubNode));
    choose(file('new.pdf', 'application/pdf', 1));
    expect(screen.getByRole('alert').textContent).toBe(testI18n.t('kb.replaceFileWrongType', { extension: 'xml' }));

    choose(file('new.xml', 'text/xml', 1));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(save().disabled).toBe(false);
  });

  it('clears the message once a good file is chosen, and replaces with it', () => {
    render(dialog());
    choose(file('notes.docx', 'application/msword', 1));
    const good = file('new.pdf', 'application/pdf', MB);
    choose(good);

    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(save());
    expect(onReplace).toHaveBeenCalledWith(ITEM, good);
  });

  it('applies a limit that loads after the dialog mounted', () => {
    const view = render(dialog());
    setLimit(100);
    view.rerender(dialog());
    choose(file('big.pdf', 'application/pdf', 50 * MB));

    expect(screen.queryByRole('alert')).toBeNull();
    expect(save().disabled).toBe(false);
  });
});

describe('replace file dialog when the limit arrives late', () => {
  it('drops a size rejection made against the earlier limit', () => {
    setLimit(30);
    const view = render(dialog());
    pick(file('big.pdf', 'application/pdf', 50 * MB));
    expect(screen.queryByRole('alert')).toBeTruthy();

    setLimit(100);
    view.rerender(dialog());
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('replace file dialog, wrong type then a new limit', () => {
  it('keeps the wrong-type message', () => {
    setLimit(30);
    const view = render(dialog());
    pick(file('notes.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 10));
    expect(screen.queryByRole('alert')).toBeTruthy();

    setLimit(100);
    view.rerender(dialog());
    expect(screen.queryByRole('alert')).toBeTruthy();
  });
});

describe('replace file dialog, macro-enabled and template Office files', () => {
  it.each([
    ['pptm', 'application/vnd.ms-powerpoint.presentation.macroEnabled.12'],
    ['xlsm', 'application/vnd.ms-excel.sheet.macroEnabled.12'],
    ['docm', 'application/vnd.ms-word.document.macroEnabled.12'],
    ['potx', 'application/vnd.openxmlformats-officedocument.presentationml.template'],
    ['dotx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.template'],
  ])('replaces a .%s file with one of its own type, and not with a PDF', (extension, type) => {
    const item = { ...ITEM, extension } as KnowledgeHubNode;
    render(dialog(item));
    pick(file('new.pdf', 'application/pdf', 1));
    expect(screen.getByRole('alert').textContent).toBe(testI18n.t('kb.replaceFileWrongType', { extension }));

    const good = file(`new.${extension}`, type, 1);
    pick(good);
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(save());
    expect(onReplace).toHaveBeenCalledWith(item, good);
  });
});
