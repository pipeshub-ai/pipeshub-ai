'use client';

import { useTranslation } from 'react-i18next';

import React, { useState, useMemo, useRef, useCallback, useEffect, useId } from 'react';
import { Flex, Box, Text, Popover, Checkbox, RadioGroup } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { FilterChip } from '@/app/components/ui/filter-chip';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SearchField } from '@/app/components/ui/search-field';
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
      intent="quiet"
      size="sm"
      type="button"
      onClick={clearSelection}
    >
      {t('common.clear')}
    </Button>
  );

  const optionRow = (option: FilterOption) => ({
    title: option.description,
    align: 'center' as const,
    gap: '2' as const,
    className: 'hover-fill',
    onClick: () => selectOption(option.value),
    style: {
      padding: '6px 8px',
      minHeight: isMobile ? 44 : 32,
      // With a minHeight set, a wrapped long name would be squeezed to it and run over the next row.
      flexShrink: 0,
      borderRadius: 'var(--radius-2)',
      cursor: 'pointer',
      backgroundColor: selectedValues.includes(option.value) ? 'var(--fill-ghost-hover)' : undefined,
    },
  });

  const optionLabel = (option: FilterOption) => (
    <>
      {option.customIcon ??
        (option.icon && <MaterialIcon name={option.icon} size={16} color={option.iconColor || 'var(--text-secondary)'} />)}
      <Text size="2" style={{ color: 'var(--text-primary)', minWidth: 0, overflowWrap: 'anywhere' }}>
        {option.label}
      </Text>
    </>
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
              type="button"
              intent="secondary"
              className="field-trigger"
              icon={icon}
              iconEnd="expand_more"
              disabled={disabled}
              title={triggerTitle ?? label}
              aria-label={triggerTitle ?? label}
            >
              <Text truncate style={{ flex: 1, textAlign: 'left' }}>
                {label}
              </Text>
              {!summaryBelowTrigger && hasSelection ? (
                <Badge tone="accent">{t('filterDropdown.selectedCount', { count: selectedValues.length })}</Badge>
              ) : null}
            </Button>
          </Popover.Trigger>
          {summaryBelowTrigger && hasSelection ? (
            <Flex direction="column" gap="2">
              <Flex align="center" gap="2" wrap="wrap" justify="between">
                <Badge tone="accent">
                  {t('filterDropdown.selectedCount', { count: selectedValues.length })}
                </Badge>
                {clearSelectionButton()}
              </Flex>
              <Flex wrap="wrap" gap="1" align="start">
                {selectedValues.map((val) => {
                  const text = optionLabelByValue.get(val) ?? val;
                  return (
                    <Badge
                      tone="accent"
                      key={val}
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
        <FilterChip
          icon={icon}
          label={label}
          verb={selectionVerb}
          clearLabel={t('filterDropdown.clear', { label, defaultValue: 'Clear {{label}} filter' })}
          onClear={clearFromChip}
        >
          {onlyValue !== null ? (
            <>
              {onlyOption?.customIcon}
              <Text truncate style={{ maxWidth: 180 }}>
                {optionLabelByValue.get(onlyValue) ?? onlyValue}
              </Text>
            </>
          ) : (
            <>
              <span className="figures">{selectedValues.length}</span> <span>{pluralLabel}</span>
            </>
          )}
        </FilterChip>
      ) : (
        <Popover.Trigger>
          <Button
            type="button"
            intent="secondary"
            size="sm"
            icon={icon}
            iconEnd="expand_more"
            ref={unsetTriggerRef}
            disabled={disabled}
          >
            {label}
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
          padding: 'var(--space-2)',
          minWidth: 180,
          maxWidth: 240,
          // On a phone the list may open from inside a bottom sheet: it stacks above it, or it opens unreachable behind it.
          ...(isMobile ? { zIndex: MOBILE_SHEET_Z_INDEX + 1 } : {}),
          ...popoverContentStyle,
        }}
      >
        {/* Search input */}
        {searchable && (
          <Box style={{ marginBottom: '8px' }}>
            <SearchField size="sm" placeholder={t('form.search')} value={searchQuery} onChange={handleSearchChange} />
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
              style={{ padding: '6px 8px' }}
            >
              <Spinner size={12} />
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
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
                <Flex key={option.value} {...optionRow(option)}>
                  <RadioGroup.Item
                    value={option.value}
                    aria-label={option.label}
                    onClick={(e) => e.stopPropagation()}
                    style={{ cursor: 'pointer', flexShrink: 0 }}
                  />
                  {optionLabel(option)}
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
              <Flex {...optionRow(option)}>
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
                {optionLabel(option)}
              </Flex>
              </React.Fragment>
            ))
          )}
          {isLoadingMore && (
            <Flex align="center" justify="center" gap="2" style={{ padding: '8px' }}>
              <Spinner size={12} />
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t('filterDropdown.loadingMore')}
              </Text>
            </Flex>
          )}
          {filteredOptions.length === 0 && !isLoadingMore && !isLoadingOptions && (
            <Text size="2" style={{ color: 'var(--text-secondary)', padding: '8px' }}>
              {hasMore && onLoadMore ? t('filterDropdown.nothingYet') : emptyMessage || t('message.noResults')}
            </Text>
          )}
          {listNote && filteredOptions.length > 0 && !isLoadingOptions && (
            <Text as="p" size="1" style={{ color: 'var(--text-secondary)', padding: 'var(--space-1) var(--space-2)' }}>
              {listNote}
            </Text>
          )}
          {/* Always offered while more remain: a list that does not scroll (empty or short) never fires the scroll handler. */}
          {hasMore && onLoadMore && !isLoadingMore && !isLoadingOptions && (
            <Flex justify="center" style={{ padding: '0 8px 8px' }}>
              <Button intent="quiet" size="sm" onClick={onLoadMore}>
                {t('filterDropdown.loadMore')}
              </Button>
            </Flex>
          )}
        </Flex>
      </Popover.Content>
    </Popover.Root>
  );
}
