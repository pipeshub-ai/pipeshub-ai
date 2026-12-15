-- The janitor's mail log task removes each organisation's entries past the retention window, in that organisation's own unit: the
-- node role gets DELETE under the org_scope policy it already reads and inserts through (as on platform.notifications). The jobs
-- role keeps holding nothing on the mail log.
GRANT DELETE ON platform.mail_log TO pipeshub_node;
