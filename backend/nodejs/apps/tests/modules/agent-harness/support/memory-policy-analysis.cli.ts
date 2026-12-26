/**
 * Runs the memory policy analysis in a process of its own: a type-checked program of the stores and what they import
 * is too large for a test worker that runs the whole suite in one process. Reads a `PolicyAnalysisInput` as JSON on
 * stdin; prints the uses as JSON.
 */
import { readFileSync } from 'fs';
import { memoryPolicyUses, PolicyAnalysisInput } from './memory-policy-analysis';

const input = JSON.parse(readFileSync(0, 'utf8')) as PolicyAnalysisInput;
process.stdout.write(JSON.stringify(memoryPolicyUses(input)));
