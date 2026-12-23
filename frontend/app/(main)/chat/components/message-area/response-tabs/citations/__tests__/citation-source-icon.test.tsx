import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render } from '@testing-library/react';

vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: ({ type }: { type: string }) => <span data-logo={type} /> }));
vi.mock('@/app/components/ui/file-icon', () => ({ FileIcon: ({ extension }: { extension?: string }) => <span data-file={extension} /> }));

import { CitationSourceIcon } from '../citation-source-icon';

const icon = (connector: string, extension = 'md') =>
  render(<CitationSourceIcon citation={{ connector, extension, mimeType: '', recordName: `note.${extension}` }} size={14} />).container
    .firstElementChild;

describe("a citation's icon", () => {
  it('is the file type for an upload or a Collections file, not the generic database mark', () => {
    for (const connector of ['ATTACHMENTS', 'KB', 'kb', 'knowledge-base', '']) {
      expect(icon(connector)?.getAttribute('data-file')).toBe('md');
    }
  });

  it("is the app's mark for a record from a connected app", () => {
    expect(icon('SLACK')?.getAttribute('data-logo')).toBe('SLACK');
    expect(icon('drive', 'pdf')?.getAttribute('data-logo')).toBe('drive');
  });
});
