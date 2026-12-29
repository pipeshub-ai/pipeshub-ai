'use client';

import React, { useId, useRef, useState } from 'react';
import { Box, DropdownMenu, Flex, Spinner, Text, Tooltip } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { MobileBottomSheet } from '@/app/components/ui/mobile-bottom-sheet';
import { useTranslation } from 'react-i18next';

// ── Sub-menu radio option ──

export interface SubMenuRadioOption {
  value: string;
  label: string;
  description?: string;
}

// ── Sub-menu configuration ──

export interface SubMenuConfig {
  type: 'radio';
  value: string;
  onValueChange: (value: string) => void;
  options: SubMenuRadioOption[];
}

export interface RowAction {
  icon: string;
  label: string;
  /** Runs when the action is picked (omit when using `subMenu`). Return the promise: the entry stays off until it settles. */
  onClick?: () => void | Promise<void>;
  /** Visual variant (danger renders in red) */
  variant?: 'default' | 'danger';
  separatorBefore?: boolean;
  /** A choice this action opens, such as a role, instead of running something. */
  subMenu?: SubMenuConfig;
  /** When true the item is greyed out and not clickable. */
  disabled?: boolean;
  /** Tooltip shown on hover (useful when disabled to explain why). */
  tooltip?: string;
}

export interface EntityRowActionMenuProps {
  actions: (RowAction | false | null | undefined)[];
}

type View = 'actions' | 'rolePicker';
/**
 * The ⋯ menu at the end of a table row. On a desktop it is the house dropdown menu, with a role choice as its submenu;
 * on a phone a bottom sheet with full-width rows, where the role choice takes the actions' place.
 */
export function EntityRowActionMenu({ actions }: EntityRowActionMenuProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<View>('actions');
  const [tooltipOpen, setTooltipOpen] = useState(false);
  // Hover only, and only after the pointer moves: focus returns here when the menu
  // closes (even if the pointer never left), and a tooltip opened by that focus
  // would catch the next Escape meant for the panel the picked item opened.
  const hoverArmed = useRef(false);
  const triggerId = useId();
  /** Labels of the actions still running: the menu closes at once, so a second pick must not run them again. */
  const [running, setRunning] = useState<string[]>([]);

  const visibleActions = actions.filter(Boolean) as RowAction[];
  if (visibleActions.length === 0) return null;

  const subMenuAction = visibleActions.find((a) => a.subMenu);

  const run = (action: RowAction) => {
    if (running.includes(action.label)) return;
    const result = action.onClick?.();
    if (!(result instanceof Promise)) return;
    setRunning((labels) => [...labels, action.label]);
    void result.finally(() => setRunning((labels) => labels.filter((label) => label !== action.label)));
  };

  const handleOpenChange = (isOpen: boolean) => {
    setOpen(isOpen);
    setTooltipOpen(false);
    hoverArmed.current = false;
    if (!isOpen) setView('actions');
  };

  const trigger = (
    <IconButton
      size={isMobile ? 'lg' : 'sm'}
      // On a desktop Radix gives the id that names its menu.
      {...(isMobile && { id: triggerId })}
      aria-label={t('common.moreOptions')}
      aria-busy={running.length > 0 || undefined}
      onPointerMove={() => { hoverArmed.current = true; }}
      onPointerLeave={() => { hoverArmed.current = false; }}
      // Radix opens on pointer down and on keys; this also covers a click from assistive technology.
      onClick={(e) => {
        e.stopPropagation();
        setOpen(true);
      }}
    >
      <Spinner loading={running.length > 0}>
        <MaterialIcon name="more_horiz" size={16} color="var(--text-secondary)" />
      </Spinner>
    </IconButton>
  );

  if (!isMobile) {
    return (
      <DropdownMenu.Root open={open} onOpenChange={handleOpenChange}>
        <Tooltip
          content={t('common.moreOptions')}
          open={tooltipOpen && !open}
          onOpenChange={(next) => setTooltipOpen(next && hoverArmed.current)}
        >
          <DropdownMenu.Trigger>{trigger}</DropdownMenu.Trigger>
        </Tooltip>
        {/* Menu clicks bubble through the React tree; keep them from opening the row. */}
        <DropdownMenu.Content align="end" onClick={(e) => e.stopPropagation()}>
          {visibleActions.map((action, i) => {
            const { subMenu } = action;
            const item = subMenu ? (
              <DropdownMenu.Sub>
                <DropdownMenu.SubTrigger disabled={action.disabled}>
                  <span aria-hidden style={{ display: 'inline-flex', flexShrink: 0 }}>
                    <MaterialIcon name={action.icon} size={16} color="var(--text-secondary)" />
                  </span>
                  {action.label}
                </DropdownMenu.SubTrigger>
                <DropdownMenu.SubContent>
                  <DropdownMenu.RadioGroup value={subMenu.value} onValueChange={subMenu.onValueChange}>
                    {subMenu.options.map((option) => (
                      <DropdownMenu.RadioItem
                        key={option.value}
                        value={option.value}
                        textValue={option.label}
                        style={option.description ? { height: 'auto', paddingBlock: 'var(--space-2)' } : undefined}
                      >
                        <Flex direction="column">
                          <Text size="2">{option.label}</Text>
                          {option.description && (
                            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                              {option.description}
                            </Text>
                          )}
                        </Flex>
                      </DropdownMenu.RadioItem>
                    ))}
                  </DropdownMenu.RadioGroup>
                </DropdownMenu.SubContent>
              </DropdownMenu.Sub>
            ) : (
              <IconMenuItem
                icon={action.icon}
                color={action.variant === 'danger' ? 'red' : undefined}
                disabled={action.disabled || running.includes(action.label)}
                onSelect={() => run(action)}
              >
                {action.label}
              </IconMenuItem>
            );
            return (
              <React.Fragment key={i}>
                {action.separatorBefore && i > 0 && <DropdownMenu.Separator />}
                {action.tooltip && !subMenu ? (
                  <Tooltip content={action.tooltip} side="left">
                    {item}
                  </Tooltip>
                ) : (
                  item
                )}
              </React.Fragment>
            );
          })}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    );
  }

  const menuBody = (
    <>
      {view === 'actions' ? (
        /* ── Action list ── */
        // aria-labelledby lets a dialog opened from an item return focus to the ⋯ button.
        <Box
          role="menu"
          aria-labelledby={triggerId}
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--space-2)',
          }}
        >
          {visibleActions.map((action, i) => {
            const isDanger = action.variant === 'danger';
            const isDisabled = action.disabled === true || running.includes(action.label);

            const row = (
              <Flex
                role="menuitem"
                aria-disabled={isDisabled || undefined}
                tabIndex={isDisabled ? -1 : 0}
                align="center"
                gap="2"
                className="hover-fill"
                onClick={(e) => {
                  e.stopPropagation();
                  if (isDisabled) return;
                  if (action.subMenu) {
                    setView('rolePicker');
                  } else {
                    run(action);
                    handleOpenChange(false);
                  }
                }}
                onKeyDown={(e) => {
                  if (isDisabled) return;
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    e.stopPropagation();
                    if (action.subMenu) {
                      setView('rolePicker');
                    } else {
                      run(action);
                      handleOpenChange(false);
                    }
                  }
                }}
                style={{
                  height: 44,
                  padding: '0 var(--space-2)',
                  borderRadius: 'var(--radius-2)',
                  cursor: isDisabled ? 'not-allowed' : 'pointer',
                  opacity: isDisabled ? 0.45 : 1,
                }}
              >
                <span aria-hidden style={{ display: 'inline-flex', flexShrink: 0 }}>
                  <MaterialIcon name={action.icon} size={16} color={isDanger ? 'var(--red-11)' : 'var(--text-secondary)'} />
                </span>
                <Text
                  size="2"
                  style={{
                    color: isDanger ? 'var(--red-11)' : 'var(--text-primary)',
                  }}
                >
                  {action.label}
                </Text>
              </Flex>
            );

            return action.tooltip ? (
              <Tooltip key={i} content={action.tooltip} side="left">
                {row}
              </Tooltip>
            ) : (
              <React.Fragment key={i}>{row}</React.Fragment>
            );
          })}
        </Box>
      ) : (
        /* ── Role picker ── */
        subMenuAction?.subMenu && (
          <Box
            style={{
              overflow: 'hidden',
            }}
          >

            {/* Radio options */}
            {subMenuAction.subMenu.options.map((option, index) => {
              const isSelected = option.value === subMenuAction.subMenu!.value;
              const isLast =
                index === subMenuAction.subMenu!.options.length - 1;

              return (
                <Flex
                  key={option.value}
                  align="center"
                  justify="between"
                  {...pressable(() => {
                    subMenuAction.subMenu!.onValueChange(option.value);
                    handleOpenChange(false);
                  })}
                  aria-pressed={isSelected}
                  style={{
                    padding: 'var(--space-2) var(--space-4)',
                    paddingBottom: isLast ? 12 : 8,
                    cursor: 'pointer',
                  }}
                >
                  <Flex direction="column" gap="1">
                    <Text
                      size="2"
                      weight={isSelected ? 'medium' : 'regular'}
                      style={{ color: 'var(--text-primary)' }}
                    >
                      {option.label}
                    </Text>
                    {option.description && (
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {option.description}
                      </Text>
                    )}
                  </Flex>

                  <Box
                    style={{
                      width: 16,
                      height: 16,
                      borderRadius: '50%',
                      border: `2px solid ${isSelected ? 'var(--accent-9)' : 'var(--gray-a7)'}`,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexShrink: 0,
                    }}
                  >
                    {isSelected && (
                      <Box
                        style={{
                          width: 8,
                          height: 8,
                          borderRadius: '50%',
                          backgroundColor: 'var(--accent-9)',
                        }}
                      />
                    )}
                  </Box>
                </Flex>
              );
            })}
          </Box>
        )
      )}
    </>
  );

  return (
    // Sheet events bubble through the React tree; keep them from opening the row.
    <span onClick={(e) => e.stopPropagation()} style={{ display: 'contents' }}>
      {trigger}
      <MobileBottomSheet
        open={open}
        onOpenChange={handleOpenChange}
        title={view === 'rolePicker' && subMenuAction ? subMenuAction.label : t('common.moreOptions')}
        onBack={view === 'rolePicker' ? () => setView('actions') : undefined}
      >
        <Box style={{ padding: '0 var(--space-2) var(--space-4)' }}>{menuBody}</Box>
      </MobileBottomSheet>
    </span>
  );
}
