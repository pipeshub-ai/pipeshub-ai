import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'fs';
import type { Server } from 'http';
import { AddressInfo } from 'net';
import { tmpdir } from 'os';
import path from 'path';
import vm from 'vm';
import { createApiDocsRouter } from '../../../src/modules/api-docs/docs.routes';
import { findSourceFontsDir, sourceFontsFallback } from '../../../src/modules/api-docs/source-fonts';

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

// Every URL the page makes the browser fetch: each element attribute that loads something, every srcset candidate,
// and the url() and @import references in its styles.
const fetchedUrls = (html: string): string[] => [
  ...[...html.matchAll(/<(?:link|script|img|iframe|source|embed|use|image|track|audio|video|input)\b[^>]*?\s(?:href|xlink:href|src|poster)\s*=\s*["']?([^"'\s>]+)/gi)].map((m) => m[1] ?? ''),
  ...[...html.matchAll(/<object\b[^>]*?\sdata\s*=\s*["']?([^"'\s>]+)/gi)].map((m) => m[1] ?? ''),
  ...[...html.matchAll(/\s(?:srcset|imagesrcset)\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)].flatMap((m) =>
    (m[1] ?? m[2] ?? '').split(',').map((candidate) => candidate.trim().split(/\s+/)[0] ?? '').filter(Boolean),
  ),
  ...[...html.matchAll(/url\(\s*["']?([^"')]+)/gi)].map((m) => m[1] ?? ''),
  ...[...html.matchAll(/@import\s+["']([^"']+)/gi)].map((m) => m[1] ?? ''),
];
const isOtherOrigin = (url: string): boolean => /^(?:[a-z][a-z0-9+.-]*:)?\/\//i.test(url);

describe('the external-asset check', () => {
  it('catches every asset form that can load from another origin', () => {
    const forms = [
      '<img srcset="/a.png 1x, //cdn.example.com/a.png 2x">',
      '<source srcset=\'//cdn.example.com/b.webp\'>',
      '<svg><use href="//cdn.example.com/sprite.svg#i"></use></svg>',
      '<svg><use xlink:href="//cdn.example.com/sprite.svg#j"></use></svg>',
      '<embed src="//cdn.example.com/c.swf">',
      '<object data="//cdn.example.com/d.pdf"></object>',
      '<video poster="//cdn.example.com/e.jpg"></video>',
      '<link rel="preload" as="image" imagesrcset="//cdn.example.com/f.png 2x">',
      '<script src="HTTPS://cdn.example.com/g.js"></script>',
    ];
    for (const form of forms) expect(fetchedUrls(form).filter(isOtherOrigin), form).to.have.length(1);
  });

  it('lets same-origin and data: assets through', () => {
    expect(fetchedUrls('<img src="/x.png" srcset="/x.png 1x, /x@2.png 2x"><use href="#icon"></use>').filter(isOtherOrigin))
      .to.deep.equal([]);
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
    const urls = [...html.matchAll(/https?:\/\/[^\s"'`)<>\\]+/gi)].map((m) => m[0]);
    expect(urls).to.not.be.empty;
    expect(urls.filter((u) => !NEVER_FETCHED.has(u))).to.deep.equal([]);
  });

  it('loads no stylesheet, script, font or image from another origin', () => {
    expect(fetchedUrls(html).filter(isOtherOrigin)).to.deep.equal([]);
  });

  it('points every font it declares at a file the dashboard build ships', () => {
    const fonts = [...html.matchAll(/url\('(\/fonts\/[^']+)'\)/g)].map((m) => m[1] ?? '');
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

// From a source checkout (npm run dev) the static directory holds no build, yet the docs page asks this server for /fonts.
describe('API docs fonts served by the app that serves the page', () => {
  let server: Server | undefined;
  let base = '';
  let publicDir = '';

  const startApp = async (fonts: express.RequestHandler | null): Promise<void> => {
    const app = express();
    app.use(express.static(publicDir));
    if (fonts) app.use('/fonts', fonts);
    app.use('/api/v1/docs', createApiDocsRouter({ get: () => ({}) } as any));
    app.get('*', (_req, res) => { res.status(404).send('Not Found'); });
    const listening = await new Promise<Server>((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
    server = listening;
    base = `http://127.0.0.1:${(listening.address() as AddressInfo).port}`;
  };

  const declaredFonts = async (): Promise<string[]> => {
    const html = await (await fetch(`${base}/api/v1/docs`)).text();
    return [...html.matchAll(/url\('(\/fonts\/[^']+)'\)/g)].map((m) => m[1] ?? '');
  };

  beforeEach(() => {
    server = undefined;
    publicDir = mkdtempSync(path.join(tmpdir(), 'docs-public-'));
  });
  afterEach(async () => {
    const started = server;
    if (started) await new Promise<void>((resolve) => started.close(() => resolve()));
    rmSync(publicDir, { recursive: true, force: true });
  });

  it('serves every font the page declares when the static directory has no build', async () => {
    await startApp(sourceFontsFallback());
    const fonts = await declaredFonts();
    expect(fonts).to.have.length.greaterThan(0);
    for (const font of fonts) {
      const res = await fetch(`${base}${font}`);
      expect(res.status, font).to.equal(200);
      expect(res.headers.get('content-type'), font).to.equal('font/woff2');
      expect((await res.arrayBuffer()).byteLength, font).to.be.greaterThan(0);
    }
  });

  it('404s the fonts without the source fallback, which is the bug it fixes', async () => {
    await startApp(null);
    const [font] = await declaredFonts();
    expect((await fetch(`${base}${font}`)).status).to.equal(404);
  });

  it('still serves the built copy from the static directory first', async () => {
    const font = '/fonts/manrope/manrope-latin-wght-normal.woff2';
    mkdirSync(path.join(publicDir, path.dirname(font)), { recursive: true });
    writeFileSync(path.join(publicDir, font), 'built-copy');
    await startApp(sourceFontsFallback());
    expect(await (await fetch(`${base}${font}`)).text()).to.equal('built-copy');
  });

  it('mounts nothing when the source tree is absent, as in the image', () => {
    expect(sourceFontsFallback(path.join(publicDir, 'missing'))).to.equal(null);
    expect(sourceFontsFallback(null)).to.equal(null);
  });

  // Hot-reload mounts the API package at /app/backend and the frontend at /app/frontend: two levels fewer than a checkout.
  it('finds and serves the fonts from the hot-reload container layout', async () => {
    const font = '/fonts/manrope/manrope-latin-wght-normal.woff2';
    const app = path.join(publicDir, 'app');
    const moduleDir = path.join(app, 'backend', 'src', 'modules', 'api-docs');
    mkdirSync(moduleDir, { recursive: true });
    mkdirSync(path.join(app, 'frontend', 'public', path.dirname(font)), { recursive: true });
    writeFileSync(path.join(app, 'frontend', 'public', font), 'source-copy');
    const static_ = path.join(app, 'backend', 'src', 'public');
    mkdirSync(static_);

    expect(findSourceFontsDir(moduleDir)).to.equal(path.join(app, 'frontend', 'public', 'fonts'));
    expect(findSourceFontsDir(path.join(app, 'backend', 'dist', 'modules', 'api-docs'))).to.equal(
      path.join(app, 'frontend', 'public', 'fonts'),
    );
    publicDir = static_;
    await startApp(sourceFontsFallback(findSourceFontsDir(moduleDir)));
    publicDir = path.dirname(app);
    const res = await fetch(`${base}${font}`);
    expect(res.status).to.equal(200);
    expect(await res.text()).to.equal('source-copy');
  });

  it('finds nothing in the runtime image layout, which has no frontend tree', () => {
    const moduleDir = path.join(publicDir, 'app', 'backend', 'dist', 'modules', 'api-docs');
    mkdirSync(moduleDir, { recursive: true });
    expect(findSourceFontsDir(moduleDir)).to.equal(null);
  });
});
