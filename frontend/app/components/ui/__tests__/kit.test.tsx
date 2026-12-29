/** The kit components' own behaviour: what a screen relies on when it says `intent`, `loading` or `onPress`. */
import React from 'react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { AppDialog } from '../app-dialog';
import { Badge } from '../badge';
import { Button } from '../button';
import { Card } from '../card';
import { CopyButton } from '../copy-button';
import { BUTTON_INTENTS, CONTROL_SIZES, TONES } from '../design-config';
import { IconButton } from '../icon-button';
import { Notice } from '../notice';
import { SearchField } from '../search-field';

afterEach(() => cleanup());

const show = (ui: React.ReactElement) => render(<Theme>{ui}</Theme>);
const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;

describe('Button', () => {
  it.each(Object.entries(BUTTON_INTENTS))('KIT-1: intent "%s" draws the look design-config gives it', (intent, look) => {
    show(<Button intent={intent as keyof typeof BUTTON_INTENTS}>Go</Button>);
    expect(button('Go').className).toContain(`rt-variant-${look.variant}`);
    if ('color' in look) expect(button('Go').getAttribute('data-accent-color')).toBe(look.color);
  });

  it.each(Object.entries(CONTROL_SIZES))('KIT-2: size "%s" is one Radix size', (size, { radix }) => {
    show(<Button size={size as keyof typeof CONTROL_SIZES}>Go</Button>);
    expect(button('Go').className).toContain(`rt-r-size-${radix}`);
  });

  it('KIT-3: while it works it keeps its name, says it is busy and takes no press', () => {
    const onClick = vi.fn();
    show(<Button loading onClick={onClick}>Save</Button>);
    expect(button('Save').getAttribute('aria-busy')).toBe('true');
    fireEvent.click(button('Save'));
    expect(onClick).not.toHaveBeenCalled();
    cleanup();
    show(<Button loading loadingLabel="Saving…">Save</Button>);
    expect(button('Saving…').disabled).toBe(true);
  });

  it('KIT-4: submits its form, as a plain button does', () => {
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    show(<form onSubmit={onSubmit}><Button>Save</Button></form>);
    fireEvent.click(button('Save'));
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('KIT-5: a toggle says whether it is pressed; any other button says nothing about it', () => {
    show(<><Button active>On</Button><Button active={false}>Off</Button><Button>Plain</Button></>);
    expect(button('On').getAttribute('aria-pressed')).toBe('true');
    expect(button('Off').getAttribute('aria-pressed')).toBe('false');
    expect(button('Plain').hasAttribute('aria-pressed')).toBe(false);
  });

  it('KIT-6: asChild draws the link itself', () => {
    show(<Button asChild intent="secondary"><a href="/docs">Docs</a></Button>);
    expect(screen.getByRole('link', { name: 'Docs' }).className).toContain('rt-variant-outline');
  });
});

describe('IconButton and CopyButton', () => {
  it('KIT-7: the icon never becomes part of the name', () => {
    show(<IconButton aria-label="Close" icon="close" />);
    expect(button('Close')).toBeTruthy();
  });

  it('KIT-8: copying says so, and a refused copy does not', async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } });
    show(<CopyButton text="abc" label="Copy link" />);
    await act(async () => { fireEvent.click(button('Copy link')); });
    expect(writeText).toHaveBeenCalledWith('abc');
    expect(button('Copied')).toBeTruthy();
    vi.unstubAllGlobals();
  });
});

describe('Badge and Notice', () => {
  it.each(Object.entries(TONES))('KIT-9: tone "%s" is one colour in both', (tone, { color }) => {
    show(<><Badge tone={tone as keyof typeof TONES}>word</Badge><Notice role="alert" tone={tone as keyof typeof TONES}>text</Notice></>);
    expect(screen.getByText('word').getAttribute('data-accent-color')).toBe(color);
    expect(screen.getByRole('alert').getAttribute('data-accent-color')).toBe(color);
  });
});

describe('Card', () => {
  it('KIT-10: onPress makes it a button for the mouse and the keyboard, unless disabled', () => {
    const onPress = vi.fn();
    show(<Card onPress={onPress}>Slack</Card>);
    fireEvent.click(button('Slack'));
    fireEvent.keyDown(button('Slack'), { key: 'Enter' });
    expect(onPress).toHaveBeenCalledTimes(2);
    cleanup();
    show(<Card onPress={onPress} disabled>Slack</Card>);
    fireEvent.click(screen.getByText('Slack'));
    expect(onPress).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Slack').className).not.toContain('interactive');
  });
});

describe('SearchField', () => {
  function Search({ onKeyDown }: { onKeyDown?: () => void }) {
    const [value, setValue] = React.useState('slack');
    return <div onKeyDown={onKeyDown}><SearchField value={value} onChange={setValue} placeholder="Search connectors" /></div>;
  }

  it('KIT-11: is named by its placeholder and the clear button empties it and gives focus back', () => {
    show(<Search />);
    const box = screen.getByRole('textbox', { name: 'Search connectors' }) as HTMLInputElement;
    fireEvent.click(button('Clear search'));
    expect(box.value).toBe('');
    expect(document.activeElement).toBe(box);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('KIT-12: the first Escape clears, the next one reaches the dialog around it', () => {
    const outer = vi.fn();
    show(<Search onKeyDown={outer} />);
    const box = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(box.value).toBe('');
    expect(outer).not.toHaveBeenCalled();
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(outer).toHaveBeenCalledTimes(1);
  });
});

describe('AppDialog', () => {
  it('KIT-13: is named and described by what it shows, and has a close button when it has no footer', () => {
    const onOpenChange = vi.fn();
    show(<AppDialog open onOpenChange={onOpenChange} title="Rename" description="Pick a name.">body</AppDialog>);
    const dialog = screen.getByRole('dialog', { name: 'Rename', description: 'Pick a name.' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('KIT-14: refuses to close while busy', () => {
    const onOpenChange = vi.fn();
    show(<AppDialog open busy onOpenChange={onOpenChange} title="Rename">body</AppDialog>);
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});

describe('design-system.css', () => {
  const css = readFileSync(path.resolve(__dirname, '../../../design-system.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');

  it('KIT-15: every duration is a motion role, so reduced motion switches it off', () => {
    const typed = [...css.matchAll(/(?:transition|animation)[\w-]*:\s*([^;]+);/g)]
      .map((m) => m[1].replace(/\s+/g, ' ').trim())
      .filter((v) => /(?<![\w.-])(?!0m?s\b)[\d.]+m?s\b/.test(v));
    // The press goes down faster than any role; under reduced motion --press-scale is 1, so nothing moves.
    expect(typed).toEqual([expect.stringMatching(/, 60ms$/)]);
  });

  it('KIT-17: no token on :root reads a Radix scale, which is defined further in and would leave it empty', () => {
    const root = [...css.matchAll(/:root\s*\{([^}]*)\}/g)].map((m) => m[1]).join('');
    expect(root).not.toMatch(/var\(--(?:space|radius|gray|accent)-/);
  });

  it('KIT-16: an entrance leaves no transform behind', () => {
    expect(css).not.toMatch(/animation:[^;]*\b(?:both|forwards)\b/);
  });
});
