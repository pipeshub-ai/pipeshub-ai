import { expect } from 'chai';
import { checkStored, type DefinitionData } from '../../../src/modules/dashboards/contract/reader';
import { readableChanges } from '../../../src/modules/dashboards/consent';

type Json = Record<string, any>;

const base = (): Json => ({
  schemaVersion: 1, title: 'Team tickets', layout: 'grid', timezone: 'viewer', weekStartsOn: 'monday', refreshSeconds: 300,
  queries: {
    open: { where: [{ field: 'record_type', in: ['TICKET'] }, { field: 'labels', in: ['reorg'] }] },
    theirs: { where: [{ person: { role: 'assignee', ids: ['p-1'] } }] },
  },
  tiles: [
    { id: 't1', type: 'number', title: 'Open', width: 'third', query: 'open' },
    { id: 't2', type: 'table', title: 'The list', width: 'full', query: 'open', columns: ['title', 'due'], sort: 'due asc', rows: 25 },
    { id: 't3', type: 'bar', title: 'By state', width: 'half', query: 'theirs', group_by: { field: 'status' } },
    { id: 't4', type: 'text', title: 'Note', width: 'full', text: 'Read this first.' },
  ],
});
const data = (change: (d: Json) => void = () => undefined): DefinitionData => {
  const d = base();
  change(d);
  return checkStored(d).data;
};

describe('dashboards: what a change shows its readers', () => {
  const asks: Array<[string, (d: Json) => void, unknown[]]> = [
    ['the title', (d) => { d.title = 'Other'; }, [{ tile: null, parts: ['title'] }]],
    ['the time zone: "today" is another day', (d) => { d.timezone = 'Europe/Berlin'; }, [{ tile: null, parts: ['timezone'] }]],
    ['the first day of the week', (d) => { d.weekStartsOn = 'sunday'; }, [{ tile: null, parts: ['weekStartsOn'] }]],
    ['the title of a tile', (d) => { d.tiles[0].title = 'Late'; }, [{ tile: 't1', parts: ['title'] }]],
    ['a text', (d) => { d.tiles[3].text = 'Layoffs next week.'; }, [{ tile: 't4', parts: ['text'] }]],
    ['a filter value, on every tile that counts by it', (d) => { d.queries.open.where[1].in = ['layoffs']; }, [{ tile: 't1', parts: ['query'] }, { tile: 't2', parts: ['query'] }]],
    ['a person a tile names', (d) => { d.queries.theirs.where[0].person.ids = ['p-2']; }, [{ tile: 't3', parts: ['query'] }]],
    ['a key that is taken out', (d) => { d.queries.theirs.where[0].person = { role: 'assignee', removed: true }; }, [{ tile: 't3', parts: ['query'] }]],
    ['the filters of a tile, by another query', (d) => { d.tiles[0].query = 'theirs'; }, [{ tile: 't1', parts: ['query'] }]],
    ['columns, order and length of a table', (d) => { Object.assign(d.tiles[1], { columns: ['title'], sort: 'newest', rows: 10 }); }, [{ tile: 't2', parts: ['columns', 'rows', 'sort'] }]],
    ['what the bars stand for', (d) => { d.tiles[2].group_by = { field: 'priority' }; }, [{ tile: 't3', parts: ['group_by'] }]],
    ['what a number adds up', (d) => { d.tiles[0].measure = { op: 'sum', field: 'points' }; }, [{ tile: 't1', parts: ['measure'] }]],
    ['a tile that comes', (d) => { d.tiles.push({ id: 't9', type: 'text', title: 'New', width: 'full', text: 'x' }); }, [{ tile: 't9', parts: ['added'] }]],
    ['a tile that goes', (d) => { d.tiles.splice(3, 1); }, [{ tile: 't4', parts: ['removed'] }]],
    ['several at once', (d) => { d.title = 'Other'; d.tiles[0].title = 'Late'; d.tiles.splice(3, 1); }, [{ tile: null, parts: ['title'] }, { tile: 't1', parts: ['title'] }, { tile: 't4', parts: ['removed'] }]],
  ];
  for (const [what, change, said] of asks) it(`asks for ${what}`, () => expect(readableChanges(data(), data(change))).to.deep.equal(said));

  const silent: Array<[string, (d: Json) => void]> = [
    ['nothing', () => undefined],
    ['the order of the tiles', (d) => { d.tiles.reverse(); }],
    ['how wide a tile is', (d) => { d.tiles[0].width = 'full'; }],
    ['how often the page asks again', (d) => { d.refreshSeconds = null; }],
    ['the name of a query, which is told to nobody', (d) => { d.queries.late = d.queries.open; delete d.queries.open; d.tiles[0].query = d.tiles[1].query = 'late'; }],
    ['one query written as two that say the same', (d) => { d.queries.again = structuredClone(d.queries.open); d.tiles[1].query = 'again'; }],
  ];
  for (const [what, change] of silent) it(`does not ask for ${what}`, () => expect(readableChanges(data(), data(change))).to.deep.equal([]));

  it('asks when a tile that lost a key is repaired', () => {
    const lost = data((d) => { d.queries.theirs.where[0].person = { role: 'assignee', removed: true }; });
    expect(readableChanges(lost, data())).to.deep.equal([{ tile: 't3', parts: ['query'] }]);
  });

  it('asks for everything when it cannot read what is stored, and for a part it has never heard of', () => {
    expect(readableChanges(null, data()).map((c) => [c.tile, c.parts.includes('added') || c.parts.includes('title')])).to.deep.equal([[null, true], ['t1', true], ['t2', true], ['t3', true], ['t4', true]]);
    const later = { ...data(), dashboardWideFilter: { field: 'labels', in: ['x'] } } as DefinitionData;
    expect(readableChanges(data(), later)).to.deep.equal([{ tile: null, parts: ['dashboardWideFilter'] }]);
    const [first, ...rest] = data().tiles;
    const newPart = { ...data(), tiles: [{ ...first!, footnote: 'secret' }, ...rest] } as DefinitionData;
    expect(readableChanges(data(), newPart)).to.deep.equal([{ tile: 't1', parts: ['footnote'] }]);
  });
});
