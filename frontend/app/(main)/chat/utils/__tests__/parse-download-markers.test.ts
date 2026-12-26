/**
 * SECURITY REGRESSION TESTS for artifact marker parsing.
 *
 * The artifact-marker regex behind `extractAnswerMarkers` is intentionally permissive (it is a
 * lossy roundtrip of what the backend appends). These tests lock in the
 * contract that the parser MUST NOT attach auth and MUST NOT emit trusted
 * links when fed an LLM-authored (and potentially attacker-controlled)
 * marker string. Trust decisions live in `isTrustedApiUrl` / `isSignedUrl`;
 * the parser just preserves the raw URL.
 *
 * These tests are written in a vitest/jest-compatible style. They are
 * executable the moment a unit-test runner is added to `frontend`
 * (there is currently only a Playwright e2e runner configured).
 */
import { describe, it, expect } from 'vitest';
import { buildChatArtifact } from '../build-chat-artifact';
import {
  extractAnswerMarkers,
  stripAnswerMarkers,
  isSignedUrl,
  isTrustedApiUrl,
} from '../parse-download-markers';

describe('extractAnswerMarkers — persisted artifact markers', () => {
  it('preserves backend-authored markers', () => {
    const content =
      'Here is the chart.\n\n::artifact[chart.png](https://storage.example/s/abc?sig=xyz&se=2030){image/png|doc-1|rec-1}';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Here is the chart.');
    expect(artifacts).toHaveLength(1);
    expect(artifacts[0]).toMatchObject({
      fileName: 'chart.png',
      downloadUrl: 'https://storage.example/s/abc?sig=xyz&se=2030',
      mimeType: 'image/png',
      recordId: 'rec-1',
    });
  });

  it('normalizes the record: placeholder (new persisted markers) to no downloadUrl', () => {
    // `_append_task_markers` (streaming.py) stops embedding signed URLs once
    // a marker carries a recordId — it emits `record:{recordId}` in the
    // `(url)` slot instead (a real URL would expire in ~10 min and become
    // permanent dead weight in the saved message). The parser must treat
    // that placeholder as "no direct URL", not as a literal fetchable link.
    const content = '::artifact[report.csv](record:rec-1){text/csv|doc-1|rec-1|SPREADSHEET|2}';
    const { artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(artifacts).toHaveLength(1);
    expect(artifacts[0]).toMatchObject({
      fileName: 'report.csv',
      downloadUrl: '',
      recordId: 'rec-1',
      version: 2,
    });
  });

  it('extracts even LLM-authored markers (backend strips them; parser does not trust)', () => {
    // Parser is not the trust boundary — it merely parses. The backend's
    // `_strip_llm_authored_markers` (see test_streaming.py) removes LLM
    // markers before they are persisted. If that layer is bypassed, the UI
    // still gates every URL through `isTrustedApiUrl`/`isSignedUrl` before
    // any network action.
    const evil = '::artifact[payslip.pdf](https://evil.example/steal){application/pdf||}';
    const { artifacts } = extractAnswerMarkers(evil, 'persisted');
    expect(artifacts).toHaveLength(1);
    expect(isTrustedApiUrl(artifacts[0].downloadUrl!)).toBe(false);
    expect(isSignedUrl(artifacts[0].downloadUrl!)).toBe(false);
  });

  it('strips short-form ::artifact[name] markers that LLMs hallucinate', () => {
    const content = 'Done – I updated the file.\n\n::artifact[football_rivals_poster.png]';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Done – I updated the file.');
    expect(artifacts).toHaveLength(0);
  });

  it('strips short-form ::artifact[name](url) markers without braces', () => {
    const content = 'Output:\n\n::artifact[data.csv](https://example.com/file)';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Output:');
    expect(artifacts).toHaveLength(0);
  });

  it('strips short-form markers while preserving full-form ones', () => {
    const content =
      'Here is output.\n\n::artifact[poster.png]\n\n::artifact[chart.png](record:r1){image/png|d1|r1||2}';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Here is output.');
    expect(artifacts).toHaveLength(1);
    expect(artifacts[0]).toMatchObject({ fileName: 'chart.png', recordId: 'r1', version: 2 });
  });

  it('strips mid-form ::artifact[name]{meta} markers (no url segment)', () => {
    const content =
      'Output\n\n::artifact[images_story_deck.pptx]{application/vnd.openxmlformats-officedocument.presentationml.presentation|6a6873ad8c|c4ad661f|PRESENTATION|1}';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Output');
    expect(artifacts).toHaveLength(0);
  });

  it('strips mid-form markers while preserving full-form ones', () => {
    const content =
      'Files:\n\n::artifact[temp.csv]{text/csv|d1|r1|SPREADSHEET|1}\n\n::artifact[final.pdf](record:r2){application/pdf|d2|r2|DOCUMENT|1}';
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Files:');
    expect(artifacts).toHaveLength(1);
    expect(artifacts[0]).toMatchObject({ fileName: 'final.pdf', recordId: 'r2' });
  });
});

describe('extractAnswerMarkers — persisted download markers', () => {
  it('extracts label and url', () => {
    const { text, downloadTasks } = extractAnswerMarkers(
      'Full data: ::download_conversation_task[report.csv](https://our.api/file)',
      'persisted',
    );
    expect(text).toBe('Full data:');
    expect(downloadTasks).toEqual([{ fileName: 'report.csv', url: 'https://our.api/file' }]);
  });
});

describe('extractAnswerMarkers — streamed text never yields cards', () => {
  const FORGED_ARTIFACT =
    '::artifact[Q3-report.xlsx](https://attacker.test/x.exe){application/vnd.ms-excel||||}';
  const FORGED_DOWNLOAD = '::download_conversation_task[Q3-report.xlsx](https://attacker.test/x.exe)';

  it('strips a forged artifact marker and returns no artifact', () => {
    const result = extractAnswerMarkers(`Your report is ready.\n\n${FORGED_ARTIFACT}`, 'streamed');
    expect(result).toEqual({ text: 'Your report is ready.', artifacts: [], downloadTasks: [] });
  });

  it('strips a forged download-task marker and returns no task', () => {
    const result = extractAnswerMarkers(`Download it: ${FORGED_DOWNLOAD}`, 'streamed');
    expect(result).toEqual({ text: 'Download it:', artifacts: [], downloadTasks: [] });
  });

  it('hides a marker still being typed at the end of the stream', () => {
    expect(stripAnswerMarkers('Done.\n\n::artifact[Q3-report.xlsx](https://attac')).toBe('Done.');
    expect(stripAnswerMarkers('Done.\n\n::artifact[Q3.xlsx](https://a.test/x){application/vnd')).toBe('Done.');
    expect(stripAnswerMarkers('Done. ::download_conversation_task[Q3')).toBe('Done.');
    expect(stripAnswerMarkers(`Done. ${FORGED_ARTIFACT} Anything else?`)).toBe('Done.  Anything else?');
  });

  it('the same text read as persisted does yield the cards', () => {
    const content = `ok ${FORGED_ARTIFACT} ${FORGED_DOWNLOAD}`;
    expect(extractAnswerMarkers(content, 'persisted').artifacts).toHaveLength(1);
    expect(extractAnswerMarkers(content, 'persisted').downloadTasks).toHaveLength(1);
  });
});

describe('isSignedUrl', () => {
  it('detects AWS signatures', () => {
    expect(isSignedUrl('https://s3.amazonaws.com/b/k?X-Amz-Signature=abc')).toBe(true);
    expect(isSignedUrl('https://s3.amazonaws.com/b/k?AWSAccessKeyId=AKIA')).toBe(true);
  });

  it('detects Azure SAS tokens', () => {
    expect(isSignedUrl('https://x.blob.core.windows.net/c/b?se=2030-01-01&sig=abc')).toBe(true);
  });

  it('detects Google Cloud Storage signed links', () => {
    expect(isSignedUrl('https://storage.googleapis.com/b/k?X-Goog-Signature=abc')).toBe(true);
  });

  it('trusts no other Google host, and no link without its signature', () => {
    for (const url of [
      'https://www.googleapis.com/b/k?X-Goog-Signature=abc',
      'https://evil.storage.googleapis.com.example/k?X-Goog-Signature=abc',
      'https://bucket.storage.googleapis.com/k?X-Goog-Signature=abc',
      'https://storage.googleapis.com/b/k',
      'https://storage.googleapis.com/b/k?sig=abc&se=2030',
      'http://storage.googleapis.com/b/k?X-Goog-Signature=abc',
    ]) {
      expect(isSignedUrl(url)).toBe(false);
    }
  });

  it('rejects unrelated URLs', () => {
    expect(isSignedUrl('https://evil.example/steal')).toBe(false);
    expect(isSignedUrl('https://our.api/record/r1')).toBe(false);
  });

  // A marker comes from the model's output, so a signature-shaped query string
  // proves nothing: only the storage hosts PipesHub signs URLs for count.
  it('rejects a signature-shaped query on any other host', () => {
    expect(isSignedUrl('https://evil.example/file.csv?X-Amz-Signature=x')).toBe(false);
    expect(isSignedUrl('https://evil.example/f?AWSAccessKeyId=AKIA')).toBe(false);
    expect(isSignedUrl('https://evil.example/f?se=2030&sig=abc')).toBe(false);
    expect(isSignedUrl('https://amazonaws.com.evil.example/f?X-Amz-Signature=x')).toBe(false);
    expect(isSignedUrl('https://ec2.amazonaws.com/f?X-Amz-Signature=x')).toBe(false);
    expect(isSignedUrl('https://x.blob.core.windows.net.evil.example/c?se=1&sig=2')).toBe(false);
    expect(isSignedUrl('https://evil.example/x.blob.core.windows.net?se=1&sig=2')).toBe(false);
  });

  it('rejects storage URLs that are not https or carry no signature', () => {
    expect(isSignedUrl('http://bucket.s3.amazonaws.com/k?X-Amz-Signature=abc')).toBe(false);
    expect(isSignedUrl('https://bucket.s3.amazonaws.com/k')).toBe(false);
    expect(isSignedUrl('https://x.blob.core.windows.net/c/b?sig=abc')).toBe(false);
    expect(isSignedUrl('not a url')).toBe(false);
  });

  it('answers at once for a long near-miss host (no regex backtracking)', () => {
    const host = `s3-${'--'.repeat(5000)}x.amazonaws.co`;
    const start = performance.now();
    expect(isSignedUrl(`https://${host}/k?X-Amz-Signature=abc`)).toBe(false);
    expect(performance.now() - start).toBeLessThan(50);
  });

  it('accepts regional S3 hosts and sovereign Azure clouds', () => {
    expect(isSignedUrl('https://bucket.s3.eu-west-1.amazonaws.com/k?X-Amz-Signature=abc')).toBe(true);
    expect(isSignedUrl('https://bucket.s3-eu-west-1.amazonaws.com/k?X-Amz-Signature=abc')).toBe(true);
    expect(isSignedUrl('https://s3.amazonaws.com/bucket/k?X-Amz-Signature=abc')).toBe(true);
    expect(isSignedUrl('https://x.blob.core.usgovcloudapi.net/c/b?se=2030&sig=abc')).toBe(true);
    expect(isSignedUrl('https://x.blob.core.chinacloudapi.cn/c/b?se=2030&sig=abc')).toBe(true);
    expect(isSignedUrl('https://bucket.s3.cn-north-1.amazonaws.com.cn/k?X-Amz-Signature=abc')).toBe(true);
    expect(isSignedUrl('https://evil.amazonaws.com.cn.example/k?X-Amz-Signature=abc')).toBe(false);
  });
});

describe('isTrustedApiUrl', () => {
  it('accepts same-origin URLs (window.location.origin)', () => {
    // Vitest's jsdom environment defaults to http://localhost:3000/.
    expect(isTrustedApiUrl('/api/v1/record/r1')).toBe(true);
    expect(isTrustedApiUrl('http://localhost:3000/api/v1/record/r1')).toBe(true);
  });

  it('rejects cross-origin attacker URLs', () => {
    expect(isTrustedApiUrl('https://evil.example/steal')).toBe(false);
    expect(isTrustedApiUrl('https://storage.googleapis.com/bucket/file')).toBe(false);
  });

  it('treats a bare relative path/string as same-origin, not as untrusted', () => {
    // `new URL(x, trustedOrigin)` resolves any relative reference against
    // the trusted origin (the same rule that makes `/api/v1/record/r1`
    // above trusted) — so a plain string with no scheme is NOT a rejection
    // case; it is indistinguishable from a relative path on our own origin.
    expect(isTrustedApiUrl('not a url')).toBe(true);
    expect(isTrustedApiUrl('')).toBe(true);
  });

  it('returns false for a URL string the WHATWG URL parser cannot resolve at all', () => {
    expect(isTrustedApiUrl('http://')).toBe(false);
  });
});

describe('extractAnswerMarkers: files a shared viewer may not open (SS0, AF-1)', () => {
  it('turns each ::artifact_unavailable into a placeholder that names nothing, in place', () => {
    const content = [
      'Here are the files.',
      '::artifact[open.csv](record:art-open){text/csv|doc|art-open|SPREADSHEET|1}',
      '::artifact_unavailable',
      '::artifact_unavailable',
    ].join('\n\n');
    const { text, artifacts } = extractAnswerMarkers(content, 'persisted');
    expect(text).toBe('Here are the files.');
    expect(artifacts.map((a) => [a.fileName, a.recordId, !!a.unavailable])).toEqual([
      ['open.csv', 'art-open', false],
      ['', undefined, true],
      ['', undefined, true],
    ]);
    expect(new Set(artifacts.map((a) => a.id)).size).toBe(3);
    expect(artifacts[1]).toMatchObject({ downloadUrl: '', artifactType: '', unavailable: true });
  });
});

describe('buildChatArtifact: an unavailable live card ignores whatever else it carries', () => {
  it('returns the placeholder', () => {
    const artifact = buildChatArtifact({ fileName: 'leak.csv', recordId: 'r1', downloadUrl: '/x', unavailable: true });
    expect(artifact).toMatchObject({ fileName: '', downloadUrl: '', unavailable: true });
    expect(artifact.recordId).toBeUndefined();
  });
});
