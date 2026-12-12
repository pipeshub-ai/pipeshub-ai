import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { RelatedRecords } from '../components/related-records';

const expand = vi.fn();
vi.mock('../api', () => ({ GraphApi: { expand: (...a: unknown[]) => expand(...a) } }));
vi.mock('react-i18next', () => ({
  initReactI18next: { type: '3rdParty', init: () => undefined },
  useTranslation: () => ({ t: (key: string) => key }),
}));

const show = () => render(<Theme><RelatedRecords recordId="r1" /></Theme>);

beforeEach(() => {
  expand.mockReset();
  expand.mockResolvedValue({
    nodes: [
      { id: 'record:r1', kind: 'record', label: 'This one' },
      { id: 'record:r2', kind: 'record', label: 'Plan' },
      { id: 'topic:p1', kind: 'topic', label: 'Planning' },
    ],
  });
});
afterEach(cleanup);

describe('related records in a file preview', () => {
  it('are not shown, and nothing is asked, while the knowledge graph is off', async () => {
    useFeatureFlagsStore.setState({ flags: {} });
    show();
    await act(async () => undefined);
    expect(expand).not.toHaveBeenCalled();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('open a record on its own page and anything else in the graph', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_KNOWLEDGE_GRAPH_VIEW: true } });
    show();
    await act(async () => undefined);
    expect(screen.getByRole('link', { name: 'Plan' }).getAttribute('href')).toBe('/record/r2/');
    expect(screen.getByRole('link', { name: 'Planning' }).getAttribute('href')).toBe('/graph/?tab=knowledge&node=topic%3Ap1');
  });
});
