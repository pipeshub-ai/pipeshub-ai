import { describe, expect, it } from 'vitest';
import { defaultPatScopes } from '../default-scopes';

describe('defaultPatScopes', () => {
  it('ticks only the stock MCP reads, search included, never other reads', () => {
    const offered = [
      'openid',
      'offline_access',
      'semantic:read',
      'semantic:write',
      'conversation:chat',
      'kb:read',
      'kb:write',
      'agent:read',
      'agent:execute',
      'connector:sync',
      'code:read',
      'project:delete',
      'conversation:read',
      'org:read',
      'crawl:read',
      'data_explorer:read',
    ];
    expect([...defaultPatScopes(offered)]).toEqual([
      'openid',
      'semantic:read',
      'semantic:write',
      'kb:read',
      'agent:read',
      'code:read',
    ]);
  });
});
