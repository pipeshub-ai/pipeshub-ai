import { describe, it, expect } from 'vitest';
import { decideDesktopGate } from '../desktop-mode';

describe('decideDesktopGate', () => {
  it('local mode always goes to the local start screen, whatever server URL was saved', () => {
    expect(decideDesktopGate({ mode: 'local', localAvailable: true }, true)).toBe('local');
    expect(decideDesktopGate({ mode: 'local', localAvailable: true }, false)).toBe('local');
  });

  it('first run with no server configured asks which mode to use', () => {
    expect(decideDesktopGate({ mode: null, localAvailable: true }, false)).toBe('choose');
  });

  it('an existing install (server URL acknowledged, no mode yet) keeps working unchanged', () => {
    expect(decideDesktopGate({ mode: null, localAvailable: true }, true)).toBe('ready');
    expect(decideDesktopGate({ mode: 'remote', localAvailable: true }, true)).toBe('ready');
  });

  it('remote mode without a saved server asks for the server URL', () => {
    expect(decideDesktopGate({ mode: 'remote', localAvailable: true }, false)).toBe('setup');
  });

  it('a build without the local server never offers the choice: it asks for the server URL', () => {
    expect(decideDesktopGate({ mode: null, localAvailable: false }, false)).toBe('setup');
    expect(decideDesktopGate({ mode: null, localAvailable: false }, true)).toBe('ready');
  });

  it('a shell without the desktop bridge asks for the server URL, as before', () => {
    expect(decideDesktopGate(null, false)).toBe('setup');
    expect(decideDesktopGate(null, true)).toBe('ready');
  });
});
