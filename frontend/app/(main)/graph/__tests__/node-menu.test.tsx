import type React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { NodeMenu } from '../components/node-menu';

afterEach(cleanup);

const items = (spy = vi.fn()) => [
  { key: 'toggle', icon: 'unfold_more', label: 'Expand', onClick: () => spy('expand') },
  { key: 'zoom', icon: 'zoom_in', label: 'Zoom to node', onClick: () => spy('zoom') },
];

const ui = (node: React.ReactNode) => render(<Theme>{node}</Theme>);

describe('the node menu', () => {
  it('lists what can be done with the node, and an item runs its action', () => {
    const spy = vi.fn();
    ui(<NodeMenu x={40} y={30} label="Level-A" items={items(spy)} onClose={vi.fn()} />);
    expect(screen.getByRole('menu', { name: 'Level-A' })).toBeTruthy();
    expect(screen.getAllByRole('menuitem').map((el) => el.textContent)).toEqual(expect.arrayContaining(['Expand', 'Zoom to node']));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Zoom to node' }));
    expect(spy).toHaveBeenCalledWith('zoom');
  });

  it('closes on Escape and on a click elsewhere, not on a click inside', () => {
    const onClose = vi.fn();
    ui(<NodeMenu x={0} y={0} label="n" items={items()} onClose={onClose} />);
    fireEvent.mouseDown(screen.getByRole('menuitem', { name: 'Expand' }));
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.mouseDown(document.body);
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(2);
  });
});
