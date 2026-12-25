'use client';

import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { resolveOpener } from '@/lib/hooks/use-focus-return';
import { sidePanelFrame } from '@/app/components/ui/responsive';
import React, {
  createContext,
  startTransition,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { Theme, Flex, Box, Text, Button, IconButton, VisuallyHidden, Tooltip } from '@radix-ui/themes';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useTranslation } from 'react-i18next';

import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

// ========================================
// Types
// ========================================

interface WorkspaceRightPanelProps {
  /** Controls open/close */
  open: boolean;
  onOpenChange: (open: boolean) => void;

  /** Panel header */
  title: string;
  icon?: React.ReactNode;
  iconSize?: number;
  /** Optional React node to replace the plain title text (e.g. an instance switcher dropdown) */
  titleNode?: React.ReactNode;

  /** When provided, a back arrow button is rendered on the left side of the header. */
  onBack?: () => void;

  /** Optional action buttons rendered in the header (e.g. Import CSV) */
  headerActions?: React.ReactNode;

  /** Panel body content */
  children: React.ReactNode;

  /** Footer button labels */
  primaryLabel?: string;
  /** null: no secondary button, e.g. once the thing is created and only Done is left. */
  secondaryLabel?: string | null;
  /** Material icon shown after the primary label, e.g. 'arrow_forward' for a Continue step. */
  primaryIconEnd?: string;
  /** Material icon shown before the secondary label, e.g. 'arrow_back' for a Back step. */
  secondaryIcon?: string;

  /** Footer button states */
  primaryDisabled?: boolean;
  primaryLoading?: boolean;

  /** Footer button callbacks */
  onPrimaryClick?: () => void;
  onSecondaryClick?: () => void;

  /** Hide the footer entirely (for read-only panels) */
  hideFooter?: boolean;

  /** Tooltip shown on the primary button when it is disabled */
  primaryTooltip?: string;

  /** Override styles for the Dialog.Content container */
  style?: React.CSSProperties;
  /** Secondary (Cancel) button style — `ghost` for text-like actions */
  secondaryVariant?: 'outline' | 'ghost';

  /**
   * While set, the panel can't be closed (Escape, the backdrop, the header's close button and Cancel do nothing),
   * e.g. while a save runs whose result the panel shows. The close buttons are disabled and say this as a tooltip.
   */
  closeBlockedReason?: string;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"]), [contenteditable="true"]';

const TOAST_REGION_SELECTOR = '[data-ph-toast-region]';

/** What may hold the focus above an open panel: nested dialogs, menus and lists (portalled to the body) and toasts. */
const ABOVE_PANEL = `[role="dialog"]:not([data-ph-workspace-drawer-panel]), [role="alertdialog"], [role="menu"], [role="listbox"], [data-radix-popper-content-wrapper], ${TOAST_REGION_SELECTOR}`;

/**
 * Portalled `Select` / popper content should use this node as `container` (see Radix Themes
 * `Select.Content`) so menus stack above the drawer and receive clicks. {@link SchemaFormField}
 * reads this automatically; other panels (e.g. workspace actions setup) should pass
 * `container={useContext(WorkspaceRightPanelBodyPortalContext) ?? undefined}` on `Select.Content`.
 *
 * After OAuth, call {@link WorkspaceRightPanelBodyRefreshContextValue.requestRefresh} from
 * {@link useWorkspaceRightPanelBodyRefresh} so the drawer body/footer pick up updated state.
 */
export const WorkspaceRightPanelBodyPortalContext = createContext<HTMLElement | null>(null);

/**
 * After OAuth (or similar) popups, bump this from {@link WorkspaceRightPanel} so nested
 * content + footer re-commit inside `startTransition` — same idea as toolset
 * `UserToolsetConfigDialog` calling `startTransition(onClose)` after verify.
 */
export type WorkspaceRightPanelBodyRefreshContextValue = {
  requestRefresh: () => void;
  /** Increments when {@link requestRefresh} runs; use in `key` to remount sensitive subtrees. */
  refreshNonce: number;
};

export const WorkspaceRightPanelBodyRefreshContext =
  createContext<WorkspaceRightPanelBodyRefreshContextValue | null>(null);

const WORKSPACE_RIGHT_PANEL_BODY_REFRESH_NOOP: WorkspaceRightPanelBodyRefreshContextValue = {
  requestRefresh: () => {},
  refreshNonce: 0,
};

/** No-op when the tree is not under {@link WorkspaceRightPanel}. */
export function useWorkspaceRightPanelBodyRefresh(): WorkspaceRightPanelBodyRefreshContextValue {
  const v = useContext(WorkspaceRightPanelBodyRefreshContext);
  return v ?? WORKSPACE_RIGHT_PANEL_BODY_REFRESH_NOOP;
}

function isInsideToastRegion(node: EventTarget | null | undefined): boolean {
  return node instanceof Element && Boolean(node.closest(TOAST_REGION_SELECTOR));
}

/** Above main app chrome; nested Radix modals (e.g. confirm) should use z-index > PANEL. */
/** Open panels, newest last. */
const openPanels: object[] = [];

const Z_BACKDROP = 9200;
const Z_PANEL = 9201;

/** Select/Dropdown portals render on `document.body`; must stack above the drawer (`Z_PANEL`). */
export const WORKSPACE_DRAWER_POPPER_Z_INDEX = Z_PANEL + 99;

/**
 * Radix `Dialog` / `AlertDialog` overlays default below the workspace drawer portaled at `Z_PANEL`.
 * Portal nested confirmations into a host at this z-index so overlay + content stack above the drawer.
 */
export const WORKSPACE_DRAWER_MODAL_LAYER_Z_INDEX = Z_PANEL + 200;

/**
 * Creates a fixed full-viewport host on `document.body` for Radix modal `container` when UI is
 * embedded inside `WorkspaceRightPanel`. Host uses `pointer-events: none`; Radix overlay/content
 * re-enable interaction on their nodes.
 */
export function useWorkspaceDrawerNestedModalHost(enabled: boolean): HTMLElement | null {
  const [host, setHost] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!enabled || typeof document === 'undefined') return;
    const el = document.createElement('div');
    el.setAttribute('data-ph-workspace-nested-modal-host', 'true');
    Object.assign(el.style, {
      position: 'fixed',
      inset: '0',
      pointerEvents: 'none',
    });
    document.body.appendChild(el);
    setHost(el);
    return () => {
      document.body.removeChild(el);
      setHost(null);
    };
  }, [enabled]);
  return host;
}

// ========================================
// Component
// ========================================

/**
 * Right-side workspace drawer. **Not** implemented with Radix Themes `Dialog` because that
 * package forces `modal` on `Dialog.Root`, which stacks `RemoveScroll` + dismiss layers and
 * breaks pointer events when the body hosts nested dialogs (e.g. `UserToolsetConfigDialog`).
 */
export function WorkspaceRightPanel({
  open,
  onOpenChange,
  title,
  icon,
  iconSize = 24,
  titleNode,
  onBack,
  headerActions,
  children,
  primaryLabel = 'Submit',
  secondaryLabel = 'Cancel',
  secondaryIcon,
  primaryIconEnd,
  primaryDisabled = false,
  primaryLoading = false,
  onPrimaryClick,
  onSecondaryClick,
  hideFooter = false,
  primaryTooltip,
  style,
  secondaryVariant = 'outline',
  closeBlockedReason,
}: WorkspaceRightPanelProps) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();
  const primaryButtonTooltipText =
    primaryTooltip ??
    (primaryLoading
      ? t('workspace.rightPanel.primaryLoadingHint')
      : primaryDisabled
        ? t('workspace.rightPanel.primaryDisabledHint')
        : undefined);
  const showPrimaryButtonTooltip = Boolean(
    (primaryDisabled || primaryLoading) && primaryButtonTooltipText
  );
  const closeBlocked = Boolean(closeBlockedReason);
  const handleClose = () => {
    if (!closeBlocked) onOpenChange(false);
  };
  const handleSecondaryClick = () => {
    if (closeBlocked) return;
    (onSecondaryClick ?? handleClose)();
  };
  const secondaryDisabled = primaryLoading || closeBlocked;
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement>(null);
  const [bodyPortalEl, setBodyPortalEl] = useState<HTMLElement | null>(null);
  const [bodyRefreshNonce, setBodyRefreshNonce] = useState(0);

  const requestBodyRefresh = useCallback(() => {
    // Synchronous bump so the same task as Zustand updates can re-render footer + tab chrome.
    // A deferred transition pass helps Radix nested layers flush after that paint.
    setBodyRefreshNonce((n) => n + 1);
    startTransition(() => {
      setBodyRefreshNonce((n) => n + 1);
    });
  }, []);

  const bodyRefreshApi = useMemo<WorkspaceRightPanelBodyRefreshContextValue>(
    () => ({
      requestRefresh: requestBodyRefresh,
      refreshNonce: bodyRefreshNonce,
    }),
    [requestBodyRefresh, bodyRefreshNonce]
  );

  // Its own effect: the key listener below re-subscribes on every new callback, which would reorder the stack.
  const panelId = useRef({});
  useEffect(() => {
    if (!open) return;
    const me = panelId.current;
    openPanels.push(me);
    return () => {
      openPanels.splice(openPanels.indexOf(me), 1);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      // A menu or dialog open on top handles its own Escape (Radix marks it handled).
      if (e.key !== 'Escape' || e.defaultPrevented || openPanels[openPanels.length - 1] !== panelId.current) return;
      if (closeBlocked) return;
      e.preventDefault();
      onOpenChange(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onOpenChange, closeBlocked]);

  // Tab from the last control goes to the first, Shift+Tab from the first (or the panel itself) to the last, and
  // either brings back a focus that is behind the panel (a menu that opened it gives its button the focus late).
  useEffect(() => {
    if (!open) return;
    const keepTabInside = (e: KeyboardEvent) => {
      const panel = panelRef.current;
      if (e.key !== 'Tab' || e.defaultPrevented || !panel || openPanels[openPanels.length - 1] !== panelId.current) return;
      // A long text without a control in it is a stop of its own, so the arrow keys can scroll it.
      if (bodyPortalEl && bodyPortalEl.scrollHeight > bodyPortalEl.clientHeight && !bodyPortalEl.querySelector(FOCUSABLE)) {
        bodyPortalEl.tabIndex = 0;
      }
      const items = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (el) => el.tabIndex >= 0 && !el.closest('[hidden], [aria-hidden="true"]'),
      );
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      const inside = panel.contains(active);
      if (!inside && active?.closest(ABOVE_PANEL)) return;
      if (e.shiftKey && (!inside || active === first || active === panel)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (!inside || active === last)) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', keepTabInside);
    return () => window.removeEventListener('keydown', keepTabInside);
  }, [open, bodyPortalEl]);

  // Focus moves into the drawer when it opens and back to what opened it when it closes, unless the person has
  // already put it somewhere else (a field inside that focused itself, or a click outside).
  useEffect(() => {
    if (!open || typeof document === 'undefined') return;
    const opener = resolveOpener(document.activeElement);
    const panel = panelRef.current;
    if (panel && !panel.contains(document.activeElement)) panel.focus({ preventScroll: true });
    return () => {
      const now = document.activeElement;
      const lost = now === null || now === document.body || !now.isConnected || Boolean(panel?.contains(now));
      if (lost && opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, [open]);

  useEffect(() => {
    if (!open || typeof document === 'undefined') return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = prev;
    };
  }, [open]);

  // Stay mounted through the exit animation, then unmount.
  const [mounted, setMounted] = useState(open);
  useEffect(() => {
    if (open) {
      setMounted(true);
      return;
    }
    const timer = setTimeout(() => setMounted(false), 200);
    return () => clearTimeout(timer);
  }, [open]);
  const closing = !open;

  if ((!open && !mounted) || typeof document === 'undefined') return null;

  return createPortal(
    /**
     * Portaled nodes are not under the app root `div.radix-themes`, so Radix Themes
     * tokens (`--space-*`, button surfaces, etc.) do not apply unless we add a local Theme.
     */
    <Theme appearance="inherit" hasBackground={false}>
      <Box
        role="presentation"
        aria-hidden
        data-ph-workspace-drawer-backdrop
        className={`workspace-drawer-backdrop${closing ? ' is-closing' : ''}`}
        onPointerDown={(e) => {
          if (panelRef.current?.contains(e.target as Node)) return;
          if (isInsideToastRegion(e.target)) return;
          handleClose();
        }}
        style={{
          position: 'fixed',
          inset: 0,
          backgroundColor: 'var(--frost-scrim)',
          pointerEvents: closing ? 'none' : undefined,
        }}
      />
      <Box
        ref={panelRef}
        data-ph-workspace-drawer-panel
        className={`workspace-drawer-frost${closing ? ' is-closing' : ''}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        style={{
          ...sidePanelFrame(isMobile),
          padding: 0,
          margin: 0,
          // Frosted surface (tint + blur) comes from .workspace-drawer-frost in globals.css
          border: '1px solid var(--olive-3)',
          borderRadius: isMobile ? 0 : 'var(--radius-2)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          boxShadow: '0 20px 48px 0 rgba(0, 0, 0, 0.25)',
          outline: 'none',
          ...style,
          pointerEvents: closing ? 'none' : 'auto',
        }}
        // A closing drawer is gone for the keyboard too, not only the pointer.
        inert={closing}
      >
        <VisuallyHidden>
          <span id={titleId}>{title}</span>
        </VisuallyHidden>

        <Flex
          align="center"
          justify="between"
          style={{
            padding: 'var(--space-2) var(--space-2) var(--space-2) var(--space-4)',
            borderBottom: '1px solid var(--olive-3)',
            flexShrink: 0,
          }}
        >
          <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
            {onBack && (
              <IconButton
                variant="ghost"
                color="gray"
                size="2"
                onClick={onBack}
                aria-label={t('common.back')}
                // Radix ghost buttons pull out by their padding; keep the header's own inset
                style={{ cursor: 'pointer', flexShrink: 0, margin: 0 }}
              >
                <MaterialIcon name="arrow_back" size={18} color="var(--slate-11)" />
              </IconButton>
            )}
            {icon && (
              typeof icon === 'string'
                ? <MaterialIcon name={icon} size={iconSize} color="var(--slate-12)"/>
                : icon
            )}
            {titleNode ?? (
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }} truncate>
                {title}
              </Text>
            )}
          </Flex>

          <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
            {headerActions}
            <WhyDisabled reason={closeBlockedReason}>
              <IconButton
                aria-label={t('common.close')}
                variant="ghost"
                color="gray"
                size="2"
                onClick={handleClose}
                disabled={closeBlocked}
                style={{ cursor: closeBlocked ? 'not-allowed' : 'pointer', margin: 0 }}
              >
                <MaterialIcon name="close" size={18} color="var(--slate-11)" />
              </IconButton>
            </WhyDisabled>
          </Flex>
        </Flex>

        <Box
          ref={setBodyPortalEl}
          style={{
            flex: 1,
            overflow: 'auto',
            padding: 'var(--space-4)',
            minHeight: 0,
          }}
        >
          <WorkspaceRightPanelBodyRefreshContext.Provider value={bodyRefreshApi}>
            <WorkspaceRightPanelBodyPortalContext.Provider value={bodyPortalEl}>
              {children}
            </WorkspaceRightPanelBodyPortalContext.Provider>
          </WorkspaceRightPanelBodyRefreshContext.Provider>
        </Box>

        {!hideFooter && (
          <Flex
            align="center"
            justify="end"
            wrap="wrap"
            gap="2"
            style={{
            padding: 'var(--space-2) var(--space-2) var(--space-2) var(--space-4)',
              borderTop: '1px solid var(--olive-3)',
              flexShrink: 0,
            }}
          >
            {secondaryLabel !== null && (
              <WhyDisabled reason={closeBlockedReason}>
                <Button
                  variant={secondaryVariant}
                  color="gray"
                  size="2"
                  onClick={handleSecondaryClick}
                  disabled={secondaryDisabled}
                  style={{ cursor: secondaryDisabled ? 'not-allowed' : 'pointer' }}
                >
                  {/* Decorative: MaterialIcon renders its name as text, which a screen reader would read out */}
                  {secondaryIcon && (
                    <span aria-hidden style={{ display: 'inline-flex' }}>
                      <MaterialIcon name={secondaryIcon} size={16} />
                    </span>
                  )}
                  {secondaryLabel}
                </Button>
              </WhyDisabled>
            )}
            {showPrimaryButtonTooltip && primaryButtonTooltipText ? (
              <Tooltip content={primaryButtonTooltipText}>
                <span
                  className="inline-flex"
                  style={{ maxWidth: '100%' }}
                >
                  <LoadingButton
                    variant="solid"
                    size="2"
                    data-tour="drawer-primary"
                    onClick={onPrimaryClick}
                    disabled={primaryDisabled}
                    loading={primaryLoading}
                  >
                    {primaryLabel}
                    {primaryIconEnd && (
                      <span aria-hidden style={{ display: 'inline-flex' }}>
                        <MaterialIcon name={primaryIconEnd} size={16} />
                      </span>
                    )}
                  </LoadingButton>
                </span>
              </Tooltip>
            ) : (
              <LoadingButton
                variant="solid"
                size="2"
                data-tour="drawer-primary"
                onClick={onPrimaryClick}
                disabled={primaryDisabled}
                loading={primaryLoading}
              >
                {primaryLabel}
                {primaryIconEnd && (
                  <span aria-hidden style={{ display: 'inline-flex' }}>
                    <MaterialIcon name={primaryIconEnd} size={16} />
                  </span>
                )}
              </LoadingButton>
            )}
          </Flex>
        )}
      </Box>
    </Theme>,
    document.body
  );
}

/** A disabled control says why on hover and focus: the tooltip sits on a wrapper, since a disabled button gets no
 * pointer events. Without a reason, the control as it is. */
function WhyDisabled({ reason, children }: { reason?: string; children: React.ReactElement }) {
  if (!reason) return children;
  return (
    <Tooltip content={reason}>
      <span className="inline-flex" tabIndex={0}>
        {children}
      </span>
    </Tooltip>
  );
}

export type { WorkspaceRightPanelProps };
