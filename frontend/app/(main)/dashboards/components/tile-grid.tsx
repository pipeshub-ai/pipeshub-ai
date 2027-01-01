'use client';

import { Box, Grid } from '@radix-ui/themes';
import type { RefresherState } from '../refresh';
import type { TileDefinition, TileDescription, TileWidth } from '../types';
import { Tile, type TileProps } from './tile';

/** Of six columns; on a phone every tile takes the whole width. */
const SPANS: Record<TileWidth, string> = { third: 'span 2', half: 'span 3', full: '1 / -1' };

export interface TileGridProps extends Pick<TileProps, 'explained' | 'heading' | 'onRetry'> {
  tiles: TileDefinition[];
  descriptions: TileDescription[];
  state: RefresherState;
  onShowMore: (id: string) => void;
}

/** The tiles of a dashboard, saved or not, where its author put them. */
export function TileGrid({ tiles, descriptions, state, onShowMore, ...tile }: TileGridProps) {
  const said = new Map(descriptions.map((d) => [d.tile, d]));
  return (
    <Grid columns={{ initial: '1', md: '6' }} gap="3">
      {tiles.map((definition) => (
        <Box key={definition.id} gridColumn={{ initial: '1 / -1', md: SPANS[definition.width ?? 'full'] ?? SPANS.full }} minWidth="0">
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
