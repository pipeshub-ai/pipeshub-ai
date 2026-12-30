/**
 * A PDF of `pages` pages for real pdf.js tests. Each page has its own content stream of about `contentBytes` (a few
 * drawing ops and one long comment, so the operator list stays small), so each page's bytes sit in their own chunks.
 * `pageStart(n)` and `pageEnd(n)` give where page n's content stream lies in the file.
 */
export function buildPagedPdf(pages: number, contentBytes: number): Uint8Array & { pageStart(n: number): number; pageEnd(n: number): number } {
  const enc = new TextEncoder();
  const parts: Uint8Array[] = [];
  const offsets: number[] = [];
  const spans: Array<[number, number]> = [];
  let pos = 0;
  const push = (s: string | Uint8Array) => {
    const b = typeof s === 'string' ? enc.encode(s) : s;
    parts.push(b);
    pos += b.length;
  };
  const obj = (n: number, body: string) => {
    offsets[n] = pos;
    push(`${n} 0 obj\n${body}\nendobj\n`);
  };
  push('%PDF-1.4\n');
  // Objects: 1 catalog, 2 page tree, then per page i (0-based) a page 3+2i and its content 4+2i.
  const kids = Array.from({ length: pages }, (_, i) => `${3 + 2 * i} 0 R`).join(' ');
  obj(1, '<< /Type /Catalog /Pages 2 0 R >>');
  obj(2, `<< /Type /Pages /Kids [${kids}] /Count ${pages} >>`);
  const ops = '0 0 m 10 10 l S\n';
  for (let i = 0; i < pages; i++) {
    obj(3 + 2 * i, `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents ${4 + 2 * i} 0 R /Resources << >> >>`);
    const commentLen = Math.max(0, contentBytes - ops.length - 2);
    const comment = new Uint8Array(commentLen + 2);
    comment[0] = 0x25; // %
    comment.fill(0x78, 1, commentLen + 1);
    comment[commentLen + 1] = 0x0a;
    offsets[4 + 2 * i] = pos;
    push(`${4 + 2 * i} 0 obj\n<< /Length ${ops.length + comment.length} >>\nstream\n`);
    const start = pos;
    push(ops);
    push(comment);
    spans[i + 1] = [start, pos];
    push('\nendstream\nendobj\n');
  }
  const count = 3 + 2 * pages;
  const xref = pos;
  let x = `xref\n0 ${count}\n0000000000 65535 f \n`;
  for (let i = 1; i < count; i++) x += `${String(offsets[i]).padStart(10, '0')} 00000 n \n`;
  push(`${x}trailer\n<< /Size ${count} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);
  const out = new Uint8Array(pos) as Uint8Array & { pageStart(n: number): number; pageEnd(n: number): number };
  let o = 0;
  for (const p of parts) {
    out.set(p, o);
    o += p.length;
  }
  out.pageStart = (n) => spans[n][0];
  out.pageEnd = (n) => spans[n][1];
  return out;
}
