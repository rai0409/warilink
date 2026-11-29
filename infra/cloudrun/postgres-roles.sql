-- Initial installation only, on an already-created dedicated database.
-- Bootstrap must be able to create roles, change the public schema owner, and
-- grant membership in the new migrator role; transaction failure rolls back all changes.
\set ON_ERROR_STOP on
\getenv migrator_password WARILINK_MIGRATOR_PASSWORD
\getenv app_password WARILINK_APP_PASSWORD
\getenv backup_password WARILINK_BACKUP_PASSWORD
BEGIN;
SELECT length(:'migrator_password') >= 24 AND length(:'app_password') >= 24
  AND length(:'backup_password') >= 24 AS passwords_ok \gset
\if :passwords_ok
\else
  \quit 3
\endif
-- Reject non-contract objects before any role or ownership changes.
DO $$
DECLARE
  allowed text[] := ARRAY[
    'audit_events','deletion_journal_ops','deletion_tombstones','expense_payers',
    'expense_revisions','expense_shares','expenses','groups','idempotency_keys','identities',
    'invitations','maintenance_runs','memberships','ocr_corrections','ocr_quota_ledger',
    'ocr_runs','ocr_worker_heartbeats','passkey_credentials','payment_destination_versions',
    'payment_destinations','rate_limit_events','receipt_jobs','receipts','sessions',
    'settlement_batches','settlement_transfers','transfer_destination_pins','transfer_events',
    'webauthn_challenges','alembic_version'];
  column_contract text[] := ARRAY[
    'alembic_version.version_num',
    'audit_events.action',
    'audit_events.actor_identity_id',
    'audit_events.id',
    'audit_events.occurred_at',
    'audit_events.safe_metadata',
    'audit_events.target_id',
    'audit_events.target_type',
    'deletion_journal_ops.created_at',
    'deletion_journal_ops.finalized_at',
    'deletion_journal_ops.op_id',
    'deletion_tombstones.created_at',
    'deletion_tombstones.id',
    'deletion_tombstones.kind',
    'deletion_tombstones.op_id',
    'deletion_tombstones.target_id',
    'expense_payers.amount_minor',
    'expense_payers.expense_id',
    'expense_payers.member_id',
    'expense_revisions.change_kind',
    'expense_revisions.changed_by',
    'expense_revisions.created_at',
    'expense_revisions.expense_id',
    'expense_revisions.id',
    'expense_revisions.result',
    'expense_revisions.spec',
    'expense_revisions.version',
    'expense_shares.amount_minor',
    'expense_shares.expense_id',
    'expense_shares.member_id',
    'expenses.amount_minor',
    'expenses.category',
    'expenses.created_at',
    'expenses.created_by',
    'expenses.currency',
    'expenses.group_id',
    'expenses.id',
    'expenses.occurred_on',
    'expenses.split_mode',
    'expenses.state',
    'expenses.title',
    'expenses.updated_at',
    'expenses.version',
    'groups.closed_at',
    'groups.created_at',
    'groups.currency',
    'groups.id',
    'groups.ledger_version',
    'groups.orphaned_at',
    'groups.owner_identity_id',
    'groups.public_id',
    'groups.title',
    'idempotency_keys.created_at',
    'idempotency_keys.identity_id',
    'idempotency_keys.key',
    'idempotency_keys.request_hash',
    'idempotency_keys.response',
    'idempotency_keys.scope',
    'idempotency_keys.status_code',
    'identities.created_at',
    'identities.disabled_at',
    'identities.id',
    'identities.kind',
    'identities.registered_at',
    'identities.webauthn_user_handle',
    'invitations.created_at',
    'invitations.created_by',
    'invitations.expires_at',
    'invitations.group_id',
    'invitations.id',
    'invitations.max_uses',
    'invitations.revoked_at',
    'invitations.token_hash',
    'invitations.uses',
    'maintenance_runs.job',
    'maintenance_runs.last_failure_at',
    'maintenance_runs.last_success_at',
    'memberships.created_at',
    'memberships.display_name',
    'memberships.group_id',
    'memberships.id',
    'memberships.identity_id',
    'memberships.position',
    'memberships.role',
    'memberships.status',
    'ocr_corrections.after',
    'ocr_corrections.bbox',
    'ocr_corrections.before',
    'ocr_corrections.corrected_by',
    'ocr_corrections.created_at',
    'ocr_corrections.error_class',
    'ocr_corrections.field_path',
    'ocr_corrections.id',
    'ocr_corrections.label_status',
    'ocr_corrections.receipt_id',
    'ocr_corrections.run_id',
    'ocr_quota_ledger.created_at',
    'ocr_quota_ledger.id',
    'ocr_quota_ledger.identity_id',
    'ocr_quota_ledger.kind',
    'ocr_quota_ledger.period',
    'ocr_quota_ledger.reason',
    'ocr_quota_ledger.receipt_id',
    'ocr_quota_ledger.units',
    'ocr_runs.adapter',
    'ocr_runs.attempt',
    'ocr_runs.created_at',
    'ocr_runs.draft',
    'ocr_runs.elapsed_ms',
    'ocr_runs.error_code',
    'ocr_runs.id',
    'ocr_runs.job_id',
    'ocr_runs.model_name',
    'ocr_runs.model_version',
    'ocr_runs.params',
    'ocr_runs.parse_ms',
    'ocr_runs.parser_version',
    'ocr_runs.preprocess_ms',
    'ocr_runs.preprocess_version',
    'ocr_runs.quality',
    'ocr_runs.receipt_id',
    'ocr_runs.recognize_ms',
    'ocr_runs.started_at',
    'ocr_runs.tokens',
    'ocr_runs.worker_id',
    'ocr_worker_heartbeats.last_seen_at',
    'ocr_worker_heartbeats.model_name',
    'ocr_worker_heartbeats.model_version',
    'ocr_worker_heartbeats.started_at',
    'ocr_worker_heartbeats.worker_id',
    'passkey_credentials.aaguid',
    'passkey_credentials.backed_up',
    'passkey_credentials.created_at',
    'passkey_credentials.credential_id',
    'passkey_credentials.device_type',
    'passkey_credentials.id',
    'passkey_credentials.identity_id',
    'passkey_credentials.last_used_at',
    'passkey_credentials.nickname',
    'passkey_credentials.public_key',
    'passkey_credentials.revoked_at',
    'passkey_credentials.sign_count',
    'passkey_credentials.transports',
    'payment_destination_versions.ciphertext',
    'payment_destination_versions.created_at',
    'payment_destination_versions.destination_id',
    'payment_destination_versions.id',
    'payment_destination_versions.key_version',
    'payment_destination_versions.masked_label',
    'payment_destination_versions.nonce',
    'payment_destination_versions.version',
    'payment_destination_versions.wrapped_dek',
    'payment_destinations.created_at',
    'payment_destinations.current_version',
    'payment_destinations.erased_at',
    'payment_destinations.id',
    'payment_destinations.kind',
    'payment_destinations.owner_identity_id',
    'payment_destinations.share_with_payers',
    'rate_limit_events.bucket',
    'rate_limit_events.created_at',
    'rate_limit_events.id',
    'rate_limit_events.key_hash',
    'receipt_jobs.attempts',
    'receipt_jobs.available_at',
    'receipt_jobs.created_at',
    'receipt_jobs.finished_at',
    'receipt_jobs.id',
    'receipt_jobs.last_error_code',
    'receipt_jobs.lease_expires_at',
    'receipt_jobs.lease_owner',
    'receipt_jobs.max_attempts',
    'receipt_jobs.receipt_id',
    'receipt_jobs.state',
    'receipts.byte_size',
    'receipts.content_type',
    'receipts.created_at',
    'receipts.expense_id',
    'receipts.failure_code',
    'receipts.group_id',
    'receipts.height',
    'receipts.id',
    'receipts.image_deleted_at',
    'receipts.original_sha256',
    'receipts.review_elapsed_ms',
    'receipts.state',
    'receipts.storage_key',
    'receipts.uploaded_by',
    'receipts.width',
    'sessions.assurance_level',
    'sessions.created_at',
    'sessions.expires_at',
    'sessions.id',
    'sessions.identity_id',
    'sessions.revoked_at',
    'sessions.token_hash',
    'settlement_batches.assumptions',
    'settlement_batches.balances',
    'settlement_batches.created_at',
    'settlement_batches.created_by',
    'settlement_batches.elapsed_ms',
    'settlement_batches.fallback_reason',
    'settlement_batches.group_id',
    'settlement_batches.id',
    'settlement_batches.is_exact_minimum',
    'settlement_batches.ledger_version',
    'settlement_batches.method',
    'settlement_batches.minimum_transfer_count',
    'settlement_batches.naive_transfer_count',
    'settlement_batches.state',
    'settlement_batches.version',
    'settlement_transfers.amount_minor',
    'settlement_transfers.batch_id',
    'settlement_transfers.created_at',
    'settlement_transfers.currency',
    'settlement_transfers.from_member_id',
    'settlement_transfers.group_id',
    'settlement_transfers.id',
    'settlement_transfers.status',
    'settlement_transfers.to_member_id',
    'settlement_transfers.updated_at',
    'settlement_transfers.version',
    'transfer_destination_pins.created_at',
    'transfer_destination_pins.destination_version_id',
    'transfer_destination_pins.reference_code',
    'transfer_destination_pins.transfer_id',
    'transfer_events.actor_identity_id',
    'transfer_events.created_at',
    'transfer_events.from_status',
    'transfer_events.id',
    'transfer_events.kind',
    'transfer_events.to_status',
    'transfer_events.transfer_id',
    'webauthn_challenges.challenge',
    'webauthn_challenges.created_at',
    'webauthn_challenges.expires_at',
    'webauthn_challenges.flow_hash',
    'webauthn_challenges.id',
    'webauthn_challenges.identity_id',
    'webauthn_challenges.purpose',
    'webauthn_challenges.rp_id',
    'webauthn_challenges.session_id',
    'webauthn_challenges.used_at'];
  names text[];
  seqs text[];
  columns_seen text[];
BEGIN
  SELECT array_agg(c.relname::text ORDER BY c.relname::text) INTO names
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r','p');
  IF names IS NOT NULL AND (cardinality(names) <> cardinality(allowed) OR NOT names @> allowed) THEN
    RAISE EXCEPTION 'unexpected table set';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname='public' AND (c.relkind IN ('v','m','f','c') OR
               (c.relkind='S' AND c.relname NOT IN ('rate_limit_events_id_seq', 'deletion_tombstones_id_seq')))) OR
     EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public') OR
     EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
             WHERE n.nspname='public' AND t.typtype IN ('d','e','r','m')) OR
     EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal) OR
     EXISTS (SELECT 1 FROM pg_event_trigger) OR
     EXISTS (SELECT 1 FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public') OR
     EXISTS (SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public','information_schema')
             AND left(nspname,3) <> 'pg_') THEN
    RAISE EXCEPTION 'unexpected schema object';
  END IF;
  SELECT array_agg(c.relname::text ORDER BY c.relname::text) INTO seqs
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relkind='S';
  IF names IS NULL THEN
    IF seqs IS NOT NULL THEN RAISE EXCEPTION 'unexpected sequence set'; END IF;
  ELSE
    IF seqs IS DISTINCT FROM ARRAY['deletion_tombstones_id_seq','rate_limit_events_id_seq'] THEN
      RAISE EXCEPTION 'unexpected sequence set';
    END IF;
    SELECT array_agg((c.relname || '.' || a.attname)::text ORDER BY (c.relname || '.' || a.attname)::text)
      INTO columns_seen FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
      JOIN pg_attribute a ON a.attrelid=c.oid
      WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped;
    IF columns_seen IS DISTINCT FROM column_contract THEN RAISE EXCEPTION 'unexpected column set'; END IF;
    IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public' AND c.relkind IN ('r','p')
                 AND (c.relrowsecurity OR c.relforcerowsecurity)) THEN
      RAISE EXCEPTION 'unexpected row security';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
               JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl
               WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0
                 AND NOT a.attisdropped AND acl.grantee <> c.relowner) THEN
      RAISE EXCEPTION 'unexpected column ACL';
    END IF;
  END IF;
  IF names IS NOT NULL THEN
    IF (SELECT array_agg(version_num::text) FROM public.alembic_version)
       IS DISTINCT FROM ARRAY['4e1b7a9c2d55'] THEN
      RAISE EXCEPTION 'unexpected migration revision';
    END IF;
  END IF;
END $$;
-- Initial ACLs: owner and revocable PUBLIC grants only; column grants remain owner-only.
DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_database d CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
      WHERE d.datname=current_database() AND a.grantee NOT IN (0,d.datdba)
    UNION ALL
    SELECT 1 FROM pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
      WHERE n.nspname='public' AND a.grantee NOT IN (0,n.nspowner)
    UNION ALL
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
      CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,
        acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char" ELSE 'r'::"char" END,c.relowner))) a
      WHERE n.nspname='public' AND c.relkind IN ('r','p','S') AND a.grantee NOT IN (0,c.relowner)
    UNION ALL
    SELECT 1 FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
      CROSS JOIN LATERAL aclexplode(col.attacl) a WHERE n.nspname='public' AND c.relkind IN ('r','p')
      AND col.attnum>0 AND NOT col.attisdropped AND a.grantee<>c.relowner
  ) THEN RAISE EXCEPTION 'unexpected direct ACL'; END IF;
END $$;
CREATE ROLE warilink_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD :'migrator_password';
CREATE ROLE warilink_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD :'app_password';
CREATE ROLE warilink_backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD :'backup_password';
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO warilink_migrator, warilink_app, warilink_backup', current_database()) \gexec
ALTER SCHEMA public OWNER TO warilink_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO warilink_app, warilink_backup;
SELECT format('ALTER TABLE %I.%I OWNER TO warilink_migrator', n.nspname, c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='public' AND c.relkind IN ('r','p')
    AND c.relname IN ('audit_events', 'deletion_journal_ops', 'deletion_tombstones', 'expense_payers', 'expense_revisions', 'expense_shares', 'expenses', 'groups', 'idempotency_keys', 'identities', 'invitations', 'maintenance_runs', 'memberships', 'ocr_corrections', 'ocr_quota_ledger', 'ocr_runs', 'ocr_worker_heartbeats', 'passkey_credentials', 'payment_destination_versions', 'payment_destinations', 'rate_limit_events', 'receipt_jobs', 'receipts', 'sessions', 'settlement_batches', 'settlement_transfers', 'transfer_destination_pins', 'transfer_events', 'webauthn_challenges', 'alembic_version') \gexec
SELECT format('ALTER SEQUENCE %I.%I OWNER TO warilink_migrator', n.nspname, c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='public' AND c.relkind='S'
    AND c.relname IN ('rate_limit_events_id_seq', 'deletion_tombstones_id_seq') \gexec
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO warilink_app;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO warilink_backup;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO warilink_app;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO warilink_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO warilink_app;
ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public GRANT SELECT ON TABLES TO warilink_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO warilink_app;
ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator IN SCHEMA public GRANT SELECT ON SEQUENCES TO warilink_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE warilink_migrator REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
DO $$ BEGIN
  IF to_regclass('public.alembic_version') IS NOT NULL THEN
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON public.alembic_version FROM warilink_app;
  END IF;
END $$;
-- Bootstrap postconditions. Any error aborts all role, ownership and ACL changes.
-- POSTCONDITIONS_BEGIN
DO $$
DECLARE
  allowed text[] := ARRAY[
    'audit_events','deletion_journal_ops','deletion_tombstones','expense_payers',
    'expense_revisions','expense_shares','expenses','groups','idempotency_keys','identities',
    'invitations','maintenance_runs','memberships','ocr_corrections','ocr_quota_ledger',
    'ocr_runs','ocr_worker_heartbeats','passkey_credentials','payment_destination_versions',
    'payment_destinations','rate_limit_events','receipt_jobs','receipts','sessions',
    'settlement_batches','settlement_transfers','transfer_destination_pins','transfer_events',
    'webauthn_challenges','alembic_version'];
  column_contract text[] := ARRAY[
    'alembic_version.version_num',
    'audit_events.action',
    'audit_events.actor_identity_id',
    'audit_events.id',
    'audit_events.occurred_at',
    'audit_events.safe_metadata',
    'audit_events.target_id',
    'audit_events.target_type',
    'deletion_journal_ops.created_at',
    'deletion_journal_ops.finalized_at',
    'deletion_journal_ops.op_id',
    'deletion_tombstones.created_at',
    'deletion_tombstones.id',
    'deletion_tombstones.kind',
    'deletion_tombstones.op_id',
    'deletion_tombstones.target_id',
    'expense_payers.amount_minor',
    'expense_payers.expense_id',
    'expense_payers.member_id',
    'expense_revisions.change_kind',
    'expense_revisions.changed_by',
    'expense_revisions.created_at',
    'expense_revisions.expense_id',
    'expense_revisions.id',
    'expense_revisions.result',
    'expense_revisions.spec',
    'expense_revisions.version',
    'expense_shares.amount_minor',
    'expense_shares.expense_id',
    'expense_shares.member_id',
    'expenses.amount_minor',
    'expenses.category',
    'expenses.created_at',
    'expenses.created_by',
    'expenses.currency',
    'expenses.group_id',
    'expenses.id',
    'expenses.occurred_on',
    'expenses.split_mode',
    'expenses.state',
    'expenses.title',
    'expenses.updated_at',
    'expenses.version',
    'groups.closed_at',
    'groups.created_at',
    'groups.currency',
    'groups.id',
    'groups.ledger_version',
    'groups.orphaned_at',
    'groups.owner_identity_id',
    'groups.public_id',
    'groups.title',
    'idempotency_keys.created_at',
    'idempotency_keys.identity_id',
    'idempotency_keys.key',
    'idempotency_keys.request_hash',
    'idempotency_keys.response',
    'idempotency_keys.scope',
    'idempotency_keys.status_code',
    'identities.created_at',
    'identities.disabled_at',
    'identities.id',
    'identities.kind',
    'identities.registered_at',
    'identities.webauthn_user_handle',
    'invitations.created_at',
    'invitations.created_by',
    'invitations.expires_at',
    'invitations.group_id',
    'invitations.id',
    'invitations.max_uses',
    'invitations.revoked_at',
    'invitations.token_hash',
    'invitations.uses',
    'maintenance_runs.job',
    'maintenance_runs.last_failure_at',
    'maintenance_runs.last_success_at',
    'memberships.created_at',
    'memberships.display_name',
    'memberships.group_id',
    'memberships.id',
    'memberships.identity_id',
    'memberships.position',
    'memberships.role',
    'memberships.status',
    'ocr_corrections.after',
    'ocr_corrections.bbox',
    'ocr_corrections.before',
    'ocr_corrections.corrected_by',
    'ocr_corrections.created_at',
    'ocr_corrections.error_class',
    'ocr_corrections.field_path',
    'ocr_corrections.id',
    'ocr_corrections.label_status',
    'ocr_corrections.receipt_id',
    'ocr_corrections.run_id',
    'ocr_quota_ledger.created_at',
    'ocr_quota_ledger.id',
    'ocr_quota_ledger.identity_id',
    'ocr_quota_ledger.kind',
    'ocr_quota_ledger.period',
    'ocr_quota_ledger.reason',
    'ocr_quota_ledger.receipt_id',
    'ocr_quota_ledger.units',
    'ocr_runs.adapter',
    'ocr_runs.attempt',
    'ocr_runs.created_at',
    'ocr_runs.draft',
    'ocr_runs.elapsed_ms',
    'ocr_runs.error_code',
    'ocr_runs.id',
    'ocr_runs.job_id',
    'ocr_runs.model_name',
    'ocr_runs.model_version',
    'ocr_runs.params',
    'ocr_runs.parse_ms',
    'ocr_runs.parser_version',
    'ocr_runs.preprocess_ms',
    'ocr_runs.preprocess_version',
    'ocr_runs.quality',
    'ocr_runs.receipt_id',
    'ocr_runs.recognize_ms',
    'ocr_runs.started_at',
    'ocr_runs.tokens',
    'ocr_runs.worker_id',
    'ocr_worker_heartbeats.last_seen_at',
    'ocr_worker_heartbeats.model_name',
    'ocr_worker_heartbeats.model_version',
    'ocr_worker_heartbeats.started_at',
    'ocr_worker_heartbeats.worker_id',
    'passkey_credentials.aaguid',
    'passkey_credentials.backed_up',
    'passkey_credentials.created_at',
    'passkey_credentials.credential_id',
    'passkey_credentials.device_type',
    'passkey_credentials.id',
    'passkey_credentials.identity_id',
    'passkey_credentials.last_used_at',
    'passkey_credentials.nickname',
    'passkey_credentials.public_key',
    'passkey_credentials.revoked_at',
    'passkey_credentials.sign_count',
    'passkey_credentials.transports',
    'payment_destination_versions.ciphertext',
    'payment_destination_versions.created_at',
    'payment_destination_versions.destination_id',
    'payment_destination_versions.id',
    'payment_destination_versions.key_version',
    'payment_destination_versions.masked_label',
    'payment_destination_versions.nonce',
    'payment_destination_versions.version',
    'payment_destination_versions.wrapped_dek',
    'payment_destinations.created_at',
    'payment_destinations.current_version',
    'payment_destinations.erased_at',
    'payment_destinations.id',
    'payment_destinations.kind',
    'payment_destinations.owner_identity_id',
    'payment_destinations.share_with_payers',
    'rate_limit_events.bucket',
    'rate_limit_events.created_at',
    'rate_limit_events.id',
    'rate_limit_events.key_hash',
    'receipt_jobs.attempts',
    'receipt_jobs.available_at',
    'receipt_jobs.created_at',
    'receipt_jobs.finished_at',
    'receipt_jobs.id',
    'receipt_jobs.last_error_code',
    'receipt_jobs.lease_expires_at',
    'receipt_jobs.lease_owner',
    'receipt_jobs.max_attempts',
    'receipt_jobs.receipt_id',
    'receipt_jobs.state',
    'receipts.byte_size',
    'receipts.content_type',
    'receipts.created_at',
    'receipts.expense_id',
    'receipts.failure_code',
    'receipts.group_id',
    'receipts.height',
    'receipts.id',
    'receipts.image_deleted_at',
    'receipts.original_sha256',
    'receipts.review_elapsed_ms',
    'receipts.state',
    'receipts.storage_key',
    'receipts.uploaded_by',
    'receipts.width',
    'sessions.assurance_level',
    'sessions.created_at',
    'sessions.expires_at',
    'sessions.id',
    'sessions.identity_id',
    'sessions.revoked_at',
    'sessions.token_hash',
    'settlement_batches.assumptions',
    'settlement_batches.balances',
    'settlement_batches.created_at',
    'settlement_batches.created_by',
    'settlement_batches.elapsed_ms',
    'settlement_batches.fallback_reason',
    'settlement_batches.group_id',
    'settlement_batches.id',
    'settlement_batches.is_exact_minimum',
    'settlement_batches.ledger_version',
    'settlement_batches.method',
    'settlement_batches.minimum_transfer_count',
    'settlement_batches.naive_transfer_count',
    'settlement_batches.state',
    'settlement_batches.version',
    'settlement_transfers.amount_minor',
    'settlement_transfers.batch_id',
    'settlement_transfers.created_at',
    'settlement_transfers.currency',
    'settlement_transfers.from_member_id',
    'settlement_transfers.group_id',
    'settlement_transfers.id',
    'settlement_transfers.status',
    'settlement_transfers.to_member_id',
    'settlement_transfers.updated_at',
    'settlement_transfers.version',
    'transfer_destination_pins.created_at',
    'transfer_destination_pins.destination_version_id',
    'transfer_destination_pins.reference_code',
    'transfer_destination_pins.transfer_id',
    'transfer_events.actor_identity_id',
    'transfer_events.created_at',
    'transfer_events.from_status',
    'transfer_events.id',
    'transfer_events.kind',
    'transfer_events.to_status',
    'transfer_events.transfer_id',
    'webauthn_challenges.challenge',
    'webauthn_challenges.created_at',
    'webauthn_challenges.expires_at',
    'webauthn_challenges.flow_hash',
    'webauthn_challenges.id',
    'webauthn_challenges.identity_id',
    'webauthn_challenges.purpose',
    'webauthn_challenges.rp_id',
    'webauthn_challenges.session_id',
    'webauthn_challenges.used_at'];
  names text[];
  seqs text[];
  columns_seen text[];
BEGIN
  SELECT array_agg(c.relname::text ORDER BY c.relname::text) INTO names
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r','p');
  IF names IS NOT NULL AND (cardinality(names) <> cardinality(allowed) OR NOT names @> allowed) THEN
    RAISE EXCEPTION 'unexpected table set';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname='public' AND (c.relkind IN ('v','m','f','c') OR
               (c.relkind='S' AND c.relname NOT IN ('rate_limit_events_id_seq', 'deletion_tombstones_id_seq')))) OR
     EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public') OR
     EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
             WHERE n.nspname='public' AND t.typtype IN ('d','e','r','m')) OR
     EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal) OR
     EXISTS (SELECT 1 FROM pg_event_trigger) OR
     EXISTS (SELECT 1 FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public') OR
     EXISTS (SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public','information_schema')
             AND left(nspname,3) <> 'pg_') THEN
    RAISE EXCEPTION 'unexpected schema object';
  END IF;
  SELECT array_agg(c.relname::text ORDER BY c.relname::text) INTO seqs
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relkind='S';
  IF names IS NULL THEN
    IF seqs IS NOT NULL THEN RAISE EXCEPTION 'unexpected sequence set'; END IF;
  ELSE
    IF seqs IS DISTINCT FROM ARRAY['deletion_tombstones_id_seq','rate_limit_events_id_seq'] THEN
      RAISE EXCEPTION 'unexpected sequence set';
    END IF;
    SELECT array_agg((c.relname || '.' || a.attname)::text ORDER BY (c.relname || '.' || a.attname)::text)
      INTO columns_seen FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
      JOIN pg_attribute a ON a.attrelid=c.oid
      WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped;
    IF columns_seen IS DISTINCT FROM column_contract THEN RAISE EXCEPTION 'unexpected column set'; END IF;
    IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public' AND c.relkind IN ('r','p')
                 AND (c.relrowsecurity OR c.relforcerowsecurity)) THEN
      RAISE EXCEPTION 'unexpected row security';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
               JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl
               WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0
                 AND NOT a.attisdropped AND acl.grantee <> c.relowner) THEN
      RAISE EXCEPTION 'unexpected column ACL';
    END IF;
  END IF;
  IF names IS NOT NULL THEN
    IF (SELECT array_agg(version_num::text) FROM public.alembic_version)
       IS DISTINCT FROM ARRAY['4e1b7a9c2d55'] THEN
      RAISE EXCEPTION 'unexpected migration revision';
    END IF;
  END IF;
END $$;
DO $$
DECLARE
  role_name text;
  obj record;
  privilege text;
  expected boolean;
  expected_count integer;
BEGIN
  IF (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public') <> 'warilink_migrator' THEN
    RAISE EXCEPTION 'invalid schema owner';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname IN ('warilink_app','warilink_backup','warilink_migrator')
             AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
                  OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid))) THEN
    RAISE EXCEPTION 'invalid product role';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_database d, LATERAL aclexplode(COALESCE(d.datacl, acldefault('d',d.datdba))) a
             WHERE d.datname=current_database() AND a.grantee=0) OR
     EXISTS (SELECT 1 FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n',n.nspowner))) a
             WHERE n.nspname='public' AND a.grantee=0) OR
     EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
             LATERAL aclexplode(COALESCE(c.relacl, acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char"
                                                                  ELSE 'r'::"char" END,c.relowner))) a
             WHERE n.nspname='public' AND c.relkind IN ('r','p','S') AND a.grantee=0) OR
     EXISTS (SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl
             WHERE n.nspname='public' AND a.attnum>0 AND NOT a.attisdropped AND acl.grantee<>c.relowner) THEN
    RAISE EXCEPTION 'invalid public or column ACL';
  END IF;
  FOREACH role_name IN ARRAY ARRAY['warilink_app','warilink_backup'] LOOP
    IF NOT has_database_privilege(role_name,current_database(),'CONNECT') OR
       has_database_privilege(role_name,current_database(),'CREATE,TEMPORARY') OR
       has_database_privilege(role_name,current_database(),'CONNECT WITH GRANT OPTION') OR
       NOT has_schema_privilege(role_name,'public','USAGE') OR
       has_schema_privilege(role_name,'public','CREATE,USAGE WITH GRANT OPTION') THEN
      RAISE EXCEPTION 'invalid database or schema privileges';
    END IF;
    FOR obj IN SELECT c.oid,c.relname,c.relkind,pg_get_userbyid(c.relowner) AS owner
               FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public' AND c.relkind IN ('r','p','S') LOOP
      IF obj.owner <> 'warilink_migrator' THEN RAISE EXCEPTION 'invalid object owner'; END IF;
      IF obj.relkind='S' THEN
        FOREACH privilege IN ARRAY ARRAY['USAGE','SELECT','UPDATE'] LOOP
          expected := privilege='SELECT' OR (role_name='warilink_app' AND privilege='USAGE');
          IF has_sequence_privilege(role_name,obj.oid,privilege) <> expected OR
             has_sequence_privilege(role_name,obj.oid,privilege || ' WITH GRANT OPTION') THEN
            RAISE EXCEPTION 'invalid sequence privilege';
          END IF;
        END LOOP;
      ELSE
        FOREACH privilege IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN'] LOOP
          expected := privilege='SELECT' OR (role_name='warilink_app' AND obj.relname<>'alembic_version'
                                            AND privilege IN ('INSERT','UPDATE','DELETE'));
          IF has_table_privilege(role_name,obj.oid,privilege) <> expected OR
             has_table_privilege(role_name,obj.oid,privilege || ' WITH GRANT OPTION') THEN
            RAISE EXCEPTION 'invalid table privilege';
          END IF;
        END LOOP;
      END IF;
    END LOOP;
  END LOOP;
  -- Global function ACL replaces the built-in default; schema ACL is additive.
  IF EXISTS (SELECT 1 FROM pg_roles r LEFT JOIN pg_default_acl d ON d.defaclrole=r.oid
             AND d.defaclnamespace=0 AND d.defaclobjtype='f'
             CROSS JOIN LATERAL aclexplode(COALESCE(d.defaclacl,acldefault('f',r.oid))) a
             WHERE r.rolname='warilink_migrator' AND a.grantee<>r.oid) OR
     EXISTS (SELECT 1 FROM pg_roles r JOIN pg_default_acl d ON d.defaclrole=r.oid
             AND d.defaclnamespace='public'::regnamespace AND d.defaclobjtype='f'
             CROSS JOIN LATERAL aclexplode(d.defaclacl) a
             WHERE r.rolname='warilink_migrator' AND a.grantee<>r.oid) THEN
    RAISE EXCEPTION 'invalid function default ACL';
  END IF;
  -- Check every effective table/sequence default grant, including grant options.
  IF EXISTS (SELECT 1 FROM pg_roles r JOIN pg_default_acl d ON d.defaclrole=r.oid
             CROSS JOIN LATERAL aclexplode(d.defaclacl) a
             LEFT JOIN pg_roles g ON g.oid=a.grantee
             WHERE r.rolname='warilink_migrator' AND d.defaclobjtype IN ('r','S')
               AND (d.defaclnamespace=0 OR d.defaclnamespace='public'::regnamespace)
               AND a.grantee<>r.oid AND (a.is_grantable OR NOT (
                 (d.defaclobjtype='r' AND g.rolname='warilink_app' AND a.privilege_type IN ('SELECT','INSERT','UPDATE','DELETE')) OR
                 (d.defaclobjtype='r' AND g.rolname='warilink_backup' AND a.privilege_type='SELECT') OR
                 (d.defaclobjtype='S' AND g.rolname='warilink_app' AND a.privilege_type IN ('USAGE','SELECT')) OR
                 (d.defaclobjtype='S' AND g.rolname='warilink_backup' AND a.privilege_type='SELECT')) IS TRUE)) THEN
    RAISE EXCEPTION 'invalid table or sequence default ACL';
  END IF;
  SELECT count(*) INTO expected_count FROM pg_roles r JOIN pg_default_acl d ON d.defaclrole=r.oid
    CROSS JOIN LATERAL aclexplode(d.defaclacl) a JOIN pg_roles g ON g.oid=a.grantee
    WHERE r.rolname='warilink_migrator' AND d.defaclnamespace='public'::regnamespace AND NOT a.is_grantable AND (
      (d.defaclobjtype='r' AND g.rolname='warilink_app' AND a.privilege_type IN ('SELECT','INSERT','UPDATE','DELETE')) OR
      (d.defaclobjtype='r' AND g.rolname='warilink_backup' AND a.privilege_type='SELECT') OR
      (d.defaclobjtype='S' AND g.rolname='warilink_app' AND a.privilege_type IN ('USAGE','SELECT')) OR
      (d.defaclobjtype='S' AND g.rolname='warilink_backup' AND a.privilege_type='SELECT'));
  IF expected_count <> 8 THEN RAISE EXCEPTION 'missing default ACL'; END IF;
END $$;
-- Final direct ACLs: only object owner and the explicitly listed product grants.
DO $$ BEGIN
  IF EXISTS (
    WITH direct_acl AS (
      SELECT 'database' AS kind, ''::text AS name, d.datdba AS owner, a.grantee, a.privilege_type, a.is_grantable
        FROM pg_database d CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
        WHERE d.datname=current_database()
      UNION ALL
      SELECT 'schema',n.nspname::text,n.nspowner,a.grantee,a.privilege_type,a.is_grantable
        FROM pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
        WHERE n.nspname='public'
      UNION ALL
      SELECT CASE WHEN c.relkind='S' THEN 'sequence' ELSE 'table' END,c.relname::text,c.relowner,
             a.grantee,a.privilege_type,a.is_grantable
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,
          acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char" ELSE 'r'::"char" END,c.relowner))) a
        WHERE n.nspname='public' AND c.relkind IN ('r','p','S')
      UNION ALL
      SELECT 'column',c.relname::text,c.relowner,a.grantee,a.privilege_type,a.is_grantable
        FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL aclexplode(col.attacl) a
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND col.attnum>0 AND NOT col.attisdropped
    )
    SELECT 1 FROM direct_acl x WHERE x.grantee<>x.owner AND (x.is_grantable OR x.grantee=0 OR NOT COALESCE(
      (x.kind='database' AND x.grantee IN (SELECT oid FROM pg_roles WHERE rolname IN
        ('warilink_migrator','warilink_app','warilink_backup')) AND x.privilege_type='CONNECT') OR
      (x.kind='schema' AND x.grantee IN (SELECT oid FROM pg_roles WHERE rolname IN
        ('warilink_app','warilink_backup')) AND x.privilege_type='USAGE') OR
      (x.kind='table' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_app') AND
        (x.privilege_type='SELECT' OR (x.name<>'alembic_version' AND x.privilege_type IN ('INSERT','UPDATE','DELETE')))) OR
      (x.kind='table' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_backup') AND x.privilege_type='SELECT') OR
      (x.kind='sequence' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_app') AND
        x.privilege_type IN ('USAGE','SELECT')) OR
      (x.kind='sequence' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_backup') AND x.privilege_type='SELECT'),false))
  ) THEN RAISE EXCEPTION 'invalid direct ACL'; END IF;
END $$;
COMMIT;
