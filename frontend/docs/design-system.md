# Design system

One place decides how each kind of control looks and moves. A screen says what a thing is **for**; the system decides the rest.

| Change this | In this file |
| --- | --- |
| Control heights, padding, corner radii, page gutter and width, dialog and panel widths, layers, press and enter amounts | `app/design-system.css` (tokens at the top) |
| Colours, colour roles, shadows, motion durations and curves | `app/globals.css` |
| What each intent, size and tone means | `app/components/ui/design-config.ts` |

The CSS is written against Radix's own classes, so it also reaches a Radix control no kit component wraps (text fields, selects, switches, menus).

## Components

Import each from its own file in `@/app/components/ui/`.

| Need | Use | Not |
| --- | --- | --- |
| Button with words | `Button` from `button`: `intent`, `size`, `icon`, `iconEnd`, `loading`, `active` | Radix `Button`, a styled `<button>` |
| Icon-only button | `IconButton` from `icon-button`: always `aria-label`, plus `tooltip` when the icon is not obvious | Radix `IconButton` |
| Copy | `CopyButton` from `copy-button` | your own "copied" state |
| Search box | `SearchField` from `search-field` | `TextField` with a magnifier slot |
| Text field, text area, select | Radix `TextField.Root`, `TextArea`, `Select`, no `size` (2), no `variant` | inline height, border or radius |
| Label, control, error, help | `FormField` (`workspace/components/form-field`) | hand-placed labels |
| Badge, status word | `Badge` from `badge`: `tone`, `icon`, `dot` | Radix `Badge`, a coloured `<span>` |
| Message in a page or dialog | `Notice` from `notice`: `tone`, `title`, `action` | Radix `Callout`, a tinted `Flex` |
| Page of the workspace | `SettingsPageContainer` + `SettingsPageHeader`/`EntityPageHeader`; a page with its own scroll area takes `paddingInline: PAGE_INSET` | your own page padding or `maxWidth` |
| Box on the page | `Card` from `card`: `padding`, `surface`, `selected`, `onPress`, `interactive` | a bordered `Box` with typed radius and padding |
| Centred dialog | `AppDialog` from `app-dialog`: `width`, `footer`, `busy` | `Dialog.Content` with inline style |
| "Are you sure?" | `ConfirmationDialog` (`workspace/components`; a string or markup as its message; `width` only when that is a form), or `TypedDeleteDialog` when a name must be typed | your own `AlertDialog` |
| Side panel | `WorkspaceRightPanel` | a fixed `Box` |
| Grid of things to set up (connectors, actions, servers, skills) | `CatalogToolbar`, `CatalogGrid`, `CatalogCard` (`workspace/components/catalog-card`) | your own card |
| Group of settings, one setting | `SettingsSection`, `SettingsItem`, `SettingsRow` (`workspace/components`) | a bordered `Flex` |
| Could not load | `LoadFailed` (`workspace/components`): `title` or the server's `message`, and a retry | the empty state |
| Nothing here | `EmptyState`, `NoResults` | a centred `Text` |
| Loading | `ListSkeleton` / `.skeleton-shimmer` for known shapes, `Spinner` inside a control, `LoaderMark` for a page or panel | Radix `Spinner`, "Loading…" text alone |
| Tabs | `AnimatedTabsList` for sections of a page, `SegmentedTabs` for 2 to 5 views or filters | |
| Opening and closing a section | `Fold` | conditional render, `max-height` |

### Buttons

- `primary` once per screen, dialog or panel. `secondary` for every action beside it. `accent` for an encouraged extra. `quiet` in toolbars and rows, `link` inside text.
- `danger` only in the final confirmation; `dangerQuiet` or `dangerGhost` for the button that opens it. `caution` for a costly step that can be undone.
- Sizes: `md` everywhere; `sm` in rows, toolbars and dense panels; `lg` on sign-in and first-run forms. Buttons beside each other, or beside a field, share one size.
- In a dialog or form footer: secondary first, primary last, aligned to the end.
- A submit button in an `AppDialog` footer sits outside the form: give the form an `id` and the button `type="submit" form={id}`.
- Never set `cursor`, `margin: 0`, `minHeight: 44`, `borderRadius`, `height` or a font on a button. On touch screens the CSS grows the hit area to 44px without growing the button.
- `className` and `style` on a kit component are for placement only (flex, margin, width).

### Text

| Role | Radix props |
| --- | --- |
| Page title | `Heading size="5" weight="medium"` |
| Section or dialog title | `Heading size="4" weight="medium"` |
| Card or group title | `Text size="3" weight="medium"` |
| Body, form labels, table cells | `Text size="2"` |
| Help, captions, meta | `Text size="1"` |

Colour is a role: `--text-primary`, `--text-secondary`, `--text-tertiary`, `--text-placeholder`. Weights are 400, 500 and, for numbers that head a card, 600. Nothing under 12px.

### Colour, space, shape

- Surfaces, fills and lines are roles: `--surface-raised/subtle`, `--fill-muted/hover/active/ghost-hover`, `--border-subtle/default/strong`. A picked row or card is `--row-selected`. Never a scale step (`--slate-11`, `--olive-3`) for one of these jobs.
- Space comes from `--space-1…9` or Radix `gap`/`p`. Radii from `--radius-1…6`: 1 badges, 2 controls, 3 notices, 4 cards and menus, 5 dialogs. A box inside a padded box takes a smaller radius.
- `zIndex` 1 to 3 inside a component; anything above the page uses `--z-sticky/float/panel/overlay/toast`.

## Motion

Durations and curves are the `--motion-*` roles; all are 0 under reduced motion. Leaving is quicker than arriving. Only `opacity`, `translate`, `scale`, `rotate`, `clip-path` and colours move.

| What happens | What to use | Built in? |
| --- | --- | --- |
| Hover, press, focus on a control | nothing | yes, in the CSS |
| Menu, select, popover, tooltip, dialog opens | nothing; it grows from its trigger | yes |
| A page or a view replaces another | `className="enter"` on the new view's root | page shells have it |
| Data takes a skeleton's place | `enter-fade` on the list or the panel | |
| A grid of cards appears | `stagger` on the parent, once the data is there | |
| A card or tile can be pressed | `Card interactive` or `onPress` | yes |
| A row, chip or hand-made button changes colour | `className="eased"`, and the colours in CSS or state | |
| A row fills under the pointer | `hover-row` when it opens something, `hover-fill` for an option, tree row or menu-like entry | |
| Row actions that show on hover | `hover-host` on the row, `hover-show` / `hover-hide` inside | |
| A button that cannot be pressed yet but keeps its focus | `aria-disabled` on the kit button; the CSS draws and eases it | yes |
| Copy → tick, play → pause, eye → eye-off | `IconSwap` | |
| A section opens | `Fold` | yes |
| A count or dot appears on a button | `pop-in` | |
| A submit is refused | `useShake` on the field that must change, focus it too | |

- One entrance per screen region: a page that uses `enter` does not also `stagger` its header.
- Nothing moves for something done many times a day from the keyboard, and nothing moves while the user types.
- Never `transition: all`, never a typed time, never `ease-in`, never animate `width`, `height`, `top` or `margin`.
- A keyframe that ends at the resting state uses `backwards`, never `both`: a leftover transform breaks fixed and sticky children.

## Keep as they are

Citations in an answer, an answer's sources, the text shimmer, the skeleton shimmer, and the three loading marks (`Spinner`, `LoaderMark`, `LottieLoader`).

## Checked by lint

`eslint-rules/design-system.mjs` refuses Radix `Button`, `IconButton`, `Badge` and `Callout` outside the kit, gray scale steps used as text, `transition: all`, and typed times in a transition. `lib/__tests__/eslint-design-system-rule.test.ts` runs it over the app in the unit tests.
