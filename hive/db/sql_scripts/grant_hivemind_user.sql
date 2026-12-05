-- Grants only what the ACLs lack: a GRANT rewrites its catalog row even when the privilege is already
-- there, and a session outside hivemind updating the same row at that moment fails one of the two with
-- "tuple concurrently updated". On a restart everything is in place and no row is written.
-- The transaction-scoped lock serializes the hivemind sessions running this block.
DO $$
DECLARE
  __grantee CONSTANT OID := 'hivemind_user'::regrole;
  __owner CONSTANT OID := (SELECT oid FROM pg_roles WHERE rolname = current_user);
  __schema TEXT;
  __relation REGCLASS;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('hivemind_grant_hivemind_user'));

  FOREACH __schema IN ARRAY ARRAY['hivemind_app', 'hivemind_endpoints', 'hivemind_postgrest_utilities'] LOOP
    IF NOT EXISTS (
      SELECT NULL FROM pg_namespace n, aclexplode(n.nspacl) a
      WHERE n.nspname = __schema AND a.grantee = __grantee AND a.privilege_type = 'USAGE'
    ) THEN
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO hivemind_user', __schema);
    END IF;

    -- the relation kinds GRANT ... ON ALL TABLES IN SCHEMA covers
    FOR __relation IN
      SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = __schema AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
        AND NOT EXISTS (
          SELECT NULL FROM aclexplode(c.relacl) a WHERE a.grantee = __grantee AND a.privilege_type = 'SELECT'
        )
      ORDER BY c.oid
    LOOP
      EXECUTE format('GRANT SELECT ON %s TO hivemind_user', __relation);
    END LOOP;

    IF NOT EXISTS (
      SELECT NULL FROM pg_default_acl d JOIN pg_namespace n ON n.oid = d.defaclnamespace, aclexplode(d.defaclacl) a
      WHERE n.nspname = __schema AND d.defaclrole = __owner AND d.defaclobjtype = 'r'
        AND a.grantee = __grantee AND a.privilege_type = 'SELECT'
    ) THEN
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO hivemind_user', __schema);
    END IF;
  END LOOP;
END
$$;
