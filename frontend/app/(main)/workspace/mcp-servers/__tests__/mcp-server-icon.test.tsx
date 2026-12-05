import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';

vi.mock('@/app/components/ui/MaterialIcon', () => ({
  MaterialIcon: ({ name }: { name: string }) => <span data-icon={name} />,
}));

const UPLOADED = 'data:image/png;base64,iVBORw0KGgo=';
const getLogos = vi.fn(async () => ({ logos: { 'custom-1': UPLOADED } }));
vi.mock('../api', () => ({ McpServersApi: { getLogos: () => getLogos() } }));

import { McpServerIcon } from '../components';
import { ensureMcpLogosLoaded, resetMcpLogos } from '../logo-store';

beforeEach(resetMcpLogos);
afterEach(cleanup);

/** Which logo is shown, by its alt text ("atlassian icon"). */
function logo(ui: React.ReactElement): string | null {
  return render(ui).container.querySelector('img')?.getAttribute('alt') ?? null;
}

/** Path of the shown logo file, so a wrong asset mapping can't pass on alt text alone. */
function logoPath(ui: React.ReactElement): string | null {
  const src = render(ui).container.querySelector('img')?.src;
  return src ? new URL(src, window.location.href).pathname : null;
}

describe('McpServerIcon', () => {
  it("shows a catalog server's own logo", () => {
    expect(logo(<McpServerIcon typeId="atlassian_rovo" name="Atlassian Rovo" />)).toBe('atlassian icon');
    expect(logo(<McpServerIcon typeId="stripe" name="Stripe" />)).toBe('stripe icon');
  });

  it.each(['Airtable', 'Team records'])("shows Airtable's catalog logo for %s", (name) => {
    const { container } = render(<McpServerIcon typeId="airtable" name={name} />);

    const image = container.querySelector('img');
    expect(image?.getAttribute('alt')).toBe('airtable icon');
    const sourcePath = new URL(image?.src ?? '', window.location.href).pathname;
    expect(sourcePath).toBe('/icons/connectors/airtable.svg');
  });

  it("shows Microsoft Learn's own logo, not the broad Microsoft match", () => {
    expect(logo(<McpServerIcon typeId="microsoft_learn" name="Microsoft Learn" />)).toBe('microsoft-learn icon');
  });

  it.each([
    { typeId: 'monday', name: 'monday.com' },
    { typeId: 'monday', name: 'Team tracker' },
    { typeId: null, name: 'monday.com' },
  ])("shows monday.com's logo for $name with type $typeId", ({ typeId, name }) => {
    const { container } = render(<McpServerIcon typeId={typeId} name={name} />);

    const image = container.querySelector('img');
    expect(image?.getAttribute('alt')).toBe('monday icon');
    const sourcePath = new URL(image?.src ?? '', window.location.href).pathname;
    expect(sourcePath).toBe('/icons/connectors/monday.svg');
    expect(image?.style.filter).toBe('');
  });

  it('keeps the MCP mark for an unrelated server named after a weekday', () => {
    const { container } = render(<McpServerIcon name="Monday planning" />);

    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[data-icon="hub"]')).toBeTruthy();
  });

  it('shows the DocuSign, Okta, and HubSpot catalog logos', () => {
    expect(logo(<McpServerIcon typeId="docusign" name="DocuSign" />)).toBe('docusign icon');
    expect(logo(<McpServerIcon typeId="okta" name="Okta" />)).toBe('okta icon');
    expect(logo(<McpServerIcon typeId="hubspot" name="HubSpot" />)).toBe('hubspot icon');
  });

  it('goes by the catalog type when the server was renamed', () => {
    expect(logo(<McpServerIcon typeId="linear" name="Team tracker" />)).toBe('linear icon');
  });

  it.each(['Clay', 'Prospecting workspace'])("shows Clay's catalog logo for %s", (name) => {
    expect(logoPath(<McpServerIcon typeId="clay" name={name} />)).toBe('/icons/connectors/clay.png');
  });

  it('shows Todoist at the catalog asset URL', () => {
    const { container } = render(<McpServerIcon typeId="todoist" name="Todoist" />);
    const image = container.querySelector('img');

    expect(image?.getAttribute('alt')).toBe('todoist icon');
    expect(new URL(image?.getAttribute('src') ?? '', window.location.origin).pathname).toBe('/icons/connectors/todoist.svg');
    expect(image?.style.filter).toBe('');
  });

  it('keeps the Todoist logo when the instance was renamed', () => {
    expect(logo(<McpServerIcon typeId="todoist" name="Personal tasks" />)).toBe('todoist icon');
  });

  it('resolves a custom server named Todoist', () => {
    expect(logo(<McpServerIcon typeId={null} name="Todoist" />)).toBe('todoist icon');
  });

  it('shows the logo of the service a custom server is named after', () => {
    expect(logo(<McpServerIcon typeId={null} name="Notion" />)).toBe('notion icon');
  });

  it("shows Context7's logo", () => {
    expect(logo(<McpServerIcon typeId="context7" name="Context7" />)).toBe('context7 icon');
  });

  it("shows Zoom's catalog logo", () => {
    expect(logo(<McpServerIcon typeId="zoom" name="Zoom" />)).toBe('zoom icon');
  });

  it("shows PayPal's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="paypal" name="PayPal" />)).toBe('paypal icon');
    expect(logo(<McpServerIcon typeId={null} name="PayPal" />)).toBe('paypal icon');
  });

  it("shows Egnyte's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="egnyte" name="Egnyte" />)).toBe('egnyte icon');
    expect(logo(<McpServerIcon typeId={null} name="Egnyte MCP" />)).toBe('egnyte icon');
  });

  it("shows Intercom's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="intercom" name="Intercom" />)).toBe('intercom icon');
    expect(logo(<McpServerIcon typeId={null} name="Intercom MCP" />)).toBe('intercom icon');
    expect(logoPath(<McpServerIcon typeId="intercom" name="Intercom" />)).toBe('/icons/connectors/intercom.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Intercom MCP" />)).toBe('/icons/connectors/intercom.svg');
  });

  it("shows Granola's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="granola" name="Granola" />)).toBe('granola icon');
    expect(logo(<McpServerIcon typeId={null} name="Granola MCP" />)).toBe('granola icon');
    expect(logoPath(<McpServerIcon typeId="granola" name="Granola" />)).toBe('/icons/connectors/granola.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Granola MCP" />)).toBe('/icons/connectors/granola.svg');
  });

  it("shows Fireflies's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="fireflies" name="Fireflies" />)).toBe('fireflies icon');
    expect(logo(<McpServerIcon typeId={null} name="Fireflies MCP" />)).toBe('fireflies icon');
    expect(logoPath(<McpServerIcon typeId="fireflies" name="Fireflies" />)).toBe('/icons/connectors/fireflies.png');
    expect(logoPath(<McpServerIcon typeId={null} name="Fireflies MCP" />)).toBe('/icons/connectors/fireflies.png');
  });

  it("shows Fathom's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="fathom" name="Fathom" />)).toBe('fathom icon');
    expect(logo(<McpServerIcon typeId={null} name="Fathom MCP" />)).toBe('fathom icon');
    expect(logoPath(<McpServerIcon typeId="fathom" name="Fathom" />)).toBe('/icons/connectors/fathom.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Fathom MCP" />)).toBe('/icons/connectors/fathom.svg');
    expect(logo(<McpServerIcon typeId={null} name="Unfathomable Drive" />)).toBe('google-drive icon');
  });

  it("shows Hugging Face's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="huggingface" name="Hugging Face" />)).toBe('huggingface icon');
    expect(logo(<McpServerIcon typeId={null} name="Hugging Face" />)).toBe('huggingface icon');
  });

  it("shows Square's logo, also for a custom server named after it, without matching Squarespace", () => {
    expect(logo(<McpServerIcon typeId="square" name="Square" />)).toBe('square icon');
    expect(logo(<McpServerIcon typeId={null} name="Square" />)).toBe('square icon');
    expect(logoPath(<McpServerIcon typeId="square" name="Square" />)).toBe('/icons/connectors/square.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Square MCP" />)).toBe('/icons/connectors/square.svg');
    expect(logo(<McpServerIcon typeId={null} name="Squarespace" />)).toBeNull();
  });

  it('shows the logo uploaded for a custom server, over the one its name would find', async () => {
    const { container } = render(<McpServerIcon instanceId="custom-1" name="Notion" size={18} />);
    await act(() => ensureMcpLogosLoaded());

    const image = container.querySelector('img');
    expect(image?.getAttribute('src')).toBe(UPLOADED);
    expect(image?.getAttribute('width')).toBe('18');
  });

  it('finds the logo as before for a server with nothing uploaded', async () => {
    const { container } = render(<McpServerIcon instanceId="custom-2" name="Notion" />);
    await act(() => ensureMcpLogosLoaded());

    expect(container.querySelector('img')?.getAttribute('alt')).toBe('notion icon');
  });

  it('keeps the MCP mark for a custom server with no logo, not a stock icon', () => {
    const { container } = render(<McpServerIcon name="Acme internal" />);

    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[data-icon="hub"]')).toBeTruthy();
  });

  it("shows Vercel's logo", () => {
    expect(logo(<McpServerIcon typeId="vercel" name="Vercel" />)).toBe('vercel icon');
  });

  it("shows Zapier's logo", () => {
    expect(logo(<McpServerIcon typeId="zapier" name="Zapier" />)).toBe('zapier icon');
  });

  it("shows Trello's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="trello" name="Trello" />)).toBe('trello icon');
    expect(logo(<McpServerIcon typeId={null} name="Trello" />)).toBe('trello icon');
  });

  it("shows Cloudflare's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="cloudflare" name="Cloudflare" />)).toBe('cloudflare icon');
    expect(logo(<McpServerIcon typeId={null} name="Cloudflare" />)).toBe('cloudflare icon');
  });

  it("shows GitLab's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="gitlab" name="GitLab" />)).toBe('gitlab icon');
    expect(logo(<McpServerIcon typeId={null} name="GitLab" />)).toBe('gitlab icon');
  });

  it("shows PostHog's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="posthog" name="PostHog" />)).toBe('posthog icon');
    expect(logo(<McpServerIcon typeId={null} name="PostHog" />)).toBe('posthog icon');
  });

  it("shows Lucid's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="lucid" name="Lucid" />)).toBe('lucid icon');
    expect(logo(<McpServerIcon typeId={null} name="Lucid" />)).toBe('lucid icon');
  });

  it("shows Miro's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="miro" name="Miro" />)).toBe('miro icon');
    expect(logo(<McpServerIcon typeId={null} name="Miro" />)).toBe('miro icon');
  });

  it("shows Canva's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="canva" name="Canva" />)).toBe('canva icon');
    expect(logoPath(<McpServerIcon typeId="canva" name="Canva" />)).toBe('/icons/connectors/canva.svg');
    expect(logo(<McpServerIcon typeId={null} name="Canva" />)).toBe('canva icon');
  });

  it("shows Instantly's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="instantly" name="Instantly" />)).toBe('instantly icon');
    expect(logo(<McpServerIcon typeId={null} name="Instantly MCP" />)).toBe('instantly icon');
    expect(logoPath(<McpServerIcon typeId="instantly" name="Instantly" />)).toBe('/icons/connectors/instantly.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Instantly MCP" />)).toBe('/icons/connectors/instantly.svg');
  });

  it("shows Smartlead's logo, also for a custom server named after it", () => {
    expect(logo(<McpServerIcon typeId="smartlead" name="Smartlead" />)).toBe('smartlead icon');
    expect(logo(<McpServerIcon typeId={null} name="Smartlead MCP" />)).toBe('smartlead icon');
    expect(logoPath(<McpServerIcon typeId="smartlead" name="Smartlead" />)).toBe('/icons/connectors/smartlead.png');
    expect(logoPath(<McpServerIcon typeId={null} name="Smartlead MCP" />)).toBe('/icons/connectors/smartlead.png');
  });

  it('shows the Apollo logo for catalog instances and matching custom servers', () => {
    expect(logoPath(<McpServerIcon typeId="apollo" name="Sales research" />)).toBe('/icons/connectors/apollo.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Apollo MCP" />)).toBe('/icons/connectors/apollo.svg');
  });

  it('shows the Zapmail logo for catalog instances and matching custom servers', () => {
    expect(logoPath(<McpServerIcon typeId="zapmail" name="Cold email" />)).toBe('/icons/connectors/zapmail.svg');
    expect(logoPath(<McpServerIcon typeId={null} name="Zapmail MCP" />)).toBe('/icons/connectors/zapmail.svg');
  });
});
