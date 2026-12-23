-- A chat's share rows as a read returns them (`sharedWith`), in their order. A build that keeps share rows of its own
-- replaces this function in its own revision; the rows it returns may carry dates as {"$date": "<ISO>"}.
CREATE FUNCTION conversation.share_rows(p_org text, p_session text) RETURNS jsonb
  LANGUAGE sql STABLE
  SET search_path = pg_catalog, pg_temp
  AS $$
    SELECT COALESCE(jsonb_agg(jsonb_build_object('userId', m.user_id, 'accessLevel', m.access_level, '_id', m.entry_id)
                              ORDER BY m.pos), '[]'::jsonb)
    FROM conversation.chat_session_members m
    WHERE m.org_id = p_org AND m.session_id = p_session
  $$;
REVOKE ALL ON FUNCTION conversation.share_rows(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION conversation.share_rows(text, text) TO pipeshub_node, pipeshub_jobs;

-- The people a chat is shared with and their level, as the membership checks read them. A build that keeps share rows of
-- its own replaces this view in its own revision, with the same columns.
CREATE VIEW conversation.session_members WITH (security_invoker = true) AS
  SELECT m.org_id, m.session_id, m.user_id, m.access_level FROM conversation.chat_session_members m;
GRANT SELECT ON conversation.session_members TO pipeshub_node, pipeshub_jobs;
