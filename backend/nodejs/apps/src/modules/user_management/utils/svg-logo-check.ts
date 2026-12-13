import { BadRequestError } from '../../../libs/errors/http.errors';

/**
 * Checks an uploaded SVG logo before it is stored and served as image/svg+xml.
 *
 * The file is read in one pass by a small XML scanner, the way a browser's XML
 * parser reads it, instead of by patterns over the raw text: patterns cannot
 * tell a comment from CDATA, a tag from text, or a URL attribute from a label,
 * and lazy ones turn quadratic on unclosed markup. Anything that could run
 * script or load another document is refused; anything the scanner cannot read
 * is refused too, never skipped.
 */

const MAX_BYTES = 10 * 1024 * 1024;
const MAX_CHARACTERS = 1_000_000;
// Each expansion is counted, so a few references to a long entity cannot
// build a string far larger than the upload.
const MAX_EXPANDED_CHARACTERS = 2_000_000;

const REFUSED = {
  script:
    'SVG file contains script tags which are not allowed for security reasons',
  handler:
    'SVG file contains event handlers (onclick, onload, etc.) which are not allowed for security reasons',
  javascript:
    'SVG file contains javascript: protocols which are not allowed for security reasons',
  html: 'SVG file contains data:text/html protocols which are not allowed for security reasons',
  data: 'SVG file contains a data: URL other than a PNG, JPEG, GIF or WebP image, which is not allowed for security reasons',
  embedding:
    'SVG file contains iframe, object, or embed tags which are not allowed for security reasons',
  foreignObject:
    'SVG file contains a foreignObject element (embedded HTML), which is not allowed for security reasons',
  instruction:
    'SVG file contains a processing instruction other than the XML declaration (such as xml-stylesheet), which is not allowed for security reasons',
  attlist:
    'SVG file contains an ATTLIST declaration, which is not allowed for security reasons',
  nestedEntity:
    'SVG file contains an entity declaration built from other entities, which is not allowed for security reasons',
  markupEntity:
    'SVG file contains an entity declaration whose value holds markup, which is not allowed for security reasons',
  uncheckedEntity:
    'SVG file contains an entity declaration that cannot be checked (a parameter or external entity), which is not allowed for security reasons',
  expansion: 'SVG file expands to too much text through its entities',
  encoding: 'SVG file must be UTF-8 encoded',
} as const;

function refuse(message: string): never {
  throw new BadRequestError(message);
}

function malformed(detail: string): never {
  throw new BadRequestError(`SVG file is not well-formed XML: ${detail}`);
}

// Leading zeroes are legal (`&#x0000073;` is `s`), so they are read past.
const REFERENCE = /&(#x0*[0-9a-f]{1,6}|#0*[0-9]{1,7}|[a-z_][\w.:-]{0,199});?/gi;
const REFERENCE_START = /&(?:#|[a-z_:])/i;
const ENTITY_NAME = /^[a-z_][\w.:-]{0,199}$/i;
const XML_PREDEFINED = new Map([
  ['amp', '&'],
  ['lt', '<'],
  ['gt', '>'],
  ['quot', '"'],
  ['apos', "'"],
]);
// HTML-only names, read too in case the logo is ever inlined into a page.
const NAMED_CHARACTERS = new Map([
  ...XML_PREDEFINED,
  ['colon', ':'],
  ['tab', '\t'],
  ['newline', '\n'],
]);
const ENCODING = /\bencoding\s*=\s*["']([^"']*)["']/;
const SCRIPT_ELEMENTS = new Set(['script', 'handler']);
const EMBEDDING_ELEMENTS = new Set(['iframe', 'object', 'embed']);
// Attributes that hold words for people, never a URL or CSS.
const TEXT_ATTRIBUTES = new Set([
  'id',
  'class',
  'title',
  'alt',
  'lang',
  'role',
]);
// A data: URL may carry only a raster picture: an SVG or HTML one is a
// document with scripts of its own.
const UNSAFE_DATA_ANYWHERE =
  /(?:^|;)data:(?!image\/(?:png|jpe?g|gif|webp)[;,])/;
const UNSAFE_DATA_AT_START = /^data:(?!image\/(?:png|jpe?g|gif|webp)[;,])/;
const UNQUOTED_CSS_URL = /url\(([^)]*)/g;
const HEX_DIGIT = /^[0-9a-f]$/i;

const isSpace = (c: string | undefined): boolean =>
  c === ' ' || c === '\t' || c === '\r' || c === '\n';

const localName = (name: string): string =>
  name.slice(name.lastIndexOf(':') + 1).toLowerCase();

function character(code: number): string {
  return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : '\uFFFD';
}

function referencedCharacter(ref: string): string | undefined {
  if (!ref.startsWith('#')) return undefined;
  const hex = ref[1] === 'x' || ref[1] === 'X';
  return character(parseInt(ref.slice(hex ? 2 : 1), hex ? 16 : 10));
}

// The ASCII whitespace and control characters a browser skips inside a scheme.
const asUrl = (text: string): string =>
  // eslint-disable-next-line no-control-regex
  text.replace(/[\x00-\x20\x7f]/g, '').toLowerCase();

/**
 * One CSS escape starting at the backslash at `at`, read as CSS reads it: up
 * to six hex digits and one whitespace after them, a backslash-newline that
 * adds nothing, or the next character as itself. Returns the text and where
 * reading goes on.
 */
function cssEscape(css: string, at: number): [string, number] {
  const next = css[at + 1];
  if (next === undefined) return ['', at + 1];
  if (next === '\n') return ['', at + 2];
  if (!HEX_DIGIT.test(next)) return [next, at + 2];
  let end = at + 1;
  while (end < at + 7 && HEX_DIGIT.test(css[end] ?? '')) end += 1;
  const code = parseInt(css.slice(at + 1, end), 16);
  if (css[end] === ' ' || css[end] === '\t' || css[end] === '\n') end += 1;
  return [character(code), end];
}

// An attribute is read for a scheme anywhere in it (animation values lists
// hold several URLs); a CSS string or url() only at its start.
function checkUrl(url: string, anywhere: boolean): void {
  const holds = (scheme: string): boolean =>
    anywhere ? url.includes(scheme) : url.startsWith(scheme);
  if (holds('javascript:')) refuse(REFUSED.javascript);
  if (holds('data:text/html')) refuse(REFUSED.html);
  if ((anywhere ? UNSAFE_DATA_ANYWHERE : UNSAFE_DATA_AT_START).test(url)) {
    refuse(REFUSED.data);
  }
}

/**
 * Every URL a stylesheet can load: each string (an @import target or a quoted
 * url()) and each unquoted url(), read with comments, line continuations and
 * escapes resolved. Strings and comments are told apart in one pass, so a
 * `/*` inside a string cannot hide what follows it.
 */
function checkCss(source: string): void {
  // CSS reads CRLF, CR and FF as one newline before tokenising.
  const css = source.replace(/\r\n?|\f/g, '\n');
  let plain = '';
  let i = 0;
  while (i < css.length) {
    const c = css[i];
    if (c === '\\') {
      // An escaped quote or slash opens no string or comment.
      const [text, next] = cssEscape(css, i);
      plain += text;
      i = next;
    } else if (c === '/' && css[i + 1] === '*') {
      const end = css.indexOf('*/', i + 2);
      if (end < 0) break;
      i = end + 2;
      plain += ' ';
    } else if (c === '"' || c === "'") {
      // Escapes are read before a quote or newline can end the string.
      let value = '';
      let j = i + 1;
      while (j < css.length && css[j] !== c && css[j] !== '\n') {
        if (css[j] === '\\') {
          const [text, next] = cssEscape(css, j);
          value += text;
          j = next;
        } else {
          value += css[j];
          j += 1;
        }
      }
      checkUrl(asUrl(value), false);
      i = j + 1;
      plain += ' ';
    } else {
      plain += c;
      i += 1;
    }
  }
  for (const [, url] of asUrl(plain).matchAll(UNQUOTED_CSS_URL)) {
    checkUrl(url ?? '', false);
  }
}

class SvgScanner {
  private i = 0;
  private readonly entities = new Map<string, string>();
  private expanded = 0;
  private style: string[] | undefined;
  // A style element nested in another one leaves the outer one's text part
  // of the same stylesheet, so it is checked only when the outer one closes.
  private styleDepth = 0;
  private readonly open: string[] = [];
  private rootClosed = false;

  constructor(private readonly s: string) {}

  scan(): void {
    const s = this.s;
    while (this.i < s.length) {
      const lt = s.indexOf('<', this.i);
      if (lt < 0) break;
      if (lt > this.i) this.text(this.expand(s.slice(this.i, lt)));
      if (s.startsWith('<!--', lt)) {
        this.i = this.after('-->', lt + 4, 'a comment');
      } else if (s.startsWith('<![CDATA[', lt)) {
        this.i = this.after(']]>', lt + 9, 'a CDATA section');
        this.text(s.slice(lt + 9, this.i - 3));
      } else if (s.startsWith('<?', lt)) {
        this.i = this.after('?>', lt + 2, 'a processing instruction');
        this.instruction(s.slice(lt + 2, this.i - 2));
      } else if (s.startsWith('<!DOCTYPE', lt)) {
        this.i = this.doctype(lt + 9);
      } else if (s.startsWith('<!', lt)) {
        malformed('a markup declaration outside the DOCTYPE');
      } else if (s[lt + 1] === '/') {
        this.i = this.after('>', lt + 2, 'an end tag');
        this.endTag(s.slice(lt + 2, this.i - 1).trim());
      } else {
        this.i = this.startTag(lt + 1);
      }
    }
    if (this.style) malformed('a style element is not closed');
    if (this.open.length > 0 || !this.rootClosed) {
      malformed('an element is not closed');
    }
  }

  private after(marker: string, from: number, what: string): number {
    const at = this.s.indexOf(marker, from);
    if (at < 0) malformed(`${what} is not closed`);
    return at + marker.length;
  }

  private skipSpace(i: number): number {
    while (isSpace(this.s[i])) i += 1;
    return i;
  }

  private text(text: string): void {
    this.style?.push(text);
  }

  // Only the XML declaration is read; any other instruction is refused,
  // since a browser applies xml-stylesheet (XSLT included) to a logo opened
  // as a data: URL.
  private instruction(body: string): void {
    const target = body.split(/[ \t\r\n]/, 1)[0];
    if (target !== 'xml') refuse(REFUSED.instruction);
    const encoding = ENCODING.exec(body)?.[1]?.toLowerCase();
    if (encoding && encoding !== 'utf-8' && encoding !== 'us-ascii') {
      refuse(REFUSED.encoding);
    }
  }

  private startTag(from: number): number {
    const s = this.s;
    let i = from;
    while (i < s.length && !isSpace(s[i]) && s[i] !== '>' && s[i] !== '/') {
      i += 1;
    }
    const name = s.slice(from, i);
    if (!name || /[<>"'=&]/.test(name)) malformed('a tag has no readable name');
    if (this.rootClosed) malformed('there is more than one root element');
    const local = localName(name);
    if (SCRIPT_ELEMENTS.has(local)) refuse(REFUSED.script);
    if (EMBEDDING_ELEMENTS.has(local)) refuse(REFUSED.embedding);
    if (local === 'foreignobject') refuse(REFUSED.foreignObject);
    for (;;) {
      i = this.skipSpace(i);
      if (i >= s.length) malformed('a tag is not closed');
      if (s[i] === '>') {
        if (local === 'style') {
          this.style ??= [];
          this.styleDepth += 1;
        }
        this.open.push(name);
        return i + 1;
      }
      if (s[i] === '/' && s[i + 1] === '>') {
        if (this.open.length === 0) this.rootClosed = true;
        return i + 2;
      }
      const start = i;
      while (
        i < s.length &&
        !isSpace(s[i]) &&
        s[i] !== '=' &&
        s[i] !== '>' &&
        s[i] !== '/'
      ) {
        i += 1;
      }
      const attribute = s.slice(start, i);
      i = this.skipSpace(i);
      if (!attribute || s[i] !== '=') malformed('an attribute has no value');
      i = this.skipSpace(i + 1);
      const quote = s[i];
      if (quote !== '"' && quote !== "'") {
        malformed('an attribute value is not quoted');
      }
      const close = s.indexOf(quote, i + 1);
      if (close < 0) malformed('an attribute value is not closed');
      this.attribute(attribute, this.expand(s.slice(i + 1, close)));
      i = close + 1;
    }
  }

  private attribute(name: string, value: string): void {
    const local = localName(name);
    if (local.startsWith('on')) refuse(REFUSED.handler);
    if (TEXT_ATTRIBUTES.has(local) || local.startsWith('aria-')) return;
    checkUrl(asUrl(value), true);
    // Presentation attributes such as fill="url(...)" are CSS too.
    checkCss(value);
  }

  private endTag(name: string): void {
    if (this.open.pop() !== name)
      malformed(`</${name}> closes no open element`);
    if (this.open.length === 0) this.rootClosed = true;
    if (this.style && localName(name) === 'style') {
      this.styleDepth -= 1;
      if (this.styleDepth === 0) {
        checkCss(this.style.join(''));
        this.style = undefined;
      }
    }
  }

  private doctype(from: number): number {
    const s = this.s;
    let i = from;
    for (;;) {
      if (i >= s.length) malformed('the DOCTYPE is not closed');
      const c = s[i];
      if (c === '"' || c === "'") {
        i = this.after(c, i + 1, 'a DOCTYPE literal');
      } else if (c === '[') {
        i = this.subset(i + 1);
      } else if (c === '>') {
        return i + 1;
      } else {
        i += 1;
      }
    }
  }

  private subset(from: number): number {
    const s = this.s;
    let i = from;
    for (;;) {
      i = this.skipSpace(i);
      if (i >= s.length) malformed('the DOCTYPE is not closed');
      if (s[i] === ']') return i + 1;
      if (s.startsWith('<!--', i)) {
        i = this.after('-->', i + 4, 'a comment');
      } else if (s.startsWith('<?', i)) {
        refuse(REFUSED.instruction);
      } else if (s.startsWith('<!ENTITY', i)) {
        i = this.entity(i + 8);
      } else if (s.startsWith('<!ATTLIST', i)) {
        // A default value would add attributes, such as an href, to elements.
        refuse(REFUSED.attlist);
      } else if (
        s.startsWith('<!ELEMENT', i) ||
        s.startsWith('<!NOTATION', i)
      ) {
        i = this.declarationEnd(i + 2);
      } else if (s[i] === '%') {
        refuse(REFUSED.uncheckedEntity);
      } else {
        malformed('the DOCTYPE holds a declaration that cannot be read');
      }
    }
  }

  private declarationEnd(from: number): number {
    const s = this.s;
    let i = from;
    for (;;) {
      if (i >= s.length) malformed('a declaration is not closed');
      const c = s[i];
      if (c === '"' || c === "'") i = this.after(c, i + 1, 'a literal');
      else if (c === '>') return i + 1;
      else i += 1;
    }
  }

  private entity(from: number): number {
    const s = this.s;
    let i = this.skipSpace(from);
    if (s[i] === '%') refuse(REFUSED.uncheckedEntity);
    const start = i;
    while (i < s.length && !isSpace(s[i]) && s[i] !== '>') i += 1;
    const name = s.slice(start, i);
    // Only names the reference reader can match; any other would expand
    // unseen.
    if (!ENTITY_NAME.test(name)) refuse(REFUSED.uncheckedEntity);
    i = this.skipSpace(i);
    const quote = s[i];
    // SYSTEM or PUBLIC: an external entity, which nothing here can read.
    if (!name || (quote !== '"' && quote !== "'")) {
      refuse(REFUSED.uncheckedEntity);
    }
    const close = this.after(quote, i + 1, 'an entity value');
    const raw = s.slice(i + 1, close - 1);
    i = this.skipSpace(close);
    if (s[i] !== '>') refuse(REFUSED.uncheckedEntity);
    // Character references in a value are expanded when it is declared; any
    // reference left after that would nest.
    const value = raw.replace(
      REFERENCE,
      (whole, ref: string) =>
        referencedCharacter(ref) ?? XML_PREDEFINED.get(ref) ?? whole,
    );
    if (REFERENCE_START.test(value)) refuse(REFUSED.nestedEntity);
    // Expanded in content, a value holding markup would add elements.
    if (value.includes('<')) refuse(REFUSED.markupEntity);
    // XML binds the first declaration of a name; later ones are ignored.
    if (!this.entities.has(name)) this.entities.set(name, value);
    return i + 1;
  }

  private expand(text: string): string {
    return text.replace(REFERENCE, (whole, ref: string) => {
      const value =
        referencedCharacter(ref) ??
        this.entities.get(ref) ??
        NAMED_CHARACTERS.get(ref.toLowerCase()) ??
        whole;
      this.expanded += value.length;
      if (this.expanded > MAX_EXPANDED_CHARACTERS) refuse(REFUSED.expansion);
      return value;
    });
  }
}

/**
 * The file as UTF-8 text. A browser decodes a UTF-16 or other non-UTF-8 file
 * by its BOM or declaration, where a UTF-8 reading would hide markup between
 * NULs, so any other encoding is refused.
 */
function utf8Text(buffer: Buffer): string {
  const otherBom =
    (buffer[0] === 0xfe && buffer[1] === 0xff) ||
    (buffer[0] === 0xff && buffer[1] === 0xfe);
  if (otherBom || buffer.includes(0)) refuse(REFUSED.encoding);
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buffer);
  } catch {
    return refuse(REFUSED.encoding);
  }
}

export function checkSvgLogo(buffer: Buffer): void {
  if (buffer.length > MAX_BYTES) {
    refuse('SVG file is too large (max 10MB)');
  }
  const text = utf8Text(buffer);
  if (text.length > MAX_CHARACTERS) {
    refuse('SVG file is too large to check (max 1,000,000 characters)');
  }
  new SvgScanner(text).scan();
}
