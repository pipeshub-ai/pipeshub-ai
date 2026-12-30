import fs from 'fs';
import path from 'path';
import type { RequestHandler } from 'express';

const PREFIX = '/_next/static/';
const CONTENT_TYPES: Record<string, string> = {
  '.js': 'application/javascript; charset=UTF-8',
  '.css': 'text/css; charset=UTF-8',
  '.json': 'application/json; charset=UTF-8',
};
/** Best first. Browsers offer `br` on HTTPS only, so a server on plain HTTP needs `gzip` too. */
const ENCODINGS = [
  ['br', '.br'],
  ['gzip', '.gz'],
] as const;

/**
 * Sends the web app's build assets compressed when the image holds a compressed copy next to them (written by
 * frontend/scripts/compress-static.mjs) and the browser takes it. Mount it right before `express.static(publicDir)`,
 * which serves the copy. Only the content-hashed files under `/_next/static` are looked at: API answers and event
 * streams never come through here. Without compressed copies it does nothing.
 */
export function precompressedStatic(publicDir: string): RequestHandler {
  const root = path.join(publicDir, ...PREFIX.split('/').filter(Boolean));
  // The files never change while the server runs, so they are listed once.
  const copies = new Set(
    fs.existsSync(root)
      ? fs
          .readdirSync(root, { recursive: true, encoding: 'utf8' })
          .filter((name) => /\.(?:br|gz)$/.test(name))
          .map((name) => PREFIX + name.split(path.sep).join('/'))
      : [],
  );

  return (req, res, next) => {
    if (
      (req.method !== 'GET' && req.method !== 'HEAD') ||
      !req.path.startsWith(PREFIX)
    ) {
      return next();
    }
    let asset: string;
    try {
      asset = decodeURIComponent(req.path);
    } catch {
      return next(); // express.static turns a malformed path away
    }
    const contentType = CONTENT_TYPES[path.extname(asset)];
    const offered = ENCODINGS.filter(([, extension]) =>
      copies.has(asset + extension),
    );
    if (contentType === undefined || offered.length === 0) return next();

    res.vary('Accept-Encoding');
    const chosen = offered.find(([encoding]) => req.acceptsEncodings(encoding));
    if (chosen !== undefined) {
      const [encoding, extension] = chosen;
      res.setHeader('Content-Encoding', encoding);
      res.setHeader('Content-Type', contentType);
      req.url = req.url.replace(/^[^?]*/, (pathname) => pathname + extension);
    }
    return next();
  };
}
