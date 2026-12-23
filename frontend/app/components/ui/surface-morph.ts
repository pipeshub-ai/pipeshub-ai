/**
 * Dialogs grow out of what opened them and close back into it. A Radix dialog fades and scales at the middle of the
 * screen, so the eye has to find it; here its box starts as the button (or menu item) that was pressed and becomes
 * the dialog, one uniform scale plus a clip so text never stretches, and on close it shrinks back into that button,
 * measured again so a list that scrolled still receives it. A dialog nobody pressed open (a timeout, a prompt after a
 * fetch that took long) keeps Radix's own centred motion, the only honest origin it has.
 *
 * It works on every Radix Dialog and AlertDialog at once, through their show and hide animations: the show is
 * replaced, and the hide is stretched to the close's length so Radix keeps the dialog mounted until it lands.
 * Imported for its side effect, once per page.
 */

/** A critically damped spring, x(t) = 1 − (1 + ωt)·e^(−ωt), ω = 9.2: leaves at zero speed, no overshoot. */
const SPRING = `linear(${Array.from({ length: 31 }, (_, i) =>
  i === 30 ? 1 : +(1 - (1 + (9.2 * i) / 30) * Math.exp((-9.2 * i) / 30)).toFixed(4),
).join(',')})`;
const RETURN = 'cubic-bezier(.4,0,.2,1)';
/** A dialog that opens later than this after the press didn't come from it. */
const PRESS_WINDOW_MS = 1500;

type Box = { x: number; y: number; width: number; height: number };

/** Durations by distance: how far the centre travels plus half the change in size, between 240 and 520 ms. */
export function morphDuration(a: Box, b: Box): number {
  const d =
    Math.hypot(a.x + a.width / 2 - b.x - b.width / 2, a.y + a.height / 2 - b.y - b.height / 2) +
    (Math.abs(a.width - b.width) + Math.abs(a.height - b.height)) / 2;
  return Math.round(Math.min(520, Math.max(240, 160 + 7 * Math.sqrt(d))));
}

/**
 * The frame where the dialog's visible box is exactly `from`: centred on it, scaled uniformly to cover it, and
 * clipped (in the dialog's own pixels) to its size and corner radius.
 */
export function startFrame(from: Box, to: Box, fromRadius: number, toRadius: number) {
  const scale = Math.max(from.width / to.width, from.height / to.height);
  const w = from.width / scale;
  const h = from.height / scale;
  return {
    translate: `${from.x + from.width / 2 - (to.x + to.width / 2)}px ${from.y + from.height / 2 - (to.y + to.height / 2)}px`,
    scale: `${scale}`,
    clipPath: `inset(${(to.height - h) / 2}px ${(to.width - w) / 2}px round ${fromRadius / scale}px)`,
    end: { translate: '0px 0px', scale: '1', clipPath: `inset(0px 0px round ${toRadius}px)` },
  };
}

// Each Radix animation is taken over once, whichever of the observer and animationstart sees it first
const handled = new WeakSet<Animation>();
type Origin = { el: Element; box: Box; radius: number; returnTo: Element };
let pressed: (Origin & { at: number }) | null = null;
const origins = new WeakMap<Element, Origin>();

function visible(el: Element): Box | null {
  if (!el.isConnected) return null;
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0 || r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) return null;
  return r;
}

function remember(e: Event) {
  const el = (e.target as Element | null)?.closest?.('button, a, [role="menuitem"], [role="option"], [role="button"]');
  const box = el && visible(el);
  if (!el || !box) return;
  // A menu item is gone once its menu closes: focus goes back to the button that opened the menu
  const menu = el.closest('[role="menu"]');
  const menuButton = menu?.id ? document.querySelector(`[aria-controls="${CSS.escape(menu.id)}"]`) : null;
  // A pill's radius is written as 9999px; what shows is half its height
  const radius = Math.min(parseFloat(getComputedStyle(el).borderTopLeftRadius) || 0, box.height / 2, box.width / 2);
  pressed = { el, box, radius, returnTo: menuButton ?? el, at: performance.now() };
}

function cssAnimation(el: Element, name: string): CSSAnimation | undefined {
  return el.getAnimations().find((a) => (a as CSSAnimation).animationName === name) as CSSAnimation | undefined;
}

function onAnimationStart(e: AnimationEvent) {
  const el = e.target as HTMLElement;
  if (e.animationName === 'rt-dialog-content-show') open(el);
  else if (e.animationName === 'rt-dialog-content-hide') close(el);
  else if (e.animationName === 'surface-grow') growFromTrigger(el);
}

/** The trigger's centre clamped into the surface's box, in the surface's own pixels. */
export function originFor(trigger: Box, surface: Box): string {
  const x = Math.min(surface.width, Math.max(0, trigger.x + trigger.width / 2 - surface.x));
  const y = Math.min(surface.height, Math.max(0, trigger.y + trigger.height / 2 - surface.y));
  return `${Math.round(x)}px ${Math.round(y)}px`;
}

/**
 * A menu, popover or select grows from the point nearest the button that opened it. Radix's own origin is the corner
 * its alignment names, which is far from the button when the menu was pushed back on screen. Its first frame is
 * transparent, so moving the origin now shows nothing.
 */
function growFromTrigger(surface: HTMLElement) {
  const grow = cssAnimation(surface, 'surface-grow');
  if (!grow || handled.has(grow)) return;
  handled.add(grow);
  const trigger = pressed && performance.now() - pressed.at < PRESS_WINDOW_MS ? pressed.el.closest('[aria-expanded="true"]') : null;
  const box = trigger && visible(trigger);
  // The wrapper Radix positions is the surface's box without its scale
  const frame = surface.parentElement?.getBoundingClientRect();
  if (box && frame) surface.style.transformOrigin = originFor(box, frame);
}

function open(dialog: HTMLElement) {
  const show = cssAnimation(dialog, 'rt-dialog-content-show');
  if (!show || handled.has(show)) return;
  handled.add(show);
  // Reopened during its close: drop the close's held last frame
  for (const a of dialog.getAnimations()) if (!('animationName' in a)) a.cancel();
  const from = pressed;
  pressed = null;
  if (!from || performance.now() - from.at > PRESS_WINDOW_MS) return;
  origins.set(dialog, from);
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  // Radix's own show would compound with this one
  show.cancel();
  const to = dialog.getBoundingClientRect();
  const toRadius = parseFloat(getComputedStyle(dialog).borderTopLeftRadius) || 0;
  const f = startFrame(from.box, to, from.radius, toRadius);
  const duration = morphDuration(from.box, to);
  dialog.animate(
    [
      { translate: f.translate, scale: f.scale, clipPath: f.clipPath },
      { translate: f.end.translate, scale: f.end.scale, clipPath: f.end.clipPath },
    ],
    { duration, easing: SPRING },
  );
  // Opaque by a quarter of the move, so it never reads as two things at once
  dialog.animate([{ opacity: 0 }, { opacity: 1, offset: 0.25 }, { opacity: 1 }], { duration });
}

function close(dialog: HTMLElement) {
  const from = origins.get(dialog);
  origins.delete(dialog);
  const hide = cssAnimation(dialog, 'rt-dialog-content-hide');
  if (!from || !hide) return;
  // Radix returns focus to what was focused before; when that was a menu item it is gone and focus falls to the page
  const refocus = (frames: number) => {
    // React removes the dialog a frame or two after its hide ends; focus falls to the page only then
    if (dialog.isConnected) return frames > 0 && requestAnimationFrame(() => refocus(frames - 1));
    if ((!document.activeElement || document.activeElement === document.body) && from.returnTo.isConnected) {
      (from.returnTo as HTMLElement).focus?.({ preventScroll: true });
    }
  };
  // Radix removes the dialog in its animationend, which can cancel the hide before `finished` resolves; a reopen keeps the
  // dialog connected, so refocus leaves focus alone then
  void hide.finished.then(() => refocus(10), () => refocus(10));
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const to = dialog.getBoundingClientRect();
  const target = visible(from.el);
  const duration = Math.round(0.7 * morphDuration(target ?? from.box, to));
  // Radix unmounts when its hide ends: stretch it to this close and let it draw nothing of its own
  // Two frames longer than the return: the hide starts a frame earlier, and the return's last frame holds meanwhile
  hide.effect?.updateTiming({ duration: duration + 34 });
  // Radix Themes puts the dialog inside its overlay, whose shorter fade unmounts both: it lasts as long
  const overlay = dialog.parentElement?.closest('.rt-BaseDialogOverlay');
  for (const a of overlay?.getAnimations({ subtree: true }) ?? []) {
    if ('animationName' in a && (a.effect as KeyframeEffect | null)?.target === overlay) a.effect?.updateTiming({ duration: duration + 34 });
  }
  (hide.effect as KeyframeEffect | null)?.setKeyframes([{ opacity: 1 }, { opacity: 1 }]);
  if (!target) {
    // The button is gone or off screen: shrink a little and fade in place rather than fly somewhere stale
    dialog.animate([{ scale: '1', opacity: 1 }, { scale: '0.96', opacity: 0 }], { duration, easing: RETURN, fill: 'forwards' });
    return;
  }
  const f = startFrame(target, to, from.radius, parseFloat(getComputedStyle(dialog).borderTopLeftRadius) || 0);
  dialog.animate(
    [
      { translate: f.end.translate, scale: f.end.scale, clipPath: f.end.clipPath },
      { translate: f.translate, scale: f.scale, clipPath: f.clipPath },
    ],
    { duration, easing: RETURN, fill: 'forwards' },
  );
  // Stays opaque until the last 40%, so it lands on the button instead of vanishing before it
  dialog.animate([{ opacity: 1 }, { opacity: 1, offset: 0.6 }, { opacity: 0 }], { duration, fill: 'forwards' });
}

if (typeof document !== 'undefined' && typeof Element.prototype.animate === 'function') {
  document.addEventListener('pointerdown', remember, true);
  document.addEventListener('keydown', (e) => (e.key === 'Enter' || e.key === ' ') && remember(e), true);
  document.addEventListener('animationstart', onAnimationStart, true);
  // animationstart comes a frame or two after the surface is drawn; this runs before the first paint. A dialog is
  // placed when it mounts; a menu once Radix has positioned it and lifted its `animation: none`.
  new MutationObserver((records) => {
    for (const r of records) {
      if (r.type === 'attributes') {
        const el = r.target as HTMLElement;
        if (r.attributeName === 'data-state') {
          // Same frame as Radix starts its hide, so the return is not cut short when Radix unmounts
          if (el.dataset.state === 'closed' && el.classList.contains('rt-BaseDialogContent')) close(el);
        } else if (el.classList.contains('rt-PopperContent') && !el.classList.contains('rt-TooltipContent')) growFromTrigger(el);
        continue;
      }
      for (const node of r.addedNodes) {
        if (!(node instanceof HTMLElement)) continue;
        for (const el of [node, ...node.querySelectorAll<HTMLElement>('.rt-BaseDialogContent, .rt-PopperContent')]) {
          if (el.classList.contains('rt-BaseDialogContent')) open(el);
          else if (el.classList.contains('rt-PopperContent') && !el.classList.contains('rt-TooltipContent')) growFromTrigger(el);
        }
      }
    }
  }).observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'data-state'] });
}
