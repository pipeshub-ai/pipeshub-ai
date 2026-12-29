'use client';

import React, { useState, useMemo, useEffect } from 'react';
import { Flex, Box, Text, Popover, Tabs, TextField } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { FilterChip } from '@/app/components/ui/filter-chip';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useTranslation } from 'react-i18next';

/**
 * Date filter type for the DateRangePicker component
 * - 'on': Exact date match
 * - 'between': Date range (from-to)
 * - 'before': Dates before the selected date
 * - 'after': Dates after the selected date
 */
export type DateFilterType = 'on' | 'between' | 'before' | 'after';

/**
 * Props for the DateRangePicker component
 */
export interface DateRangePickerProps {
  /** Label text displayed on the trigger button */
  label: string;
  /** Optional Google Material Icon name to display on the trigger button */
  icon?: string;
  /** Start date in ISO format (YYYY-MM-DD) */
  startDate?: string;
  /** End date in ISO format (YYYY-MM-DD) - only used when dateType is 'between' */
  endDate?: string;
  /** Current date filter type (controlled from parent) */
  dateType?: DateFilterType;
  /** Callback fired when date(s) are applied - includes the date type */
  onApply: (startDate: string, endDate: string | undefined, dateType: DateFilterType) => void;
  /** Callback fired when dates are cleared */
  onClear: () => void;
  /** Default tab to show when opening (optional) */
  defaultDateType?: DateFilterType;
  /**
   * When true, values use local `YYYY-MM-DDTHH:mm` and a time control is shown for each active boundary.
   * Date-only `YYYY-MM-DD` props still work; time defaults to `00:00`.
   */
  withTime?: boolean;
  /** Hide type tabs and keep this mode (e.g. connector filters where the operator is fixed). */
  fixedDateType?: DateFilterType;
  /** Portal container for popover content (e.g. nested panel) so the menu stacks correctly. */
  portalContainer?: HTMLElement | null;
  /**
   * `toolbar`: multi-segment trigger when a value is set (e.g. users filters).
   * `field`: one outline control, full width, value text + ellipsis (e.g. connector sync filters).
   */
  triggerVariant?: 'toolbar' | 'field';
  /**
   * When `triggerVariant` is `field` and there is a selection, show a Clear control under the trigger
   * (same idea as `FilterDropdown` `summaryBelowTrigger`).
   */
  summaryBelowTrigger?: boolean;
  /** Latest day that can be picked (`YYYY-MM-DD`); later days are shown but cannot be selected. */
  maxDate?: string;
  /**
   * Draw the tabs and the calendar in place, with no trigger and no popover, for a surface that is already a panel.
   * There is no Apply: `onApply` fires as soon as the dates are complete (one click for On, Before and After, the
   * second for Between), and the calendar follows `startDate`, `endDate` and `dateType` when the parent changes them.
   */
  inline?: boolean;
}

/**
 * Format Date object to ISO date string (YYYY-MM-DD)
 * @param date - Date object
 * @returns ISO date string
 */
const formatDateForInput = (date: Date): string => {
  const year = date.getFullYear();
  const month = (date.getMonth() + 1).toString().padStart(2, '0');
  const day = date.getDate().toString().padStart(2, '0');
  return `${year}-${month}-${day}`;
};

/** Calendar / range comparisons use the date portion only. */
function dateKey(iso: string | null): string {
  if (!iso) return '';
  return iso.slice(0, 10);
}

function parseDateTimeBoundary(s: string | undefined | null): { date: string; time: string } {
  if (!s?.trim()) return { date: '', time: '00:00' };
  const tIdx = s.indexOf('T');
  if (tIdx >= 0) {
    const date = s.slice(0, 10);
    const rest = s.slice(tIdx + 1);
    const hm = rest.slice(0, 5);
    return { date, time: /^\d{2}:\d{2}$/.test(hm) ? hm : '00:00' };
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return { date: s, time: '00:00' };
  return { date: '', time: '00:00' };
}

function mergeDateTime(dateYYYYMMDD: string, timeHHmm: string): string {
  if (!dateYYYYMMDD) return '';
  const t = (timeHHmm || '00:00').slice(0, 5);
  return `${dateYYYYMMDD}T${t}`;
}

function formatBoundaryForDisplay(raw: string, withTime: boolean): string {
  if (!raw) return '';
  const d = dateKey(raw);
  if (!d) return '';
  const [year, month, day] = d.split('-').map(Number);
  const displayDay = day.toString().padStart(2, '0');
  const displayMonth = month.toString().padStart(2, '0');
  const displayYear = year.toString().slice(-2);
  const datePart = `${displayDay}/${displayMonth}/${displayYear}`;
  if (withTime && raw.includes('T')) {
    const { time } = parseDateTimeBoundary(raw);
    return `${datePart} · ${time}`;
  }
  return datePart;
}

/**
 * Get number of days in a given month
 */
/** The month and year a stored `YYYY-MM-DD` names, read from its text: parsing it as a date reads it as UTC midnight, which is the day before in a zone west of UTC. */
export const monthOfDay = (day: string): { month: number; year: number } => ({
  month: Number(day.slice(5, 7)) - 1,
  year: Number(day.slice(0, 4)),
});

const getDaysInMonth = (year: number, month: number): number => {
  return new Date(year, month + 1, 0).getDate();
};

/**
 * Get the day of week (0-6) for the first day of a month
 */
const getFirstDayOfMonth = (year: number, month: number): number => {
  return new Date(year, month, 1).getDay();
};

/** The calendar's day and month names in the app's language: a Sunday-first week (as the grid is laid out), two characters of the short name. */
const weekdayNames = (locale: string): string[] => {
  const fmt = new Intl.DateTimeFormat(locale, { weekday: 'short' });
  return Array.from({ length: 7 }, (_, i) => Array.from(fmt.format(new Date(2021, 7, 1 + i))).slice(0, 2).join(''));      // 1 Aug 2021 is a Sunday
};
const monthNames = (locale: string): string[] => {
  const fmt = new Intl.DateTimeFormat(locale, { month: 'long' });
  return Array.from({ length: 12 }, (_, i) => fmt.format(new Date(2021, i, 15)));
};

/**
 * DateRangePicker - A reusable date picker component with type selection tabs
 *
 * @description Provides a calendar-based date picker with tabs for selecting
 * the date filter type (On, Between, Before, After).
 *
 * Features include:
 * - Tabs for selecting date filter type
 * - Custom calendar UI with month navigation
 * - Shows previous/next month days at reduced opacity
 * - Today indicator dot
 * - Visual highlighting for selected dates and ranges
 * - Apply/Clear actions
 * - Formatted date display (DD/MM/YY)
 *
 * @example
 * ```tsx
 * <DateRangePicker
 *   label="Created At"
 *   icon="calendar_today"
 *   startDate={filter.createdAfter}
 *   endDate={filter.createdBefore}
 *   dateType={filter.createdDateType}
 *   onApply={(start, end, type) => setFilter({
 *     createdAfter: start,
 *     createdBefore: end,
 *     createdDateType: type,
 *   })}
 *   onClear={() => setFilter({
 *     createdAfter: undefined,
 *     createdBefore: undefined,
 *     createdDateType: undefined,
 *   })}
 *   defaultDateType="between"
 * />
 * ```
 */
export function DateRangePicker({
  label,
  icon,
  startDate,
  endDate,
  dateType,
  onApply,
  onClear,
  defaultDateType = 'between',
  withTime = false,
  fixedDateType,
  portalContainer,
  triggerVariant = 'toolbar',
  summaryBelowTrigger = false,
  maxDate,
  inline = false,
}: DateRangePickerProps) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || 'en-US';
  const WEEKDAYS = useMemo(() => weekdayNames(locale), [locale]);
  const MONTHS = useMemo(() => monthNames(locale), [locale]);
  const DATE_TYPE_LABELS: Record<DateFilterType, string> = {
    on: t('dateRangePicker.on'),
    between: t('dateRangePicker.between'),
    before: t('dateRangePicker.before'),
    after: t('dateRangePicker.after'),
  };
  const effectiveDateType = fixedDateType ?? dateType ?? defaultDateType;

  const [isOpen, setIsOpen] = useState(false);
  const anchorForCalendar = (s?: string, e?: string) => (s || e || '').slice(0, 10);
  const [currentMonth, setCurrentMonth] = useState(() => {
    const a = anchorForCalendar(startDate, endDate);
    return a ? monthOfDay(a).month : new Date().getMonth();
  });
  const [currentYear, setCurrentYear] = useState(() => {
    const a = anchorForCalendar(startDate, endDate);
    return a ? monthOfDay(a).year : new Date().getFullYear();
  });
  const [selectedStart, setSelectedStart] = useState<string | null>(startDate || null);
  const [selectedEnd, setSelectedEnd] = useState<string | null>(endDate || null);
  const [isSelectingEnd, setIsSelectingEnd] = useState(false);
  const [hoveredDay, setHoveredDay] = useState<string | null>(null);
  const [selectedDateType, setSelectedDateType] = useState<DateFilterType>(effectiveDateType);

  useEffect(() => {
    if (fixedDateType) setSelectedDateType(fixedDateType);
    else if (dateType) setSelectedDateType(dateType);
  }, [fixedDateType, dateType]);

  // Inline, the parent owns the value: a clear or a change from outside shows here too.
  useEffect(() => {
    if (!inline) return;
    if (dateType === 'between') {
      setSelectedStart(startDate || null);
      setSelectedEnd(endDate || null);
    } else {
      setSelectedStart(startDate || endDate || null);
      setSelectedEnd(null);
    }
    setIsSelectingEnd(false);
  }, [inline, startDate, endDate, dateType]);

  // A date set from outside brings its month into view. Only a change of the dates does: moving through months, or a
  // change of mode, leaves the calendar where the person put it.
  useEffect(() => {
    if (!inline) return;
    const a = anchorForCalendar(startDate, endDate);
    if (!a) return;
    const { month, year } = monthOfDay(a);
    setCurrentMonth(month);
    setCurrentYear(year);
  }, [inline, startDate, endDate]);

  const hasSelection = dateType === 'between'
    ? !!startDate && !!endDate
    : dateType === 'before'
    ? !!endDate
    : !!startDate;

  // Generate calendar days for the current month (including prev/next month days)
  const calendarDays = useMemo(() => {
    const daysInMonth = getDaysInMonth(currentYear, currentMonth);
    const firstDay = getFirstDayOfMonth(currentYear, currentMonth);
    const prevMonth = currentMonth === 0 ? 11 : currentMonth - 1;
    const prevYear = currentMonth === 0 ? currentYear - 1 : currentYear;
    const prevMonthDays = getDaysInMonth(prevYear, prevMonth);

    const days: Array<{ day: number; isCurrentMonth: boolean }> = [];

    // Previous month trailing days
    for (let i = firstDay - 1; i >= 0; i--) {
      days.push({ day: prevMonthDays - i, isCurrentMonth: false });
    }

    // Current month days
    for (let i = 1; i <= daysInMonth; i++) {
      days.push({ day: i, isCurrentMonth: true });
    }

    // Next month leading days (fill to 42 cells for 6 rows)
    const remaining = 42 - days.length;
    for (let i = 1; i <= remaining; i++) {
      days.push({ day: i, isCurrentMonth: false });
    }

    return days;
  }, [currentMonth, currentYear]);

  // Check if a day is today
  const isToday = (day: number, isCurrentMonth: boolean): boolean => {
    if (!isCurrentMonth) return false;
    const today = new Date();
    return (
      day === today.getDate() &&
      currentMonth === today.getMonth() &&
      currentYear === today.getFullYear()
    );
  };

  // Navigate to previous month
  const goToPreviousMonth = () => {
    if (currentMonth === 0) {
      setCurrentMonth(11);
      setCurrentYear(currentYear - 1);
    } else {
      setCurrentMonth(currentMonth - 1);
    }
  };

  // Navigate to next month
  const goToNextMonth = () => {
    if (currentMonth === 11) {
      setCurrentMonth(0);
      setCurrentYear(currentYear + 1);
    } else {
      setCurrentMonth(currentMonth + 1);
    }
  };

  // Handle day click - supports both single and range selection based on date type
  const isBeyondMax = (day: number) => Boolean(maxDate) && formatDateForInput(new Date(currentYear, currentMonth, day)) > (maxDate as string);

  const handleDayClick = (day: number) => {
    if (isBeyondMax(day)) return;
    const dateStr = formatDateForInput(new Date(currentYear, currentMonth, day));

    if (selectedDateType !== 'between') {
      const prevSource =
        selectedDateType === 'before' ? selectedStart || selectedEnd : selectedStart;
      const { time: prevTime } = parseDateTimeBoundary(prevSource);
      const merged = withTime ? mergeDateTime(dateStr, prevTime) : dateStr;
      setSelectedStart(merged);
      setSelectedEnd(null);
      if (inline) onApply(merged, undefined, selectedDateType);
    } else {
      if (!selectedStart || !isSelectingEnd) {
        const { time: startTime } = parseDateTimeBoundary(selectedStart);
        const merged = withTime ? mergeDateTime(dateStr, startTime || '00:00') : dateStr;
        setSelectedStart(merged);
        setSelectedEnd(null);
        setIsSelectingEnd(true);
      } else {
        const { time: endTime } = parseDateTimeBoundary(selectedEnd);
        const endMerged = withTime ? mergeDateTime(dateStr, endTime || '00:00') : dateStr;
        const startKey = dateKey(selectedStart);
        if (dateStr < startKey) {
          setSelectedEnd(selectedStart);
          setSelectedStart(endMerged);
          if (inline) onApply(endMerged, selectedStart, 'between');
        } else {
          setSelectedEnd(endMerged);
          if (inline) onApply(selectedStart, endMerged, 'between');
        }
        setIsSelectingEnd(false);
      }
    }
  };

  // Handle date type tab change
  const handleDateTypeChange = (newType: string) => {
    setSelectedDateType(newType as DateFilterType);
    // Reset end date selection when switching from 'between' to single date mode
    if (newType !== 'between') {
      setSelectedEnd(null);
      setIsSelectingEnd(false);
      // Inline there is no Apply: a day already picked takes the new way of reading it at once.
      const boundary = selectedStart || selectedEnd;
      if (inline && boundary) onApply(boundary, undefined, newType as DateFilterType);
    }
  };

  // Check if a day is selected (start or end)
  const isDaySelected = (day: number): boolean => {
    const dateStr = formatDateForInput(new Date(currentYear, currentMonth, day));
    return dateStr === dateKey(selectedStart) || dateStr === dateKey(selectedEnd);
  };

  // Check if a day is within the selected range
  const isDayInRange = (day: number): boolean => {
    if (!selectedStart || !selectedEnd || selectedDateType !== 'between') return false;
    const dateStr = formatDateForInput(new Date(currentYear, currentMonth, day));
    const a = dateKey(selectedStart);
    const b = dateKey(selectedEnd);
    return dateStr > a && dateStr < b;
  };

  // Check if a day is within the hover preview range (between mode, selecting end date)
  const isDayInHoverRange = (day: number): boolean => {
    if (!selectedStart || !hoveredDay || !isSelectingEnd || selectedDateType !== 'between') return false;
    const dateStr = formatDateForInput(new Date(currentYear, currentMonth, day));
    const hk = dateKey(hoveredDay);
    const sk = dateKey(selectedStart);
    const rangeStart = sk < hk ? sk : hk;
    const rangeEnd = sk < hk ? hk : sk;
    return dateStr >= rangeStart && dateStr <= rangeEnd;
  };

  // Handle apply button click
  const handleApply = () => {
    if (selectedDateType === 'between') {
      if (!selectedStart || !selectedEnd) return;
      onApply(selectedStart, selectedEnd, selectedDateType);
    } else {
      const boundary = selectedStart || selectedEnd;
      if (!boundary) return;
      onApply(boundary, undefined, selectedDateType);
    }
    setIsOpen(false);
  };

  // Handle clear button click
  const handleClear = (e: React.SyntheticEvent) => {
    e.stopPropagation();
    setSelectedStart(null);
    setSelectedEnd(null);
    onClear();
  };

  // Get formatted date value for the applied chip
  const getDateValue = (): string => {
    if (dateType === 'before') {
      return endDate ? formatBoundaryForDisplay(endDate, withTime) : '';
    }
    if (!startDate) return '';
    const formattedStart = formatBoundaryForDisplay(startDate, withTime);
    if (dateType === 'between' && endDate) {
      return `${formattedStart} · ${formatBoundaryForDisplay(endDate, withTime)}`;
    }
    return formattedStart;
  };

  /** Single-line summary for field-style triggers (operator mode + stored value). */
  const getFieldTriggerSummary = (): string => {
    const valuePart = getDateValue();
    if (!dateType) return valuePart;
    const mode = DATE_TYPE_LABELS[dateType];
    return valuePart ? `${mode} · ${valuePart}` : mode;
  };

  // Check if Apply button should be disabled
  const isApplyDisabled =
    selectedDateType === 'between'
      ? !selectedStart || !selectedEnd
      : selectedDateType === 'before'
        ? !(selectedStart || selectedEnd)
        : !selectedStart;

  // Reset state when opening the popover
  const handleOpenChange = (open: boolean) => {
    if (open) {
      let nextStart = startDate || null;
      let nextEnd = endDate || null;
      const eff = fixedDateType ?? dateType ?? defaultDateType;
      if (eff === 'before' && nextEnd && !nextStart) {
        nextStart = nextEnd;
        nextEnd = null;
      }
      setSelectedStart(nextStart);
      setSelectedEnd(nextEnd);
      setSelectedDateType(fixedDateType ?? dateType ?? defaultDateType);
      setIsSelectingEnd(false);
      const anchor = anchorForCalendar(nextStart ?? undefined, nextEnd ?? undefined);
      if (anchor) {
        const { month, year } = monthOfDay(anchor);
        setCurrentMonth(month);
        setCurrentYear(year);
      }
    }
    setIsOpen(open);
  };

  const fieldClearRow = summaryBelowTrigger && hasSelection && (
    <Flex justify="end" style={{ width: '100%' }}>
      <Button
        intent="quiet"
        size="sm"
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          handleClear(e);
        }}
      >
        Clear
      </Button>
    </Flex>
  );

  const triggerToolbar = hasSelection ? (
    <FilterChip
      icon={icon}
      label={label}
      verb={dateType ? DATE_TYPE_LABELS[dateType].toLocaleLowerCase(locale) : 'on'}
      clearLabel={t('chat.composerFilters.clearDate')}
      onClear={handleClear}
    >
      <span className="figures">{getDateValue()}</span>
    </FilterChip>
  ) : (
    <Popover.Trigger>
      <Button type="button" intent="secondary" size="sm" icon={icon} iconEnd="expand_more">
        {label}
      </Button>
    </Popover.Trigger>
  );

  const triggerField = (
    <Flex direction="column" gap="2" style={{ width: '100%', minWidth: 0 }}>
      <Popover.Trigger>
        <Button
          type="button"
          intent="secondary"
          className="field-trigger"
          icon={icon}
          iconEnd="expand_more"
          title={hasSelection ? getFieldTriggerSummary() : label}
          aria-label={hasSelection ? getFieldTriggerSummary() : label}
        >
          <Text truncate style={{ flex: 1, textAlign: 'left' }}>
            {hasSelection ? getFieldTriggerSummary() : label}
          </Text>
        </Button>
      </Popover.Trigger>
      {summaryBelowTrigger && hasSelection ? fieldClearRow : null}
    </Flex>
  );

  const pickerBody = (
    <>
        {!fixedDateType ? (
          <Tabs.Root value={selectedDateType} onValueChange={handleDateTypeChange}>
            <Tabs.List
              style={{
                display: 'flex',
                // The active tab's underline overlaps the list's own by 2px (its negative margin): clip that, so the list never scrolls.
                overflow: 'hidden',
                boxShadow: 'inset 0 -1px 0 0 var(--border-default)',
                marginBottom: '8px',
                backgroundColor: 'transparent',
              }}
            >
              {((inline ? ['on', 'before', 'after', 'between'] : ['on', 'between', 'before', 'after']) as DateFilterType[]).map((type) => (
                <Tabs.Trigger
                  key={type}
                  value={type}
                  style={{
                    flex: 1,
                    padding: '8px 4px',
                    backgroundColor: 'transparent',
                    border: 'none',
                    borderBottom:
                      selectedDateType === type
                        ? '2px solid var(--accent-10)'
                        : '2px solid transparent',
                    marginBottom: '-2px',
                    color: selectedDateType === type ? 'var(--text-primary)' : 'var(--text-secondary)',
                    fontWeight: selectedDateType === type ? '500' : '400',
                    fontSize: 'var(--font-size-1)',
                    cursor: 'pointer',
                    minWidth: 0,
                    whiteSpace: 'nowrap',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                  }}
                >
                  {DATE_TYPE_LABELS[type]}
                </Tabs.Trigger>
              ))}
            </Tabs.List>
          </Tabs.Root>
        ) : null}

        {/* Date input display */}
        {!inline && (
        <Flex
          align="center"
          justify="between"
          style={{
            padding: '8px 16px',
            // Translucent so the popover's frost shows through
            backgroundColor: 'var(--fill-ghost-hover)',
            borderRadius: 'var(--radius-2)',
            marginBottom: withTime ? '8px' : '16px',
            border: '1px solid var(--border-default)',
          }}
        >
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {(() => {
              const primary = selectedStart || selectedEnd;
              if (selectedDateType === 'between' && !primary) return 'Start Date - End Date';
              if (!primary) return 'Pick a date';
              if (selectedDateType === 'between' && selectedStart && selectedEnd) {
                return `${formatBoundaryForDisplay(selectedStart, withTime)} - ${formatBoundaryForDisplay(selectedEnd, withTime)}`;
              }
              if (selectedDateType === 'between' && isSelectingEnd && hoveredDay) {
                return `${formatBoundaryForDisplay(selectedStart!, withTime)} - ${formatBoundaryForDisplay(hoveredDay, withTime)}`;
              }
              if (selectedDateType === 'between' && isSelectingEnd) {
                return `${formatBoundaryForDisplay(selectedStart!, withTime)} - End Date`;
              }
              return formatBoundaryForDisplay(primary, withTime);
            })()}
          </Text>
          <MaterialIcon name="calendar_today" size={20} color="var(--text-secondary)" />
        </Flex>
        )}

        {withTime ? (
          <Flex direction="column" gap="2" style={{ marginBottom: '12px' }}>
            {selectedDateType === 'between' ? (
              <Flex align="center" gap="3" wrap="wrap">
                <Flex direction="column" gap="1" style={{ flex: '1 1 120px', minWidth: 0 }}>
                  <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                    Start time
                  </Text>
                  <TextField.Root
                    type="time"
                    aria-label="Start time"
                    step={60}
                    disabled={!selectedStart}
                    value={parseDateTimeBoundary(selectedStart).time}
                    onChange={(e) => {
                      const { date } = parseDateTimeBoundary(selectedStart);
                      if (!date) return;
                      setSelectedStart(mergeDateTime(date, e.target.value));
                    }}
                  />
                </Flex>
                <Flex direction="column" gap="1" style={{ flex: '1 1 120px', minWidth: 0 }}>
                  <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                    End time
                  </Text>
                  <TextField.Root
                    type="time"
                    aria-label="End time"
                    step={60}
                    disabled={!selectedEnd}
                    value={parseDateTimeBoundary(selectedEnd).time}
                    onChange={(e) => {
                      const { date } = parseDateTimeBoundary(selectedEnd);
                      if (!date) return;
                      setSelectedEnd(mergeDateTime(date, e.target.value));
                    }}
                  />
                </Flex>
              </Flex>
            ) : (
              <Flex direction="column" gap="1" style={{ width: '100%' }}>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  Time
                </Text>
                <TextField.Root
                  type="time"
                  aria-label="Time"
                  step={60}
                  disabled={!(selectedStart || selectedEnd)}
                  value={parseDateTimeBoundary(selectedStart || selectedEnd).time}
                  onChange={(e) => {
                    const src = selectedStart || selectedEnd;
                    const { date } = parseDateTimeBoundary(src);
                    if (!date) return;
                    const merged = mergeDateTime(date, e.target.value);
                    if (selectedDateType === 'before') {
                      setSelectedStart(merged);
                      setSelectedEnd(null);
                    } else {
                      setSelectedStart(merged);
                    }
                  }}
                  style={{ maxWidth: 200 }}
                />
              </Flex>
            )}
          </Flex>
        ) : null}

        {/* Calendar container */}
        <Box
          style={{
            backgroundColor: 'var(--fill-ghost-hover)',
            borderRadius: 'var(--radius-2)',
            padding: '8px',
            border: '1px solid var(--border-default)',
          }}
        >
          {/* Month navigation */}
          <Flex align="center" justify="between" style={{ marginBottom: '16px', padding: '4px 8px' }}>
            <IconButton type="button" icon="chevron_left" aria-label={t('common.previousMonth')} onClick={goToPreviousMonth} />
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {MONTHS[currentMonth]} {currentYear}
            </Text>
            <IconButton type="button" icon="chevron_right" aria-label={t('common.nextMonth')} onClick={goToNextMonth} />
          </Flex>

          {/* Weekday headers */}
          <Box
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(7, 1fr)',
              gap: '0px',
              marginBottom: '4px',
            }}
          >
            {WEEKDAYS.map((day) => (
              <Flex
                key={day}
                align="center"
                justify="center"
                style={{ height: '24px' }}
              >
                <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                  {day}
                </Text>
              </Flex>
            ))}
          </Box>

          {/* Calendar days */}
          <Box
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(7, 1fr)',
              gap: '0px',
            }}
          >
            {calendarDays.map(({ day, isCurrentMonth }, index) => {
              const selected = isCurrentMonth && isDaySelected(day);
              const inRange = isCurrentMonth && (isDayInRange(day) || isDayInHoverRange(day));
              return (
              <Flex
                key={index}
                className={isCurrentMonth && !selected && !inRange ? 'hover-fill focus-ring-inset' : 'focus-ring-inset'}
                direction="column"
                align="center"
                justify="center"
                onClick={() => isCurrentMonth && handleDayClick(day)}
                // A day is a button for the keyboard too: Tab reaches it, Enter or Space picks it.
                role={isCurrentMonth ? 'button' : undefined}
                tabIndex={isCurrentMonth && !isBeyondMax(day) ? 0 : undefined}
                aria-pressed={isCurrentMonth ? selected : undefined}
                aria-label={isCurrentMonth ? formatDateForInput(new Date(currentYear, currentMonth, day)) : undefined}
                onKeyDown={(e) => {
                  if (!isCurrentMonth || (e.key !== 'Enter' && e.key !== ' ')) return;
                  e.preventDefault();
                  handleDayClick(day);
                }}
                aria-disabled={isCurrentMonth && isBeyondMax(day) ? true : undefined}
                onMouseEnter={() => {
                  if (isCurrentMonth && isSelectingEnd && selectedDateType === 'between') {
                    setHoveredDay(formatDateForInput(new Date(currentYear, currentMonth, day)));
                  }
                }}
                onMouseLeave={() => {
                  if (hoveredDay) setHoveredDay(null);
                }}
                style={{
                  height: 36,
                  borderRadius: selected || !inRange ? 'var(--radius-2)' : 0,
                  cursor: isCurrentMonth && !isBeyondMax(day) ? 'pointer' : 'default',
                  opacity: !isCurrentMonth ? 0.3 : isBeyondMax(day) ? 0.4 : 1,
                  backgroundColor: selected ? 'var(--accent-9)' : inRange ? 'var(--accent-a4)' : undefined,
                  color: selected ? 'var(--accent-contrast)' : 'var(--text-primary)',
                }}
              >
                <Text size="2">{day}</Text>
                {isToday(day, isCurrentMonth) && (
                  <Box
                    style={{
                      width: '4px',
                      height: '4px',
                      borderRadius: '50%',
                      backgroundColor: 'currentColor',
                      marginTop: 2,
                    }}
                  />
                )}
              </Flex>
              );
            })}
          </Box>
        </Box>

        {/* Apply button */}
        {!inline && (
        <Flex style={{ padding: '8px 0 0 0' }}>
          <Button
            style={{ width: '100%' }}
            disabled={isApplyDisabled}
            onClick={handleApply}
          >
            Apply
          </Button>
        </Flex>
        )}
    </>
  );

  if (inline) {
    return (
      <Box data-testid="date-range-inline" style={{ minWidth: 0 }}>
        {pickerBody}
      </Box>
    );
  }

  return (
    <Popover.Root open={isOpen} onOpenChange={handleOpenChange}>
      {triggerVariant === 'field' ? triggerField : triggerToolbar}

      <Popover.Content
        side="bottom"
        align="start"
        sideOffset={4}
        container={portalContainer ?? undefined}
        style={{
          padding: 'var(--space-2)',
          minWidth: 280,
        }}
      >
        {pickerBody}
      </Popover.Content>
    </Popover.Root>
  );
}
