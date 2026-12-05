import { describe, it, expect } from 'vitest';
import {
  ACCEPTED_EXTENSIONS,
  ACCEPTED_MIME_TYPES,
  PRESENTATION_MAX_BYTES,
  SUPPORTED_FILE_TYPES,
  attachmentMaxBytes,
  isFileTypeSupported,
  pasteFallbackExtension,
} from '../utils/attachment-file-types';

function makeFile(name: string, type: string): Pick<File, 'type' | 'name'> {
  return { name, type };
}

describe('isFileTypeSupported', () => {
  it('accepts DOCX / XLSX / CSV / TSV by MIME type, and by extension when MIME is empty (Windows)', () => {
    expect(
      isFileTypeSupported(
        makeFile(
          'report.docx',
          'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        ),
      ),
    ).toBe(true);
    expect(
      isFileTypeSupported(
        makeFile(
          'data.xlsx',
          'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        ),
      ),
    ).toBe(true);
    expect(isFileTypeSupported(makeFile('rows.csv', 'text/csv'))).toBe(true);
    expect(isFileTypeSupported(makeFile('rows.tsv', 'text/tab-separated-values'))).toBe(true);
    expect(isFileTypeSupported(makeFile('report.docx', ''))).toBe(true);
  });

  it('rejects unsupported legacy types (.doc / .xls)', () => {
    expect(isFileTypeSupported(makeFile('legacy.doc', 'application/msword'))).toBe(false);
    expect(isFileTypeSupported(makeFile('legacy.xls', 'application/vnd.ms-excel'))).toBe(false);
  });

  it('accepts .pptx and .ppt by MIME type, by an alias, and by extension when MIME is empty', () => {
    const pptx = 'application/vnd.openxmlformats-officedocument.presentationml.presentation';
    expect(isFileTypeSupported(makeFile('deck.pptx', pptx))).toBe(true);
    expect(isFileTypeSupported(makeFile('deck.ppt', 'application/vnd.ms-powerpoint'))).toBe(true);
    expect(isFileTypeSupported(makeFile('deck.ppt', 'application/x-mspowerpoint'))).toBe(true);
    expect(isFileTypeSupported(makeFile('deck.pptx', ''))).toBe(true);
    expect(isFileTypeSupported(makeFile('OLD.PPT', ''))).toBe(true);
  });

  it('still rejects macro decks, shows and Keynote', () => {
    expect(isFileTypeSupported(makeFile('macro.pptm', ''))).toBe(false);
    expect(isFileTypeSupported(makeFile('talk.key', ''))).toBe(false);
    expect(isFileTypeSupported(makeFile('show.pps', ''))).toBe(false);
    expect(isFileTypeSupported(makeFile('template.pot', ''))).toBe(false);
    expect(
      isFileTypeSupported(makeFile('macro.pptm', 'application/vnd.ms-powerpoint.presentation.macroEnabled.12')),
    ).toBe(false);
  });

  it('rejects a show or template the browser labels with the PowerPoint type, as the server does', () => {
    for (const name of ['show.pps', 'template.pot', 'addin.ppa', 'SHOW.PPS']) {
      for (const type of ['application/vnd.ms-powerpoint', 'application/x-mspowerpoint']) {
        expect(isFileTypeSupported(makeFile(name, type)), `${name} ${type}`).toBe(false);
      }
    }
    // The bytes decide which reader runs: a name without an extension, or the other deck extension, is kept.
    expect(isFileTypeSupported(makeFile('deck', 'application/vnd.ms-powerpoint'))).toBe(true);
    expect(isFileTypeSupported(makeFile('deck.pptx', 'application/vnd.ms-powerpoint'))).toBe(true);
  });

  it('lists PowerPoint in the picker accept list and the supported types the toast names', () => {
    const accept = [...Object.keys(ACCEPTED_MIME_TYPES), ...ACCEPTED_EXTENSIONS.map((ext) => `.${ext}`)];
    expect(accept).toContain('.pptx');
    expect(accept).toContain('.ppt');
    expect(accept).toContain('application/vnd.ms-powerpoint');
    expect(SUPPORTED_FILE_TYPES).toContain('PPTX');
    expect(SUPPORTED_FILE_TYPES).toContain('PPT');
  });
});

describe('attachmentMaxBytes', () => {
  it('lets a presentation be 25 MB and keeps every other file at 5 MB', () => {
    expect(PRESENTATION_MAX_BYTES).toBe(25 * 1024 * 1024);
    expect(attachmentMaxBytes(makeFile('deck.pptx', ''))).toBe(25 * 1024 * 1024);
    expect(attachmentMaxBytes(makeFile('deck', 'application/vnd.ms-powerpoint'))).toBe(25 * 1024 * 1024);
    expect(attachmentMaxBytes(makeFile('report.pdf', 'application/pdf'))).toBe(5 * 1024 * 1024);
    expect(attachmentMaxBytes(makeFile('notes.txt', ''))).toBe(5 * 1024 * 1024);
  });
});

describe('pasteFallbackExtension', () => {
  it('names an unnamed paste of every accepted type with an extension the composer accepts', () => {
    for (const type of Object.keys(ACCEPTED_MIME_TYPES)) {
      for (const name of ['', 'image']) {
        const ext = pasteFallbackExtension(makeFile(name, type));
        expect((ACCEPTED_EXTENSIONS as readonly string[]).includes(ext), `${type} "${name}" -> ${ext}`).toBe(true);
        expect(isFileTypeSupported(makeFile(`pasted-1.${ext}`, type)), `${type} -> pasted-1.${ext}`).toBe(true);
      }
    }
  });

  it('names an unnamed PowerPoint paste under any alias a .ppt', () => {
    for (const type of ['application/x-mspowerpoint', 'application/powerpoint', 'application/x-ppt']) {
      expect(pasteFallbackExtension(makeFile('', type)), type).toBe('ppt');
    }
  });
});
