import { describe, expect, it } from 'vitest';
import { getConnectorIconConfig, resolveConnectorType } from '../ConnectorIcon';

describe('resolveConnectorType', () => {
  it('gives API action groups the API icon', () => {
    expect(resolveConnectorType('api_action:0123456789abcdef0123456789abcdef')).toBe('api');
    expect(resolveConnectorType('api')).toBe('api');
  });

  it('leaves app slugs to their own icons', () => {
    expect(resolveConnectorType('jira')).toBe('jira');
    expect(resolveConnectorType('docusign')).toBe('docusign');
    expect(resolveConnectorType('okta')).toBe('okta');
    expect(resolveConnectorType('zoom')).toBe('zoom');
    expect(resolveConnectorType('paypal')).toBe('paypal');
    expect(resolveConnectorType('PayPal')).toBe('paypal');
    expect(resolveConnectorType('gitlab')).toBe('gitlab');
    expect(resolveConnectorType('GitLab')).toBe('gitlab');
    expect(resolveConnectorType('egnyte')).toBe('egnyte');
    expect(resolveConnectorType('intercom')).toBe('intercom');
    expect(resolveConnectorType('granola')).toBe('granola');
    expect(resolveConnectorType('fireflies')).toBe('fireflies');
    expect(resolveConnectorType('fathom')).toBe('fathom');
    expect(resolveConnectorType('canva')).toBe('canva');
    expect(resolveConnectorType('Canva MCP')).toBe('canva');
    expect(resolveConnectorType('instantly')).toBe('instantly');
    expect(resolveConnectorType('Instantly')).toBe('instantly');
    expect(resolveConnectorType('smartlead')).toBe('smartlead');
    expect(resolveConnectorType('Smartlead')).toBe('smartlead');
  });

  it('matches named MCP services as whole words only', () => {
    expect(resolveConnectorType('Fathom MCP')).toBe('fathom');
    expect(resolveConnectorType('Instantly MCP')).toBe('instantly');
    expect(resolveConnectorType('Smartlead MCP')).toBe('smartlead');
    expect(resolveConnectorType('my-fireflies-server')).toBe('fireflies');
    expect(resolveConnectorType('my-instantly-server')).toBe('instantly');
    expect(resolveConnectorType('my-smartlead-server')).toBe('smartlead');
    expect(resolveConnectorType('Unfathomable Drive')).toBe('google-drive');
    expect(resolveConnectorType('Intercomm')).toBe('generic');
    expect(resolveConnectorType('Smartleader')).toBe('generic');
  });

  it('prefers Smartlead Inbox and Dropbox over the broader Box match', () => {
    expect(resolveConnectorType('Smartlead Inbox')).toBe('smartlead');
    expect(resolveConnectorType('Box')).toBe('box');
    expect(resolveConnectorType('Dropbox')).toBe('dropbox');
  });

  it('maps the bare Google toolset slugs to their logos', () => {
    expect(resolveConnectorType('docs')).toBe('google-docs');
    expect(resolveConnectorType('sheets')).toBe('google-sheets');
    expect(resolveConnectorType('Docs')).toBe('google-docs');
    expect(resolveConnectorType('drive')).toBe('google-drive');
  });

  it('maps the bare Meet, Forms and Slides connector names, but not names containing them', () => {
    expect(resolveConnectorType('Meet')).toBe('google-meet');
    expect(resolveConnectorType('Forms')).toBe('google-forms');
    expect(resolveConnectorType('Slides')).toBe('google-slides');
    expect(resolveConnectorType('Platforms')).toBe('generic');
    expect(resolveConnectorType('Zoho Forms')).toBe('generic');
    expect(resolveConnectorType('Microsoft Forms')).toBe('sharepoint');
  });

  it('gives custom sources an icon of their own, by type and by connector name', () => {
    expect(resolveConnectorType('Custom Source')).toBe('custom-source');
    expect(resolveConnectorType('CUSTOM SOURCE')).toBe('custom-source');
    expect(resolveConnectorType('customsource')).toBe('custom-source');
    expect(resolveConnectorType('Custom Source GitHub feed')).toBe('custom-source');
    expect(resolveConnectorType('GitHub Custom Source')).toBe('github');
    expect(getConnectorIconConfig('Custom Source').svg).toBe('/icons/connectors/customsource.svg');
  });

  it('maps Vercel MCP servers to the Vercel logo', () => {
    expect(resolveConnectorType('vercel')).toBe('vercel');
    expect(resolveConnectorType('Vercel MCP')).toBe('vercel');
  });
});
