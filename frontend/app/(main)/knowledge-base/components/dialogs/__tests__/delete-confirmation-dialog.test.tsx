import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import fs from 'node:fs';
import path from 'node:path';
import '@/lib/__tests__/test-i18n';

import { DeleteConfirmationDialog } from '../delete-confirmation-dialog';
import { BulkDeleteConfirmationDialog } from '../bulk-delete-confirmation-dialog';

afterEach(cleanup);

const NOTE = 'Answers that used it will be removed. You can ask those questions again.';
const BULK_NOTE = 'Answers that used them will be removed. You can ask those questions again.';

describe('deleting from a collection says what happens to the answers that used it', () => {
  for (const itemType of ['record', 'folder', 'KB'] as const) {
    it(`a ${itemType} delete says so`, () => {
      render(
        <Theme>
          <DeleteConfirmationDialog open onOpenChange={() => {}} onConfirm={async () => {}} itemName="Q3 report.pdf" itemType={itemType} />
        </Theme>,
      );
      expect(screen.getByRole('dialog').textContent).toContain(NOTE);
    });
  }

  it('a bulk delete says so', () => {
    render(
      <Theme>
        <BulkDeleteConfirmationDialog open onOpenChange={() => {}} onConfirm={async () => {}} itemCount={3} />
      </Theme>,
    );
    expect(screen.getByRole('dialog').textContent).toContain(BULK_NOTE);
  });

  it('is translated in every locale', () => {
    const dir = path.resolve(__dirname, '../../../../../../lib/i18n/locales');
    for (const file of fs.readdirSync(dir).filter((f) => f.endsWith('.json'))) {
      const locale = JSON.parse(fs.readFileSync(path.join(dir, file), 'utf8')) as { dialog: Record<string, unknown> };
      for (const key of ['deleteAnswersNote', 'deleteAnswersNoteBulk']) {
        const text = locale.dialog[key];
        expect(typeof text === 'string' && text.length > 0, `${file} ${key}`).toBe(true);
      }
    }
  });
});
