import React, { useState } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { defaultChatSlots } from '@/chat/chat-extension';
import { MentionComposerField } from '../mention-composer-field';

function Composer() {
  const [value, setValue] = useState('');
  return (
    <Theme>
      <MentionComposerField value={value} mentions={[]} onChange={setValue} onMentionsChange={() => {}} aria-label="composer" />
    </Theme>
  );
}

afterEach(cleanup);

describe('the default composer trigger seam', () => {
  it('offers no menu', () => {
    expect(defaultChatSlots.useComposerTrigger({ value: '#a', caret: 2, enabled: true, surface: 'chat' })).toBeNull();
  });

  it('leaves "#" as plain text: no menu opens and the text is as typed', () => {
    render(<Composer />);
    const field = screen.getByLabelText('composer') as HTMLTextAreaElement;
    for (const text of ['#', '#a', 'C#', '# Title', '#42']) {
      fireEvent.change(field, { target: { value: text } });
      expect(screen.queryByRole('listbox')).toBeNull();
      expect(field.value).toBe(text);
    }
  });
});
