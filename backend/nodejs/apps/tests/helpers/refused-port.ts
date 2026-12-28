/**
 * A loopback port that refuses every connection. It is below the ports an operating system hands out, so no server of
 * this or another test gets it. A port that was opened and closed again does not do: the next server can be given it,
 * and the "unreachable" address then answers. Not port 1, which `fetch` refuses to call at all.
 */
export const REFUSED_PORT = 2
export const REFUSED_ORIGIN = `http://127.0.0.1:${REFUSED_PORT}`
