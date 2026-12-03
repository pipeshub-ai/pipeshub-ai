-- the Node org purge removes every row of a removed organisation; the node role already reads and writes these rows under the
-- org row policy and now may delete them too.
GRANT DELETE ON platform.connectors_config TO pipeshub_node;
