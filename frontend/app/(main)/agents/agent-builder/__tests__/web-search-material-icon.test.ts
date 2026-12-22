import { describe, expect, it } from 'vitest';
import { webSearchMaterialIcon } from '../display-utils';
import type { FlowNodeData } from '../types';

const node = (type: string, provider?: string) => ({ type, config: { provider } }) as unknown as FlowNodeData;

describe('webSearchMaterialIcon', () => {
  it('gives a provider with no logo file its Material icon', () => {
    expect(webSearchMaterialIcon(node('web-search', 'firecrawl'))).toBe('local_fire_department');
    expect(webSearchMaterialIcon(node('web-search', 'searxng'))).toBe('dns');
  });

  it('leaves logo providers and other nodes to their image', () => {
    expect(webSearchMaterialIcon(node('web-search', 'exa'))).toBeUndefined();
    expect(webSearchMaterialIcon(node('toolset-firecrawl', 'firecrawl'))).toBeUndefined();
  });
});
