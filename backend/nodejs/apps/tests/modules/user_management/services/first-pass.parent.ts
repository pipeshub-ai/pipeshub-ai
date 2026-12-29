// The parent of first-pass-across-processes.test.ts: two of the processes in first-pass.child.ts.
import path from 'path';
import { startApiProcesses } from '../../../../src/libs/services/api-processes';

startApiProcesses(2, path.join(__dirname, 'first-pass.child.ts'));
