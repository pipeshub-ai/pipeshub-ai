/**
 * One session router serves the chat and the agent conversations (session-routes.ts): `readScope` and
 * `executeScope` are `agent:*` on an agent's and `conversation:*` on a chat's. A client that follows a spec naming
 * the other family's scope gets 403, so every harness session operation documents its own family.
 */
import { expect } from 'chai';
import { readFileSync } from 'fs';
import yaml from 'js-yaml';
import { join } from 'path';

const spec = yaml.load(
  readFileSync(
    join(
      __dirname,
      '..',
      '..',
      '..',
      'src',
      'modules',
      'api-docs',
      'pipeshub-openapi.yaml',
    ),
    'utf8',
  ),
) as {
  paths: Record<
    string,
    Record<string, { security?: Array<Record<string, string[]>> }>
  >;
};

const FAMILIES: Array<{ prefix: string; family: string }> = [
  { prefix: '/agents/{agentKey}/conversations/{sessionId}/', family: 'agent' },
  { prefix: '/conversations/{sessionId}/', family: 'conversation' },
];

describe('harness session routes document the scope family their router enforces', () => {
  for (const { prefix, family } of FAMILIES) {
    it(`every operation under ${prefix} names only ${family}:* scopes`, () => {
      const wrong: string[] = [];
      let seen = 0;
      for (const [path, ops] of Object.entries(spec.paths)) {
        if (!path.startsWith(prefix)) continue;
        for (const [method, op] of Object.entries(ops)) {
          const scopes = (op?.security ?? []).flatMap(
            (req) => req.oauth2 ?? [],
          );
          if (scopes.length === 0) continue;
          seen += 1;
          const others = scopes.filter(
            (scope) => !scope.startsWith(`${family}:`),
          );
          if (others.length > 0)
            wrong.push(`${method.toUpperCase()} ${path}: ${others.join(', ')}`);
        }
      }
      expect(seen).to.be.greaterThan(5);
      expect(wrong).to.deep.equal([]);
    });
  }
});
