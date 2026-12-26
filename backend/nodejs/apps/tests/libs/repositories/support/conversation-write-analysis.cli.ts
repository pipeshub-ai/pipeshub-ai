/**
 * Runs the conversation write analysis in a process of its own: the type-checked program of `src/` takes about 2 GB,
 * which a test worker that runs the whole suite in one process (the serial job) cannot spare. Reads
 * `{ src, tsconfig, extra, mode? }` as JSON on stdin. Prints `{ all, files }` as JSON: by default the write findings of
 * every file under `src` that reaches the conversation store, and of each in-memory file; with `mode: 'creates'`, the
 * places that create a conversation through the repository (`conversation-create-analysis.ts`).
 */
import { readFileSync } from 'fs';
import { ConversationWriteAnalysis } from './conversation-write-analysis';
import { ConversationCreateAnalysis } from './conversation-create-analysis';

const input = JSON.parse(readFileSync(0, 'utf8')) as {
  src: string;
  tsconfig: string;
  extra: Record<string, string>;
  mode?: 'writes' | 'creates';
};
const analysis = new ConversationWriteAnalysis(input.src, input.tsconfig, input.extra);
const reader = input.mode === 'creates' ? new ConversationCreateAnalysis(analysis.program, input.src) : analysis;
process.stdout.write(
  JSON.stringify({
    all: [...reader.all()],
    files: Object.fromEntries(Object.keys(input.extra).map((path) => [path, reader.of(path)])),
  }),
);
