import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { TEAM_CONNECTOR_VISIBILITY_WARNINGS } from '../team-visibility-warning';

const SOURCES = resolve(process.cwd(), '../backend/python/app/connectors/sources');

// Collections (localKB) are not set up as a connector; CIFS is not in the registry yet.
const NOT_OFFERED = /^(localKB|cifs)[\\/]/;

describe('TEAM_CONNECTOR_VISIBILITY_WARNINGS', () => {
  it('names every team connector that takes over no permissions from its source', () => {
    const open = readdirSync(SOURCES, { recursive: true, encoding: 'utf8' })
      .filter((file) => file.endsWith('connector.py') && !NOT_OFFERED.test(file))
      .map((file) => readFileSync(resolve(SOURCES, file), 'utf8'))
      .filter((code) => /with_permission_model\(PermissionModel\.APP_LEVEL\)/.test(code) && /with_scopes\([^)]*TEAM/.test(code))
      .map((code) => /ConnectorBuilder\("([^"]+)"\)/.exec(code)?.[1] ?? '');

    expect(Object.keys(TEAM_CONNECTOR_VISIBILITY_WARNINGS).sort()).toEqual(open.sort());
  });
});
