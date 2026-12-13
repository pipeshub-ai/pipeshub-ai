/** The default mount name is "PipesHub"; 64 leaves room for any readable folder name and keeps stored paths short. */
export const LOCAL_MOUNT_NAME_MAX = 64;

export const LOCAL_MOUNT_NAME_RULE = `A mount name is 1 to ${String(LOCAL_MOUNT_NAME_MAX)} characters and names one folder: no /, \\ or :, not . or .., and no control characters.`;

/** The error for a stored mount name that breaks the rule: it names the setting and the fix, files included. */
export const INVALID_LOCAL_MOUNT_NAME = `The local storage mount name (mountName in the storage settings) is not valid. ${LOCAL_MOUNT_NAME_RULE} Save the storage settings again with a valid mount name, then move the files already stored under the old name into the new mount folder: they are not moved for you.`;

// Counted in code points (the u flag), as the query service counts them, so both accept the same names.
// eslint-disable-next-line no-control-regex
const ONE_FOLDER_NAME = /^[^/\\:\u0000-\u001f\u007f-\u009f]{1,64}$/u;

/**
 * Whether a local storage mount name is one folder name, so the mount stays inside the storage folder. The query
 * service's storage search applies the same rule (`_is_valid_mount_name` in storage_search.py).
 */
export const isValidLocalMountName = (name: unknown): name is string =>
  typeof name === 'string' &&
  name !== '.' &&
  name !== '..' &&
  ONE_FOLDER_NAME.test(name);
