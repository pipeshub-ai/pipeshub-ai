import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';

/** The published text of each answer that may leave a source out has to say so: a number or an empty list reads as final otherwise. */
describe('Answers that may leave a source out', () => {
  const spec: any = yaml.load(
    readFileSync(
      join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'),
      'utf8',
    ),
  );
  const CAUSE = 'not every source the caller can open records in could be read';
  const schemas = spec.components.schemas;
  const expanded = schemas.GraphExpandResponse.properties;
  const words = (text: string): string => text.replace(/\s+/g, ' ');

  it('name it as a reason for a lower bound and for an incomplete answer', () => {
    const texts: Record<string, string> = {
      'graph expand, atLeast': expanded.anchors.items.properties.atLeast.description,
      'graph expand, page.incomplete': expanded.page.properties.incomplete.description,
      'graph expand, the route': spec.paths['/graph/expand'].post.description,
      'entity search, incomplete': schemas.EntitySearchResponse.properties.incomplete.description,
      'records by entities, incomplete': schemas.RecordsByEntitiesResponse.properties.incomplete.description,
    };
    const silent = Object.keys(texts).filter((name) => !words(texts[name]!).includes(CAUSE));
    expect(silent).to.deep.equal([]);
  });

  it('call a total exact only when no more edges follow and nothing was left unread', () => {
    for (const text of [
      expanded.anchors.items.properties.total.description,
      spec.paths['/graph/expand'].post.description,
    ]) {
      expect(words(text)).to.match(/exact when `page\.truncated` and `page\.incomplete` are both false/i);
    }
  });

  it('call the field of an entity search absent only when every source was read too', () => {
    expect(words(schemas.EntitySearchResponse.properties.incomplete.description)).to.include(
      'Absent when the search finished and every such source was read.',
    );
  });
});
