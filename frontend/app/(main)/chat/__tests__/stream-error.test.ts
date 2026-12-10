import { describe, expect, it } from 'vitest';
import '@/lib/__tests__/test-i18n';
import i18n from 'i18next';
import { StreamError } from '@/lib/api/stream-errors';
import {
  ChatStreamError,
  failedRowText,
  MCP_SERVER_CONFIG_MISSING,
  mcpConfigMissingDetails,
  NO_RESPONSE_CODE,
  streamErrorInfo,
} from '../stream-error';
import { admissionRefusalText, DurableAdmissionError } from '../harness-errors';

describe('streamErrorInfo', () => {
  it('keeps the code and details of a server error', () => {
    expect(streamErrorInfo(new ChatStreamError('x', 'mcp_server_config_missing', { servers: [] }))).toEqual({
      code: 'mcp_server_config_missing',
      details: { servers: [] },
      source: 'run',
    });
  });

  it('UX-06: a refused turn keeps its code as an admission, and one that never reached the server says so', () => {
    expect(streamErrorInfo(new DurableAdmissionError('HTTP_AGENT_HARNESS_SESSION_ERASED'))).toEqual({
      code: 'HTTP_AGENT_HARNESS_SESSION_ERASED',
      source: 'admission',
    });
    expect(streamErrorInfo(new DurableAdmissionError(null))).toEqual({ code: NO_RESPONSE_CODE, source: 'admission' });
  });

  it('has nothing for an error without a code', () => {
    expect(streamErrorInfo(new ChatStreamError('x'))).toBeUndefined();
    expect(streamErrorInfo(new Error('x'))).toBeUndefined();
  });
});

describe('mcpConfigMissingDetails', () => {
  const server = { instanceId: 'inst-1', name: 'GitHub', problem: 'not_connected', authMode: 'oauth', sharedCredential: false };

  it('reads what the backend sends', () => {
    expect(
      mcpConfigMissingDetails({
        code: MCP_SERVER_CONFIG_MISSING,
        details: { agentId: 'a-1', serviceAccount: false, servers: [server] },
      }),
    ).toEqual({ agentId: 'a-1', serviceAccount: false, servers: [server] });
  });

  it('ignores other errors', () => {
    expect(mcpConfigMissingDetails({ code: 'stream_error', details: { servers: [server] } })).toBeNull();
    expect(mcpConfigMissingDetails(undefined)).toBeNull();
  });

  it('does not trust the shape', () => {
    expect(mcpConfigMissingDetails({ code: MCP_SERVER_CONFIG_MISSING })).toBeNull();
    expect(mcpConfigMissingDetails({ code: MCP_SERVER_CONFIG_MISSING, details: { servers: 'x' } })).toBeNull();
    expect(
      mcpConfigMissingDetails({
        code: MCP_SERVER_CONFIG_MISSING,
        details: { servers: [null, { name: 'no id' }, { instanceId: 'i', problem: 'exploded' }] },
      }),
    ).toBeNull();
  });

  it('drops bad fields and keeps the server', () => {
    const parsed = mcpConfigMissingDetails({
      code: MCP_SERVER_CONFIG_MISSING,
      details: {
        serviceAccount: 'yes',
        servers: [{ instanceId: 'inst-2', problem: 'not_found', authMode: 'telepathy', sharedCredential: 1 }],
      },
    });
    expect(parsed).toEqual({
      agentId: undefined,
      serviceAccount: false,
      servers: [{ instanceId: 'inst-2', name: 'inst-2', problem: 'not_found', authMode: undefined, sharedCredential: false }],
    });
  });
});

describe('E3: failedRowText', () => {
  const never = () => false;
  const server = (message: string, code?: string) => new StreamError(message, 403, code, { serverText: true });

  it("keeps the server's readable refusal whatever its code (D2)", () => {
    expect(failedRowText(server('This agent is not shared with you.', 'FORBIDDEN'), 'Generic', never)).toBe('This agent is not shared with you.');
    expect(failedRowText(server('You can only send 20 messages a minute.'), 'Generic', never)).toBe('You can only send 20 messages a minute.');
  });

  it('reads technical server text as the generic line, unless the extension knows its code', () => {
    expect(failedRowText(server("KeyError: 'orgId'", 'X'), 'Generic', never)).toBe('Generic');
    expect(failedRowText(server("KeyError: 'orgId'", 'X'), 'Generic', (code) => code === 'X')).toBe("KeyError: 'orgId'");
  });

  it('keeps text the app wrote, and an empty error is the generic line', () => {
    expect(failedRowText(new StreamError('PipesHub is busy right now.', 429), 'Generic', never)).toBe('PipesHub is busy right now.');
    expect(failedRowText(new Error(''), 'Generic', never)).toBe('Generic');
    expect(failedRowText('nope', 'Generic', never)).toBe('Generic');
  });
});

describe('E3: admissionRefusalText for a code this build has no words for', () => {
  const failed = () => i18n.t('chatStream.admission.failed');

  it("says the server's readable message", () => {
    expect(admissionRefusalText('HTTP_AGENT_HARNESS_SOMETHING_NEW', null, 'Agent runs are paused while billing is updated.')).toBe(
      'Agent runs are paused while billing is updated.',
    );
    expect(new DurableAdmissionError('HTTP_AGENT_HARNESS_SOMETHING_NEW', null, 403, 'Agent runs are paused.').message).toBe('Agent runs are paused.');
  });

  it('falls back to the generic refusal without one', () => {
    expect(admissionRefusalText('HTTP_AGENT_HARNESS_SOMETHING_NEW')).toBe(failed());
    expect(admissionRefusalText('HTTP_AGENT_HARNESS_SOMETHING_NEW', null, '  ')).toBe(failed());
  });

  it("keeps this build's own words for a code it knows", () => {
    expect(admissionRefusalText('HTTP_AGENT_HARNESS_VIEWER_READ_ONLY', null, 'Server words')).toBe(i18n.t('chatStream.admission.readOnly'));
  });
});
