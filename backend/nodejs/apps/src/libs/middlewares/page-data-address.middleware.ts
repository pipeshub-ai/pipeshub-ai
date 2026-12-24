import type { RequestHandler } from 'express';
import { isWebAppFile } from './rate-limit.middleware';

const PAGE_DATA = /\/index\.txt$/;

/**
 * Sends a browser that opens a page's data address (`/login/index.txt`) to the page itself (`/login/`). The web app's
 * router reads that file to change pages, and opens the same address as a page when its request fails, so the person
 * would see the raw data. A request fails when the network does, and in WebKit also when the page is being left:
 * signing out sets `location.href` while the router is on its way to `/login`.
 *
 * The router's own request takes anything (`Accept: *\/*`), a page load asks for `text/html`. Not `Sec-Fetch-Mode`:
 * browsers leave it out on plain HTTP. Mount it before `express.static(publicDir)`, which holds the files.
 */
export function pageForItsDataAddress(): RequestHandler {
  return (req, res, next) => {
    if (!isWebAppFile(req) || !PAGE_DATA.test(req.path)) return next();
    res.vary('Accept');
    if (!req.headers.accept?.includes('text/html')) return next();
    // A cache that ignores Vary would answer the router's request with this.
    res.set('Cache-Control', 'no-store');
    // Relative, so whatever the path says (`//elsewhere/index.txt`), it stays on this origin.
    const query = req.url.indexOf('?');
    res.redirect(`./${query < 0 ? '' : req.url.slice(query)}`);
  };
}
