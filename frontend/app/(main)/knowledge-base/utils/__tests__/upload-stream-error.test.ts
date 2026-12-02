import { describe, expect, it } from 'vitest';
import { uploadStreamErrorMessage } from '../upload-stream-error';

const FALLBACK = 'Upload failed on the server';

describe('uploadStreamErrorMessage', () => {
  it.each([
    ['a Node `{ message }` frame', { message: 'Storage quota reached for this collection' }],
    ['an `{ error: "…" }` frame', { error: 'Storage quota reached for this collection' }],
    ['an `{ error: { message } }` frame', { error: { code: 'QUOTA', message: 'Storage quota reached for this collection' } }],
  ])('reads %s', (_case, frame) => {
    expect(uploadStreamErrorMessage(frame, FALLBACK)).toBe('Storage quota reached for this collection');
  });

  it.each([
    ['no frame', undefined],
    ['an empty frame', {}],
    ['text that reads as code', { error: "KeyError: 'kb_id'" }],
    ['a blank message', { message: '  ' }],
  ])('falls back for %s', (_case, frame) => {
    expect(uploadStreamErrorMessage(frame, FALLBACK)).toBe(FALLBACK);
  });
});
