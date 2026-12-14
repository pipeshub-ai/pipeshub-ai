import 'reflect-metadata';
import { expect } from 'chai';
import { existsSync } from 'fs';
import path from 'path';
import vm from 'vm';
import { createApiDocsRouter } from '../../../src/modules/api-docs/docs.routes';

// The docs page is one HTML string with its script inline, so a syntax error there only shows in a browser.
// Run that script in a VM and call its helpers directly.
describe('API docs page script', () => {
  let page: Record<string, any>;
  let html = '';

  before(() => {
    const router = createApiDocsRouter({ get: () => ({}) } as any);
    const layer = (router as any).stack.find((l: any) => l.route?.path === '*');
    layer.route.stack[0].handle(
      {},
      {
        send: (body: string) => {
          html = body;
        },
      },
    );
    const script = html.slice(
      html.lastIndexOf('<script>') + '<script>'.length,
      html.lastIndexOf('</script>'),
    );

    page = {
      document: {
        addEventListener: () => undefined,
        getElementById: () => null,
      },
      window: { location: { origin: 'http://pipeshub.test' } },
      localStorage: { getItem: () => null },
      console,
      performance,
    };
    vm.createContext(page);
    vm.runInContext(script, page);
  });

  describe('renderMarkdown', () => {
    it('escapes HTML in the text instead of rendering it', () => {
      const html = page.renderMarkdown(
        '<img src=x onerror=alert(1)> and <script>alert(1)</script>',
      );
      expect(html).to.not.include('<img');
      expect(html).to.not.include('<script');
      expect(html).to.include('&lt;img src=x onerror=alert(1)&gt;');
    });

    it('links only http(s), relative and fragment targets', () => {
      expect(
        page.renderMarkdown('[docs](https://docs.pipeshub.com)'),
      ).to.include('<a href="https://docs.pipeshub.com"');
      expect(page.renderMarkdown('[x](javascript:alert(1))')).to.not.include(
        '<a ',
      );
    });

    it('keeps quotes from breaking out of a link attribute', () => {
      expect(page.renderMarkdown('[x](/a"onmouseover="alert(1))')).to.not.match(
        /href="[^"]*"onmouseover/,
      );
    });

    it('renders paragraphs, bullet lists with continuation lines, and bold', () => {
      const html = page.renderMarkdown(
        '**Rules:**\n- `email`: Required\n- `password`: only for\n  demo personas\n\nAfter.',
      );
      expect(html).to.equal(
        '<p><strong>Rules:</strong></p>' +
          '<ul><li><code>email</code>: Required</li><li><code>password</code>: only for demo personas</li></ul>' +
          '<p>After.</p>',
      );
    });

    it('does not format inside code spans or fenced code', () => {
      expect(page.renderMarkdown('`**not bold**`')).to.equal(
        '<p><code>**not bold**</code></p>',
      );
      expect(page.renderMarkdown('```json\n{"a": "<b>"}\n```')).to.equal(
        '<pre><code>{&quot;a&quot;: &quot;&lt;b&gt;&quot;}</code></pre>',
      );
    });

    it('turns headings into sub-headings of the page', () => {
      expect(page.renderMarkdown('## Authentication')).to.equal(
        '<h4>Authentication</h4>',
      );
    });
  });

  describe('generateExample', () => {
    it('builds the body from properties when a oneOf/anyOf only constrains them', () => {
      const example = page.generateExample({
        type: 'object',
        required: ['email'],
        properties: {
          email: { type: 'string', example: 'john@company.com' },
          role: { type: 'string', enum: ['admin', 'member'] },
          password: { type: 'string' },
        },
        anyOf: [
          { not: { required: ['password'] } },
          { properties: { email: { pattern: '@demo$' } } },
        ],
      });
      expect(example).to.deep.equal({
        email: 'john@company.com',
        role: 'admin',
      });
    });

    it('keeps every field when none is required or documented', () => {
      expect(
        page.generateExample({
          type: 'object',
          properties: { name: { type: 'string' }, size: { type: 'integer' } },
        }),
      ).to.deep.equal({ name: 'string', size: 0 });
    });
  });

  describe('code examples', () => {
    it('show a placeholder host, not the host serving the docs', () => {
      expect(page.exampleBaseUrl()).to.equal('https://your-pipeshub-host');
    });

    it('show the base URL the reader typed in Try It', () => {
      const { getElementById } = page.document;
      page.document.getElementById = (id: string) =>
        id === 'baseUrlInput' ? { value: 'https://pipeshub.example.com/' } : null;
      try {
        expect(page.exampleBaseUrl()).to.equal('https://pipeshub.example.com');
      } finally {
        page.document.getElementById = getElementById;
      }
    });
  });

  it('does not call the service health endpoints', () => {
    expect(html).to.not.include('/api/v1/health');
  });

  it('links the OpenAPI spec download from the header', () => {
    expect(html).to.include('href="/api/v1/docs/openapi.yaml" download="pipeshub-openapi.yaml"');
  });

  it('writes JSON as a Python literal without touching strings', () => {
    expect(page.toPython({ a: true, b: null, c: 'true or null' })).to.equal(
      '{\n  "a": True,\n  "b": None,\n  "c": "true or null"\n}',
    );
  });
});

describe('API docs spec download', () => {
  const download = (specYaml: string | null) => {
    const router = createApiDocsRouter({ get: () => ({ getSpecYaml: () => specYaml }) } as any);
    const layer = (router as any).stack.find((l: any) => l.route?.path === '/openapi.yaml');
    const res: Record<string, any> = { headers: {} as Record<string, string> };
    res.status = (code: number) => { res.statusCode = code; return res; };
    res.attachment = (name: string) => { res.headers['content-disposition'] = 'attachment; filename="' + name + '"'; return res; };
    res.type = (type: string) => { res.headers['content-type'] = type; return res; };
    res.send = (body: string) => { res.body = body; return res; };
    res.json = (body: unknown) => { res.body = body; return res; };
    layer.route.stack[0].handle({}, res);
    return res;
  };

  it('sends the spec as a YAML attachment', () => {
    const res = download('openapi: 3.0.0\n');
    expect(res.statusCode).to.be.undefined;
    expect(res.headers['content-type']).to.equal('application/yaml');
    expect(res.headers['content-disposition']).to.equal('attachment; filename="pipeshub-openapi.yaml"');
    expect(res.body).to.equal('openapi: 3.0.0\n');
  });

  it('answers 404 when no spec is loaded', () => {
    expect(download(null).statusCode).to.equal(404);
  });
});

// A server without internet access must draw the same page: nothing the browser fetches may live on another host.
describe('API docs page assets', () => {
  const frontendPublic = path.resolve(__dirname, '../../../../../../frontend/public');
  let html = '';

  before(() => {
    const router = createApiDocsRouter({ get: () => ({}) } as any);
    const layer = (router as any).stack.find((l: any) => l.route?.path === '*');
    layer.route.stack[0].handle({}, { send: (body: string) => { html = body; } });
  });

  // Absolute URLs that are never requested: the SVG namespace inside a data: URI, and sample values the page prints.
  const NEVER_FETCHED = new Set([
    'http://www.w3.org/2000/svg',
    'https://example.com',
    'https://your-pipeshub-host',
  ]);

  it('names no absolute URL other than ones the browser never requests', () => {
    const urls = [...html.matchAll(/https?:\/\/[^\s"'`)<>\\]+/g)].map((m) => m[0]);
    expect(urls).to.not.be.empty;
    expect(urls.filter((u) => !NEVER_FETCHED.has(u))).to.deep.equal([]);
  });

  it('loads no stylesheet, script, font or image from another origin', () => {
    const fetched = [
      ...html.matchAll(/<(?:link|script|img|iframe|source)\b[^>]*\b(?:href|src)\s*=\s*["']?([^"'\s>]+)/gi),
      ...html.matchAll(/url\(\s*["']?([^"')]+)/gi),
      ...html.matchAll(/@import\s+["']([^"']+)/gi),
    ].map((m) => m[1]);
    expect(fetched.filter((u) => /^(?:[a-z][a-z0-9+.-]*:)?\/\//i.test(u))).to.deep.equal([]);
  });

  it('points every font it declares at a file the dashboard build ships', () => {
    const fonts = [...html.matchAll(/url\('(\/fonts\/[^']+)'\)/g)].map((m) => m[1]);
    expect(fonts).to.include.members([
      '/fonts/manrope/manrope-latin-wght-normal.woff2',
      '/fonts/jetbrains-mono/jetbrains-mono-latin-wght-normal.woff2',
      '/fonts/material-symbols/material-symbols-outlined.woff2',
    ]);
    for (const font of fonts) {
      expect(existsSync(path.join(frontendPublic, font)), font).to.equal(true);
      expect(existsSync(path.join(frontendPublic, path.dirname(font), 'LICENSE')), font).to.equal(true);
    }
  });
});
