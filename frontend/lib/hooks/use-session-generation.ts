'use client';

import { useSyncExternalStore } from 'react';
import { onSessionEnd, sessionGeneration } from '@/lib/api/session-cache';

/**
 * A number that changes when the account or organization does. As a component's `key` it drops everything typed,
 * picked or held in component state, which an in-place switch would otherwise leave on screen.
 */
export const useSessionGeneration = (): number =>
  useSyncExternalStore(onSessionEnd, sessionGeneration, sessionGeneration);
