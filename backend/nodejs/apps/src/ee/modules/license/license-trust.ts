// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

/**
 * PipesHub's license signing public keys, as PEM blocks. A build with a key
 * here trusts only these, so a license can only come from PipesHub. Image
 * builds write them here with docker/pin-license-keys.js, from the build
 * argument PIPESHUB_LICENSE_PUBLIC_KEYS (the release workflow passes the
 * repository variable of that name); it rewrites this line and the one below
 * by their exact text. A release without the variable fails once
 * LICENSE_ENFORCED is on; until then it keeps these lines and warns. A build
 * with no key here reads PIPESHUB_LICENSE_PUBLIC_KEY.
 */
export const BUILT_IN_LICENSE_PUBLIC_KEYS: readonly string[] = [];

/** The image build sets this to false, so an image never reads a key from env. */
export const LICENSE_KEY_FROM_ENV: boolean = true;
