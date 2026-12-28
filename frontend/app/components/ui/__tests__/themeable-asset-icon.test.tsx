import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { ThemeableAssetIcon } from '../themeable-asset-icon';

const fetchMock = vi.fn();

const serve = (body: string) => fetchMock.mockResolvedValue({ ok: true, status: 200, text: async () => body });

beforeEach(() => {
  fetchMock.mockReset();
  serve('<svg xmlns="http://www.w3.org/2000/svg" fill="currentColor"><path d="M0 0h1"/></svg>');
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

// The component caches a file by its path, so each test that fetches uses a path of its own.
describe('ThemeableAssetIcon', () => {
  it.each([
    ['protocol-relative', '//other.example/x.svg'],
    ['protocol-relative with a static folder', '//other.example/icons/x.svg'],
    ['backslash host', '/\\other.example/icons/x.svg'],
    ['absolute', 'https://other.example/icons/x.svg'],
    ['same-origin path outside the static folders', '/api/v1/files/x.svg'],
    ['path that climbs out of a static folder', '/icons/../api/v1/files/x.svg'],
  ])('does not fetch a %s src and shows it as an image', (_label, src) => {
    const { container } = render(<ThemeableAssetIcon src={src} size={16} />);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(container.querySelector('img')?.getAttribute('src')).toBe(src);
  });

  it('inlines a static icon that uses currentColor at the requested size', async () => {
    serve(
      '<?xml version="1.0"?><svg fill="currentColor" fill-rule="evenodd" height="1em" style="flex:none" ' +
        'viewBox="0 0 24 24" width="1em" xmlns="http://www.w3.org/2000/svg"><title>Icon</title><path d="M16 6H8z"/></svg>',
    );
    const { container } = render(<ThemeableAssetIcon src="/icons/test/plain.svg" size={18} />);
    await waitFor(() => expect(container.querySelector('svg')).not.toBeNull());

    expect(fetchMock).toHaveBeenCalledWith('/icons/test/plain.svg');
    const svg = container.querySelector('svg');
    expect(svg?.getAttribute('width')).toBe('18');
    expect(svg?.getAttribute('height')).toBe('18');
    expect(svg?.getAttribute('viewBox')).toBe('0 0 24 24');
    expect(svg?.getAttribute('fill')).toBe('currentColor');
    expect(svg?.getAttribute('aria-hidden')).toBe('true');
    expect(svg?.querySelector('path')?.getAttribute('d')).toBe('M16 6H8z');
  });

  it('draws the OpenRouter mark in the text color, so it is seen on a dark page', async () => {
    serve(readFileSync(join(process.cwd(), 'public/icons/ai-models/openrouter.svg'), 'utf8'));
    const { container } = render(<ThemeableAssetIcon src="/icons/ai-models/openrouter.svg" size={16} />);
    await waitFor(() => expect(container.querySelector('svg')).not.toBeNull());
    expect(container.innerHTML).not.toMatch(/#[0-9a-f]{3,8}"/i);
  });

  it('drops event handlers, scripts and embedded HTML from an inlined icon', async () => {
    serve(
      '<svg xmlns="http://www.w3.org/2000/svg" fill="currentColor" onload="alert(1)"><script>alert(1)</script>' +
        '<foreignObject><div xmlns="http://www.w3.org/1999/xhtml" onclick="alert(1)">x</div></foreignObject>' +
        '<path d="M0 0h1" onclick="alert(1)"/></svg>',
    );
    const { container } = render(<ThemeableAssetIcon src="/icons/test/handlers.svg" size={16} />);
    await waitFor(() => expect(container.querySelector('svg')).not.toBeNull());

    expect(container.querySelector('path')).not.toBeNull();
    expect(container.querySelector('script, foreignObject, div')).toBeNull();
    expect(container.innerHTML).not.toMatch(/onload|onclick|alert/);
  });

  it('does not turn text inside an attribute into markup when it sets the size', async () => {
    serve(
      '<svg xmlns="http://www.w3.org/2000/svg" fill="currentColor"><text> width="</text>' +
        '<g id="&lt;img src=x onerror=alert(1)&gt;"><path d="M0 0h1"/></g></svg>',
    );
    const { container } = render(<ThemeableAssetIcon src="/icons/test/attribute-text.svg" size={16} />);
    await waitFor(() => expect(container.querySelector('svg')).not.toBeNull());

    expect(container.querySelector('img')).toBeNull();
  });

  it('shows the image when the server answers with an HTML page', async () => {
    serve('<!doctype html><html><body><svg fill="currentColor"><path d="M0 0h1"/></svg></body></html>');
    const src = '/icons/test/missing.svg';
    const { container } = render(<ThemeableAssetIcon src={src} size={16} />);
    await waitFor(() => expect(container.querySelector('img')?.getAttribute('src')).toBe(src));

    expect(container.querySelector('svg')).toBeNull();
  });
});
