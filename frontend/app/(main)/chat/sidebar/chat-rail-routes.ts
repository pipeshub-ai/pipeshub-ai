/**
 * The pages that show the chat rail: Chat (with its agent and project views), the Agents page, All artifacts and
 * Dashboards. The app's layout keeps one rail across them, so moving between them rebuilds and reloads nothing. The agent
 * builder (`/agents/edit`, `/agents/new`) shows no rail.
 */
export function isChatRailPath(pathname: string | null): boolean {
  const path = (pathname ?? '').replace(/\/+$/, '');
  return ['/chat', '/agents', '/artifacts', '/dashboards'].includes(path) || path.startsWith('/chat/') || path.startsWith('/artifacts/');
}
