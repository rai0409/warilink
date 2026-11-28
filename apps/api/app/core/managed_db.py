"""Managed PostgreSQL connections and read-only readiness checks."""

import os
import re
import ssl
import unicodedata
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.pool import NullPool


class ManagedDBError(ValueError):
    """A sanitized configuration or database validation error."""


def validate_managed_url(value: str) -> URL:
    """Reject alternate libpq routing and TLS parameters before opening a connection."""
    try:
        if any(k.upper().startswith("PG") for k in os.environ):
            raise ValueError
        if re.search(r"%(?![0-9a-fA-F]{2})", value) or any(ord(c) < 33 for c in value):
            raise ValueError
        parts = urlsplit(value)
        if parts.scheme != "postgresql+psycopg" or parts.fragment or not parts.hostname or not parts.port:
            raise ValueError
        if not parts.username or parts.password is None or not parts.password or not parts.path[1:]:
            raise ValueError
        if "," in parts.netloc or "/" in parts.path[1:] or "@" in parts.netloc.rsplit("@", 1)[0]:
            raise ValueError
        host = parts.hostname
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
            raise ValueError
        if re.search(r"(?:^|[.-])pooler(?:[.-]|$)", host, re.I):
            raise ValueError
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, errors="strict")
        if len(query) != 2 or len(dict(query)) != 2:
            raise ValueError
        options = dict(query)
        if set(options) != {"sslmode", "sslrootcert"} or options["sslmode"] != "verify-full":
            raise ValueError
        ca = Path(options["sslrootcert"])
        if not ca.is_absolute() or not ca.is_file():
            raise ValueError
        ssl.create_default_context(cafile=str(ca))
        url = make_url(value)
        decoded_user = unquote(parts.username, errors="strict")
        decoded_password = unquote(parts.password, errors="strict")
        decoded_database = unquote(parts.path[1:], errors="strict")
        if (url.username != decoded_user or url.password != decoded_password or url.database != decoded_database
                or url.host != host or url.port != parts.port):
            raise ValueError
        if any(unicodedata.category(c) == "Cc" for field in
               (decoded_user, decoded_password, decoded_database, *options.values()) for c in field):
            raise ValueError
        return url
    except Exception:
        raise ManagedDBError("invalid managed database configuration") from None


def managed_engine(value: str, *, migration: bool = False) -> Engine:
    url = validate_managed_url(value)
    if url.username != ("warilink_migrator" if migration else "warilink_app"):
        raise ManagedDBError("invalid managed database configuration")
    options = {"connect_args": {"connect_timeout": 5, "gssencmode": "disable",
                                "options": "-csearch_path=public,pg_catalog"}, "hide_parameters": True}
    if migration:
        return create_engine(url, poolclass=NullPool, **options)
    return create_engine(url, pool_size=4, max_overflow=0, pool_timeout=5, pool_recycle=300,
                         pool_pre_ping=True, **options)


def migration_heads() -> list[str]:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    return ScriptDirectory.from_config(cfg).get_heads()


def check_app_database(conn: Connection) -> None:
    """Inspect effective privileges and schema without changing the database."""
    import app.models.tables  # noqa: F401, PLC0415
    from app.core.db import Base  # noqa: PLC0415

    def require(condition: object) -> None:
        if not condition:
            raise ManagedDBError("managed database readiness check failed")

    role = conn.execute(text("""
        SELECT current_user, current_database(), r.rolsuper, r.rolcreatedb, r.rolcreaterole,
               r.rolreplication, r.rolbypassrls,
               (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()), session_user
        FROM pg_roles r WHERE r.rolname = current_user
    """)).one()
    require(role[0] == role[8] == "warilink_app" and role[1] == conn.engine.url.database
            and not any(role[2:7]) and role[7] is True)
    require(not conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = "
                                  "(SELECT oid FROM pg_roles WHERE rolname = current_user))")).scalar_one())
    require(conn.execute(text("SELECT has_database_privilege(current_user, current_database(), 'CONNECT')"))
            .scalar_one())
    require(not conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema')
                       AND left(nspname,3) <> 'pg_')
            OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                       WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                       WHERE n.nspname='public' AND t.typtype IN ('d','e','r','m'))
            OR EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal)
            OR EXISTS (SELECT 1 FROM pg_event_trigger)
            OR EXISTS (SELECT 1 FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname='public' AND (c.relkind IN ('v','m','f','c') OR
                         (c.relkind='S' AND c.relname NOT IN
                          ('rate_limit_events_id_seq', 'deletion_tombstones_id_seq'))))
    """)).scalar_one())
    require(conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'"))
            .scalar_one() == "warilink_migrator")
    for privilege in ("CREATE", "TEMPORARY"):
        require(not conn.execute(text("SELECT has_database_privilege(current_user, current_database(), :p)"),
                                 {"p": privilege}).scalar_one())
    for privilege, expected in (("USAGE", True), ("CREATE", False)):
        require(conn.execute(text("SELECT has_schema_privilege(current_user, 'public', :p)"),
                             {"p": privilege}).scalar_one() == expected)
    rows = conn.execute(text("""
        SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner),
          has_table_privilege(current_user, c.oid, 'SELECT'),
          has_table_privilege(current_user, c.oid, 'INSERT'),
          has_table_privilege(current_user, c.oid, 'UPDATE'),
          has_table_privilege(current_user, c.oid, 'DELETE'),
          has_table_privilege(current_user, c.oid, 'TRUNCATE'),
          has_table_privilege(current_user, c.oid, 'REFERENCES'),
          has_table_privilege(current_user, c.oid, 'TRIGGER')
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r','p')
    """)).all()
    by_name = {r[0]: r for r in rows}
    require(set(by_name) == set(Base.metadata.tables) | {"alembic_version"})
    for name, row in by_name.items():
        require(row[2] == "warilink_migrator" and row[3] and not any(row[7:10]))
        require(not any(row[4:7]) if name == "alembic_version" else all(row[4:7]))
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
            require(not conn.execute(text("SELECT has_table_privilege(current_user, :table, :privilege)"),
                                     {"table": 'public."' + name + '"',
                                      "privilege": privilege + " WITH GRANT OPTION"}).scalar_one())
        require(not conn.execute(text("SELECT has_table_privilege(current_user, :table, 'MAINTAIN')"),
                                 {"table": 'public."' + name + '"'}).scalar_one())
        for privilege in ("INSERT", "UPDATE", "REFERENCES"):
            if name == "alembic_version" or privilege == "REFERENCES":
                require(not conn.execute(text("""
                    SELECT EXISTS (SELECT 1 FROM pg_attribute a
                    WHERE a.attrelid=to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped
                    AND has_column_privilege(current_user, a.attrelid, a.attnum, :privilege))
                """), {"table": 'public."' + name + '"', "privilege": privilege}).scalar_one())
        for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
            require(not conn.execute(text("""
                SELECT EXISTS (SELECT 1 FROM pg_attribute a
                WHERE a.attrelid=to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped
                AND has_column_privilege(current_user, a.attrelid, a.attnum, :privilege))
            """), {"table": 'public."' + name + '"',
                    "privilege": privilege + " WITH GRANT OPTION"}).scalar_one())
    sequences = conn.execute(text("""
        SELECT pg_get_userbyid(c.relowner), has_sequence_privilege(current_user, c.oid, 'USAGE'),
          has_sequence_privilege(current_user, c.oid, 'SELECT'),
          has_sequence_privilege(current_user, c.oid, 'UPDATE')
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind='S'
    """)).all()
    require(all(r[0] == "warilink_migrator" and r[1] and r[2] and not r[3] for r in sequences))
    require(not conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname='public' AND c.relkind='S' AND
          (has_sequence_privilege(current_user,c.oid,'USAGE WITH GRANT OPTION') OR
           has_sequence_privilege(current_user,c.oid,'SELECT WITH GRANT OPTION') OR
           has_sequence_privilege(current_user,c.oid,'UPDATE WITH GRANT OPTION')))
    """)).scalar_one())
    check_product_grants(conn)
    heads = migration_heads()
    revisions = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
    require(len(heads) == 1 and revisions == heads)


def check_product_grants(conn: Connection) -> None:
    """Check app and backup grants without assuming the connection is either role."""
    import app.models.tables  # noqa: F401, PLC0415
    from app.core.db import Base  # noqa: PLC0415

    def require(ok: object) -> None:
        if not ok:
            raise ManagedDBError("managed database privilege check failed")

    require(conn.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'"))
            .scalar_one() == "warilink_migrator")
    objects = conn.execute(text("""
        SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner)
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f','S','c')
    """)).all()
    require({r[0] for r in objects if r[1] in ('r', 'p')} == set(Base.metadata.tables) | {'alembic_version'})
    require({r[0] for r in objects if r[1] == 'S'} ==
            {'rate_limit_events_id_seq', 'deletion_tombstones_id_seq'})
    expected_columns = {name: {column.name for column in table.columns} for name, table in Base.metadata.tables.items()}
    expected_columns['alembic_version'] = {'version_num'}
    actual_columns: dict[str, set[str]] = {}
    for table_name, column_name in conn.execute(text("""
        SELECT c.relname, a.attname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
    """)):
        actual_columns.setdefault(table_name, set()).add(column_name)
    require(actual_columns == expected_columns)
    require(not conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname='public' AND c.relkind IN ('r','p')
                         AND (c.relrowsecurity OR c.relforcerowsecurity))
    """)).scalar_one())
    require(all(r[2] == 'warilink_migrator' and
                (r[1] in ('r', 'p') or (r[1] == 'S' and r[0] in
                 ('rate_limit_events_id_seq', 'deletion_tombstones_id_seq'))) for r in objects))
    require(not conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public','information_schema')
                       AND left(nspname,3) <> 'pg_') OR
               EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                       WHERE n.nspname='public') OR
               EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                       WHERE n.nspname='public' AND t.typtype IN ('d','e','r','m')) OR
               EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal) OR
               EXISTS (SELECT 1 FROM pg_event_trigger) OR
               EXISTS (SELECT 1 FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public')
    """)).scalar_one())
    require(not conn.execute(text("""
        SELECT EXISTS (
          SELECT 1 FROM pg_database d, LATERAL aclexplode(COALESCE(d.datacl, acldefault('d',d.datdba))) a
          WHERE d.datname=current_database() AND a.grantee=0
        ) OR EXISTS (
          SELECT 1 FROM pg_namespace n, LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n',n.nspowner))) a
          WHERE n.nspname='public' AND a.grantee=0
        ) OR EXISTS (
          SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
            LATERAL aclexplode(COALESCE(c.relacl, acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char"
                                                                  ELSE 'r'::"char" END,c.relowner))) a
          WHERE n.nspname='public' AND c.relkind IN ('r','p','S') AND a.grantee=0
        ) OR EXISTS (
          SELECT 1 FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid
          JOIN pg_namespace n ON n.oid=c.relnamespace,
            LATERAL aclexplode(col.attacl) a
          WHERE n.nspname='public' AND col.attnum>0 AND NOT col.attisdropped AND a.grantee=0
        )
    """)).scalar_one())
    # Inspect direct ACL entries independently of effective role membership.
    # NULL ACLs have object-specific built-in defaults; NULL column ACLs add nothing.
    require(not conn.execute(text("""
        WITH direct_acl AS (
          SELECT 'database' AS kind, ''::text AS name, d.datdba AS owner,
                 a.grantee, a.privilege_type, a.is_grantable
            FROM pg_database d CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d',d.datdba))) a
            WHERE d.datname=current_database()
          UNION ALL
          SELECT 'schema', n.nspname::text, n.nspowner, a.grantee, a.privilege_type, a.is_grantable
            FROM pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n',n.nspowner))) a
            WHERE n.nspname='public'
          UNION ALL
          SELECT CASE WHEN c.relkind='S' THEN 'sequence' ELSE 'table' END, c.relname::text, c.relowner,
                 a.grantee, a.privilege_type, a.is_grantable
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,
              acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char" ELSE 'r'::"char" END,c.relowner))) a
            WHERE n.nspname='public' AND c.relkind IN ('r','p','S')
          UNION ALL
          SELECT 'column', c.relname::text, c.relowner, acl.grantee, acl.privilege_type, acl.is_grantable
            FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            CROSS JOIN LATERAL aclexplode(a.attacl) acl
            WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
        )
        SELECT EXISTS (SELECT 1 FROM direct_acl x WHERE x.grantee <> x.owner AND (
          x.is_grantable OR x.grantee=0 OR NOT COALESCE(
            (x.kind='database' AND x.grantee IN (SELECT oid FROM pg_roles WHERE rolname IN
                ('warilink_migrator','warilink_app','warilink_backup')) AND x.privilege_type='CONNECT') OR
            (x.kind='schema' AND x.grantee IN (SELECT oid FROM pg_roles WHERE rolname IN
                ('warilink_app','warilink_backup')) AND x.privilege_type='USAGE') OR
            (x.kind='table' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_app') AND
                (x.privilege_type='SELECT' OR (x.name<>'alembic_version' AND
                 x.privilege_type IN ('INSERT','UPDATE','DELETE')))) OR
            (x.kind='table' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_backup') AND
                x.privilege_type='SELECT') OR
            (x.kind='sequence' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_app') AND
                x.privilege_type IN ('USAGE','SELECT')) OR
            (x.kind='sequence' AND x.grantee=(SELECT oid FROM pg_roles WHERE rolname='warilink_backup') AND
                x.privilege_type='SELECT'), false)))
    """)).scalar_one())
    db_owner = conn.execute(text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()"))
    require(db_owner.scalar_one() not in ('warilink_app', 'warilink_backup'))
    for role in ("warilink_app", "warilink_backup"):
        info = conn.execute(text("""
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
              EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)
            FROM pg_roles r WHERE rolname=:role
        """), {"role": role}).one_or_none()
        require(info is not None and not any(info))
        for privilege, expected in (("CONNECT", True), ("CREATE", False), ("TEMPORARY", False)):
            require(conn.execute(text("SELECT has_database_privilege(:role, current_database(), :p)"),
                                 {"role": role, "p": privilege}).scalar_one() == expected)
            require(not conn.execute(text("SELECT has_database_privilege(:role, current_database(), :p)"),
                                     {"role": role, "p": privilege + " WITH GRANT OPTION"}).scalar_one())
        for privilege, expected in (("USAGE", True), ("CREATE", False)):
            require(conn.execute(text("SELECT has_schema_privilege(:role, 'public', :p)"),
                                 {"role": role, "p": privilege}).scalar_one() == expected)
            require(not conn.execute(text("SELECT has_schema_privilege(:role, 'public', :p)"),
                                     {"role": role, "p": privilege + " WITH GRANT OPTION"}).scalar_one())
        for table in sorted(set(Base.metadata.tables) | {"alembic_version"}):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"):
                expected = privilege == "SELECT" or (role == "warilink_app" and table != "alembic_version"
                                                     and privilege in ("INSERT", "UPDATE", "DELETE"))
                params = {"role": role, "table": 'public."' + table + '"', "p": privilege}
                require(conn.execute(text("SELECT has_table_privilege(:role,:table,:p)"), params).scalar_one()
                        == expected)
                params["p"] += " WITH GRANT OPTION"
                require(not conn.execute(text("SELECT has_table_privilege(:role,:table,:p)"), params).scalar_one())
            for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                for grant_option in (False, True):
                    if not grant_option and (privilege == "SELECT" or
                       (role == "warilink_app" and table != "alembic_version" and privilege in ("INSERT", "UPDATE"))):
                        continue
                    params = {"role": role, "table": 'public."' + table + '"',
                              "p": privilege + (" WITH GRANT OPTION" if grant_option else "")}
                    require(not conn.execute(text("""
                        SELECT EXISTS (SELECT 1 FROM pg_attribute a
                        WHERE a.attrelid=to_regclass(:table) AND a.attnum>0 AND NOT a.attisdropped
                          AND has_column_privilege(:role,a.attrelid,a.attnum,:p))
                    """), params).scalar_one())
        for row in conn.execute(text("""
            SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind='S'
        """)):
            for privilege in ("USAGE", "SELECT", "UPDATE"):
                expected = privilege == "SELECT" or (role == "warilink_app" and privilege == "USAGE")
                params = {"role": role, "oid": row[0], "p": privilege}
                require(conn.execute(text("SELECT has_sequence_privilege(:role,:oid,:p)"), params).scalar_one()
                        == expected)
                params["p"] += " WITH GRANT OPTION"
                require(not conn.execute(text("SELECT has_sequence_privilege(:role,:oid,:p)"), params).scalar_one())
    # Inspect the explicit global and public-schema default ACLs for the migrator.
    acl = conn.execute(text("""
        SELECT d.defaclobjtype, COALESCE(grantee.rolname, 'PUBLIC'), x.privilege_type, x.is_grantable
        FROM pg_default_acl d
        JOIN pg_roles owner ON owner.oid=d.defaclrole
        CROSS JOIN LATERAL aclexplode(d.defaclacl) x
        LEFT JOIN pg_roles grantee ON grantee.oid=x.grantee
        WHERE owner.rolname='warilink_migrator' AND d.defaclobjtype IN ('r','S')
          AND (d.defaclnamespace=0 OR d.defaclnamespace='public'::regnamespace)
    """)).all()
    allowed = {'r': {'warilink_app': {'SELECT', 'INSERT', 'UPDATE', 'DELETE'},
                     'warilink_backup': {'SELECT'}},
               'S': {'warilink_app': {'USAGE', 'SELECT'}, 'warilink_backup': {'SELECT'}}}
    for kind, grantee, privilege, grantable in acl:
        if grantee != 'warilink_migrator':
            require(not grantable and privilege in allowed[kind].get(grantee, set()))
    for kind, roles in allowed.items():
        for role, privileges in roles.items():
            require(all((kind, role, p, False) in acl for p in privileges))
    # Global defaults replace PostgreSQL's built-in ACL; schema defaults add to them.
    # A missing global row therefore means PUBLIC EXECUTE, not an empty ACL.
    function_acl = conn.execute(text("""
        SELECT x.grantee, x.privilege_type, x.is_grantable, owner.oid
        FROM pg_roles owner
        LEFT JOIN pg_default_acl global_acl ON global_acl.defaclrole=owner.oid
            AND global_acl.defaclnamespace=0 AND global_acl.defaclobjtype='f'
        CROSS JOIN LATERAL aclexplode(COALESCE(global_acl.defaclacl, acldefault('f',owner.oid))) x
        WHERE owner.rolname='warilink_migrator'
        UNION ALL
        SELECT x.grantee, x.privilege_type, x.is_grantable, owner.oid
        FROM pg_roles owner JOIN pg_default_acl schema_acl ON schema_acl.defaclrole=owner.oid
            AND schema_acl.defaclnamespace='public'::regnamespace AND schema_acl.defaclobjtype='f'
        CROSS JOIN LATERAL aclexplode(schema_acl.defaclacl) x
        WHERE owner.rolname='warilink_migrator'
    """)).all()
    require(bool(function_acl) and all(row[0] == row[3] for row in function_acl))
