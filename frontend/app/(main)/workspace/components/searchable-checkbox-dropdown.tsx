'use client';

import React, { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { Avatar, Badge, Box, Flex, IconButton, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { getInitials } from '@/app/components/ui/user-avatar';
import { pressable } from '@/app/components/ui/pressable';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

// ========================================
// Types
// ========================================

export interface CheckboxOption {
  id: string;
  label: string;
  /** Optional subtitle (e.g. email) shown below the label */
  subtitle?: string;
  /** Data URI for profile picture */
  profilePicture?: string;
  /**
   * Short word shown beside the label, for an option that is not the sort of
   * thing the list is mostly made of — a service account among colleagues.
   */
  badge?: string;
}

interface SearchableCheckboxDropdownProps {
  /** Available options */
  options: CheckboxOption[];
  /** Currently selected option IDs */
  selectedIds: string[];
  /** Called when selection changes */
  onSelectionChange: (ids: string[]) => void;
  /** Placeholder text */
  placeholder?: string;
  /** Text shown when no options match search */
  emptyText?: string;
  /** Whether the dropdown is disabled */
  disabled?: boolean;
  /** Show avatar + subtitle for each option (user-style rows) */
  showAvatar?: boolean;
  /** Server-side search callback. When provided, search is handled externally. */
  onSearch?: (query: string) => void;
  /** Called when user scrolls to bottom of the options list (infinite scroll). */
  onLoadMore?: () => void;
  /** Whether more options are being loaded */
  isLoadingMore?: boolean;
  /** Whether there are more options to load */
  hasMore?: boolean;
  /** Leave chosen options out of the field, for a caller that lists them itself (with their remove control). */
  hideChips?: boolean;
}

// ========================================
// Component
// ========================================

export function SearchableCheckboxDropdown({
  options,
  selectedIds,
  onSelectionChange,
  placeholder = 'Search or select',
  emptyText = 'No options available',
  disabled = false,
  showAvatar = false,
  onSearch,
  onLoadMore,
  isLoadingMore = false,
  hasMore = false,
  hideChips = false,
}: SearchableCheckboxDropdownProps) {
  const { t } = useTranslation();
  const [isOpen, setIsOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [openDirection, setOpenDirection] = useState<'down' | 'up'>('down');
  const dropdownRef = useRef<HTMLDivElement>(null);
  const chevronRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const chipsContainerRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const searchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const loadMoreLockRef = useRef(false);
  const isServerSearch = !!onSearch;

  // Close on click outside
  useEffect(() => {
    function handleClickOutside(event: MouseEvent) {
      if (
        dropdownRef.current &&
        !dropdownRef.current.contains(event.target as Node)
      ) {
        setIsOpen(false);
      }
    }
    if (isOpen) {
      document.addEventListener('mousedown', handleClickOutside);
    }
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [isOpen]);

  // Escape closes only the open list when focus is in it or nowhere (a clicked
  // row can leave focus on the page). Caught in the capture phase and marked
  // handled, so a surrounding panel or dialog (and what was typed in it) stays
  // open. An Escape from another layer, such as an open menu, is left to it.
  useEffect(() => {
    if (!isOpen) return;
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      const target = e.target instanceof Node ? e.target : null;
      const inList = !!target && !!dropdownRef.current?.contains(target);
      const nowhere = !target || target === document.body || target === document.documentElement;
      if (!inList && !nowhere) return;
      e.preventDefault();
      setIsOpen(false);
      // The field or row that held the focus goes away with the list.
      if (inList) chevronRef.current?.focus();
    };
    window.addEventListener('keydown', handleEscape, true);
    return () => window.removeEventListener('keydown', handleEscape, true);
  }, [isOpen]);

  // Auto-scroll chips container to bottom when selection changes (for wrapped layout)
  useEffect(() => {
    if (chipsContainerRef.current) {
      chipsContainerRef.current.scrollTop =
        chipsContainerRef.current.scrollHeight;
    }
  }, [selectedIds]);

  // Filter options locally only when NOT using server search
  const filteredOptions = useMemo(() => {
    if (isServerSearch) return options;
    if (!searchQuery.trim()) return options;
    const q = searchQuery.toLowerCase();
    return options.filter(
      (o) =>
        o.label.toLowerCase().includes(q) ||
        (o.subtitle && o.subtitle.toLowerCase().includes(q))
    );
  }, [options, searchQuery, isServerSearch]);

  // Debounced server search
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

  // Release scroll lock when parent finishes loading (covers one-frame gap before isLoadingMore updates)
  useEffect(() => {
    if (!isLoadingMore) {
      loadMoreLockRef.current = false;
    }
  }, [isLoadingMore]);

  // Infinite scroll
  const handleScroll = useCallback(() => {
    if (
      !onLoadMore ||
      !hasMore ||
      isLoadingMore ||
      loadMoreLockRef.current
    ) {
      return;
    }
    const el = listRef.current;
    if (!el) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 40) {
      loadMoreLockRef.current = true;
      onLoadMore();
    }
  }, [onLoadMore, hasMore, isLoadingMore]);

  // Reset search when dropdown closes
  useEffect(() => {
    if (!isOpen) {
      setSearchQuery('');
      if (isServerSearch) onSearch!('');
    }
  }, [isOpen, isServerSearch, onSearch]);

  // When client-side filtering removed every loaded row, pull the next page.
  useEffect(() => {
    if (
      isOpen &&
      filteredOptions.length === 0 &&
      hasMore &&
      onLoadMore &&
      !isLoadingMore
    ) {
      onLoadMore();
    }
  }, [isOpen, filteredOptions.length, hasMore, onLoadMore, isLoadingMore]);

  const toggleOption = useCallback(
    (id: string) => {
      if (selectedIds.includes(id)) {
        onSelectionChange(selectedIds.filter((sid) => sid !== id));
      } else {
        onSelectionChange([...selectedIds, id]);
      }
      // Clear search text after selection so the full list is visible again
      setSearchQuery('');
    },
    [selectedIds, onSelectionChange]
  );

  const removeChip = useCallback(
    (id: string) => {
      onSelectionChange(selectedIds.filter((sid) => sid !== id));
    },
    [selectedIds, onSelectionChange]
  );

  const handleTriggerClick = () => {
    if (!disabled) {
      // Determine whether to open up or down based on available space
      if (dropdownRef.current) {
        const rect = dropdownRef.current.getBoundingClientRect();
        const spaceBelow = window.innerHeight - rect.bottom;
        const dropdownHeight = 220; // maxHeight (216) + margin (4)
        setOpenDirection(spaceBelow < dropdownHeight ? 'up' : 'down');
      }
      setIsOpen(true);

      // Focus the input and scroll the trigger into view after dropdown renders
      setTimeout(() => {
        inputRef.current?.focus();
        dropdownRef.current?.scrollIntoView({
          behavior: 'smooth',
          block: 'nearest',
        });
      }, 0);
    }
  };

  const handleSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (
      e.key === 'Backspace' &&
      searchQuery === '' &&
      !hideChips &&
      selectedIds.length > 0
    ) {
      // Remove last selected chip
      onSelectionChange(selectedIds.slice(0, -1));
    }
  };

  // Down goes from the search field into the list; Up and Down move in it, and Up from the first row goes back.
  const handleArrowKeys = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!isOpen || (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') || e.nativeEvent.isComposing) return;
    const rows = Array.from(listRef.current?.querySelectorAll<HTMLElement>('[role="checkbox"]') ?? []);
    const at = rows.indexOf(e.target as HTMLElement);
    if (at === -1 && e.target !== inputRef.current) return;
    e.preventDefault();
    if (e.key === 'ArrowDown') rows[Math.min(at + 1, rows.length - 1)]?.focus();
    else (rows[at - 1] ?? inputRef.current)?.focus();
  };

  const selectedOptions = options.filter((o) => selectedIds.includes(o.id));

  return (
    <Box ref={dropdownRef} onKeyDown={handleArrowKeys} style={{ position: 'relative' }}>
      {/* Trigger */}
      <Box
        onClick={handleTriggerClick}
        style={{
          display: 'flex',
          alignItems: 'flex-start',
          gap: 'var(--space-1)',
          width: '100%',
          // 32px like the text fields beside it (1px border + 3px + a 24px row); the 2px focus border eats 1px of padding.
          minHeight: 'var(--space-6)',
          padding: isOpen ? '2px 9px 2px 3px' : '3px 10px 3px 4px',
          backgroundColor: 'var(--color-surface)',
          border: `${isOpen ? 2 : 1}px solid ${isOpen ? 'var(--accent-8)' : 'var(--slate-a5)'}`,
          borderRadius: 'var(--radius-2)',
          cursor: disabled ? 'not-allowed' : 'pointer',
          boxSizing: 'border-box',
          opacity: disabled ? 0.6 : 1,
        }}
      >
        {/* Chips + input area */}
        <Flex
          ref={chipsContainerRef}
          align="start"
          gap="1"
          style={{
            flex: 1,
            flexWrap: 'wrap',
            maxHeight: 120,
            overflowY: 'auto',
            minWidth: 0,
          }}
        >
          {(hideChips ? [] : selectedOptions).map((opt) => (
            <Flex
              key={opt.id}
              align="center"
              gap="1"
              style={{
                backgroundColor: 'var(--slate-a3)',
                borderRadius: 'var(--radius-2)',
                padding: '2px 8px',
                flexShrink: 0,
                whiteSpace: 'nowrap',
              }}
            >
              <Text
                size="2"
                weight="medium"
                style={{ color: 'var(--slate-12)' }}
              >
                {opt.label}
              </Text>
              {opt.badge && (
                // Kept on the chip as well as in the list. Once the list is
                // closed the chips are all that is left, and a machine
                // identity should not read as a colleague there either.
                <Badge color="gray" size="1" style={{ flexShrink: 0 }}>
                  {opt.badge}
                </Badge>
              )}
              <Box
                {...pressable((e) => {
                  e.stopPropagation();
                  removeChip(opt.id);
                })}
                aria-label={t('shareSidebar.removeSelection', { name: opt.label })}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  cursor: 'pointer',
                  flexShrink: 0,
                }}
              >
                <MaterialIcon
                  name="close"
                  size={14}
                  color="var(--slate-11)"
                />
              </Box>
            </Flex>
          ))}

          {isOpen ? (
            <input
              ref={inputRef}
              type="text"
              value={searchQuery}
              onChange={(e) => handleSearchChange(e.target.value)}
              onKeyDown={handleSearchKeyDown}
              placeholder={hideChips || selectedIds.length === 0 ? placeholder : ''}
              style={{
                border: 'none',
                outline: 'none',
                backgroundColor: 'transparent',
                fontSize: 14,
                lineHeight: '20px',
                fontFamily: 'var(--default-font-family)',
                color: 'var(--slate-12)',
                flex: 1,
                minWidth: 80,
                padding: '2px 4px',
              }}
            />
          ) : (
            (hideChips || selectedIds.length === 0) && (
              <Text
                size="2"
                style={{
                  color: 'var(--slate-a11)',
                  padding: '2px 4px',
                }}
              >
                {placeholder}
              </Text>
            )
          )}
        </Flex>

        {/* Chevron: the way in and out of the list for the keyboard */}
        <IconButton
          ref={chevronRef}
          type="button"
          variant="ghost"
          color="gray"
          size="1"
          disabled={disabled}
          onClick={(e) => {
            e.stopPropagation();
            if (isOpen) setIsOpen(false);
            else handleTriggerClick();
          }}
          aria-label={placeholder}
          aria-expanded={isOpen}
          style={{ flexShrink: 0, width: 16, height: 24, padding: 0, margin: 0 }}
        >
          <MaterialIcon
            name={isOpen ? 'expand_less' : 'expand_more'}
            size={16}
            color="var(--slate-11)"
          />
        </IconButton>
      </Box>

      {/* Dropdown list */}
      {isOpen && (
        <Box
          ref={listRef}
          className="no-scrollbar menu-in"
          onScroll={handleScroll}
          style={{
            ...(openDirection === 'up' && ({ '--menu-origin': 'bottom', '--surface-slide': '0 6px' } as React.CSSProperties)),
            position: 'absolute',
            ...(openDirection === 'down'
              ? { top: '100%', marginTop: 'var(--space-1)' }
              : { bottom: '100%', marginBottom: 'var(--space-1)' }),
            left: 0,
            right: 0,
            maxHeight: 216,
            overflowY: 'auto',
            backgroundColor: 'var(--olive-2)',
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-2)',
            boxShadow: 'var(--shadow-popover)',
            zIndex: 100,
          }}
        >
          {filteredOptions.length === 0 && !isLoadingMore ? (
            hasMore ? (
              <ListSkeleton variant="menu-row" count={4} style={{ padding: 'var(--space-2)' }} />
            ) : (
              <Flex align="center" justify="center" style={{ padding: 'var(--space-4)' }}>
                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                  {emptyText}
                </Text>
              </Flex>
            )
          ) : (
            filteredOptions.map((option) => {
              const isChecked = selectedIds.includes(option.id);

              return (
                <Flex
                  key={option.id}
                  align="center"
                  gap="3"
                  {...pressable(() => toggleOption(option.id))}
                  role="checkbox"
                  aria-checked={isChecked}
                  onMouseEnter={(e) => {
                    (e.currentTarget as HTMLElement).style.backgroundColor =
                      'var(--slate-a3)';
                  }}
                  onMouseLeave={(e) => {
                    (e.currentTarget as HTMLElement).style.backgroundColor =
                      'transparent';
                  }}
                  style={{
                    padding: 'var(--space-2) var(--space-4)',
                    cursor: 'pointer',
                    // The list clips what is drawn outside a row, the focus ring included.
                    outlineOffset: -2,
                  }}
                >
                  {/* Custom checkbox */}
                  <Box
                    style={{
                      width: 'var(--space-4)',
                      height: 'var(--space-4)',
                      borderRadius: 'var(--radius-1)',
                      border: isChecked
                        ? 'none'
                        : '1px solid var(--slate-a7)',
                      backgroundColor: isChecked
                        ? 'var(--emerald-9)'
                        : 'transparent',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexShrink: 0,
                    }}
                  >
                    {isChecked && (
                      <MaterialIcon
                        name="check"
                        size={12}
                        color="white"
                      />
                    )}
                  </Box>

                  {showAvatar ? (
                    <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
                      <Avatar
                        size="2"
                        variant="soft"
                        src={option.profilePicture}
                        // The same initials as the user's avatar everywhere else.
                        fallback={getInitials({ fullName: option.label, email: option.subtitle })}
                        style={{
                          width: 'var(--space-7)',
                          height: 'var(--space-7)',
                          flexShrink: 0,
                        }}
                      />
                      <Flex direction="column" style={{ minWidth: 0 }}>
                        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                          <Text
                            size="2"
                            weight="medium"
                            style={{
                              color: 'var(--slate-12)',
                              whiteSpace: 'nowrap',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {option.label}
                          </Text>
                          {option.badge && (
                            <Badge color="gray" size="1" style={{ flexShrink: 0 }}>
                              {option.badge}
                            </Badge>
                          )}
                        </Flex>
                        {option.subtitle && (
                          <Text
                            size="1"
                            style={{
                              color: 'var(--slate-11)',
                              whiteSpace: 'nowrap',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {option.subtitle}
                          </Text>
                        )}
                      </Flex>
                    </Flex>
                  ) : (
                    <Text
                      size="2"
                      style={{ color: 'var(--slate-12)' }}
                    >
                      {option.label}
                    </Text>
                  )}
                </Flex>
              );
            })
          )}
          {isLoadingMore && <ListSkeleton variant="menu-row" count={2} style={{ padding: 'var(--space-2)' }} />}
        </Box>
      )}
    </Box>
  );
}

export type { SearchableCheckboxDropdownProps };
