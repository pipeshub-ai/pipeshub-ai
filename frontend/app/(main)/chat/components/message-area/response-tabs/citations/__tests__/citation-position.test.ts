import { describe, it, expect } from 'vitest';
import type { CitationApiResponse } from '@/chat/types';
import type { StreamingCitationData } from '../types';
import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';

// The server names a row's sheet and a deck's slide; the preview needs both to open at the right place.
const row = {
  recordName: 'stock.xlsx', recordId: 'r1', connector: 'KB', recordType: 'FILE', extension: 'xlsx',
  mimeType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', previewRenderable: true,
  orgId: 'o1', recordVersion: 0, blockNum: [9], sheetName: 'Stock', sheetNum: 2,
};
const slide = { ...row, recordId: 'r2', extension: 'pptx', blockNum: [4], pageNum: [3], slideNumber: 3, sheetName: undefined, sheetNum: undefined };

describe('a citation keeps its sheet and slide', () => {
  it('from a saved answer', () => {
    const raw = [row, slide].map((metadata, i) => ({
      citationId: `c${i}`,
      citationData: { _id: `c${i}`, content: 'x', chunkIndex: i + 1, citationType: 'vectordb|document', metadata },
    })) as unknown as CitationApiResponse[];
    const { citations } = buildCitationMapsFromApi(raw);
    expect(citations.c0).toMatchObject({ sheetName: 'Stock', sheetNum: 2, blockNum: [9] });
    expect(citations.c1).toMatchObject({ slideNumber: 3, pageNum: [3] });
    expect(citations.c1.sheetName).toBeUndefined();
  });

  it('while streaming', () => {
    const raw = [row, slide].map((metadata, i) => ({ content: 'x', chunkIndex: i + 1, citationType: 'vectordb|document', metadata })) as unknown as StreamingCitationData[];
    const { citations } = buildCitationMapsFromStreaming(raw);
    expect(citations['streaming-1']).toMatchObject({ sheetName: 'Stock', sheetNum: 2 });
    expect(citations['streaming-2']).toMatchObject({ slideNumber: 3 });
  });

  it('names a slide by its slide number even when its page number differs or is missing', () => {
    const raw = [
      { citationId: 'a', citationData: { _id: 'a', content: 'x', chunkIndex: 1, citationType: 'v', metadata: { ...slide, pageNum: [2], slideNumber: 3 } } },
      { citationId: 'b', citationData: { _id: 'b', content: 'x', chunkIndex: 2, citationType: 'v', metadata: { ...slide, pageNum: [null], slideNumber: 4 } } },
    ] as unknown as CitationApiResponse[];
    const { citations } = buildCitationMapsFromApi(raw);
    expect([citations.a.pageNum, citations.a.slideNumber]).toEqual([[3], 3]);
    expect([citations.b.pageNum, citations.b.slideNumber]).toEqual([[4], 4]);
    const streamed = buildCitationMapsFromStreaming([{ content: 'x', chunkIndex: 1, citationType: 'v', metadata: { ...slide, pageNum: [2], slideNumber: 3 } }] as unknown as StreamingCitationData[]);
    expect(streamed.citations['streaming-1'].pageNum).toEqual([3]);
  });

  it('drops a malformed sheet or slide rather than open the wrong place', () => {
    const raw = [{ citationId: 'c', citationData: { _id: 'c', content: 'x', chunkIndex: 1, citationType: 'v', metadata: { ...row, sheetName: '', sheetNum: 0, slideNumber: 'three' } } }] as unknown as CitationApiResponse[];
    const c = buildCitationMapsFromApi(raw).citations.c;
    expect([c.sheetName, c.sheetNum, c.slideNumber]).toEqual([undefined, undefined, undefined]);
  });
});
