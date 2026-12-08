/**
 * The SAML settings page shows the ACS URL the server's sign-in requests carry, so what an
 * admin registers at the identity provider always matches what the request names.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { getSamlConfig, getFrontendUrl } = vi.hoisted(() => ({
  getSamlConfig: vi.fn(),
  getFrontendUrl: vi.fn(),
}));
vi.mock('../api', () => ({
  AuthConfigApi: { getSamlConfig },
  FrontendUrlApi: { getFrontendUrl },
}));

import { PROVIDER_CONFIGS } from '../constants';

describe('the ACS URL on the SAML settings page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.unstubAllEnvs();
  });

  it("is the server's, even where this page's API address points elsewhere", async () => {
    vi.stubEnv('NEXT_PUBLIC_API_BASE_URL', 'http://api.internal:3000');
    getSamlConfig.mockResolvedValue({ spEntityId: 'pipeshub', acsUrl: 'https://pipeshub.acme.example/api/v1/saml/signIn/callback' });
    getFrontendUrl.mockResolvedValue('https://elsewhere.example');

    const values = await PROVIDER_CONFIGS.samlSso.loadValues();

    expect(values.acsUrl).toBe('https://pipeshub.acme.example/api/v1/saml/signIn/callback');
    // Viewed from another origin than the one to register: the page says so.
    expect(values._acsUrlMismatch).toBe(true);
  });

  it('falls back to the public URL and the callback path when the server gives none', async () => {
    getSamlConfig.mockResolvedValue(null);
    getFrontendUrl.mockResolvedValue(`${window.location.origin}/`);

    const values = await PROVIDER_CONFIGS.samlSso.loadValues();

    expect(values.acsUrl).toBe(`${window.location.origin}/api/v1/saml/signIn/callback`);
    expect(values._acsUrlMismatch).toBe(false);
  });
});
