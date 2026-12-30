/**
 * READ_ONLY_SOURCES hides the release items that can write to Box and
 * SharePoint from the control-plane catalog, as the Python registries do
 * (app/agents/read_only_sources.py); a mistyped value counts as on.
 */
import { expect } from 'chai';
import { READ_ONLY_SOURCE_ITEMS } from '../../../src/modules/control-plane/contracts/release-catalog.generated';
import {
  readOnlySources,
  releaseItemsOf,
} from '../../../src/modules/control-plane/domain/release-items';

const refsOf = (kind: string): string[] =>
  releaseItemsOf(kind).map((i) => `${i.kind}:${i.publisher}/${i.name}`);

describe('control-plane release items under READ_ONLY_SOURCES', () => {
  const saved = process.env.READ_ONLY_SOURCES;
  afterEach(() => {
    if (saved === undefined) delete process.env.READ_ONLY_SOURCES;
    else process.env.READ_ONLY_SOURCES = saved;
  });

  it('lists the SharePoint toolset and the Box MCP server while it is off', () => {
    delete process.env.READ_ONLY_SOURCES;
    expect(refsOf('toolset')).to.include('toolset:pipeshub/sharepoint');
    expect(refsOf('mcp')).to.include('mcp:pipeshub/box');
  });

  it('hides every item that can write to the source while it is on', () => {
    process.env.READ_ONLY_SOURCES = 'true';
    const listed = [...refsOf('toolset'), ...refsOf('mcp')];
    expect(listed).to.not.include('toolset:pipeshub/sharepoint');
    expect(listed).to.not.include('mcp:pipeshub/box');
    expect(READ_ONLY_SOURCE_ITEMS.filter((ref) => listed.includes(ref))).to.deep.equal([]);
    expect(refsOf('toolset').length).to.be.greaterThan(0);
  });

  for (const [value, on] of [
    ['', false], ['false', false], ['OFF', false], [' no ', false], ['0', false],
    ['true', true], ['1', true], ['yes', true], ['nope', true],
  ] as const) {
    it(`reads ${JSON.stringify(value)} as ${on ? 'on' : 'off'}`, () => {
      process.env.READ_ONLY_SOURCES = value;
      expect(readOnlySources()).to.equal(on);
    });
  }
});
