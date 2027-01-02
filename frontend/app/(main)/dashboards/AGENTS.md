# Dashboards page

Read this before you change `/dashboards/`: the list, an open dashboard, its tiles, or how they are refreshed. A dashboard is a saved definition (contracts/dashboards). It never holds results: every number on the page was counted a moment ago for the person looking, from what that person can open.

## How it fits

`page.tsx` checks the switch, then whether the server can serve dashboards. `components/dashboards-list.tsx` is the second view of All artifacts (`app/components/library-views.tsx`). `use-open-dashboard.ts` opens one dashboard and gives it a `TileRefresher` (`refresh.ts`), a plain class that asks for tiles and holds what they show. `tile-words.ts` turns an answer into what a tile says. Charts are ours: `app/components/charts/`, one `ChartTile` for all kinds. Every request goes through `api.ts`. A dashboard is pinned from its menu, and the pins stand above the list (`app/components/pins`).

The card an answer shows for a suggested dashboard (`chat/components/message-area/dashboard-card.tsx`) is the same tiles over a definition nobody has saved (`use-draft.ts`). New tiles have no id there: their place in the list stands for them. A suggestion that names a `dashboardId` changes that dashboard: `chat/components/message-area/dashboard-change.tsx` says what differs (`changes.ts`) and saves it.

`components/edit-dashboard.tsx` changes name, order, width and removal of an open dashboard; `edit.ts` holds what a change is. `components/version-history.tsx` lists the versions and brings one back. `print.css` and `use-printing.ts` make the sheet of paper.

A report is the values of one moment, kept as a file: `components/report-dialog.tsx` makes one, `../artifacts/report/` shows it with the tiles of this page (`report.ts` turns a stored tile into what `TileGrid` draws, `kept`).

## Rules

- **Results live in component memory only.** No store, no SWR, no web storage, no address. They go when the page is left, at sign-out (`onSessionEnd`), and at once on a 401, 403 or 404, with the dashboard's title. Any other failure keeps values for five minutes, marked with their time.
- **A number that is not final never looks final.** `tileWords` is the only place that decides whether a value may be shown. A lower limit is marked wherever it stands (number, bar tips, table cells, row count), `lowerBound` is never drawn as the value, and an unfinished 0 is never shown as 0. A status or reason the page does not know shows no value.
- **"Nothing here that you can open" is one sentence for hidden, gone and empty.** No note, count or icon may tell the three apart. Only "This tile uses something you can't open." may stand beside it: the server says that of a hidden and a missing thing alike.
- **Good news needs everybody looked at.** A 0 with records whose source does not keep the field (`neverCarried`) gets no check mark and no 0; the reason is the headline.
- **No `ServiceGate` around the page.** It would take titles and values away while the query service is down, and let every open page ask again at the moment it returns.
- **Nothing of a dashboard is logged.** Titles, filter values, results and the server's refusals (they can quote a query's name) reach no console, toast or error report. A search stays out of the address.
- **The server groups the requests.** Send one request per entry of `description.requests`. At most two `keyed` groups run at once, and they never get the follow-up for slow tiles.
- **Everything drawn has words.** A chart has a one-sentence name and a table view. Colours are roles (`--chart-mark`, `--text-secondary`), never scale steps.
- **The card in the chat is a suggestion, not a dashboard.** Its numbers are the looking person's own request and stay on it: not in the chat's store, not in the save. It asks once for the newest answer and otherwise only when the person asks. Save stands beside the server's sentence for each tile, never without it (`allDescribed` decides, and the card says why it is not offered), and sends the definition word for word with the suggestion's id as `Idempotency-Key`. Whether it was saved before is the server's word (`repeated`). The card is drawn on the reader's own answer only, whatever the server sent.
- **A change is saved over the version it was made from.** "Edit in chat" opens a new chat with `?dashboardId=`; `chat/attached-dashboard.ts` says which dashboard a chat's next turn is about, and every turn names it until the person takes it away. The save sends the suggestion's own `baseVersion`, never the version just read, so what somebody saved since is not lost. A difference that has no word of its own is still said (`shown`): none at all means that it is saved already. A refused turn is not stored, so its question goes back to the box and the reason stands at the dashboard.
- **A wait has a reason on the page.** One person can have so many queries counted in a minute. A tile refused for that (429) waits as long as the server asks and is asked for once more. `RefresherState.busy` says so, and `BusyLine` tells it on the page and on the card; a wait of under ten seconds passes for counting. A change of a dashboard can be saved only once every tile of its card has an answer and says what it counts (`allDescribed`).
- **A dashboard opens although nothing can be counted.** With `descriptionReason` the server says that it cannot describe the tiles now: the titles show, each tile says that it could not be read, and the dashboard is opened again when the person asks, or by itself after half a minute, then after twice as long each time, up to about five minutes (`UnreadTiles`). No tile is asked for meanwhile.
- **Sharing shows every word first.** The share panel is the app's own (`components/share`) with our adapter (`share-adapter.tsx`): the words readers get stand in it (`words-shared.tsx`), and what is sent names the version they were read from. The server refuses another one; then the panel closes and the page reads the dashboard again. While what the tiles count could not be read (`descriptionReason`), or one of them does not say it (`allDescribed`), nobody is added; taking somebody off still works.
- **A reader sees a dashboard, not its definition.** `relation: 'reader'` has no `queries`, no share button and nothing to change it, but a pin button, "Make my own copy" (`components/copy-button.tsx`), which names the version on the page, and a menu with "Save as report" and Print. On a phone no fifth button fits beside the title. Whose it is, and that everybody sees their own numbers, stands above the tiles for owner and reader alike.
- **An owner may be given the reader's form too.** `withheld` says that the definition came without its queries: `not_visible` stands above the tiles as a line, `unknown` claims nothing. Whatever changes a definition must first have it whole; `POST /:id/take-out-unseen` is the owner's own act for that, offered beside the line (`components/take-out.tsx`).
- **A change is one save, of the version that was seen.** The editor works on a copy and keeps it while the page learns of another version: then it says so and offers the new one, and never saves over it. Only an ended session or an ended access takes away what was typed. What a tile counts is not changed here, but a tile without the server's sentence is not saved again: the editor says so, and its Save comes back when that tile is removed.
- **A dialog gives the focus back to what opened it.** Radix does not where it was a menu item or a button that is off while it saves: `returnFocus` of the confirmation dialog, `useFocusReturn` of any other.
- **What others read changes only after a yes.** The server refuses such a save (`readers_see_changes`) with the new words and the number of readers; `components/consent-dialog.tsx` shows them all, and the yes goes back as `confirmAudience`. While one of those tiles does not say what it counts, there is no yes to give: the dialog says so and can only be closed. So do a version that comes back and what is taken out. The page never decides by itself that nobody has to be asked. A save goes on from the readers of now, who may have changed on this page since it was opened.
- **No Edit without the whole of it.** `canChange`: not with a tile of a newer version, whose id is all the page holds, not while `withheld`, and not while the tiles cannot be described. A save would lose the rest, or nobody could see what it changes.
- **What can be dragged has arrows as well.** The focus stays on the arrow, and the place is announced.
- **Paper shows the dashboard, or the report, alone, whole, in the light theme.** Times are said in full, and each tile says what it counts. A new part of the page that is only for the screen gets `data-print="no"`; a box that scrolls gets a rule in `print.css`.
- **No table on paper looks whole when it is not.** Our own Print reads the rest of the tables first (`readForPaper`, `components/print-dialog.tsx`), for half a minute and 40 pages at most: the server counts 60 runs a minute for one person (`limits.py`), and the page needs up to twelve of them to refresh. The browser's own print command waits for nothing. Wherever rows are still missing, the table says on paper how many it has of how many (`onPaper`).
- **A dashboard that was deleted, or may not be opened any more, leaves the pins at once.** `DeleteDialog` and `useOpenDashboard` tell the pins' store (`forget`); the next answer of the server says the same.
- **A report says what was, and offers nothing that would count again.** With `kept`, `tileWords` has its own words for what was not finished then. Its page does not ask for the switch: a report that was made stays readable. People without a name stay apart ("A person", "Another person"), and a name that could not be read is never one of them.
- **A report that is closed says whose it is and since when, never why.** That a record was deleted and that it was closed to the reader read the same, for its maker too. The stored file is offered nowhere: it holds ids.
- **Off means absent.** With `ENABLE_DASHBOARDS` off, unknown or unreadable, the page is the not-found page and asks nothing.

## Decisions

All from the pull request that added the page (#9788).

- **A plain class holds the results, not SWR or a store.** Those keep an answer after the page is left, for whoever opens it next. The class is gone with the page, and holds the timing in one place that a fake clock can test.
- **The id of a dashboard is a query parameter, not a path.** The desktop app is a static export, which has no page for an address like `/dashboards/<id>`.
- **Charts are ours.** Rejected: a chart library. The app has none, the licence of the one we looked at was not cleared, and two kinds of chart are a few lines each.

## Changing this code

- A new status or reason: `types.ts`, `tileWords`, a text in every locale, a row in `tile-states.test.tsx` and in `STATES` of `tests/e2e/dashboards/support/dashboards-world.ts`.
- A new tile type: a body in `components/tile-body.tsx` with a table view, its height in `tile.tsx`, and both test files above.
- Anything about when to ask: `refresh.test.ts` first. It runs on a fake clock and holds every timing.
- Removing a state, reason or tile type: only when no server that a browser can meet sends it, since a tile of it then reads "needs a newer version". Take away its case in `tileWords`, its text in every locale, its rows in both test files, and what this guide says of it.
- Removing the page: also its view in `app/components/library-views.tsx`, `dashboards` in every locale, `tests/e2e/dashboards/` with its lines in `tests/e2e/support/spec-sets.ts` and `.github/workflows/main.yml`, and `selectDashboardsEnabled`. The charts stay if anything else draws them.

## Tests

`npx vitest run dashboards components/charts` for the units. A new spec there, or another number of tests in one, changes the counts in `main.yml` (`held`). `tests/e2e/dashboards/` runs in the `served-ui` project against the built app and answers every request itself; `AF_THEME=dark` runs it dark.

## Keeping this file true

A change to a rule, a decision, a file or a symbol named here changes this file in the same pull request. A new decision gets a line with what was rejected, why, and the pull request. Name files and symbols, not line numbers.
