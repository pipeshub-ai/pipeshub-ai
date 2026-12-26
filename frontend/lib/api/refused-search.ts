import type { ProcessedError } from './api-error';
import { apiErrorStatus } from './caught-api-error';

/** What the server's markup and format checks refuse: `<b>`, `onclick=`, `javascript:`, `data: text/html`, `&lt;script`, `%s`. */
const REFUSABLE =
  /<[^<>]*>|\bon\w+\s*=|javascript:|data:\s*text\/html|(?:&lt;|%3c|&#60;|&#x3c;)script|(?:^|\W)%(?:\d+\$)?(?: (?=[#0\-+]))?[#0\-+]*\d*(?:\.\d+)?(?:hh?|ll?|L|z|j|t)?[nsxp]/i;

type Quiet = { suppressErrorToast?: (error: ProcessedError) => boolean };

/**
 * A list of people, groups or teams searched by name or email. The server answers 400 to a search that looks like
 * markup. The same check guards those names, so such a search matches nobody: the list is `noMatch`, not an error.
 * Any other failure, and a 400 for an ordinary search, is thrown as always. Not for lists whose text may hold markup
 * (chats, records): there "nothing found" could be wrong.
 */
export async function searchByName<T>(
  search: string | undefined,
  noMatch: T,
  read: (quiet: Quiet) => Promise<T>,
): Promise<T> {
  if (!search || !REFUSABLE.test(search)) return read({});
  try {
    return await read({ suppressErrorToast: (error) => error.statusCode === 400 });
  } catch (error) {
    if (apiErrorStatus(error) === 400) return noMatch;
    throw error;
  }
}
