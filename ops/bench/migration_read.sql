-- Industrial 16. Counts only, on the isolated, neutralized legacy copy.
-- Agreement of ACL projections is a prerequisite, not a proof of read access.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '500ms';
SET LOCAL max_parallel_workers_per_gather = 0;
WITH channel AS MATERIALIZED (
    SELECT b.id, b.channel_id, b.conversation_type = 'group' AS grp,
           b.conversation_type = 'direct' AND i.partner_id IS NOT NULL AS linked,
           c.contact_center_company_id IS DISTINCT FROM b.company_id
           OR ARRAY(SELECT user_id FROM contact_center_channel_access_user_rel
                    WHERE channel_id = b.channel_id ORDER BY user_id)
              <> ARRAY(SELECT user_id FROM contact_center_account_access_user_rel
                       WHERE account_id = b.account_id ORDER BY user_id)
           OR ARRAY(SELECT team_id FROM contact_center_channel_access_team_rel
                    WHERE channel_id = b.channel_id ORDER BY team_id)
              <> ARRAY(SELECT team_id FROM contact_center_account_access_team_rel
                       WHERE account_id = b.account_id ORDER BY team_id) AS acl_diff
      FROM contact_center_channel_binding b
      LEFT JOIN contact_center_identity i ON i.id = b.identity_id
      JOIN mail_channel c ON c.id = b.channel_id
     WHERE b.active
), files AS (
    SELECT f.message_binding_id,
           count(*) AS parts,
           count(*) FILTER (WHERE f.state = 'ready' AND a.id IS NOT NULL
                            AND r.message_id IS NOT NULL AND a.type = 'binary'
                            AND a.public IS NOT TRUE AND a.access_token IS NULL
                            AND ((a.res_model = 'mail.channel' AND a.res_id = c.channel_id)
                              OR (a.res_model = 'mail.message' AND a.res_id = m.message_id))) AS ordinary,
           count(*) FILTER (WHERE f.state = 'ready' AND r.message_id IS NULL) AS detached,
           count(*) FILTER (WHERE f.state = 'failed') AS failed,
           count(*) <> count(DISTINCT f.sequence) AS ambiguous
      FROM contact_center_media_binding f
      JOIN contact_center_message_binding m ON m.id = f.message_binding_id
      JOIN channel c ON c.id = m.channel_binding_id
      LEFT JOIN ir_attachment a ON a.id = f.attachment_id
      LEFT JOIN message_attachment_rel r ON r.message_id = m.message_id AND r.attachment_id = f.attachment_id
     GROUP BY f.message_binding_id
)
SELECT c.grp, c.linked, c.acl_diff, count(DISTINCT c.id) AS conversations,
       count(m.id) AS messages, count(*) FILTER (WHERE m.direction = 'inbound') AS inbound,
       count(*) FILTER (WHERE m.direction = 'outbound') AS outbound,
       count(*) FILTER (WHERE m.reply_to_binding_id IS NOT NULL) AS quotes,
       count(*) FILTER (WHERE m.message_state = 'edited') AS edited,
       count(*) FILTER (WHERE m.message_state = 'deleted') AS deleted,
       count(*) FILTER (WHERE f.parts = 1 AND f.ordinary = 1) AS ordinary_single,
       count(*) FILTER (WHERE f.parts > 1) AS multipart,
       count(*) FILTER (WHERE f.ambiguous) AS tied_positions,
       coalesce(sum(f.detached), 0) AS detached, coalesce(sum(f.failed), 0) AS failed,
       count(m.id) FILTER (WHERE mm.model IS DISTINCT FROM 'mail.channel'
                            OR mm.res_id IS DISTINCT FROM c.channel_id) AS wrong_parent
  FROM channel c
  LEFT JOIN contact_center_message_binding m ON m.channel_binding_id = c.id
  LEFT JOIN mail_message mm ON mm.id = m.message_id
  LEFT JOIN files f ON f.message_binding_id = m.id
 GROUP BY c.grp, c.linked, c.acl_diff ORDER BY 1,2,3;

-- Inventory across all bindings, including inactive records and unresolved cases.
SELECT
 (SELECT count(*) FROM contact_center_channel_binding WHERE active IS NOT TRUE) AS inactive,
 (SELECT count(*) FROM contact_center_channel_binding b
   LEFT JOIN mail_channel c ON c.id = b.channel_id
   LEFT JOIN contact_center_account a ON a.id = b.account_id
   WHERE c.id IS NULL OR a.id IS NULL) AS orphan_channel,
 (SELECT count(*) FROM contact_center_message_binding m
   LEFT JOIN contact_center_channel_binding b ON b.id = m.channel_binding_id
   LEFT JOIN mail_message a ON a.id = m.message_id
   WHERE b.id IS NULL OR a.id IS NULL) AS orphan_message,
 (SELECT count(*) FROM contact_center_media_binding f
   LEFT JOIN contact_center_message_binding m ON m.id = f.message_binding_id
   LEFT JOIN ir_attachment a ON a.id = f.attachment_id
   WHERE m.id IS NULL OR (f.state = 'ready' AND a.id IS NULL)) AS orphan_medium,
 (SELECT count(*) FROM contact_center_message_binding m
   LEFT JOIN contact_center_message_binding parent ON parent.id = m.reply_to_binding_id
   WHERE m.reply_to_binding_id IS NOT NULL
     AND parent.channel_binding_id IS DISTINCT FROM m.channel_binding_id) AS invalid_quote,
 (SELECT count(*) FROM (SELECT 1 FROM contact_center_message_binding
   WHERE external_message_id IS NOT NULL GROUP BY channel_binding_id,external_message_id
   HAVING count(*) > 1) x) AS repeated_external_keys,
 (SELECT count(*) FROM (SELECT 1 FROM contact_center_media_binding
   WHERE attachment_id IS NOT NULL GROUP BY message_binding_id,attachment_id
   HAVING count(*) > 1) x) AS repeated_file_keys,
 (SELECT count(*) FROM mail_message mm JOIN mail_channel c ON mm.res_id = c.id
   WHERE mm.model = 'mail.channel' AND c.channel_type = 'contact_center'
     AND NOT EXISTS (SELECT 1 FROM contact_center_message_binding m WHERE m.message_id = mm.id)
   ) AS unbound_messages;
-- Resolve the unbound count into mutually exclusive categories without text.
WITH unbound AS (
    SELECT m.id, m.res_id, m.author_id, m.author_guest_id,
           CASE WHEN m.subtype_id = (SELECT res_id FROM ir_model_data
                                    WHERE module = 'mail' AND name = 'mt_note')
                THEN 'note'
                WHEN m.message_type IN ('notification','user_notification') THEN 'system'
                WHEN m.message_type = 'comment' THEN 'comment'
                WHEN m.message_type = 'email' THEN 'email'
                ELSE 'other' END AS kind,
           m.is_internal IS TRUE AS internal,
           EXISTS (SELECT 1 FROM contact_center_channel_binding b
                   WHERE b.channel_id = m.res_id AND b.active) AS active_binding
      FROM mail_message m
      JOIN mail_channel c ON m.res_id = c.id
     WHERE m.model = 'mail.channel' AND c.channel_type = 'contact_center'
       AND NOT EXISTS (SELECT 1 FROM contact_center_message_binding b WHERE b.message_id = m.id)
)
SELECT kind, internal, active_binding, count(*) AS messages, count(DISTINCT res_id) AS channels,
       count(author_id) AS partner_authors, count(author_guest_id) AS guest_authors,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM message_attachment_rel r
                                      WHERE r.message_id = u.id)) AS with_file
  FROM unbound u
 GROUP BY kind, internal, active_binding ORDER BY 1,2,3;
ROLLBACK;
