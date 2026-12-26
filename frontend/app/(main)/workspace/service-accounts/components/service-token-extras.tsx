'use client';

import type { ServiceToken } from '../types';

/** More of what a new service token is minted with, and whether it is ready to mint. */
export interface ServiceTokenMintExtrasValue {
  fields: Record<string, unknown>;
  ready: boolean;
}

export const NO_MINT_EXTRAS: ServiceTokenMintExtrasValue = { fields: {}, ready: true };

export interface ServiceTokenMintExtrasProps {
  serviceAccountId: string;
  /** Called on mount and on every change. */
  onChange: (value: ServiceTokenMintExtrasValue) => void;
}

/** Extension point: more of the mint form, above its buttons. None here. */
export function ServiceTokenMintExtras(_props: ServiceTokenMintExtrasProps) {
  return null;
}

export interface ServiceTokenRowExtrasProps {
  serviceAccountId: string;
  token: ServiceToken;
  /** The token as the server now has it. */
  onTokenChange: (token: ServiceToken) => void;
  onRefresh: () => void;
}

/** Extension point: more for one listed token, below it. None here. */
export function ServiceTokenRowExtras(_props: ServiceTokenRowExtrasProps) {
  return null;
}
