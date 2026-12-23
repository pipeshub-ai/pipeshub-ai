import { expect } from 'chai';
import {
  HEADER_REQUEST_ID,
  ENVELOPE_REQUEST_ID,
  NO_CONTEXT,
  sanitizeRootId,
  runWithRequestContext,
  getRequestContext,
  getRootId,
  newSystemRoot,
  newAnonRoot,
  currentDisplayId,
  injectRequestHeaders,
  injectEnvelope,
  injectEnvelopeText,
  HEADER_MCP_RELAY,
  withoutUserId,
  currentChannel,
  contextFromEnvelope,
} from '../../../src/libs/context/request-context';

describe('request-context', () => {
  // ---------------------------------------------------------------------------
  // sanitizeRootId — client-controlled ids land verbatim in logs
  // ---------------------------------------------------------------------------
  describe('sanitizeRootId', () => {
    it('returns undefined for empty/nullish input', () => {
      expect(sanitizeRootId(undefined)).to.equal(undefined);
      expect(sanitizeRootId(null)).to.equal(undefined);
      expect(sanitizeRootId('')).to.equal(undefined);
    });

    it('preserves the allowed charset', () => {
      const raw = 'User_42.svc:abc-DEF';
      expect(sanitizeRootId(raw)).to.equal(raw);
    });

    it('strips CR/LF to prevent log-line forging', () => {
      expect(sanitizeRootId('abc\r\nFAKE LOG LINE')).to.equal('abcFAKELOGLINE');
    });

    it('strips other unsafe characters', () => {
      expect(sanitizeRootId('a b/c@d#e')).to.equal('abcde');
    });

    it('collapses an all-unsafe string to undefined', () => {
      expect(sanitizeRootId('@@@ ///')).to.equal(undefined);
    });

    it('truncates to the max length', () => {
      const out = sanitizeRootId('a'.repeat(250));
      expect(out).to.equal('a'.repeat(64));
    });

    it('preserves a full frontend id (<objectId>-<nanoid>) uncut', () => {
      // 24-char ObjectId + '-' + 21-char nanoid = 46 chars, under the 64 cap.
      const frontendId = '6a3992e0a771842adbf1039f-ZgUvzvsipDj0C_kjKwhMj';
      expect(frontendId.length).to.equal(46);
      expect(sanitizeRootId(frontendId)).to.equal(frontendId);
    });
  });

  // ---------------------------------------------------------------------------
  // AsyncLocalStorage binding
  // ---------------------------------------------------------------------------
  describe('channel', () => {
    const PASSED = 'x-pipeshub-origin-channel';
    it("is the caller's, and travels on headers and envelopes", () => {
      runWithRequestContext(
        { rootId: 'web-1', client: { channel: 'mcp' } },
        () => {
          expect(currentChannel()).to.equal('mcp');
          expect(injectRequestHeaders({})[PASSED]).to.equal('mcp');
          expect(
            (injectEnvelope({}) as Record<string, unknown>).channel,
          ).to.equal('mcp');
        },
      );
      runWithRequestContext({ rootId: 'anon-1' }, () => {
        expect(currentChannel()).to.equal(undefined);
        expect(injectRequestHeaders({})).to.not.have.property(PASSED);
      });
      expect(
        contextFromEnvelope({ requestId: 'r', channel: 'sdk' }).originChannel,
      ).to.equal('sdk');
      expect(
        contextFromEnvelope({ requestId: 'r', channel: 'bogus' }).originChannel,
      ).to.equal(undefined);
    });

    it('machine work has no channel (its sys- id says so), and system is never accepted', () => {
      runWithRequestContext({ rootId: 'sys-sweep-1' }, () => {
        expect(currentChannel()).to.equal(undefined);
        expect(injectRequestHeaders({})).to.not.have.property(PASSED);
        expect(injectEnvelope({})).to.not.have.property('channel');
      });
      expect(
        contextFromEnvelope({ requestId: 'r', channel: 'system' }).originChannel,
      ).to.equal(undefined);
    });

    it("a proxied caller's own channel header is replaced by the request's", () => {
      runWithRequestContext(
        { rootId: 'web-1', client: { channel: 'web' } },
        () => {
          expect(injectRequestHeaders({ [PASSED]: 'system' })[PASSED]).to.equal(
            'web',
          );
        },
      );
      runWithRequestContext({ rootId: 'sys-1' }, () => {
        expect(injectRequestHeaders({ [PASSED]: 'sdk' })).to.not.have.property(
          PASSED,
        );
      });
    });

    it('a passed-on channel names the log channel, never the usage classification', () => {
      runWithRequestContext(
        { rootId: 'web-1', client: { channel: 'api' }, originChannel: 'sdk' },
        () => {
          expect(currentChannel()).to.equal('sdk');
          expect(injectRequestHeaders({})[PASSED]).to.equal('sdk');
          // the header usage classification reads is never forwarded
          expect(injectRequestHeaders({})).to.not.have.property(
            'x-pipeshub-channel',
          );
        },
      );
    });
  });

  describe('withoutUserId', () => {
    const user = '6a1b2c3d4e5f6a7b8c9d0e1f';
    const nano = 'V1StGXR8_Z5jdHi6B-myT';
    it('takes the user id out of an older client id', () => {
      expect(withoutUserId(`${user}-${nano}`)).to.equal(`web-${nano}`);
      expect(withoutUserId(`prelogin-${nano}`)).to.equal(`web-${nano}`);
      expect(withoutUserId(`sdk-py-${user}-${'f'.repeat(32)}`)).to.equal(
        `sdk-py-${'f'.repeat(32)}`,
      );
      expect(withoutUserId(`mcp-${user}-${nano}`)).to.equal(`mcp-${nano}`);
    });
    it('leaves every other id alone', () => {
      for (const id of [
        `web-${nano}`,
        'sys-crawl-0123abcd',
        'anon-0123abcd',
        `${user}-short`,
        'client-id-1',
      ]) {
        expect(withoutUserId(id)).to.equal(id);
      }
    });
  });

  describe('runWithRequestContext / getRequestContext / getRootId', () => {
    it('returns undefined when called outside any context', () => {
      expect(getRequestContext()).to.equal(undefined);
      expect(getRootId()).to.equal(undefined);
    });

    it('binds the context for the duration of fn', () => {
      const result = runWithRequestContext({ rootId: 'root-1' }, () => {
        expect(getRequestContext()).to.deep.equal({ rootId: 'root-1' });
        expect(getRootId()).to.equal('root-1');
        return 'ok';
      });
      expect(result).to.equal('ok');
    });

    it('does not leak the context after fn returns', () => {
      runWithRequestContext({ rootId: 'root-1' }, () => undefined);
      expect(getRootId()).to.equal(undefined);
    });

    it('propagates across an awaited async subtree', async () => {
      await runWithRequestContext({ rootId: 'root-async' }, async () => {
        await Promise.resolve();
        expect(getRootId()).to.equal('root-async');
      });
    });

    it('keeps nested contexts isolated', () => {
      runWithRequestContext({ rootId: 'outer' }, () => {
        runWithRequestContext({ rootId: 'inner' }, () => {
          expect(getRootId()).to.equal('inner');
        });
        expect(getRootId()).to.equal('outer');
      });
    });
  });

  // ---------------------------------------------------------------------------
  // newSystemRoot
  // ---------------------------------------------------------------------------
  describe('newSystemRoot', () => {
    it('mints a unique sys-prefixed id each call', () => {
      const a = newSystemRoot();
      const b = newSystemRoot();
      expect(a).to.not.equal(b);
      expect(a).to.match(/^sys-[a-f0-9]{32}$/);
    });
  });

  // ---------------------------------------------------------------------------
  // newAnonRoot
  // ---------------------------------------------------------------------------
  describe('newAnonRoot', () => {
    it('mints a unique anon-prefixed id matching Python new_anon_root', () => {
      const a = newAnonRoot();
      const b = newAnonRoot();
      expect(a).to.not.equal(b);
      expect(a).to.match(/^anon-[a-f0-9]{32}$/);
    });

    it('survives sanitizeRootId unchanged (safe charset, under cap)', () => {
      const id = newAnonRoot();
      expect(sanitizeRootId(id)).to.equal(id);
    });
  });

  // ---------------------------------------------------------------------------
  // currentDisplayId
  // ---------------------------------------------------------------------------
  describe('currentDisplayId', () => {
    it('returns the placeholder when there is no context', () => {
      expect(currentDisplayId()).to.equal(NO_CONTEXT);
    });

    it('returns the root id without a suffix', () => {
      runWithRequestContext({ rootId: 'root-1' }, () => {
        expect(currentDisplayId()).to.equal('root-1');
      });
    });
  });

  // ---------------------------------------------------------------------------
  // injectRequestHeaders — returns a copy, never mutates; the root id always wins
  // ---------------------------------------------------------------------------
  describe('injectRequestHeaders', () => {
    it('returns a copy unchanged when there is no context', () => {
      const original = { 'content-type': 'application/json' };
      const out = injectRequestHeaders(original);
      expect(out).to.deep.equal(original);
      expect(out).to.not.equal(original);
    });

    it('defaults to an empty object', () => {
      expect(injectRequestHeaders()).to.deep.equal({});
    });

    it('adds the request id when a context is bound', () => {
      runWithRequestContext({ rootId: 'root-9' }, () => {
        const out = injectRequestHeaders({});
        expect(out[HEADER_REQUEST_ID]).to.equal('root-9');
      });
    });

    // Callers copy the inbound headers: the client's raw id must not reach the service in place of the sanitised root.
    it('replaces a request id already in the headers, in any case, with the root', () => {
      runWithRequestContext({ rootId: 'rqbad' }, () => {
        for (const name of ['x-request-id', 'X-Request-ID']) {
          const out = injectRequestHeaders({
            [name]: 'rq bad!',
            authorization: 'Bearer t',
          });
          expect(out).to.deep.equal({
            [HEADER_REQUEST_ID]: 'rqbad',
            authorization: 'Bearer t',
          });
        }
      });
    });

    it('keeps a request id already in the headers when there is no context', () => {
      expect(injectRequestHeaders({ 'X-Request-Id': 'sys-1' })).to.deep.equal({
        'X-Request-Id': 'sys-1',
      });
    });

    it('does not overwrite a relay header the caller set', () => {
      runWithRequestContext({ rootId: 'root-9', mcpRelay: 'relay-1' }, () => {
        expect(
          injectRequestHeaders({ [HEADER_MCP_RELAY]: 'own' })[HEADER_MCP_RELAY],
        ).to.equal('own');
      });
    });

    it('adds the /mcp relay header when the context has one', () => {
      runWithRequestContext({ rootId: 'root-9', mcpRelay: 'relay-1' }, () => {
        expect(injectRequestHeaders({})[HEADER_MCP_RELAY]).to.equal('relay-1');
      });
      runWithRequestContext({ rootId: 'root-9' }, () => {
        expect(injectRequestHeaders({})).to.not.have.property(HEADER_MCP_RELAY);
      });
    });

    it('does not mutate the caller object', () => {
      runWithRequestContext({ rootId: 'root-9' }, () => {
        const original: Record<string, string> = {};
        injectRequestHeaders(original);
        expect(original).to.deep.equal({});
      });
    });
  });

  // ---------------------------------------------------------------------------
  // injectEnvelope — returns a copy, never mutates, never clobbers
  // ---------------------------------------------------------------------------
  describe('injectEnvelopeText', () => {
    it('adds the request id inside unsigned JSON text and keeps it text', () => {
      const text = JSON.stringify({ eventType: 'e', payload: { a: 1 } });
      runWithRequestContext({ rootId: 'web-row' }, () => {
        const out = injectEnvelopeText(text);
        expect(out).to.be.a('string');
        expect(JSON.parse(out as string)).to.include({ requestId: 'web-row', eventType: 'e' });
      });
    });

    it('a consumer reads the id back from the text, and the value it hands on stays text', () => {
      const text = runWithRequestContext({ rootId: 'web-row' }, () =>
        injectEnvelopeText(JSON.stringify({ eventType: 'e', payload: {} })),
      ) as string;
      expect(contextFromEnvelope(text).rootId).to.equal('web-row');
      expect(contextFromEnvelope('not json').rootId).to.match(/^anon-/);
      expect(text).to.be.a('string');
    });

    it('leaves text that is not a JSON object, a non-string, or text outside a context as it is', () => {
      runWithRequestContext({ rootId: 'web-row' }, () => {
        expect(injectEnvelopeText('not json')).to.equal('not json');
        expect(injectEnvelopeText('[1,2]')).to.equal('[1,2]');
        expect(injectEnvelopeText(7)).to.equal(7);
      });
      const text = JSON.stringify({ payload: {} });
      expect(injectEnvelopeText(text)).to.equal(text);
    });
  });

  describe('injectEnvelope', () => {
    it('returns the message unchanged when there is no context', () => {
      const msg = { recordId: 'r1' };
      const out = injectEnvelope(msg);
      expect(out).to.equal(msg);
    });

    it('adds the request id without mutating the input', () => {
      runWithRequestContext({ rootId: 'root-7' }, () => {
        const msg = { recordId: 'r1' };
        const out = injectEnvelope(msg);
        expect((out as Record<string, unknown>)[ENVELOPE_REQUEST_ID]).to.equal(
          'root-7',
        );
        expect(out).to.not.equal(msg);
        expect(msg).to.not.have.property(ENVELOPE_REQUEST_ID);
      });
    });

    it('does not overwrite an existing request id', () => {
      runWithRequestContext({ rootId: 'root-7' }, () => {
        const out = injectEnvelope({ [ENVELOPE_REQUEST_ID]: 'preexisting' });
        expect(out[ENVELOPE_REQUEST_ID]).to.equal('preexisting');
      });
    });
  });
});
