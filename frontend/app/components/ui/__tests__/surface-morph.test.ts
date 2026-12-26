import { describe, expect, it } from 'vitest';
import { morphDuration, originFor, startFrame } from '../surface-morph';

const button = { x: 100, y: 50, width: 80, height: 32 };
const dialog = { x: 400, y: 200, width: 480, height: 320 };

describe('surface-morph', () => {
  it('starts the dialog as exactly the button box: centred on it, scaled to cover it, clipped to its size', () => {
    const f = startFrame(button, dialog, 8, 12);
    const scale = Number(f.scale);
    expect(scale).toBeCloseTo(Math.max(80 / 480, 32 / 320));
    // centre of the dialog lands on the centre of the button
    const [tx, ty] = f.translate.split(' ').map(parseFloat);
    expect(640 + tx).toBeCloseTo(140);
    expect(360 + ty).toBeCloseTo(66);
    // the clip, scaled, is the button's size; its corners are the button's radius on screen
    const [top, side] = f.clipPath.match(/inset\(([\d.]+)px ([\d.]+)px/)!.slice(1).map(Number);
    expect((480 - 2 * side) * scale).toBeCloseTo(80);
    expect((320 - 2 * top) * scale).toBeCloseTo(32);
    expect(f.clipPath).toContain(`round ${8 / scale}px`);
    expect(f.end.clipPath).toBe('inset(0px 0px round 12px)');
  });

  it('takes longer the further it travels, between 240 and 520 ms', () => {
    expect(morphDuration(button, button)).toBe(240);
    const near = morphDuration(button, dialog);
    expect(near).toBeGreaterThan(240);
    expect(morphDuration({ x: 0, y: 0, width: 10, height: 10 }, { x: 5000, y: 5000, width: 3000, height: 3000 })).toBe(520);
  });

  it('grows a menu from the button centre, clamped into the menu', () => {
    // a menu pushed left of its button: the origin is the button's centre on the menu's top edge
    expect(originFor({ x: 1384, y: 175, width: 24, height: 24 }, { x: 1252, y: 203, width: 178, height: 162 })).toBe('144px 0px');
    // a menu opened above its button: its bottom edge
    expect(originFor({ x: 10, y: 500, width: 40, height: 20 }, { x: 0, y: 300, width: 200, height: 180 })).toBe('30px 180px');
  });
});
