-- the user purge removes the calls a person made with their tokens once the account is erased, in the person's org (row policy org_scope)
GRANT DELETE ON oauth.agent_call_events TO pipeshub_node;
