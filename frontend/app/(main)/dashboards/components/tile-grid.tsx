'use client';

import type { CSSProperties } from 'react';
import { Box, Grid } from '@radix-ui/themes';
import type { RefresherState } from '../refresh';
import type { TileDefinition, TileDescription, TileWidth } from '../types';
import { Tile, type TileProps } from './tile';

/** Of six columns; on a phone every tile takes the whole width. */
const SPANS: Record<TileWidth, string> = { third: 'span 2', half: 'span 3', full: '1 / -1' };

/** The columns a tile takes where there are six. */
export const spanOf = (width: TileWidth | undefined): string => SPANS[width ?? 'full'] ?? SPANS.full;

export interface TileGridProps extends Pick<TileProps, 'explained' | 'kept' | 'onPaper' | 'heading' | 'onRetry'> {
  tiles: TileDefinition[];
  descriptions: TileDescription[];
  state: Pick<RefresherState, 'tiles' | 'fixedTimezone'>;
  onShowMore: (id: string) => void;
}

/** The tiles of a dashboard, saved or not, where its author put them. */
export function TileGrid({ tiles, descriptions, state, onShowMore, ...tile }: TileGridProps) {
  const said = new Map(descriptions.map((d) => [d.tile, d]));
  return (
    <Grid columns={{ initial: '1', md: '6' }} gap="3" data-print="grid">
      {tiles.map((definition) => (
        <Box
          key={definition.id}
          gridColumn={{ initial: '1 / -1', md: spanOf(definition.width) }}
          minWidth="0"
          data-print="tile"
          // Paper is narrower than six columns ask for on a screen, but the places are the same (print.css).
          style={{ '--print-span': spanOf(definition.type === 'table' ? 'full' : definition.width) } as CSSProperties}
        >
          <Tile
            definition={definition}
            description={said.get(definition.id)}
            state={state.tiles.get(definition.id)}
            timezone={state.fixedTimezone ?? undefined}
            onShowMore={() => onShowMore(definition.id)}
            {...tile}
          />
        </Box>
      ))}
    </Grid>
  );
}
