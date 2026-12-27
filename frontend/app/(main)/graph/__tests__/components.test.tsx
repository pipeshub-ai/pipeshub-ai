import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import en from '@/lib/i18n/locales/en-US.json';
import { DetailPanel } from '../components/detail-panel';
import { FamilyChips } from '../components/family-chips';
import { Notices } from '../components/notices';
import { TableTwin } from '../components/table-twin';
import { Toolbar } from '../components/toolbar';
import { emptyModel, mergeExpand, type GraphModel } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { noticesFor } from '../status';
import type { ExpandResponse } from '../types';

vi.mock('react-i18next', () => ({
  // The notices read the server's words through the API error helpers, which load the i18n config.
  initReactI18next: { type: '3rdParty', init: () => undefined },
  useTranslation: () => ({
    i18n: { language: 'en-US' },
    t: (key: string, vars?: Record<string, unknown>) => {
      let cur: unknown = en;
      for (const part of key.split('.')) {
        if (typeof cur !== 'object' || cur === null || !(part in cur)) return key;
        cur = (cur as Record<string, unknown>)[part];
      }
      return typeof cur === 'string' ? cur.replace(/{{(\w+)}}/g, (_, k) => String(vars?.[k] ?? '')) : key;
    },
  }),
}));

afterEach(cleanup);
const ui = (node: React.ReactNode) => render(<Theme>{node}</Theme>);

const answer = (over: Partial<ExpandResponse>): ExpandResponse => ({
  nodes: [],
  edges: [],
  anchors: [{ id: 'block:main', total: 1 }],
  page: { truncated: false, incomplete: false },
  graphStatus: 'ready',
  ...over,
});
const MAIN = { id: 'block:main', label: 'main', kind: 'function', file: 'src/a.py', line: 3 };

/** main calls lib (read from the code); sub extends main (inferred), and main has more callers than it shows. */
function built(): GraphModel {
  let model = mergeExpand(
    emptyModel(),
    { source: 'code', nodeIds: ['block:main'] },
    answer({ nodes: [MAIN, { id: 'block:lib', label: 'lib', kind: 'class', file: 'src/b.py' }], edges: [{ id: 'e:1', from: 'block:main', to: 'block:lib', type: 'CALLS', confidence: 'EXTRACTED', line: 9 }] }),
    { side: 'out', family: 'calls' },
  );
  model = mergeExpand(
    model,
    { source: 'code', nodeIds: ['block:main'] },
    answer({
      nodes: [MAIN, { id: 'block:sub', label: 'sub', kind: 'class', file: 'src/c.py' }],
      edges: [{ id: 'e:2', from: 'block:sub', to: 'block:main', type: 'INHERITS', confidence: 'INFERRED' }],
      anchors: [{ id: 'block:main', total: 11 }],
      page: { truncated: true, incomplete: false, nextCursor: 'c' },
    }),
    { side: 'in', family: 'types' },
  );
  return model;
}
const IN_TYPES = groupKey('block:main', 'in', 'types');

describe('TableTwin', () => {
  const handlers = () => ({ onSelect: vi.fn(), onOpen: vi.fn(), onExpand: vi.fn(), onShowMore: vi.fn() });

  it('lists every node with what it is to the centre, in words, and the same actions as the canvas', () => {
    const h = handlers();
    ui(<TableTwin model={built()} selection={null} focus="block:main" {...h} />);
    expect(screen.getAllByRole('row')).toHaveLength(4);
    const lib = within(screen.getByRole('rowheader', { name: /^lib/ }).closest('tr')!);
    expect(lib.getByText('called by main')).toBeTruthy();
    const sub = within(screen.getByRole('rowheader', { name: /^sub/ }).closest('tr')!);
    expect(sub.getByText('extends main')).toBeTruthy();
    fireEvent.click(sub.getByRole('button', { name: en.graph.ui.open }));
    fireEvent.click(sub.getByRole('button', { name: en.graph.ui.expand }));
    expect(h.onOpen).toHaveBeenCalledWith('block:sub');
    expect(h.onExpand).toHaveBeenCalledWith('block:sub');
    // The relationship is a control too: it selects the link, as clicking its line does, and not the row's node.
    const onSelectEdge = vi.fn();
    cleanup();
    ui(<TableTwin model={built()} selection={null} focus="block:main" {...h} onSelectEdge={onSelectEdge} />);
    const subAgain = within(screen.getByRole('rowheader', { name: /^sub/ }).closest('tr')!);
    h.onSelect.mockClear();
    fireEvent.click(subAgain.getByRole('button', { name: 'extends main' }));
    expect(onSelectEdge).toHaveBeenCalledWith('e:2');
    expect(h.onSelect).not.toHaveBeenCalled();
    // Two symbols that call each other: each direction is a link of its own to inspect.
    cleanup();
    const both = built();
    both.edges['e:back'] = { id: 'e:back', from: 'block:lib', to: 'block:main', type: 'CALLS', confidence: 'EXTRACTED' };
    ui(<TableTwin model={both} selection={null} focus="block:main" {...h} onSelectEdge={onSelectEdge} />);
    const mutual = within(screen.getByRole('rowheader', { name: /^lib/ }).closest('tr')!);
    onSelectEdge.mockClear();
    fireEvent.click(mutual.getByRole('button', { name: 'calls main' }));
    expect(onSelectEdge).toHaveBeenLastCalledWith('e:back');
    fireEvent.click(mutual.getByRole('button', { name: 'called by main' }));
    expect(onSelectEdge).toHaveBeenLastCalledWith('e:1');
    expect(onSelectEdge).toHaveBeenCalledTimes(2);
    // The centre has been read and is the centre: neither action is offered on it.
    const main = within(screen.getByRole('rowheader', { name: /^main/ }).closest('tr')!);
    expect(main.queryByRole('button')).toBeNull();
  });

  it('offers the next page of every group that has one, so the table can do what the canvas\'s "more" rows do', () => {
    const h = handlers();
    ui(<TableTwin model={built()} selection={null} focus="block:main" {...h} />);
    const buttons = screen.getAllByRole('button', { name: /^Show more:/ });
    expect(buttons).toHaveLength(1);
    expect(buttons[0].textContent).toContain('Subtypes and overrides');
    expect(buttons[0].textContent).toContain('11+');
    fireEvent.click(buttons[0]);
    expect(h.onShowMore).toHaveBeenCalledWith(IN_TYPES);
  });
});

describe('TableTwin paging', () => {
  it('draws 200 rows and adds 200 more on request, so the table lists everything without drawing it all at once', async () => {
    const { TABLE_PAGE } = await import('../components/table-twin');
    const nodes = Object.fromEntries(Array.from({ length: 450 }, (_, i) => [`block:n${String(i).padStart(3, '0')}`, { id: `block:n${String(i).padStart(3, '0')}`, label: `n${String(i).padStart(3, '0')}` }]));
    const big = { ...emptyModel(), nodes };
    ui(<TableTwin model={big} selection={null} onSelect={vi.fn()} onOpen={vi.fn()} onExpand={vi.fn()} onShowMore={vi.fn()} />);
    expect(screen.getAllByRole('row')).toHaveLength(TABLE_PAGE + 1);
    fireEvent.click(screen.getByRole('button', { name: en.graph.ui.table.moreRows }));
    expect(screen.getAllByRole('row')).toHaveLength(2 * TABLE_PAGE + 1);
    fireEvent.click(screen.getByRole('button', { name: en.graph.ui.table.moreRows }));
    expect(screen.getAllByRole('row')).toHaveLength(451);
    expect(screen.queryByRole('button', { name: en.graph.ui.table.moreRows })).toBeNull();
  }, 30_000);
});

describe('DetailPanel', () => {
  const actions = () => ({ onOpen: vi.fn(), onExpand: vi.fn(), onShowMore: vi.fn(), onOnly: vi.fn(), onSelect: vi.fn() });

  it('says nothing is selected when the selected node is gone', () => {
    ui(<DetailPanel model={built()} selection="block:revoked" {...actions()} />);
    expect(screen.getByText(en.graph.ui.nothingSelected)).toBeTruthy();
    expect(screen.queryByText('revoked')).toBeNull();
  });

  it('lists the node\'s relationships with their counts, at-least counts for a cut-off group, and shows one on a click', () => {
    const a = actions();
    ui(<DetailPanel model={built()} selection="block:main" focus="block:main" {...a} />);
    expect(screen.getByRole('heading', { name: 'main' })).toBeTruthy();
    expect(screen.getByText('src/a.py:3')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.graph.ui.open })).toBeNull();
    const types = screen.getByRole('button', { name: /Subtypes and overrides/ });
    expect(types.textContent).toContain('11+');
    expect(screen.getByRole('button', { name: /^Calls/ }).textContent).toContain('1');
    fireEvent.click(types);
    expect(a.onOnly).toHaveBeenCalledWith('block:main', 'in', 'types');
    // Paging a group is the panel's "Load more", as in the data explorer's inspector.
    fireEvent.click(screen.getByRole('button', { name: en.graph.ui.loadMore }));
    expect(a.onShowMore).toHaveBeenCalledWith(IN_TYPES);
  });

  it('offers Preview on a file record only', () => {
    const onPreview = vi.fn();
    const nodes = {
      'record:r1': { id: 'record:r1', kind: 'record', label: 'Plan.pdf' },
      'record:f1': { id: 'record:f1', kind: 'record', label: 'Docs', properties: { isFolder: true } },
      'team:t1': { id: 'team:t1', kind: 'team', label: 'Alpha' },
    };
    const model = { ...emptyModel(), nodes };
    const preview = { name: en.filePreview.preview };
    for (const id of ['record:f1', 'team:t1']) {
      ui(<DetailPanel model={model} selection={id} {...actions()} knowledge onPreview={onPreview} />);
      expect(screen.queryByRole('button', preview)).toBeNull();
      cleanup();
    }
    ui(<DetailPanel model={model} selection="record:r1" {...actions()} knowledge onPreview={onPreview} />);
    // The button's icon is a ligature, so its name ends with the word.
    fireEvent.click(screen.getByRole('button', { name: new RegExp(`${en.filePreview.preview}$`) }));
    expect(onPreview).toHaveBeenCalledWith('record:r1');
  });

  it('says what a selected link is: both ends, its kind in words, how it was found and where', () => {
    const a = actions();
    ui(<DetailPanel model={built()} selection={null} edgeSelection="e:1" {...a} />);
    expect(screen.getByRole('region', { name: en.graph.edge.title })).toBeTruthy();
    expect(screen.getByText('calls')).toBeTruthy();
    expect(screen.getByText(en.graph.confidence.EXTRACTED)).toBeTruthy();
    expect(screen.getByText('src/a.py:9')).toBeTruthy();
    expect(screen.queryByText(en.graph.edge.inferredNote)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /lib/ }));
    expect(a.onSelect).toHaveBeenCalledWith('block:lib');
    cleanup();
    ui(<DetailPanel model={built()} selection={null} edgeSelection="e:2" {...actions()} />);
    expect(screen.getByText('extends')).toBeTruthy();
    expect(screen.getByText(en.graph.edge.inferredNote)).toBeTruthy();
  });
});

describe('FamilyChips', () => {
  it('shows one chip per kind of link with the centre\'s count, and toggles one', () => {
    const onToggle = vi.fn();
    const model = built();
    ui(<FamilyChips enabled={['calls', 'types', 'imports']} groups={Object.values(model.groups)} onToggle={onToggle} />);
    const calls = screen.getByRole('button', { name: /^Calls/ });
    expect(calls.getAttribute('aria-pressed')).toBe('true');
    expect(calls.textContent).toContain('1');
    expect(screen.getByRole('button', { name: /^Inheritance/ }).textContent).toContain('11+');
    const members = screen.getByRole('button', { name: /^Members/ });
    expect(members.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(members);
    expect(onToggle).toHaveBeenCalledWith('members');
  });

  it('cannot hide the last kind shown', () => {
    ui(<FamilyChips enabled={['types']} groups={[]} onToggle={vi.fn()} />);
    expect((screen.getByRole('button', { name: /^Inheritance/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('Notices', () => {
  it('renders nothing when there is nothing to say', () => {
    const { container } = ui(<Notices notices={[]} />);
    expect(container.textContent).toBe('');
  });

  it('announces an error as an alert and reads the rest in order', () => {
    ui(
      <Notices
        notices={noticesFor({ status: 'stale', incomplete: true, verify: 'ok', failure: 'unavailable', simplified: false })}
      />,
    );
    expect(screen.getByRole('alert').textContent).toContain(en.graph.error.unavailable);
    expect(screen.getByText(en.graph.status.stale)).toBeTruthy();
    expect(screen.getByText(en.graph.incomplete)).toBeTruthy();
  });

  it("reads the server's words after the ambiguous notice: they name the repositories that match", () => {
    ui(
      <Notices
        notices={noticesFor({
          status: 'ready',
          incomplete: false,
          verify: 'ok',
          failure: 'ambiguous',
          failureDetail: 'Matching repositories: acme/shop, beta/shop', // the graph view's 409 (graph_view.py)
          simplified: false,
        })}
      />,
    );
    expect(screen.getByRole('status').textContent).toContain(
      `${en.graph.error.ambiguous} Matching repositories: acme/shop, beta/shop.`,
    );
  });

  it('says some groups did not load, and offers a retry', () => {
    expect(noticesFor({ status: 'ready', incomplete: false, verify: 'ok', failure: 'partial', simplified: false })).toEqual([
      { level: 'warning', key: 'graph.error.partial', action: 'retry' },
    ]);
  });
});

describe('Toolbar', () => {
  const props = () => ({
    direction: 'any' as const,
    includeTests: false,
    hasGraph: true,
    tableView: false,
    tableOnly: false,
    onDirection: vi.fn(),
    onIncludeTests: vi.fn(),
    onFit: vi.fn(),
    onToggleView: vi.fn(),
  });

  it('wires the controls, and leaves Back and Forward to the browser', () => {
    const p = props();
    ui(<Toolbar {...p} />);
    // The browser's history already holds every node that was centred: a button that repeated it was never the way in.
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Forward' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.graph.ui.showTable }));
    fireEvent.click(screen.getByRole('button', { name: 'Fit to view' }));
    expect(p.onToggleView).toHaveBeenCalled();
    expect(p.onFit).toHaveBeenCalled();
  });

  it('reads the directions in the order the picture does: used by, both, uses', () => {
    ui(<Toolbar {...props()} />);
    // Radix writes each label twice (one copy sizes the segment): read one.
    expect(screen.getAllByRole('radio').map((r) => (r.textContent ?? '').slice(0, (r.textContent ?? '').length / 2))).toEqual([
      en.graph.ui.direction.inbound, en.graph.ui.direction.any, en.graph.ui.direction.outbound,
    ]);
  });

  it('has no way to the canvas when the table is the only view', () => {
    ui(<Toolbar {...props()} tableOnly />);
    expect(screen.queryByRole('button', { name: en.graph.ui.showTable })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Fit to view' })).toBeNull();
  });
});
