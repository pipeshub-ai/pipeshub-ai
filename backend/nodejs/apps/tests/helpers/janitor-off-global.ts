/**
 * Loaded via .mocharc.yaml `require` BEFORE any test file.
 *
 * A test that boots the app would start the janitor's timer on its fakes and leave it ticking into later tests
 * (their log captures then see its errors). The janitor's own tests drive `JanitorRunner` directly.
 */
if (process.env.JANITOR_DISABLED == null) {
  process.env.JANITOR_DISABLED = 'true';
}
