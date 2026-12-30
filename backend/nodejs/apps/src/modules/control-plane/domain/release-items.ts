import { z } from 'zod/v3';
import {
  READ_ONLY_SOURCE_ITEMS,
  RELEASE_CATALOG_JSON,
} from '../contracts/release-catalog.generated';
import { type CatalogItem, catalogItemSchema } from './catalog-item';

const parsed = new Map<string, readonly CatalogItem[]>();

/**
 * A kind's release items from the generated data
 * (`python -m app.control_plane.catalog.dump --write`), parsed once.
 */
export function releaseItemsOf(kind: string): readonly CatalogItem[] {
  let items = parsed.get(kind);
  if (items === undefined) {
    items = z
      .array(catalogItemSchema)
      .parse(JSON.parse(RELEASE_CATALOG_JSON[kind] ?? '[]'));
    parsed.set(kind, items);
  }
  if (!readOnlySources()) {
    return items;
  }
  return items.filter(
    (item) =>
      !READ_ONLY_SOURCE_ITEMS.includes(
        `${item.kind}:${item.publisher}/${item.name}`,
      ),
  );
}

const OFF = new Set(['', 'false', '0', 'no', 'off']);

/**
 * READ_ONLY_SOURCES, read as the Python services read it (app/agents/read_only_sources.py): on for any value but a
 * clear off, so a mistyped value never offers a tool that can write to the source.
 */
export function readOnlySources(): boolean {
  return !OFF.has((process.env.READ_ONLY_SOURCES ?? '').trim().toLowerCase());
}
