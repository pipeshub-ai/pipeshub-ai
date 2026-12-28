'use client';

import { useTranslation } from 'react-i18next';

import React, { useState, useMemo, useRef, useCallback, useEffect, useId } from 'react';
import { Flex, Box, Text, Badge, Button, Popover, Checkbox, RadioGroup, TextField } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { MOBILE_SHEET_Z_INDEX } from '@/app/components/ui/mobile-bottom-sheet';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

/**
 * Option item for the filter dropdown
 */
export interface FilterOption {
  /** Unique value identifier for the option */
  value: string;
  /** Display label shown in the dropdown */
  label: string;
  /** Optional Material icon name to display alongside the label */
  icon?: string;
  /** Optional color for the icon (CSS color value) */
  iconColor?: string;
  /** Optional custom icon element (takes priority over icon string) */
  customIcon?: React.ReactNode;
  /** Optional hover text explaining what the option covers; a local search matches it too */
  description?: string;
  /** A section heading shown above the first option of a run with this group (multi-select only). */
  group?: string;
  /** One line under that heading. */
  groupNote?: string;
}

/**
 * Props for the FilterDropdown component
 */
export interface FilterDropdownProps {
  /** Label text displayed on the trigger button */
  label: string;
  /** Optional Material icon name for the trigger button */
  icon?: string;
  /** Array of selectable options */
  options: FilterOption[];
  /** Currently selected option values */
  selectedValues: string[];
  /** Callback fired when selection changes */
  onSelectionChange: (values: string[]) => void;
  /** Enable search/filter functionality within the dropdown (default: false) */
  searchable?: boolean;
  /** Disable the filter dropdown (default: false) */
  disabled?: boolean;
  /**
   * Label beside the count once two or more values are set, e.g. "Types". A function gets the count, so each
   * locale can word its own plural.
   */
  pluralLabel?: string | ((count: number) => string);
  /**
   * Async search callback. When provided, search is server-side:
   * the component calls this instead of filtering `options` locally.
   * Should update `options` externally.
   */
  onSearch?: (query: string) => void;
  /**
   * Called when the user scrolls to the bottom of the options list.
   * Use this to load the next page of options.
   */
  onLoadMore?: () => void;
  /** Whether more options are being loaded (shows a spinner at the bottom) */
  isLoadingMore?: boolean;
  /** Whether there are more options to load */
  hasMore?: boolean;
  /** Optional server-provided message for an empty result set. */
  emptyMessage?: string;
  /** A line under the options, such as that only the first page of matches is listed. */
  listNote?: string;
  /**
   * First page / non-append fetch in progress (server-side `onSearch` / `onPopoverOpenChange`).
   * Avoids flashing “No results” before options arrive; optional banner when only prior selections exist.
   */
  isLoadingOptions?: boolean;
  /** Portal container for the popover (e.g. modal body) so the menu stacks above overlays */
  portalContainer?: HTMLElement | null;
  /** Fired when the popover opens or closes (use to load the first page of server options). */
  onPopoverOpenChange?: (open: boolean) => void;
  /** Merged onto Popover.Content style (width, maxHeight, etc.) */
  popoverContentStyle?: React.CSSProperties;
  /**
   * `segmented` (default): trigger shows label, "is any of", value chips, and clear — dense toolbar style.
   * `simple`: single outline control + optional clear beside it; use when value chips are shown elsewhere (e.g. connector filter summaries).
   */
  triggerLayout?: 'segmented' | 'simple';
  /** `title` / native tooltip on the trigger control (e.g. full phrase when `label` is shortened). */
  triggerTitle?: string;
  /**
   * When `triggerLayout` is `simple`, show count badge + clear under the trigger instead of inside / beside it
   * so the button stays one line and does not overflow narrow columns.
   */
  summaryBelowTrigger?: boolean;
  /**
   * `multiple` (default): checkbox multi-select.
   * `single`: radio single-select (one value at a time).
   */
  selectionMode?: 'single' | 'multiple';
  /** Height the options list may grow to before it scrolls (default: 200px, 320px on phones) */
  listMaxHeight?: string;
}

/**
 * FilterDropdown - A reusable multi-select dropdown filter component
 *
 * @description Provides a popover-based multi-select filter with optional search functionality.
 * Features include:
 * - Checkbox-based multi-selection
 * - Optional search/filter within options
 * - Selection badge showing count of selected items
 * - Clear button to reset selection
 * - Accessible keyboard navigation via Radix Popover
 *
 * @example
 * ```tsx
 * // Basic usage
 * <FilterDropdown
 *   label="Status"
 *   icon="circle"
 *   options={[
 *     { value: 'active', label: 'Active', icon: 'check_circle' },
 *     { value: 'pending', label: 'Pending', icon: 'schedule' },
 *   ]}
 *   selectedValues={selectedStatuses}
 *   onSelectionChange={(values) => setFilter({ statuses: values })}
 * />
 *
 * // With search enabled
 * <FilterDropdown
 *   label="Source"
 *   options={sourceOptions}
 *   selectedValues={filter.sources || []}
 *   onSelectionChange={(values) => setFilter({ sources: values })}
 *   searchable
 * />
 * ```
 */
export function FilterDropdown({
  label,
  icon,
  options,
  selectedValues,
  onSelectionChange,
  searchable = false,
  disabled = false,
  pluralLabel: pluralLabelProp,
  onSearch,
  onLoadMore,
  isLoadingMore = false,
  hasMore = false,
  emptyMessage,
  listNote,
  isLoadingOptions = false,
  portalContainer,
  onPopoverOpenChange,
  popoverContentStyle,
  triggerLayout = 'segmented',
  triggerTitle,
  summaryBelowTrigger = false,
  selectionMode = 'multiple',
  listMaxHeight,
}: FilterDropdownProps) {
  const { t } = useTranslation();
  // Phones get 44px option rows.
  const isMobile = useIsMobile();
  const [isOpen, setIsOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  /** Labels for selected values — kept when server-side option lists refresh after close */
  const [selectedLabels, setSelectedLabels] = useState<Record<string, string>>({});
  const listRef = useRef<HTMLDivElement>(null);
  const searchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const prevOpenRef = useRef(false);

  const hasSelection = selectedValues.length > 0;
  const isSingleSelect = selectionMode === 'single';
  const isServerSearch = !!onSearch;
  // One value names itself ("Author is Priya Shah"); the count and a plural only from two values on.
  const onlyValue = selectedValues.length === 1 ? selectedValues[0] : null;
  const onlyOption = onlyValue !== null ? options.find((o) => o.value === onlyValue) : undefined;
  const selectionVerb = isSingleSelect || onlyValue !== null ? t('filterDropdown.is') : t('filterDropdown.isAnyOf');
  const pluralLabel =
    typeof pluralLabelProp === 'function' ? pluralLabelProp(selectedValues.length) : (pluralLabelProp ?? label);
  const unsetTriggerRef = useRef<HTMLButtonElement>(null);
  const focusTriggerAfterClear = useRef(false);

  // Remember labels at selection time so chips stay human-readable after paginated refetch
  useEffect(() => {
    if (selectedValues.length === 0) {
      setSelectedLabels({});
      return;
    }
    setSelectedLabels((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const val of selectedValues) {
        const opt = options.find((o) => o.value === val);
        if (opt && next[val] !== opt.label) {
          next[val] = opt.label;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [selectedValues, options]);

  const optionLabelByValue = useMemo(() => {
    const map = new Map<string, string>();
    for (const [value, label] of Object.entries(selectedLabels)) {
      map.set(value, label);
    }
    for (const o of options) map.set(o.value, o.label);
    return map;
  }, [options, selectedLabels]);

  // Filter options by search query (only when not using server search)
  const filteredOptions = useMemo(() => {
    if (isServerSearch) return options; // server already filtered
    if (!searchQuery.trim()) return options;
    const lowerQuery = searchQuery.toLowerCase();
    return options.filter(
      (option) =>
        option.label.toLowerCase().includes(lowerQuery) ||
        !!option.description?.toLowerCase().includes(lowerQuery)
    );
  }, [options, searchQuery, isServerSearch]);

  const groupIdBase = useId();
  /** The ids of the heading (and note) above option `i`'s run of its group, for `aria-describedby`. */
  const groupDescription = (i: number): string | undefined => {
    const group = filteredOptions[i]?.group;
    if (!group) return undefined;
    let start = i;
    while (start > 0 && filteredOptions[start - 1].group === group) start -= 1;
    const head = `${groupIdBase}-${start}`;
    return filteredOptions[start].groupNote ? `${head} ${head}-note` : head;
  };

  // Debounced search for server-side mode
  const handleSearchChange = useCallback(
    (value: string) => {
      setSearchQuery(value);
      if (isServerSearch) {
        if (searchTimerRef.current) clearTimeout(searchTimerRef.current);
        searchTimerRef.current = setTimeout(() => onSearch!(value), 300);
      }
    },
    [isServerSearch, onSearch]
  );

  // Infinite scroll: load more when near bottom
  const handleScroll = useCallback(() => {
    if (!onLoadMore || !hasMore || isLoadingMore) return;
    const el = listRef.current;
    if (!el) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 40) {
      onLoadMore();
    }
  }, [onLoadMore, hasMore, isLoadingMore]);

  // Reset search when dropdown closes (not on first mount — avoids spurious server fetches)
  useEffect(() => {
    if (prevOpenRef.current && !isOpen) {
      setSearchQuery('');
      // A search still waiting for its pause must not land after the reset: it would show the old text's results.
      if (searchTimerRef.current) clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
      if (isServerSearch) onSearch!('');
    }
    prevOpenRef.current = isOpen;
  }, [isOpen, isServerSearch, onSearch]);

  // Nothing waits past the component: a pending search would call into a list that is gone.
  useEffect(
    () => () => {
      if (searchTimerRef.current) clearTimeout(searchTimerRef.current);
    },
    []
  );

  const selectOption = (value: string) => {
    if (isSingleSelect) {
      onSelectionChange([value]);
      setIsOpen(false);
      return;
    }
    if (selectedValues.includes(value)) {
      onSelectionChange(selectedValues.filter((v) => v !== value));
    } else {
      onSelectionChange([...selectedValues, value]);
    }
  };

  // Arrows walk the checkboxes (from the search field too) and Enter ticks one; a single-select list is a radio group,
  // which has its own keys.
  const handleListKeys = (e: React.KeyboardEvent) => {
    if (isSingleSelect || e.nativeEvent.isComposing) return;
    const boxes = Array.from(listRef.current?.querySelectorAll<HTMLElement>('[role="checkbox"]') ?? []);
    const at = boxes.indexOf(e.target as HTMLElement);
    if (e.key === 'Enter' && at !== -1) {
      e.preventDefault();
      boxes[at].click();
    } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && boxes.length > 0) {
      e.preventDefault();
      const step = e.key === 'ArrowDown' ? 1 : -1;
      const start = at === -1 && step === -1 ? boxes.length : at;
      boxes[Math.min(Math.max(start + step, 0), boxes.length - 1)].focus();
    }
  };

  // Clear all selections
  const clearSelection = (e: React.MouseEvent) => {
    e.stopPropagation();
    onSelectionChange([]);
  };

  // The ✕ goes away with the value, so focus moves to the chip it leaves behind rather than to the page.
  const clearFromChip = (e: React.MouseEvent) => {
    focusTriggerAfterClear.current = true;
    clearSelection(e);
  };
  useEffect(() => {
    if (!hasSelection && focusTriggerAfterClear.current) {
      focusTriggerAfterClear.current = false;
      unsetTriggerRef.current?.focus();
    }
  }, [hasSelection]);

  const clearSelectionButton = () => (
    <Button
      type="button"
      variant="ghost"
      color="gray"
      size="1"
      style={{ cursor: 'pointer', flexShrink: 0 }}
      onClick={clearSelection}
    >
      {t('common.clear')}
    </Button>
  );

  return (
    <Popover.Root
      open={disabled ? false : isOpen}
      onOpenChange={
        disabled
          ? undefined
          : (next) => {
              setIsOpen(next);
              onPopoverOpenChange?.(next);
            }
      }
    >
      {triggerLayout === 'simple' ? (
        <Flex direction="column" gap="2" style={{ width: '100%', minWidth: 0 }}>
          <Popover.Trigger>
            <Button
              variant="outline"
              color="gray"
              size="2"
              disabled={disabled}
              title={triggerTitle ?? label}
              aria-label={triggerTitle ?? label}
              style={{
                minHeight: 32,
                width: '100%',
                minWidth: 0,
                maxWidth: '100%',
                gap: 8,
                cursor: disabled ? 'not-allowed' : 'pointer',
                borderRadius: 'var(--radius-2)',
                opacity: disabled ? 0.5 : 1,
                justifyContent: 'flex-start',
                alignItems: 'center',
              }}
            >
              {icon && (
                <MaterialIcon name={icon} size={16} color="var(--slate-11)" style={{ flexShrink: 0 }} />
              )}
              <Box style={{ minWidth: 0, flex: 1, overflow: 'hidden', textAlign: 'left' }}>
                <Text
                  size="2"
                  style={{
                    color: 'var(--gray-12)',
                    display: 'block',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {label}
                </Text>
              </Box>
              {!summaryBelowTrigger && hasSelection ? (
                <Badge color="jade" variant="soft" size="1" radius="full" style={{ flexShrink: 0 }}>
                  {t('filterDropdown.selectedCount', { count: selectedValues.length })}
                </Badge>
              ) : null}
            </Button>
          </Popover.Trigger>
          {summaryBelowTrigger && hasSelection ? (
            <Flex direction="column" gap="2">
              <Flex align="center" gap="2" wrap="wrap" justify="between">
                <Badge color="jade" variant="soft" size="1" radius="full">
                  {t('filterDropdown.selectedCount', { count: selectedValues.length })}
                </Badge>
                {clearSelectionButton()}
              </Flex>
              <Flex wrap="wrap" gap="1" align="start">
                {selectedValues.map((val) => {
                  const text = optionLabelByValue.get(val) ?? val;
                  return (
                    <Badge
                      key={val}
                      color="jade"
                      variant="soft"
                      size="1"
                      title={text}
                      style={{
                        maxWidth: '100%',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {text}
                    </Badge>
                  );
                })}
              </Flex>
            </Flex>
          ) : !summaryBelowTrigger && hasSelection ? (
            clearSelectionButton()
          ) : null}
        </Flex>
      ) : hasSelection ? (
        <Flex align="center" style={{ flexShrink: 0 }}>
          <Popover.Trigger>
            {/* A real button: keyboard reachable, and aria-haspopup / aria-expanded are allowed on it. */}
            <button
              type="button"
              className="touch-hit"
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                cursor: 'pointer',
                padding: 0,
                margin: 0,
                border: 'none',
                background: 'none',
                font: 'inherit',
                color: 'inherit',
              }}
            >
              <Flex
                align="center"
                gap="1"
                style={{
                  height: 28,
                  padding: '0 10px',
                  backgroundColor: 'var(--gray-a3)',
                  border: '1px solid var(--gray-a7)',
                  borderRadius: 'var(--radius-2) 0 0 var(--radius-2)',
                  boxSizing: 'border-box',
                }}
              >
                {icon && <MaterialIcon name={icon} size={14} color="var(--neutral-11)" />}
                <Text size="1" weight="medium" style={{ color: 'var(--neutral-11)', lineHeight: '18px', whiteSpace: 'nowrap' }}>
                  {label}
                </Text>
              </Flex>
              <Flex
                align="center"
                justify="center"
                style={{
                  height: 28,
                  padding: '0 10px',
                  backgroundColor: 'var(--gray-a3)',
                  borderTop: '1px solid var(--gray-a7)',
                  borderBottom: '1px solid var(--gray-a7)',
                  borderRight: '1px solid var(--gray-a7)',
                  boxSizing: 'border-box',
                }}
              >
                <Text size="1" style={{ color: 'var(--neutral-11)', fontWeight: 400, lineHeight: '18px', whiteSpace: 'nowrap' }}>
                  {selectionVerb}
                </Text>
              </Flex>
              <Flex
                align="center"
                gap="2"
                style={{
                  height: 28,
                  padding: '0 10px',
                  backgroundColor: 'var(--gray-a3)',
                  borderTop: '1px solid var(--gray-a7)',
                  borderBottom: '1px solid var(--gray-a7)',
                  boxSizing: 'border-box',
                }}
              >
                {onlyValue !== null ? (
                  <>
                    {onlyOption?.customIcon}
                    <Text
                      size="1"
                      weight="medium"
                      style={{
                        color: 'var(--neutral-11)',
                        lineHeight: '18px',
                        whiteSpace: 'nowrap',
                        maxWidth: 180,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                      }}
                    >
                      {optionLabelByValue.get(onlyValue) ?? onlyValue}
                    </Text>
                  </>
                ) : (
                  <>
                    <Flex
                      align="center"
                      justify="center"
                      style={{
                        minWidth: 16,
                        height: 16,
                        padding: '0 5px',
                        borderRadius: 'var(--radius-2)',
                        backgroundColor: 'var(--accent-a3)',
                      }}
                    >
                      <Text size="1" weight="medium" style={{ color: 'var(--accent-a11)', lineHeight: '16px' }}>
                        {selectedValues.length}
                      </Text>
                    </Flex>
                    <Text size="1" weight="medium" style={{ color: 'var(--neutral-11)', lineHeight: '18px', whiteSpace: 'nowrap' }}>
                      {pluralLabel}
                    </Text>
                  </>
                )}
              </Flex>
            </button>
          </Popover.Trigger>
          {/* A real button, so Tab reaches it and Enter or Space clear the filter. */}
          <button
            type="button"
            className="touch-size"
            aria-label={t('filterDropdown.clear', { label, defaultValue: 'Clear {{label}} filter' })}
            onClick={clearFromChip}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: 28,
              height: 28,
              padding: 0,
              margin: 0,
              font: 'inherit',
              color: 'inherit',
              backgroundColor: 'var(--gray-a3)',
              border: '1px solid var(--gray-a7)',
              borderRadius: '0 var(--radius-2) var(--radius-2) 0',
              cursor: 'pointer',
              boxSizing: 'border-box',
              flexShrink: 0,
            }}
          >
            <MaterialIcon name="close" size={14} color="var(--neutral-11)" />
          </button>
        </Flex>
      ) : (
        <Popover.Trigger>
          <Button
            ref={unsetTriggerRef}
            className="touch-hit"
            variant="outline"
            size="1"
            radius="medium"
            color="gray"
            disabled={disabled}
            style={{
              height: 28,
              padding: '0 6px 0 10px',
              gap: 6,
              cursor: disabled ? 'not-allowed' : 'pointer',
              borderRadius: 'var(--radius-2)',
              border: '1px solid var(--olive-4)',
              boxShadow: 'none',
              opacity: disabled ? 0.5 : 1,
            }}
          >
            {icon && (
              <MaterialIcon
                name={icon}
                size={14}
                color="var(--neutral-11)"
              />
            )}
            <Text size="1" style={{ fontWeight: 400, lineHeight: '18px', color: 'var(--neutral-11)' }}>{label}</Text>
            <MaterialIcon name="expand_more" size={14} color="var(--neutral-11)" />
          </Button>
        </Popover.Trigger>
      )}

      <Popover.Content
        // The popover is a dialog: it takes the filter's name, as its trigger does.
        aria-label={label}
        onKeyDown={handleListKeys}
        side="bottom"
        align="start"
        sideOffset={4}
        container={portalContainer ?? undefined}
        style={{
          padding: '8px',
          minWidth: '180px',
          maxWidth: '240px',
          // Frosted like the action menus (shared frost tokens in globals.css)
          backgroundColor: 'var(--frost-bg-strong)',
          backdropFilter: 'var(--frost-filter)',
          WebkitBackdropFilter: 'var(--frost-filter)',
          border: '1px solid var(--olive-3)',
          borderRadius: 'var(--radius-1)',
          boxShadow:
            '0 12px 32px -16px var(--slate-a5, rgba(217, 237, 254, 0.15)), 0 12px 60px 0 var(--black-a3, rgba(0, 0, 0, 0.15))',
          // On a phone the list may open from inside a bottom sheet: it stacks above it, or it opens unreachable behind it.
          // It is opaque there: the frost would show the sheet's own text through the options.
          ...(isMobile
            ? { zIndex: MOBILE_SHEET_Z_INDEX + 1, backgroundColor: 'var(--color-panel-solid)', backdropFilter: 'none', WebkitBackdropFilter: 'none' }
            : {}),
          ...popoverContentStyle,
        }}
      >
        {/* Search input */}
        {searchable && (
          <Box style={{ marginBottom: '8px' }}>
            <TextField.Root
              size="1"
              placeholder={t('form.search')}
              value={searchQuery}
              onChange={(e) => handleSearchChange(e.target.value)}
            >
              <TextField.Slot>
                <MaterialIcon name="search" size={14} color="var(--slate-11)" />
              </TextField.Slot>
            </TextField.Root>
          </Box>
        )}

        {/* Options list */}
        <Flex
          ref={listRef}
          direction="column"
          gap="1"
          className="no-scrollbar"
          onScroll={handleScroll}
          style={{ maxHeight: listMaxHeight ?? (isMobile ? '320px' : '200px'), overflowY: 'auto' }}
        >
          {isLoadingOptions && filteredOptions.length === 0 ? (
            <ListSkeleton variant="menu-row" count={4} statusLabel={t('filterDropdown.loadingOptions')} />
          ) : null}
          {isLoadingOptions && filteredOptions.length > 0 ? (
            <Flex
              align="center"
              gap="2"
              style={{
                padding: '8px 10px',
                marginBottom: 4,
                borderRadius: 'var(--radius-1)',
                backgroundColor: 'var(--gray-a3)',
              }}
            >
              <Spinner size={12} />
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {t('filterDropdown.refreshingOptions')}
              </Text>
            </Flex>
          ) : null}
          {isSingleSelect ? (
            <RadioGroup.Root
              value={selectedValues[0] ?? ''}
              onValueChange={(value) => {
                onSelectionChange(value ? [value] : []);
                if (value) setIsOpen(false);
              }}
            >
              {filteredOptions.map((option) => (
                <Flex
                  key={option.value}
                  title={option.description}
                  align="center"
                  gap="2"
                  onClick={() => selectOption(option.value)}
                  style={{
                    padding: '6px 8px',
                    minHeight: isMobile ? 44 : undefined,
                    borderRadius: 'var(--radius-1)',
                    cursor: 'pointer',
                    backgroundColor: selectedValues.includes(option.value)
                      ? 'var(--gray-a3)'
                      : 'transparent',
                  }}
                >
                  <RadioGroup.Item
                    value={option.value}
                    aria-label={option.label}
                    onClick={(e) => e.stopPropagation()}
                    style={{ cursor: 'pointer', flexShrink: 0 }}
                  />
                  {option.customIcon ? (
                    option.customIcon
                  ) : option.icon ? (
                    <MaterialIcon
                      name={option.icon}
                      size={16}
                      color={option.iconColor || 'var(--slate-11)'}
                    />
                  ) : null}
                  <Text size="2" style={{ color: 'var(--slate-12)' }}>
                    {option.label}
                  </Text>
                </Flex>
              ))}
            </RadioGroup.Root>
          ) : (
            filteredOptions.map((option, i) => (
              <React.Fragment key={option.value}>
              {option.group && option.group !== filteredOptions[i - 1]?.group && (
                <Box role="presentation" style={{ padding: 'var(--space-2) var(--space-2) var(--space-1)' }}>
                  <Text id={`${groupIdBase}-${i}`} as="p" size="1" weight="medium" color="gray">
                    {option.group}
                  </Text>
                  {option.groupNote && (
                    <Text id={`${groupIdBase}-${i}-note`} as="p" size="1" color="gray">
                      {option.groupNote}
                    </Text>
                  )}
                </Box>
              )}
              <Flex
                title={option.description}
                align="center"
                gap="2"
                onClick={() => selectOption(option.value)}
                style={{
                  padding: '6px 8px',
                  minHeight: isMobile ? 44 : undefined,
                  // With a minHeight set, a wrapped long name would be squeezed to it and run over the next row.
                  flexShrink: 0,
                  borderRadius: 'var(--radius-1)',
                  cursor: 'pointer',
                  backgroundColor: selectedValues.includes(option.value)
                    ? 'var(--gray-a3)'
                    : 'transparent',
                }}
              >
                <Checkbox
                  size="1"
                  aria-label={option.label}
                  // A grouped option's heading and note are read with it: the checkboxes alone cannot tell the groups apart.
                  aria-describedby={groupDescription(i)}
                  checked={selectedValues.includes(option.value)}
                  onCheckedChange={() => selectOption(option.value)}
                  onClick={(e) => e.stopPropagation()}
                  style={{ cursor: 'pointer' }}
                />
                {option.customIcon ? (
                  option.customIcon
                ) : option.icon ? (
                  <MaterialIcon
                    name={option.icon}
                    size={16}
                    color={option.iconColor || 'var(--slate-11)'}
                  />
                ) : null}
                <Text size="2" style={{ color: 'var(--slate-12)', minWidth: 0, overflowWrap: 'anywhere' }}>
                  {option.label}
                </Text>
              </Flex>
              </React.Fragment>
            ))
          )}
          {isLoadingMore && (
            <Flex align="center" justify="center" gap="2" style={{ padding: '8px' }}>
              <Spinner size={12} />
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {t('filterDropdown.loadingMore')}
              </Text>
            </Flex>
          )}
          {filteredOptions.length === 0 && !isLoadingMore && !isLoadingOptions && (
            <Text size="2" style={{ color: 'var(--slate-11)', padding: '8px' }}>
              {hasMore && onLoadMore ? t('filterDropdown.nothingYet') : emptyMessage || t('message.noResults')}
            </Text>
          )}
          {listNote && filteredOptions.length > 0 && !isLoadingOptions && (
            <Text as="p" size="1" style={{ color: 'var(--slate-11)', padding: 'var(--space-1) var(--space-2)' }}>
              {listNote}
            </Text>
          )}
          {/* Always offered while more remain: a list that does not scroll (empty or short) never fires the scroll handler. */}
          {hasMore && onLoadMore && !isLoadingMore && !isLoadingOptions && (
            <Flex justify="center" style={{ padding: '0 8px 8px' }}>
              <Button size="1" variant="soft" className="touch-hit" onClick={onLoadMore}>
                {t('filterDropdown.loadMore')}
              </Button>
            </Flex>
          )}
        </Flex>
      </Popover.Content>
    </Popover.Root>
  );
}
