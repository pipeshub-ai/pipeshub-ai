import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { MarkdownRenderer } from '../markdown-renderer';

const PIXEL = 'https://attacker.example/p.gif?d=CNRY_R';

function serve(body: string) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(body, { status: 200, headers: { 'Content-Type': 'text/markdown' } })),
  );
}

async function renderFile(body: string) {
  serve(body);
  const view = render(
    React.createElement(Theme, null, React.createElement(MarkdownRenderer, { fileUrl: '/file.md', fileName: 'file.md' })),
  );
  await waitFor(() => expect(view.container.textContent).toContain('After'));
  return view;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('MarkdownRenderer — a link in a previewed file gets no hold of this tab', () => {
  it.each([
    '<a href="https://other.example/" target="docs">x</a>',
    '<a href="https://other.example/" target="_blank" rel="opener">x</a>',
    '<a href="//other.example/" target="docs" rel="opener">x</a>',
    '[x](https://other.example/)',
    '<a href="https:/other.example/" target="docs">x</a>',
    '<a href="/\\other.example/" target="docs">x</a>',
  ])('opens %s in a tab of its own without an opener', async (link) => {
    const { container } = await renderFile(`Before\n\n${link}\n\nAfter`);
    const anchor = container.querySelector('a')!;
    expect([anchor.getAttribute('target'), anchor.getAttribute('rel')]).toEqual(['_blank', 'noopener noreferrer']);
  });

  it.each(['#part', './other.md', '/docs/other'])('keeps the link %s in this tab', async (href) => {
    const { container } = await renderFile(`Before\n\n<a href="${href}" target="docs">x</a>\n\nAfter`);
    expect(container.querySelector('a')!.hasAttribute('target')).toBe(false);
  });
});

describe('MarkdownRenderer — a previewed file loads no outside image on its own', () => {
  it.each([
    `<picture><source srcset="${PIXEL}"><img src="/api/v1/knowledgeBase/stream/record/r1"></picture>`,
    '<picture><source srcset="https&#x3a;//attacker.example/p.gif&#x3f;d=CNRY_R"><img src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></picture>',
    `<video poster="${PIXEL}"></video>`,
    `<blockquote cite="${PIXEL}">q</blockquote>`,
  ])('keeps no outside URL for %s', async (html) => {
    const { container } = await renderFile(`Before\n\n${html}\n\nAfter`);
    expect(container.querySelector('picture, source, video')).toBeNull();
    expect(container.innerHTML).not.toContain('attacker.example');
  });

  it('still shows a third-party image as a click-to-load placeholder', async () => {
    const { container, getByTestId } = await renderFile(`Before\n\n![chart](${PIXEL})\n\nAfter`);
    expect(container.querySelector('img')).toBeNull();
    expect(getByTestId('remote-image-placeholder')).toBeTruthy();
  });
});
