/** The most a local filesystem holds in one folder name (NAME_MAX), in UTF-8 bytes: no name that works on disk is refused. */
export const LOCAL_MOUNT_NAME_MAX_BYTES = 255;

export const LOCAL_MOUNT_NAME_RULE = `A mount name is one folder name of at most ${String(LOCAL_MOUNT_NAME_MAX_BYTES)} bytes: no /, \\ or :, no control characters, not starting with a space and not ending with a space or a dot.`;

/** The error for a stored mount name that breaks the rule: it names the setting and the fix, and what happens to stored files. */
export const INVALID_LOCAL_MOUNT_NAME = `The local storage mount name (mountName in the storage settings) is not valid. ${LOCAL_MOUNT_NAME_RULE} Save the storage settings again with a valid mount name, then upload again the files you need: files stored under the old name stay in their old folder and cannot be opened under the new name.`;

// Each refused for being a separator, a Windows drive or stream mark, a control character, or not text (a lone
// surrogate, which UTF-8 cannot hold).
// eslint-disable-next-line no-control-regex
const FORBIDDEN = /[/\\:\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u;
// Windows drops trailing dots and spaces from a folder name (`.. .` is `..`), and padding with a space, ASCII or not,
// makes two names look the same. A new name is held to this everywhere; a stored one only where it opens on Windows,
// so a name saved before keeps its folder on Linux and macOS.
const SPACE =
  '[ \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff]';
const BAD_ENDS = new RegExp(`^${SPACE}|(?:${SPACE}|\\.)$`, 'u');

/**
 * Whether a local storage mount name is one folder name, so the mount stays inside the storage folder. Without
 * `storedOn` it is a new name and every rule applies; with it, a stored name about to be opened on that platform,
 * where the space and trailing-dot rule applies only on Windows. The query service's storage search applies the same
 * rule (`_is_valid_mount_name` in storage_search.py).
 */
export const isValidLocalMountName = (
  name: unknown,
  storedOn?: NodeJS.Platform,
): name is string =>
  typeof name === 'string' &&
  name !== '' &&
  name !== '.' &&
  name !== '..' &&
  !FORBIDDEN.test(name) &&
  ((storedOn !== undefined && storedOn !== 'win32') || !BAD_ENDS.test(name)) &&
  Buffer.byteLength(name, 'utf8') <= LOCAL_MOUNT_NAME_MAX_BYTES;
