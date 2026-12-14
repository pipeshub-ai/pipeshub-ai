/**
 * Runs the conversation write analysis in a process of its own: the type-checked program of `src/` takes about 2 GB,
 * which a test worker that runs the whole suite in one process (the serial job) cannot spare. Reads
 * `{ src, tsconfig, extra }` as JSON on stdin; prints `{ all, files }` as JSON: the findings of every file under `src`
 * that reaches the conversation store, and of each in-memory file.
 */
import { readFileSync } from 'fs';
import { ConversationWriteAnalysis } from './conversation-write-analysis';

const input = JSON.parse(readFileSync(0, 'utf8')) as { src: string; tsconfig: string; extra: Record<string, string> };
const analysis = new ConversationWriteAnalysis(input.src, input.tsconfig, input.extra);
process.stdout.write(
  JSON.stringify({
    all: [...analysis.all()],
    files: Object.fromEntries(Object.keys(input.extra).map((path) => [path, analysis.of(path)])),
  }),
);
