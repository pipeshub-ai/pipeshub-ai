/**
 * A stored failure reason can speak to the person who added the file. Anyone else reads the line named for it: told
 * "you", another reader would take it for themselves. None is named by default.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import type { TFunction } from 'i18next';
import enUS from '@/lib/i18n/locales/en-US.json';
import { indexingReasonFor, isSpokenToUploader, setReasonsSpokenToUploader } from '../indexing-reason';

const t = ((key: string, options?: { name?: string }) =>
  options?.name ? `t(${key}, ${options.name})` : `t(${key})`) as unknown as TFunction;
const FOR_OTHERS = { unnamed: 'kb.reasonForOthers', named: 'kb.reasonForOthersNamed' };

const TO_YOU = 'You have no access to the folder this came from, so this file was not indexed. Ask an admin for access, then reindex.';
const ANYONE = 'Unsupported file type';

afterEach(() => setReasonsSpokenToUploader(undefined));

describe('indexingReasonFor, with no reason named', () => {
  it('leaves every reason as stored, for every reader', () => {
    expect(indexingReasonFor(TO_YOU, t)).toBe(TO_YOU);
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: true })).toBe(TO_YOU);
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: false, uploaderName: 'Ana' })).toBe(TO_YOU);
    expect(indexingReasonFor(ANYONE, t)).toBe(ANYONE);
    expect(isSpokenToUploader(TO_YOU)).toBe(false);
    expect(indexingReasonFor(undefined, t)).toBeUndefined();
    expect(indexingReasonFor(null, t)).toBeNull();
  });
});

describe('indexingReasonFor, with a reason that speaks to the uploader', () => {
  beforeEach(() => setReasonsSpokenToUploader(new Map([[TO_YOU, FOR_OTHERS]])));

  it('tells other readers the line named for it, not the words meant for the uploader', () => {
    expect(indexingReasonFor(TO_YOU, t)).toBe('t(kb.reasonForOthers)');
  });

  it('names the uploader to other readers when the name is known', () => {
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: false, uploaderName: ' Ana ' })).toBe('t(kb.reasonForOthersNamed, Ana)');
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: false, uploaderName: '  ' })).toBe('t(kb.reasonForOthers)');
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: false, uploaderName: null })).toBe('t(kb.reasonForOthers)');
  });

  it('keeps the words written for the uploader, for the uploader', () => {
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: true })).toBe(TO_YOU);
    expect(indexingReasonFor(TO_YOU, t, { readerIsUploader: true, uploaderName: 'Ana' })).toBe(TO_YOU);
  });

  it('knows which reasons are written for the uploader', () => {
    expect(isSpokenToUploader(TO_YOU)).toBe(true);
    expect(isSpokenToUploader(` ${TO_YOU} `)).toBe(true);
    expect(isSpokenToUploader(ANYONE)).toBe(false);
    expect(isSpokenToUploader(null)).toBe(false);
  });

  it('leaves every other reason as stored: they are true for any reader', () => {
    expect(indexingReasonFor(ANYONE, t)).toBe(ANYONE);
    expect(indexingReasonFor('constructor', t)).toBe('constructor');
    expect(indexingReasonFor(undefined, t)).toBeUndefined();
    expect(indexingReasonFor(null, t)).toBeNull();
  });

  it('matches a reason with space around it', () => {
    expect(indexingReasonFor(`  ${TO_YOU}\n`, t)).toBe('t(kb.reasonForOthers)');
  });

  it('names none again once the default is restored', () => {
    setReasonsSpokenToUploader(undefined);
    expect(indexingReasonFor(TO_YOU, t)).toBe(TO_YOU);
  });
});

describe('indexingReasonFor, with the wait for parsing capacity', () => {
  const WAIT = 'Waiting for parsing capacity. Indexing continues automatically.';

  it('reads in the reader\'s language, for every reader', () => {
    expect(indexingReasonFor(WAIT, t)).toBe('t(kb.indexingStatus.waitingForParsingCapacity)');
    expect(indexingReasonFor(`  ${WAIT}`, t, { readerIsUploader: true })).toBe('t(kb.indexingStatus.waitingForParsingCapacity)');
  });

  it('leaves other reasons as stored', () => {
    expect(indexingReasonFor('Waiting for something else', t)).toBe('Waiting for something else');
  });
});

describe('indexingReasonFor, with indexing stopped by hand', () => {
  it('does not tell the reader of a repository file to reindex that one file, which is refused', () => {
    const stored = 'Indexing of this file was stopped by an administrator. Reindex it to start again.';
    expect(indexingReasonFor(stored, t)).toBe('t(kb.indexingStatus.stoppedByAdmin)');
    expect(enUS.kb.indexingStatus.stoppedByAdmin).toContain('whole repository');
    // The words are the server's: a change there must be made here too.
    const server = readFileSync(join(process.cwd(), '../backend/python/app/utils/user_errors.py'), 'utf8');
    expect(server).toContain(`INDEXING_STOPPED = "${stored}"`);
  });
});

describe('indexingReasonFor, with a file too large for the AI model', () => {
  it("reads in the reader's language, in the server's words", () => {
    // The key's English text is what the server stores, whose lines are wrapped in the source.
    const stored = enUS.kb.indexingStatus.tooLargeForModel;
    expect(indexingReasonFor(stored, t)).toBe('t(kb.indexingStatus.tooLargeForModel)');
    const server = readFileSync(join(process.cwd(), '../backend/python/app/utils/user_errors.py'), 'utf8');
    expect(server.replace(/"\n\s*"/g, '')).toContain(`"${stored}"`);
  });
});
