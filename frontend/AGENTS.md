# Frontend — agent guide

UI conventions for `frontend/`. For backend or repo-wide changes, also read the repository-root `AGENTS.md`.

The dashboard is a client-rendered Next.js 15 App Router app (React, TypeScript, Radix UI Themes, Zustand, SWR, i18next). In Docker Compose the built UI is served by the Node API on port 3000, on the same origin as `/api` and `/mcp`. `npm run dev` from this directory serves the dashboard separately and calls the API on 3000; contributors usually run it as `PORT=3001 npm run dev`. Do not assume 3001 is where operators open the product.

## Commands

```bash
npm run dev                  # Next dev server (turbopack)
npm run build                # production build
npm run lint                 # next lint
npm run typecheck            # next typegen + tsc --noEmit
npm run test:unit            # vitest, all app/**/*.test.ts(x) and lib/**/*.test.ts(x)
npx vitest run lib/i18n/__tests__/formatters.test.ts   # one file
npm run i18n:check           # locale parity against en-US
npm run i18n:keys            # translation keys used in code exist
npm run test:e2e             # Playwright, tests/e2e (needs a running stack)
npm run test:e2e:smoke       # only @smoke-tagged specs
```

Unit tests live in `__tests__/` folders next to the code they test and run under jsdom.

## Where things live

- `app/(main)/` — signed-in app: `chat`, `agents`, `knowledge-base`, `workspace`, `connectors`, `notifications`, `projects`, `record`, `toolsets`. `@sidebar` is a parallel route for the sidebar slot.
- `app/(public)/` — unauthenticated pages: `login`, `sign-up`, `reset-password`, `oauth`, plus `api.ts` for public auth calls.
- `app/components/` — shared components; `app/components/ui/` holds primitives such as `MaterialIcon.tsx` and `Select.tsx`.
- `lib/api/` — HTTP client, SWR fetchers, SSE streaming, error types.
- `lib/store/` — global Zustand stores (`auth-store.ts`, `language-store.ts`, …).
- `lib/i18n/` — i18next config and `locales/`.
- `lib/socket/` — socket.io notification client.
- `docs/` — longer guides: `style-guide.md`, `i18n-guide.md`, `knowledge-base-architecture.md`, `url-driven-panel-state.md`.

## Naming: Collections vs Knowledge Base

The feature once called "Knowledge Base" is called "Collections" in the UI. Only user-facing text changed.

| Context | Name |
| --- | --- |
| UI labels and translations | "Collections", "All records" |
| Route | `/knowledge-base` |
| API | `/api/v1/knowledgeBase` |
| Code (types, stores, variables) | `KnowledgeBase`, `kb`, `kbId` |

The `/knowledge-base` page has two modes: Collections (folder tree) and All Records (`?view=all-records`, flat list across collections and connectors). Its components take a `pageViewMode` prop. URL state is parsed and serialized in `app/(main)/knowledge-base/url-params.ts`. See `docs/knowledge-base-architecture.md` before changing it.

## Routing

- There are no dynamic route segments. Identify entities with query params (`/chat?conversationId=…`, `/agents?agentId=…`, `/knowledge-base?nodeType=app&nodeId=…` for a collection; `nodeType` is the Knowledge Hub parent type `app`, `recordGroup`, `folder` or `record`, never `kb`). The desktop build uses `output: 'export'` (`next.config.mjs`), which cannot emit per-id pages.
- Pages and components that use hooks or browser APIs start with `'use client'`.

## Page co-location

A feature folder under `app/(main)/<page>/` keeps its own `page.tsx`, `api.ts`, `store.ts`, `types.ts` and `components/` (with an `index.ts` barrel). Put page-specific code there; move it to `app/components/` or `lib/` only when a second page needs it.

File and folder names are kebab-case (`kb-data-table.tsx`), hooks are `use-*.ts`, components are PascalCase in code, constants are `SCREAMING_SNAKE_CASE`.

## Styling

- Read `docs/design-system.md` before writing any screen: which component to use for each need, sizes, text roles, colour roles and motion. ESLint refuses Radix `Button`, `IconButton`, `Badge` and `Callout` outside `app/components/ui/`, gray scale steps as text, and typed times in a transition (`eslint-rules/design-system.mjs`).
- To change how every button, field, card, dialog or animation looks, change the token in `app/design-system.css` (size, shape, press, enter), `app/globals.css` (colours, `--motion-*`) or `app/components/ui/design-config.ts` (what an intent or tone means), never one screen.
- There is no Tailwind. Use Radix Themes for layout and text (`Flex`, `Box`, `Grid`, `Text`, `Heading`) and their props (`gap="2"`, `size="2"`, responsive `columns={{ initial: '1', md: '2' }}`). For values outside the Radix scale use inline `style` with a CSS variable.
- `className` is only for classes defined in `design-system.css` and `globals.css`. Do not add utility-class strings.
- Hover is CSS (`eased`, `hover-row`, `hover-fill`, `hover-show`), not React state, unless hovering changes more than a colour.
- The theme is set once in `app/components/theme-provider.tsx` (accent `jade`, gray `olive`, radius `medium`, light/dark/system appearance). Do not wrap subtrees in another `<Theme>`.
- Text in a hue (status words, links, icons) is step 11 (`var(--red-11)`, `color="amber"`), never 9 or 10. `globals.css` darkens the light step 11 of the hues the UI writes text in so it holds 4.5:1 on the page and neutral steps 1-5; a new hue used as text must pass `text-step-contrast.test.ts` (TEXTSTEP-6/7) or get its own line in that `globals.css` block.
- Icons: use `MaterialIcon` from `app/components/ui/`.
- `docs/style-guide.md` covers Radix itself: theme, colour scales, responsive props.

## i18n

- Every user-facing string goes through `useTranslation()` and a key in `lib/i18n/locales/en-US.json`. Code outside React (`lib/api`, `lib/utils`) calls `i18n.t` from `@/lib/i18n` when it builds the text, never in a module-level constant (that freezes the language it loaded in), and never passes the server's own words to `t`. A table of such lines uses getters (`STREAM_ERROR_MESSAGES` in `lib/api/stream-errors.ts`), and code never compares display text to tell errors apart: it reads a status or a field such as `StreamError.kind`.
- There are 11 locales: `en-US` (source), `en-IN`, `de-DE`, `es-ES`, `hi-IN`, `ko-KR`, `zh-CN`, `zh-TW`, `zh-SG`, `cs-CZ`, `it-IT`. `lib/i18n/locale-policy.json` gates all of them on parity with `en-US`, so a new key must be added to every locale file. A plural key gets each locale's own categories (`Intl.PluralRules`), not a copy of the `en-US` ones: `es-ES` and `it-IT` also need `_many`, `cs-CZ` `_few` and `_many`, Chinese and Korean only `_other`. Run `npm run i18n:check` and `npm run i18n:keys` after editing strings.
- Adding a language: follow `docs/i18n-guide.md` (locale file, `lib/i18n/supported-languages.ts`, `lib/i18n/locales/index.ts`).

## State

- Zustand. Page stores live in the page's `store.ts`; global stores in `lib/store/`. Most stores use the `immer` and `devtools` middleware; follow the store next to yours.
- `lib/store/auth-store.ts` holds the access token in memory and is read by the API client; the refresh token is an HttpOnly cookie (desktop: the OS keychain), never in web storage (ADR-WEB-02, enforced by `lib/__tests__/no-token-in-web-storage.test.ts`). At page load `restoreSession` keeps asking while the server gives no verdict on the session (429, 408, 5xx, offline): `isHydrated` stays false and `sessionCheck` is set, so a guard shows `LoadingScreen` and never `/login`; only a refusal ends the session (a 401, or a 400, 403 or 404 with this server's error code). `lib/api/refresh-cycle.ts` decides when to ask again: always once more within the 60 s the server takes a replaced refresh token. Use stores instead of prop drilling across more than a couple of levels.

## API and data fetching

- Components do not call axios directly. Each page exposes calls from its `api.ts` using `apiClient` from `@/lib/api` (`lib/api/axios-instance.ts`).
- `apiClient` adds the bearer token, refreshes on 401 and replays a GET, HEAD or OPTIONS once (a write is never sent twice), signs out at once when the server says the session is over, converts failures to `ProcessedError` (`lib/api/api-error.ts`), and sends the user to `/login` when the server refuses the refresh (a 5xx, 408, 429 or network failure is retried with backoff and keeps the session). A request made as one account is never sent or replayed with another account's token; it is cancelled quietly. Otherwise only the refresh decides the session: a 401 that comes back with the fresh token, or a write's 401, is shown as a refusal and the session is kept. Handle auth and network errors there; handle business errors in the component.
- Unauthenticated calls use `publicAuthClient` (`lib/api/public-auth-client.ts`), as in `app/(public)/api.ts`. It has no error interceptor and rejects with the raw AxiosError (callers read `response.status` and `response.data`), so never show its `err.message` ("Request failed with status code 500"): read the reason with `getUserFacingErrorMessage(err, t('...'))`, and the status, code or body with `apiErrorStatus` / `apiErrorCode` / `apiErrorBody` from `lib/api/caught-api-error.ts`, which read an `apiClient` `ProcessedError` the same way.
- Reads use SWR with the fetchers in `lib/api/fetcher.ts`. Mutations with loading state and toasts use `useMutation` / `withToast` from `@/lib/api`.
- An opening of the app asks only for what its first screen shows, and for each thing once: two parts of a page that need the same answer share one SWR key, store or `sharedGet` (`lib/api/shared-get.ts`). What is read ahead of a menu nobody has opened yet waits until the reads that fill the screen (`forFirstScreen`) are back and the page has settled (`usePageSettled`, `whenPageSettled`, all in `lib/utils/page-opening.ts`); a menu that opens asks at once.
- An error toast is never replaced by another toast, and `apiClient` has already toasted a failed call with the server's reason, so a second one is a second notice. A success ends the notice of the same request only (method, address, parameters, body, byte range and session). In a `catch`, call `toastApiFailure(err, title, fallback?)` (`lib/api/error-toast.ts`), not `toast.error(title, { description: <fixed text> })`: it puts your title over that reason, or shows title + reason for a quiet call. A bare `toast.error(title)` raised in the `catch` that handles the failure (the same task, before any timer or further request) is folded into it the same way (`toast-store.ts`, `apiToastToFoldInto`).
- ESLint enforces the two bullets above under `app/` (`eslint-rules/api-errors.mjs`): on a caught value it rejects `err instanceof Error ? err.message : …`, `isAxiosError(err)` / `err instanceof AxiosError` / `err.response.data`, and an error toast that never uses the error. A caught value that is not an API failure (clipboard, a parser, `fetch` of a blob URL, Electron IPC) gets `// eslint-disable-next-line api-errors/<rule> -- <reason>`. CI does not lint `frontend/`; `lib/__tests__/eslint-api-errors-rule.test.ts` runs these rules over `app/` in the unit tests.
- Chat responses stream over SSE with native `fetch` (`lib/api/streaming.ts`, `app/(main)/chat/streaming.ts`), because axios cannot stream. Notifications use socket.io (`lib/socket/notification-socket.ts`).

## Types

`tsconfig.json` has `"strict": false`, so the compiler will not catch nullish access for you. Guard optional values yourself, and do not add new `any`.

## Responsiveness

Support mobile widths (375–428px) through 1920px desktop. Use Radix responsive props, keep touch targets at least 44px, and collapse the sidebar on mobile.

## Keeping this file true

When you change a convention here (naming, routing, styling, i18n, state or data fetching), update this file in the same PR. Cite files and symbols, not line numbers.
