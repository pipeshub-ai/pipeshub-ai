# Radix UI Implementation Guide

This guide documents how Radix UI Themes is implemented in the PipesHub Dashboard UI application.

## Overview

- **Library**: Radix UI Themes v3.2.1
- **Styling Approach**: Radix components + inline styles with CSS variables (no Tailwind CSS)
- **Font**: Manrope (Google Fonts)
- **Icons**: Google Material Icons Outlined

---

## Theme Configuration

### Theme Provider

The application uses a custom `ThemeProvider` that wraps Radix UI's `Theme` component.

**File**: `app/components/theme-provider.tsx`

```tsx
import { Theme } from '@radix-ui/themes';

<Theme
  accentColor="jade"           // Fallback accent color
  grayColor="olive"            // Gray scale with green tint
  appearance={appearance}      // 'light' or 'dark'
  radius="medium"              // Border radius scale
  data-accent-color="emerald"  // Custom emerald mapping
>
  {children}
</Theme>
```

### Configuration Options

| Property | Value | Description |
|----------|-------|-------------|
| `accentColor` | `"jade"` | Fallback Radix accent (overridden by custom emerald) |
| `grayColor` | `"olive"` | Gray scale with subtle green tint |
| `appearance` | `"light"` / `"dark"` | Theme mode (auto-detects system preference) |
| `radius` | `"medium"` | Default border radius for components |

### Dark/Light Mode

The theme automatically detects system preference via `prefers-color-scheme` media query:

```tsx
// Access current theme appearance in components
import { useThemeAppearance } from '@/app/components/theme-provider';

function MyComponent() {
  const { appearance } = useThemeAppearance();
  // appearance is 'light' or 'dark'
}
```

---

## CSS Variables Reference

**File**: `app/globals.css`

### Custom Emerald Color Scale (Accent)

The project uses a custom emerald color scale that maps to Radix's `--accent-*` variables.

**Base Color**: `#047857`

#### Light Mode

| Variable | Hex | Usage |
|----------|-----|-------|
| `--accent-1` | `#f5fefb` | Subtle backgrounds |
| `--accent-2` | `#edfdf8` | Light backgrounds |
| `--accent-3` | `#d4f7eb` | Hover states, selected backgrounds |
| `--accent-4` | `#bbf0dd` | Active states |
| `--accent-5` | `#9fe7cd` | Borders (light) |
| `--accent-6` | `#7edabb` | Borders (medium) |
| `--accent-7` | `#53c9a4` | Borders (strong) |
| `--accent-8` | `#12b589` | Focus rings |
| `--accent-9` | `#047857` | **Primary color** - buttons, icons |
| `--accent-10` | `#036b4e` | Hover on primary |
| `--accent-11` | `#035e44` | Text on light backgrounds |
| `--accent-12` | `#0f3d2c` | High contrast text |

#### Alpha Variants

Use `--accent-a1` through `--accent-a12` for transparent overlays:

```tsx
backgroundColor: 'var(--accent-a3)'  // Subtle transparent accent
```

#### Special Variables

| Variable | Usage |
|----------|-------|
| `--accent-contrast` | Text color on accent backgrounds (white) |
| `--accent-surface` | Semi-transparent surface color |
| `--accent-indicator` | Active indicator color |

### Gray Scale (Olive)

Radix provides `--slate-1` through `--slate-12` based on the olive gray color:

| Variable | Usage |
|----------|-------|
| `--slate-1` | Lightest background |
| `--slate-2` | App background |
| `--slate-3` | Hover states |
| `--slate-4` | Light borders |
| `--slate-6` | Medium borders |
| `--slate-9` | Secondary text |
| `--slate-11` | Primary text |
| `--slate-12` | High contrast text |

Use `--slate-alpha-*` for transparent grays (e.g., `--slate-alpha-3` for hover).

### Spacing Scale

Radix provides `--space-1` through `--space-9`:

```tsx
padding: 'var(--space-2) var(--space-3)'
gap: 'var(--space-2)'
marginBottom: 'var(--space-4)'
```

### Border Radius

| Variable | Usage |
|----------|-------|
| `--radius-1` | Small (inputs, small buttons) |
| `--radius-2` | Medium (cards, buttons) |
| `--radius-3` | Large (modals, panels) |
| `--radius-full` | Pill shape (chips, tags) |

### Font Configuration

```css
.radix-themes {
  --default-font-family: 'Manrope', sans-serif;
}
```

Available weights: 400, 500, 600, 700

---

## Core Radix Components

### Layout Components

```tsx
import { Flex, Box, Grid } from '@radix-ui/themes';

// Flexbox container
<Flex align="center" justify="between" gap="2" direction="column">

// Generic container
<Box style={{ padding: 'var(--space-4)' }}>

// Grid layout
<Grid columns={{ initial: "1", md: "2" }} gap="4">
```

**Flex Props**:
- `align`: `"start"` | `"center"` | `"end"` | `"baseline"` | `"stretch"`
- `justify`: `"start"` | `"center"` | `"end"` | `"between"`
- `direction`: `"row"` | `"column"` | `"row-reverse"` | `"column-reverse"`
- `gap`: `"1"` - `"9"`
- `wrap`: `"wrap"` | `"nowrap"`

### Typography

```tsx
import { Text, Heading } from '@radix-ui/themes';

<Text size="2" color="gray" weight="medium">
  Secondary text
</Text>

<Heading size="5" weight="bold">
  Page Title
</Heading>
```

**Text Props**:
- `size`: `"1"` - `"9"` (1 = smallest)
- `weight`: `"light"` | `"regular"` | `"medium"` | `"bold"`
- `color`: `"gray"` | `"accent"` | custom via style

### Buttons, badges, notices, cards, dialogs

These come from the kit in `app/components/ui/`, not from Radix. See [design-system.md](design-system.md). `Checkbox`, `Switch`, `Select` and `TextField` are used from Radix directly, without `size` or `variant`.

---

## Styling Patterns

### Pattern 1: Inline Styles with CSS Variables

Always use CSS variables for colors, spacing, and radius:

```tsx
<Flex
  style={{
    backgroundColor: 'var(--surface-subtle)',
    padding: 'var(--space-3)',
    borderRadius: 'var(--radius-3)',
    border: '1px solid var(--border-default)',
  }}
>
```

### Pattern 2: Hover and Selected States

Hover is a class from `app/design-system.css`, so it eases on the shared clock and does not stick after a tap. A selected row sets its own fill, which the hover class leaves alone:

```tsx
<Flex className="hover-fill" aria-selected={isSelected} style={{ background: isSelected ? 'var(--fill-active)' : undefined }}>
```

### Pattern 3: Responsive Props

Use Radix's responsive object syntax:

```tsx
<Grid columns={{ initial: "1", sm: "2", md: "3" }} gap="4">

<Flex direction={{ initial: "column", md: "row" }}>
```

### Pattern 4: Fixed Dimensions

Use inline styles for specific pixel values:

```tsx
<Box style={{ width: '240px', height: '100vh' }}>
```

---

## UI Component Wrappers

### MaterialIcon

**File**: `app/components/ui/MaterialIcon.tsx`

Wrapper for Google Material Icons:

```tsx
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

<MaterialIcon name="search" size={16} color="var(--slate-11)" />
<MaterialIcon name="folder" size={24} color="var(--accent-9)" />
```

**Props**:
- `name`: Material icon name (e.g., `"search"`, `"folder"`, `"close"`)
- `size`: Icon size in pixels (default: 20)
- `color`: CSS color value (default: inherit)
- `style`: Additional inline styles

### IconMenuItem

**File**: `app/components/ui/icon-menu-item.tsx`

Every action in a `DropdownMenu` leads with its glyph. Use `IconMenuItem` instead of building the row from `Flex`, `MaterialIcon` and `Text`:

```tsx
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';

<IconMenuItem icon="drive_file_rename_outline" onSelect={onRename}>{t('chat.rename')}</IconMenuItem>
<IconMenuItem icon="delete" color="red" onSelect={onDelete}>{t('chat.deleteChat')}</IconMenuItem>
```

- The glyph is 16px in `--text-secondary`, 8px from the words. A red or disabled item draws it in the item's own colour.
- The glyph is hidden from screen readers and from type-ahead. When the children are not one string (a trailing lock icon, a tooltip), pass `textValue`.
- One glyph per action in every menu: Rename `drive_file_rename_outline`, Edit `edit`, Pin `keep` / Unpin `keep_off`, Export or Download `download`, Archive `archive` / Unarchive `unarchive`, Mute `notifications_off` / Unmute `notifications`, Move to project `drive_file_move`, Remove from project `folder_off`, Share `ios_share`, Leave `logout`, Delete `delete`.
- Choice menus (a radio or checkbox list, such as a role or a page size) keep their own markers.

### Select

**File**: `app/components/ui/Select.tsx`

Re-exports Radix Select with convenient naming:

```tsx
import {
  Select,
  SelectTrigger,
  SelectContent,
  SelectItem,
} from '@/app/components/ui/Select';

<Select value={value} onValueChange={setValue}>
  <SelectTrigger />
  <SelectContent>
    <SelectItem value="option1">Option 1</SelectItem>
    <SelectItem value="option2">Option 2</SelectItem>
  </SelectContent>
</Select>
```

---

## Quick Reference

### Color Usage Guide

| Use Case | Variable |
|----------|----------|
| Raised, subtle surface | `var(--surface-raised)`, `var(--surface-subtle)` |
| Hover, selected fill | `var(--fill-muted)`, `var(--fill-active)` |
| Primary, secondary, tertiary text | `var(--text-primary)`, `var(--text-secondary)`, `var(--text-tertiary)` |
| Border | `var(--border-subtle)`, `var(--border-default)`, `var(--border-strong)` |
| Accent text or icon | `var(--accent-11)` |

### Common Style Snippets

**Text truncation**:
```tsx
style={{
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
}}
```

---

## Sidebar Architecture

Navigation sidebars use `SidebarBase` from `@/app/components/sidebar`. Each page co-locates its sidebar in `./sidebar/`. The layout injects sidebars via `@sidebar` parallel route slot (Chat) or inline rendering (KB — pending store migration). Import sizing constants (`SIDEBAR_WIDTH`, `ELEMENT_HEIGHT`, `SECTION_PADDING_TOP`, `SECTION_PADDING_BOTTOM`, `TREE_INDENT_PER_LEVEL`, `TREE_BASE_PADDING`) from `@/app/components/sidebar/constants`. Header and footer slots on `SidebarBase` are optional.
