'use client';

import { useEffect, useRef, useState } from 'react';
import { Editor, Node } from '@tiptap/core';
import { EditorContent, useEditor } from '@tiptap/react';
import StarterKit from '@tiptap/starter-kit';
import Placeholder from '@tiptap/extension-placeholder';
import { Markdown, type MarkdownStorage } from 'tiptap-markdown';
import { Flex, IconButton, Separator, Text, TextArea, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useTranslation } from 'react-i18next';

// tiptap-markdown does not register its storage on tiptap 3's typed `Storage`.
declare module '@tiptap/core' {
  interface Storage {
    markdown: MarkdownStorage;
  }
}

// tiptap-markdown's text serializer turns `<` and `>` into `&lt;` and `&gt;`. With `html: false` markdown-it
// reads `<` as text, so the text is written as typed and inline HTML in a body stays as it was.
const RawText = Node.create({
  name: 'text',
  group: 'inline',
  addStorage() {
    return {
      markdown: {
        serialize(state: { text: (text: string) => void }, node: { text: string }) {
          state.text(node.text);
        },
      },
    };
  },
});

const markdownOf = (editor: Editor): string => editor.storage.markdown.getMarkdown();

/** Whether `markdown`, as loaded, serializes back to itself: if not, the rich editor would rewrite it on save. */
const roundTrips = (editor: Editor, markdown: string): boolean =>
  markdownOf(editor).trimEnd() === markdown.trimEnd();

const extensionsFor = (placeholder?: string) => [
  StarterKit.configure({
    heading: { levels: [1, 2, 3] },
    link: { openOnClick: false, autolink: true },
    // Markdown has no underline syntax, so an underline would be lost on save.
    underline: false,
    text: false,
  }),
  RawText,
  Placeholder.configure({ placeholder: placeholder ?? 'Describe how to perform this skill…' }),
  // Pasted plain text is read as markdown, so a pasted `## Heading` becomes a heading, not `\## Heading`.
  Markdown.configure({ html: false, transformCopiedText: true, transformPastedText: true }),
];

/** Whether pasted markdown survives the rich editor: an image, a table or HTML in it would be dropped. */
const pasteKeeps = (text: string): boolean => {
  const probe = new Editor({ extensions: extensionsFor(), content: text });
  try {
    return roundTrips(probe, text);
  } finally {
    probe.destroy();
  }
};

// ========================================
// Props
// ========================================

interface MarkdownEditorProps {
  /** SKILL.md body — GitHub-flavored markdown, no YAML frontmatter (that lives in the metadata tab). */
  value: string;
  onChange: (markdown: string) => void;
  placeholder?: string;
  editable?: boolean;
  minHeight?: number;
}

// ========================================
// Component
// ========================================

/**
 * Rich-text editor over a skill's SKILL.md body, serialized to/from GFM
 * markdown via `tiptap-markdown` — the editor never sees or produces YAML
 * frontmatter; the backend (`_build_content` in `api/routes/skills.py`)
 * is the single place structured fields + body become a full SKILL.md file.
 */
export function MarkdownEditor({
  value,
  onChange,
  placeholder,
  editable = true,
  minHeight = 280,
}: MarkdownEditorProps) {
  // Tracks whether the last `setContent` was from an external `value` change
  // (e.g. switching skills) vs. our own `onUpdate` echoing back — avoids a
  // feedback loop that would otherwise reset the cursor on every keystroke.
  const lastEmitted = useRef<string>(value);
  const { t } = useTranslation();
  // A body the rich editor cannot represent (a table, an image, a task list…) is edited as markdown source
  // instead, so that it is never rewritten without the author changing it.
  const [sourceMode, setSourceMode] = useState(false);
  // Until the loaded body is checked, an update is tiptap-markdown re-parsing it on create, not the author.
  const checked = useRef(false);
  const sourceModeRef = useRef(false);

  const editorRef = useRef<Editor | null>(null);

  const editor = useEditor({
    extensions: extensionsFor(placeholder),
    content: value,
    editorProps: {
      handlePaste: (_view, event) => {
        const text = event.clipboardData?.getData('text/plain');
        const current = editorRef.current;
        if (!text || !current || pasteKeeps(text)) return false;
        // The body goes to source mode with the paste as it was, where the cursor was.
        const marker = `pastedtext${Date.now()}marker`;
        sourceModeRef.current = true;
        current.commands.insertContent(marker);
        // A function, so a `$&` or `$$` in the paste is not read as a replacement pattern.
        const markdown = markdownOf(current).replace(marker, () => text);
        lastEmitted.current = markdown;
        setSourceMode(true);
        onChange(markdown);
        return true;
      },
    },
    editable,
    immediatelyRender: false,
    // The toolbar reads editor.isActive() during render, so it must re-render
    // as the selection moves.
    shouldRerenderOnTransaction: true,
    onUpdate: ({ editor: e }) => {
      if (!checked.current || sourceModeRef.current) return;
      const markdown = markdownOf(e);
      // A transaction the author did not make (e.g. a trailing paragraph added on load) leaves the text as it was.
      if (markdown.trimEnd() === lastEmitted.current.trimEnd()) return;
      lastEmitted.current = markdown;
      onChange(markdown);
    },
  });

  useEffect(() => {
    if (!editor) return;
    if (value === lastEmitted.current && checked.current) return;
    if (value !== lastEmitted.current) {
      lastEmitted.current = value;
      editor.commands.setContent(value, { emitUpdate: false });
    }
    checked.current = true;
    sourceModeRef.current = !roundTrips(editor, value);
    setSourceMode(sourceModeRef.current);
  }, [value, editor]);

  useEffect(() => {
    editor?.setEditable(editable);
    editorRef.current = editor;
  }, [editable, editor]);

  if (!editor) return null;

  if (sourceMode) {
    return (
      <Flex direction="column" gap="2" style={{ flex: 1 }}>
        <Text size="1" role="note" style={{ color: 'var(--amber-11)' }}>
          {t('workspace.skills.editorPanel.bodySourceMode')}
        </Text>
        <TextArea
          aria-label={placeholder ?? t('workspace.skills.editorPanel.bodySourceMode')}
          value={value}
          readOnly={!editable}
          onChange={(e) => {
            lastEmitted.current = e.target.value;
            onChange(e.target.value);
          }}
          style={{ minHeight, flex: 1, fontFamily: 'var(--code-font-family)' }}
        />
      </Flex>
    );
  }

  return (
    <Flex
      direction="column"
      style={{
        border: '1px solid var(--olive-4)',
        borderRadius: 'var(--radius-2)',
        overflow: 'hidden',
        flex: 1,
        transition: 'border-color 150ms ease',
      }}
      className="ph-skill-editor-container"
    >
      {editable && <MarkdownEditorToolbar editor={editor} />}
      <div
        style={{
          minHeight,
          padding: 'var(--space-3) var(--space-4)',
          cursor: 'text',
          overflowY: 'auto',
        }}
        onClick={() => editor.chain().focus().run()}
      >
        <EditorContent editor={editor} className="ph-skill-markdown-editor" />
      </div>
    </Flex>
  );
}

// ========================================
// Toolbar
// ========================================

function MarkdownEditorToolbar({ editor }: { editor: ReturnType<typeof useEditor> }) {
  const { t } = useTranslation();
  if (!editor) return null;

  const items: { icon: string; label: string; action: () => void; isActive: () => boolean }[] = [
    { icon: 'format_bold', label: 'Bold (Ctrl+B)', action: () => editor.chain().focus().toggleBold().run(), isActive: () => editor.isActive('bold') },
    { icon: 'format_italic', label: 'Italic (Ctrl+I)', action: () => editor.chain().focus().toggleItalic().run(), isActive: () => editor.isActive('italic') },
    { icon: 'code', label: 'Inline code', action: () => editor.chain().focus().toggleCode().run(), isActive: () => editor.isActive('code') },
    { icon: 'title', label: 'Heading 2', action: () => editor.chain().focus().toggleHeading({ level: 2 }).run(), isActive: () => editor.isActive('heading', { level: 2 }) },
    { icon: 'format_list_bulleted', label: 'Bullet list', action: () => editor.chain().focus().toggleBulletList().run(), isActive: () => editor.isActive('bulletList') },
    { icon: 'format_list_numbered', label: 'Numbered list', action: () => editor.chain().focus().toggleOrderedList().run(), isActive: () => editor.isActive('orderedList') },
    { icon: 'code_blocks', label: 'Code block', action: () => editor.chain().focus().toggleCodeBlock().run(), isActive: () => editor.isActive('codeBlock') },
    { icon: 'format_quote', label: 'Blockquote', action: () => editor.chain().focus().toggleBlockquote().run(), isActive: () => editor.isActive('blockquote') },
    { icon: 'horizontal_rule', label: 'Horizontal rule', action: () => editor.chain().focus().setHorizontalRule().run(), isActive: () => false },
  ];

  return (
    <Flex
      className="touch-row"
      align="center"
      gap="1"
      wrap="wrap"
      style={{
        padding: 'var(--space-1) var(--space-2)',
        borderBottom: '1px solid var(--olive-3)',
        background: 'var(--gray-a2)',
      }}
    >
      {items.map((item) => (
        <Tooltip key={item.icon} content={item.label}>
          <IconButton
            className="touch-hit"
            aria-label={item.label}
            type="button"
            variant={item.isActive() ? 'solid' : 'ghost'}
            color={item.isActive() ? undefined : 'gray'}
            size="1"
            onClick={item.action}
            style={{ cursor: 'pointer' }}
          >
            <MaterialIcon name={item.icon} size={15} color={item.isActive() ? 'white' : 'var(--slate-11)'} />
          </IconButton>
        </Tooltip>
      ))}
      <Separator orientation="vertical" size="1" style={{ margin: '0 4px' }} />
      <Tooltip content={t('common.undo')}>
        <IconButton className="touch-hit" aria-label={t('common.undo')} type="button" variant="ghost" color="gray" size="1" onClick={() => editor.chain().focus().undo().run()} style={{ cursor: 'pointer' }}>
          <MaterialIcon name="undo" size={15} color="var(--slate-11)" />
        </IconButton>
      </Tooltip>
      <Tooltip content={t('common.redo')}>
        <IconButton className="touch-hit" aria-label={t('common.redo')} type="button" variant="ghost" color="gray" size="1" onClick={() => editor.chain().focus().redo().run()} style={{ cursor: 'pointer' }}>
          <MaterialIcon name="redo" size={15} color="var(--slate-11)" />
        </IconButton>
      </Tooltip>
    </Flex>
  );
}
