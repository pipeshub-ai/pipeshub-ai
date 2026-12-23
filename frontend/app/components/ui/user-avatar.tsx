'use client';

import React from 'react';
import { Avatar, Badge } from '@radix-ui/themes';

// ─────────────────────────────────────────────
// UserAvatar — standalone avatar circle
// ─────────────────────────────────────────────

export interface UserAvatarProfile {
  /** Full name (highest priority for initials) */
  fullName?: string | null;
  firstName?: string | null;
  lastName?: string | null;
  /** Email — used as a last resort to derive initials */
  email?: string | null;
}

export interface UserAvatarProps extends UserAvatarProfile {
  /** Profile picture URL — takes precedence over initials when set */
  src?: string | null;
  /** Size in px (default: 32) */
  size?: number;
  /** Radix corner radius (default: "full") */
  radius?: React.ComponentProps<typeof Avatar>['radius'];
}

/**
 * Maps an explicit pixel size to the closest Radix Avatar size token.
 * This prevents a mismatch between the outer container size and internal
 * font/layout sizing that Radix uses when the size prop is fixed.
 */
function toRadixSize(px: number): React.ComponentProps<typeof Avatar>['size'] {
  if (px <= 20) return '1';
  if (px <= 28) return '2';
  if (px <= 36) return '3';
  if (px <= 44) return '4';
  return '5';
}

const graphemes =
  typeof Intl !== 'undefined' && 'Segmenter' in Intl ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null;

/** The first `n` characters of a string as a reader sees them (a letter and its accent are one), joined. */
function firstChars(s: string, n = 1): string {
  const chars = graphemes ? Array.from(graphemes.segment(s), (g) => g.segment) : Array.from(s);
  return chars.slice(0, n).join('');
}
const firstChar = (s: string): string => firstChars(s);

// Built at runtime: the tsconfig target rejects the `u` flag in a regex literal.
const NON_LETTERS = new RegExp('[^\\p{L}]+', 'gu');
const LETTER_FIRST = new RegExp('^\\p{L}', 'u');
const RTL_FIRST = new RegExp('^[\\p{Script=Arabic}\\p{Script=Hebrew}]', 'u');

/**
 * Derive initials from a free-form name string by splitting on separators.
 * Returns '' when no usable characters remain (caller decides the fallback).
 * e.g. "Acme Corporation" → "AC", "Pipeshub Inc." → "PI", "sofia.chen" → "SC", .
 */
function initialsFromName(name: string): string {
  // Only words that start with a letter: an emoji or a number is no initial.
  const parts = name.split(/[\s._-]+/).filter((part) => LETTER_FIRST.test(part));
  if (parts.length === 0) return '';
  if (parts.length === 1) return firstChars(parts[0].toUpperCase(), 2);
  // The last word written in the first one's direction: an Arabic name with a Latin word after it is not "مL".
  const rtl = RTL_FIRST.test(parts[0]);
  const last = parts.slice(1).reverse().find((part) => RTL_FIRST.test(part) === rtl);
  return firstChar(parts[0].toUpperCase()) + (last ? firstChar(last.toUpperCase()) : '');
}

/**
 * Resolve initials from a profile object.
 * Priority: fullName → firstName+lastName → email local-part → '?'.
 * Guards against names made of only separators, leading/trailing separators,
 * whitespace-only values, and multi-byte (emoji) first characters.
 */
export function getInitials({ fullName, firstName, lastName, email }: UserAvatarProfile): string {
  // Callers often pass the email as the name when a user has none; "a.b@x.com" must not become "AC".
  if (fullName?.includes('@')) {
    email = email || fullName;
    fullName = undefined;
  }

  // 1. fullName (e.g. "Acme Corporation" → "AC", "Pipeshub Inc." → "PI")
  const fromFullName = initialsFromName(fullName?.trim() ?? '');
  if (fromFullName) return fromFullName;

  // 2. firstName + lastName
  const first = firstChar((firstName ?? '').trim());
  const last = firstChar((lastName ?? '').trim());
  if (first || last) return (first + last).toUpperCase();

  // 3. Email local-part (e.g. "abhishek@pipeshub.com" → "AB")
  if (email) {
    const fromEmail = initialsFromName(email.split('@')[0].replace(NON_LETTERS, ' ').trim());
    if (fromEmail) return fromEmail;
  }

  return '?';
}

/**
 * UserAvatar — renders a single avatar circle.
 * Falls back to derived initials when `src` is absent or fails to load.
 * Initials resolution priority: fullName → firstName+lastName → email → '?'.
 */
export function UserAvatar({
  fullName,
  firstName,
  lastName,
  email,
  src,
  size = 32,
  radius = 'full',
}: UserAvatarProps) {
  if (src) {
    return (
      <Avatar
        size={toRadixSize(size)}
        variant="soft"
        radius={radius}
        fallback={getInitials({ fullName, firstName, lastName, email })}
        src={src}
        // Decorative: every caller shows the name beside it or sits inside a labelled control.
        alt=""
        style={{ width: `${size}px`, height: `${size}px`, flexShrink: 0 }}
      />
    );
  }

  return (
    <Badge
      style={{
        backgroundColor: 'var(--accent-a3)',
        // accent-a11 on accent-a3 is 4.2:1 at this size, under WCAG AA's 4.5:1.
        color: 'var(--accent-12)',
        padding: 0,
        // The size and shape the photo would have, so a face without one lines up with those that have it.
        borderRadius: radius === 'full' ? '50%' : 'var(--radius-2)',
        flexShrink: 0,
        width: `${size}px`,
        height: `${size}px`,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        fontSize: `${Math.max(9, Math.round(size * 0.42))}px`,
        lineHeight: 1,
      }}
    >
      {getInitials({ fullName, firstName, lastName, email })}
    </Badge>
  );
}
