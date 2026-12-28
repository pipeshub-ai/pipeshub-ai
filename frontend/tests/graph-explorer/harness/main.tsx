import { createRoot } from 'react-dom/client';
import { Theme } from '@radix-ui/themes';
import '@radix-ui/themes/styles.css';
import '@/app/globals.css';
import { GraphExplorer } from '@/app/(main)/graph/components/graph-explorer';
import './fake-graph-server';

createRoot(document.getElementById('root')!).render(
  <Theme accentColor="jade" grayColor="olive" radius="medium">
    {/* A height of its own, as the app's layout gives the page: the picture fits itself to the room it has. */}
    <div style={{ height: '100dvh' }}>
      <GraphExplorer />
    </div>
  </Theme>,
);
