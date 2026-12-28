import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { CitationsPanel } from '../citations-panel';

afterEach(cleanup);

describe('a presentation citation', () => {
  it('names its position as a slide, and a document citation as a page', () => {
    render(
      <Theme>
        <CitationsPanel
          citations={[
            { id: 'a', content: 'Dose is 5 mg', pageNumbers: [3], slideNumber: 3 },
            { id: 'b', content: 'Lot 7', pageNumbers: [2] },
          ]}
        />
      </Theme>,
    );
    expect(screen.getByText('Slide 3')).toBeTruthy();
    expect(screen.getByText('Page 2')).toBeTruthy();
    expect(screen.queryByText('Page 3')).toBeNull();
  });
});
