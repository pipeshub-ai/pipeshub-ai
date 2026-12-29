import { describe, expect, it } from 'vitest';
import { renderHook } from '@testing-library/react';
import { useMcpToolRuleCaps } from '../tool-rule-caps';
import { McpOrgToolRulesSection } from '../team/components/mcp-org-tool-rules-section';
import type { McpMyServerEntry } from '../types';

// The files behind `@/config` here, whatever a build configures there: no rules beyond a person's own.
describe("the default slots for an MCP server's tool rules", () => {
  it('put no caps on a person’s rules', () => {
    const instance = { _id: 'inst-1' } as McpMyServerEntry;
    expect(renderHook(() => useMcpToolRuleCaps(instance)).result.current).toBeNull();
    expect(renderHook(() => useMcpToolRuleCaps(null)).result.current).toBeNull();
  });

  it("leave an organization server's tools tab to its own markup", () => {
    expect(McpOrgToolRulesSection).toBeNull();
  });
});
