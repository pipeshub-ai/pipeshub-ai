import { describe, it, expect } from 'vitest';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import { mapToSidebar, toolPeopleClass } from '@/app/(main)/toolsets/api';
import { buildToolsetDragPayload, toolsetDropSelection } from '../sidebar-toolset-utils';

function slack(): BuilderSidebarToolset {
  return mapToSidebar({
    toolsetType: 'slack',
    instanceId: 'inst-1',
    isConfigured: true,
    isAuthenticated: true,
    tools: [
      { name: 'send_message', fullName: 'slack.send_message', tags: [{ key: 'effect', value: 'write' }] },
      { name: 'resolve_user', fullName: 'slack.resolve_user', tags: [{ key: 'people', value: 'resolve' }] },
      { name: 'get_users_list', fullName: 'slack.get_users_list', tags: [{ key: 'people', value: 'enumerate' }] },
    ],
  });
}

describe('tools that list people (D-141)', () => {
  it('reads the class a tool declares in its tags', () => {
    expect(toolPeopleClass([{ key: 'people', value: 'enumerate' }])).toBe('enumerate');
    expect(toolPeopleClass([{ key: 'people', value: 'resolve' }])).toBe('resolve');
    expect(toolPeopleClass([{ key: 'people', value: 'everyone' }])).toBeUndefined();
    expect(toolPeopleClass(undefined)).toBeUndefined();
    expect(slack().tools.map((t) => t.people)).toEqual([undefined, 'resolve', 'enumerate']);
  });

  it('leaves them out of a whole-toolset drop on a service account agent', () => {
    expect(toolsetDropSelection(slack(), true)).toEqual(['send_message', 'resolve_user']);
    const payload = buildToolsetDragPayload(slack(), { serviceAccount: true });
    expect(JSON.parse(payload.selectedTools)).toEqual(['send_message', 'resolve_user']);
    // Still offered to pick one at a time.
    expect(JSON.parse(payload.allTools).map((t: { toolName: string }) => t.toolName)).toContain('get_users_list');
  });

  it('adds every tool on any other agent', () => {
    expect(JSON.parse(buildToolsetDragPayload(slack()).selectedTools)).toEqual([
      'send_message',
      'resolve_user',
      'get_users_list',
    ]);
  });
});
