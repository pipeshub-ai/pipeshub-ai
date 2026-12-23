import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { ErrorBoundary, ErrorFallback } from '@/app/components/ui/error-boundary';
import { announceRenderError, onRenderError } from '../render-errors';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const boom = new Error('boom');
function Bomb(): React.ReactNode {
  throw boom;
}

let stop: (() => void) | undefined;
beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  stop?.();
  stop = undefined;
  cleanup();
  vi.restoreAllMocks();
});

describe('render errors', () => {
  it('a boundary with its own fallback announces the error it caught', () => {
    const heard = vi.fn();
    stop = onRenderError(heard);
    render(<ErrorBoundary fallback={() => <p>own fallback</p>}><Bomb /></ErrorBoundary>);
    expect(screen.getByText('own fallback')).toBeTruthy();
    expect(heard).toHaveBeenCalledWith(boom);
  });

  it('a boundary with the shared fallback announces it once, not twice', () => {
    const heard = vi.fn();
    stop = onRenderError(heard);
    const error = new Error('once');
    const Throws = (): React.ReactNode => {
      throw error;
    };
    render(<Theme><ErrorBoundary><Throws /></ErrorBoundary></Theme>);
    expect(heard).toHaveBeenCalledTimes(1);
    expect(heard).toHaveBeenCalledWith(error);
  });

  it('a thrown string is announced once too, and again when it is thrown later', () => {
    const now = vi.spyOn(Date, 'now').mockReturnValue(1_000_000);
    const heard = vi.fn();
    stop = onRenderError(heard);
    const Throws = (): React.ReactNode => {
      throw 'text';
    };
    const page = () => render(<Theme><ErrorBoundary><Throws /></ErrorBoundary></Theme>);
    page();
    expect(heard).toHaveBeenCalledTimes(1);
    now.mockReturnValue(1_001_000);
    page();
    expect(heard).toHaveBeenCalledTimes(2);
  });

  it('two strings thrown side by side are announced once each', () => {
    const heard = vi.fn();
    stop = onRenderError(heard);
    for (const thrown of ['left', 'right', 'left', 'right']) announceRenderError(thrown);
    expect(heard.mock.calls).toEqual([['left'], ['right']]);
  });

  it('0 and -0 are different values, each announced once', () => {
    const heard = vi.fn();
    stop = onRenderError(heard);
    for (const thrown of [0, -0, 0, -0]) announceRenderError(thrown);
    expect(heard.mock.calls).toEqual([[0], [-0]]);
  });

  it('the page-level fallback Next renders announces it', () => {
    const heard = vi.fn();
    stop = onRenderError(heard);
    const error = new Error('page');
    render(<Theme><ErrorFallback error={error} reset={() => {}} /></Theme>);
    expect(heard).toHaveBeenCalledWith(error);
  });

  it('a listener that throws does not stop the others, and one that left hears nothing', () => {
    const left = vi.fn();
    onRenderError(left)();
    const stopThrowing = onRenderError(() => {
      throw new Error('listener');
    });
    const heard = vi.fn();
    stop = onRenderError(heard);
    expect(() => announceRenderError(new Error('x'))).not.toThrow();
    stopThrowing();
    expect(heard).toHaveBeenCalledTimes(1);
    expect(left).not.toHaveBeenCalled();
  });

  it('with nobody listening the fallback shows as before', () => {
    render(<Theme><ErrorFallback error={new Error('quiet')} reset={() => {}} /></Theme>);
    expect(screen.getByRole('alert')).toBeTruthy();
  });
});
