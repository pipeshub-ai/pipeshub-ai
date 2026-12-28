-- kg.log_graph_change logs a change of an edge under the connector of the node it names, as it logs a change of the node itself (kg_0040's body otherwise). Every edge row
-- was logged under no connector, which a reader has to take as a change of the whole organisation: one connector that syncs kept every other connector's copy from being
-- read, and the rows were projected under the lock of the whole organisation. An app names itself; a record or record group is looked up by key (LIMIT ALL: a lookup per
-- row, by index, though the function runs with enable_nestloop = off, and enable_seqscan = off for a plan made on an empty graph); a principal has no connector.
-- grant_only now marks every row whose nodes stay where they are: a grant (on any node), a membership or an account of a principal, a user's link to a connector, and a
-- connector's own fields written in place while it stays with its organisation. The projection of such a row reads nothing of what the node is granted on or links to.
CREATE OR REPLACE FUNCTION kg.log_graph_change() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, kg, pg_temp SET enable_nestloop = off SET enable_seqscan = off SET jit = off AS $fn$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF NOT EXISTS (SELECT 1 FROM oldtab) THEN RETURN NULL; END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM newtab) THEN RETURN NULL; END IF;
  -- an update of nodes that changed no key and no document (only columns the capture does not read, as rv) logs nothing below: return before the unit is marked
  IF TG_TABLE_NAME = 'nodes' AND TG_OP = 'UPDATE' THEN
    IF NOT EXISTS (SELECT 1 FROM newtab n LEFT JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
                   WHERE o.id IS NULL OR o.doc IS DISTINCT FROM n.doc) THEN
      RETURN NULL;
    END IF;
  END IF;
  PERFORM set_config('kg.wrote', '1', true);       -- the unit wrote the graph: the commit hook reads this, and does not have to recognise the statement
  IF TG_TABLE_NAME = 'nodes' THEN
    IF TG_OP = 'INSERT' THEN
      INSERT INTO kg.graph_changes (org_id, app_id, ends)
        SELECT n.org_id, CASE n.coll WHEN 'apps' THEN n.id ELSE COALESCE(n.doc->>'connectorId', '') END, array_agg(kg.coll_code(n.coll) || ':' || n.id)
        FROM newtab n WHERE kg.coll_code(n.coll) IS NOT NULL GROUP BY 1, 2, length(n.id) > 256;
      -- a file's type document: a change of what a record's listing reads of it (kg.proj_doc), or the document coming or going, is a change of the records typed by
      -- it. A statement that writes no file document skips the read.
      IF EXISTS (SELECT 1 FROM newtab x WHERE x.coll = 'files') THEN
        INSERT INTO kg.graph_changes (org_id, app_id, ends)
          SELECT f.org_id, COALESCE(r.cid, ''), array_agg(DISTINCT kg.coll_code('records') || ':' || e.from_id)
          FROM (SELECT n.org_id, n.id FROM newtab n WHERE n.coll = 'files') f
          CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = f.org_id AND e.coll = 'isOfType' AND e.to_id = f.id AND e.to_coll = 'files' AND e.from_coll = 'records' LIMIT ALL) e
          LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE n.org_id = f.org_id AND n.coll = e.from_coll AND n.id = e.from_id LIMIT ALL) r ON true
          GROUP BY 1, 2, length(e.from_id) > 256;
      END IF;
    ELSIF TG_OP = 'DELETE' THEN
      INSERT INTO kg.graph_changes (org_id, app_id, ends)
        SELECT o.org_id, CASE o.coll WHEN 'apps' THEN o.id ELSE COALESCE(o.doc->>'connectorId', '') END, array_agg(kg.coll_code(o.coll) || ':' || o.id)
        FROM oldtab o WHERE kg.coll_code(o.coll) IS NOT NULL GROUP BY 1, 2, length(o.id) > 256;
      -- a file's type document: a change of what a record's listing reads of it (kg.proj_doc), or the document coming or going, is a change of the records typed by
      -- it. A statement that writes no file document skips the read.
      IF EXISTS (SELECT 1 FROM oldtab x WHERE x.coll = 'files') THEN
        INSERT INTO kg.graph_changes (org_id, app_id, ends)
          SELECT f.org_id, COALESCE(r.cid, ''), array_agg(DISTINCT kg.coll_code('records') || ':' || e.from_id)
          FROM (SELECT o.org_id, o.id FROM oldtab o WHERE o.coll = 'files') f
          CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = f.org_id AND e.coll = 'isOfType' AND e.to_id = f.id AND e.to_coll = 'files' AND e.from_coll = 'records' LIMIT ALL) e
          LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE n.org_id = f.org_id AND n.coll = e.from_coll AND n.id = e.from_id LIMIT ALL) r ON true
          GROUP BY 1, 2, length(e.from_id) > 256;
      END IF;
    ELSE
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT n.org_id, CASE n.coll WHEN 'apps' THEN n.id ELSE COALESCE(n.doc->>'connectorId', '') END, (n.coll = 'apps' AND o.doc->>'orgId' IS NOT DISTINCT FROM n.doc->>'orgId'),
               array_agg(kg.coll_code(n.coll) || ':' || n.id)
        FROM newtab n JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
        WHERE kg.coll_code(n.coll) IS NOT NULL AND kg.proj_doc(n.coll, o.doc) IS DISTINCT FROM kg.proj_doc(n.coll, n.doc) GROUP BY 1, 2, 3, length(n.id) > 256;
      -- a node that changed connector is also logged under the connector it left, so that connector is not current while its record is stale
      INSERT INTO kg.graph_changes (org_id, app_id, ends)
        SELECT o.org_id, CASE o.coll WHEN 'apps' THEN o.id ELSE COALESCE(o.doc->>'connectorId', '') END, array_agg(kg.coll_code(o.coll) || ':' || o.id)
        FROM newtab n JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
        WHERE kg.coll_code(o.coll) IS NOT NULL AND o.coll <> 'apps' AND COALESCE(o.doc->>'connectorId', '') IS DISTINCT FROM COALESCE(n.doc->>'connectorId', '') GROUP BY 1, 2, length(o.id) > 256;
      -- an UPDATE of the key columns: the old key is a node that went, the new one a node that came
      INSERT INTO kg.graph_changes (org_id, app_id, ends)
        SELECT o.org_id, CASE o.coll WHEN 'apps' THEN o.id ELSE COALESCE(o.doc->>'connectorId', '') END, array_agg(kg.coll_code(o.coll) || ':' || o.id)
        FROM oldtab o WHERE kg.coll_code(o.coll) IS NOT NULL AND NOT EXISTS (SELECT 1 FROM newtab n WHERE n.org_id = o.org_id AND n.coll = o.coll AND n.id = o.id) GROUP BY 1, 2, length(o.id) > 256;
      INSERT INTO kg.graph_changes (org_id, app_id, ends)
        SELECT n.org_id, CASE n.coll WHEN 'apps' THEN n.id ELSE COALESCE(n.doc->>'connectorId', '') END, array_agg(kg.coll_code(n.coll) || ':' || n.id)
        FROM newtab n WHERE kg.coll_code(n.coll) IS NOT NULL AND NOT EXISTS (SELECT 1 FROM oldtab o WHERE o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id) GROUP BY 1, 2, length(n.id) > 256;
      -- a file's type document: a change of what a record's listing reads of it (kg.proj_doc), or the document coming or going, is a change of the records typed by
      -- it. A statement that writes no file document skips the read.
      IF EXISTS (SELECT 1 FROM newtab x WHERE x.coll = 'files') OR EXISTS (SELECT 1 FROM oldtab x WHERE x.coll = 'files') THEN
        INSERT INTO kg.graph_changes (org_id, app_id, ends)
          SELECT f.org_id, COALESCE(r.cid, ''), array_agg(DISTINCT kg.coll_code('records') || ':' || e.from_id)
          FROM (SELECT n.org_id, n.id FROM newtab n LEFT JOIN oldtab o ON o.org_id = n.org_id AND o.coll = n.coll AND o.id = n.id
                  WHERE n.coll = 'files' AND (o.id IS NULL OR kg.proj_doc(n.coll, o.doc) IS DISTINCT FROM kg.proj_doc(n.coll, n.doc))
                UNION SELECT o.org_id, o.id FROM oldtab o WHERE o.coll = 'files' AND NOT EXISTS (SELECT 1 FROM newtab n WHERE n.org_id = o.org_id AND n.coll = o.coll AND n.id = o.id)) f
          CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = f.org_id AND e.coll = 'isOfType' AND e.to_id = f.id AND e.to_coll = 'files' AND e.from_coll = 'records' LIMIT ALL) e
          LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE n.org_id = f.org_id AND n.coll = e.from_coll AND n.id = e.from_id LIMIT ALL) r ON true
          GROUP BY 1, 2, length(e.from_id) > 256;
      END IF;
    END IF;
  ELSE
    IF TG_OP = 'INSERT' THEN
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT e.org_id, CASE x.coll WHEN 'apps' THEN x.id ELSE COALESCE(a.cid, '') END, (e.coll = 'permission' OR x.coll NOT IN ('records', 'recordGroups')), array_agg(DISTINCT kg.coll_code(x.coll) || ':' || x.id)
        FROM newtab e CROSS JOIN LATERAL kg.edge_ends(e.coll, e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc) x
             LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE x.coll IN ('records', 'recordGroups') AND n.org_id = e.org_id AND n.coll = x.coll AND n.id = x.id LIMIT ALL) a ON true
        GROUP BY 1, 2, 3, length(x.id) > 256;
    ELSIF TG_OP = 'DELETE' THEN
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT e.org_id, CASE x.coll WHEN 'apps' THEN x.id ELSE COALESCE(a.cid, '') END, (e.coll = 'permission' OR x.coll NOT IN ('records', 'recordGroups')), array_agg(DISTINCT kg.coll_code(x.coll) || ':' || x.id)
        FROM oldtab e CROSS JOIN LATERAL kg.edge_ends(e.coll, e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc) x
             LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE x.coll IN ('records', 'recordGroups') AND n.org_id = e.org_id AND n.coll = x.coll AND n.id = x.id LIMIT ALL) a ON true
        GROUP BY 1, 2, 3, length(x.id) > 256;
    ELSE   -- a changed document: only when what the projection reads of it changed (the old and the new row name the nodes: a link can be retyped to or from a hierarchy relation)
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT e.org_id, CASE x.coll WHEN 'apps' THEN x.id ELSE COALESCE(a.cid, '') END, (e.coll = 'permission' OR x.coll NOT IN ('records', 'recordGroups')), array_agg(DISTINCT kg.coll_code(x.coll) || ':' || x.id)
        FROM newtab e JOIN oldtab o ON o.org_id = e.org_id AND o.coll = e.coll AND o.from_coll = e.from_coll AND o.from_id = e.from_id
                                   AND o.to_coll = e.to_coll AND o.to_id = e.to_id AND o.ekey = e.ekey
             CROSS JOIN LATERAL (SELECT * FROM kg.edge_ends(e.coll, e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc)
                                 UNION SELECT * FROM kg.edge_ends(o.coll, o.from_coll, o.from_id, o.to_coll, o.to_id, o.doc)) x
             LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE x.coll IN ('records', 'recordGroups') AND n.org_id = e.org_id AND n.coll = x.coll AND n.id = x.id LIMIT ALL) a ON true
        WHERE kg.edge_sem(e.coll, o.doc) IS DISTINCT FROM kg.edge_sem(e.coll, e.doc) GROUP BY 1, 2, 3, length(x.id) > 256;
      -- an UPDATE of the key columns (from_id, to_id ...): the ends of the edge that went and of the edge that came
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT o.org_id, CASE x.coll WHEN 'apps' THEN x.id ELSE COALESCE(a.cid, '') END, (o.coll = 'permission' OR x.coll NOT IN ('records', 'recordGroups')), array_agg(DISTINCT kg.coll_code(x.coll) || ':' || x.id)
        FROM oldtab o CROSS JOIN LATERAL kg.edge_ends(o.coll, o.from_coll, o.from_id, o.to_coll, o.to_id, o.doc) x
             LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE x.coll IN ('records', 'recordGroups') AND n.org_id = o.org_id AND n.coll = x.coll AND n.id = x.id LIMIT ALL) a ON true
        WHERE NOT EXISTS (SELECT 1 FROM newtab e WHERE e.org_id = o.org_id AND e.coll = o.coll AND e.from_coll = o.from_coll AND e.from_id = o.from_id
                            AND e.to_coll = o.to_coll AND e.to_id = o.to_id AND e.ekey = o.ekey) GROUP BY 1, 2, 3, length(x.id) > 256;
      INSERT INTO kg.graph_changes (org_id, app_id, grant_only, ends)
        SELECT e.org_id, CASE x.coll WHEN 'apps' THEN x.id ELSE COALESCE(a.cid, '') END, (e.coll = 'permission' OR x.coll NOT IN ('records', 'recordGroups')), array_agg(DISTINCT kg.coll_code(x.coll) || ':' || x.id)
        FROM newtab e CROSS JOIN LATERAL kg.edge_ends(e.coll, e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc) x
             LEFT JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE x.coll IN ('records', 'recordGroups') AND n.org_id = e.org_id AND n.coll = x.coll AND n.id = x.id LIMIT ALL) a ON true
        WHERE NOT EXISTS (SELECT 1 FROM oldtab o WHERE e.org_id = o.org_id AND e.coll = o.coll AND e.from_coll = o.from_coll AND e.from_id = o.from_id
                            AND e.to_coll = o.to_coll AND e.to_id = o.to_id AND e.ekey = o.ekey) GROUP BY 1, 2, 3, length(x.id) > 256;
    END IF;
  END IF;
  RETURN NULL;
END $fn$;
SELECT kernel.exempt_trigger('kg.log_graph_change()', 'inserts the keys of the changed nodes into kg.graph_changes as the writer of graph.*, in its transaction; reads its transition tables and, for a changed file document, the isOfType edges into it and the connector of each record they come from; for a changed edge, the connector of the record or record group it changes', 'security-review');
