# Phase 2A managed DB tests

`PHASE2A_PYTHON=/path/to/locked/python infra/cloudrun/local-db/run.sh -q` creates an isolated
PostgreSQL 18 container, random synthetic passwords and synthetic TLS certificates, applies the
managed role SQL, runs the migration and executes `test_managed_integration.py`. Docker and OpenSSL
are required. The host port is allocated on loopback; the container is removed only after checking its
ID and run label. The script removes its own temporary certificate files during cleanup.
Use `PHASE2A_IMAGE=<built-image>` to run the migration twice inside the image and check rejection of
invalid configuration. Use `PHASE2A_EXISTING_SCHEMA=1` in a separate invocation to exercise role setup
against a database already at the current migration head. Both modes use synthetic data only.
These local checks do not validate Neon or authorize production release.
The script also creates isolated bootstrap failure cases and compares catalog hashes before and after
the rejected transaction. Function-default ACL and schema drift cases are exercised in PostgreSQL
transactions; the committed migration-drift case is restored in a `finally` block.
TCP connections require SCRAM authentication, including loopback connections from image containers.
Image mode also starts the API with the Cloud Run runtime command, checks health and a guest request,
and tests SIGTERM, bad authentication and an injected third-party ACL.
