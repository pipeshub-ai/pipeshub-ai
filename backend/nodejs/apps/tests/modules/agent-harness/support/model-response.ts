import { canonicalDigest, canonicalJsonBytes } from '../../../../src/libs/utils/canonical-json'
import { inlineContentRef } from '../../../../src/modules/agent-harness/domain/run-content'

export interface MadeCall { id: string; name: string; args: Record<string, unknown> }

/** The data of a `model.response` as the worker journals it: the calls by the model's names, their arguments in the message alone. */
export const modelResponse = (text: string, calls: MadeCall[] = []): Record<string, unknown> => ({
  messageRef: inlineContentRef(canonicalJsonBytes({ text, toolCalls: calls.map(({ id, name, args }) => ({ id, name, args })) } as never)),
  toolCalls: calls.map(({ id, name, args }) => ({ callId: id, modelName: name, argsDigest: canonicalDigest(args as never) })),
  provider: 'openai',
  transport: 'native',
})
