import assert from 'node:assert/strict';
import { describe, it } from 'vitest';
import { normalizeUrlInputOnBlur, getUrlValidationError } from '../url-field.ts';

describe('normalizeUrlInputOnBlur', () => {
  it('returns empty for whitespace-only input', () => {
    assert.equal(normalizeUrlInputOnBlur('   '), '');
  });

  it('prepends https for bare host', () => {
    assert.equal(normalizeUrlInputOnBlur('example.com'), 'https://example.com');
    assert.equal(normalizeUrlInputOnBlur('example.com/foo'), 'https://example.com/foo');
  });

  it('leaves http and https URLs unchanged', () => {
    assert.equal(normalizeUrlInputOnBlur('http://a.com'), 'http://a.com');
    assert.equal(normalizeUrlInputOnBlur('HTTPS://a.com/path'), 'HTTPS://a.com/path');
  });

  it('does not prepend https to other URI schemes', () => {
    assert.equal(normalizeUrlInputOnBlur('ftp://files.example/'), 'ftp://files.example/');
  });

  it('prepends https for a bare host with a port', () => {
    assert.equal(normalizeUrlInputOnBlur('jira.example.com:8443'), 'https://jira.example.com:8443');
    assert.equal(normalizeUrlInputOnBlur('localhost:8080'), 'https://localhost:8080');
    assert.equal(normalizeUrlInputOnBlur('confluence:8090/wiki'), 'https://confluence:8090/wiki');
    assert.equal(normalizeUrlInputOnBlur('git.example.com:8443?a=1'), 'https://git.example.com:8443?a=1');
  });
});

describe('getUrlValidationError', () => {
  it('returns null for empty values', () => {
    assert.equal(getUrlValidationError(''), null);
    assert.equal(getUrlValidationError('  '), null);
  });

  it('accepts bare hosts and paths after implicit https', () => {
    assert.equal(getUrlValidationError('example.com'), null);
    assert.equal(getUrlValidationError('https://example.com'), null);
    assert.equal(getUrlValidationError('http://example.com'), null);
  });

  it('accepts a bare host with a port', () => {
    assert.equal(getUrlValidationError('jira.example.com:8443'), null);
    assert.equal(getUrlValidationError('localhost:8080/path'), null);
  });

  it('returns a code for unparseable garbage', () => {
    const msg = getUrlValidationError(':::');
    assert.equal(msg, 'url');
  });

  it('rejects non-http(s) schemes', () => {
    assert.equal(getUrlValidationError('javascript:alert(1)'), 'urlProtocol');
    assert.equal(getUrlValidationError('data:text/html,hi'), 'urlProtocol');
    assert.equal(getUrlValidationError('ftp://example.com/'), 'urlProtocol');
  });

  it('rejects schemes whose body starts with digits', () => {
    for (const value of ['javascript:1', 'data:123', 'mailto:123/x', 'urn:123', 'tel:12345']) {
      assert.equal(normalizeUrlInputOnBlur(value), value);
      assert.equal(getUrlValidationError(value), 'urlProtocol');
    }
  });
});
