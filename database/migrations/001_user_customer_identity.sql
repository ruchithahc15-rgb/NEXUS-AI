-- ============================================================================
-- NEXUS-AI Migration 001: User-to-Customer Identity Mapping & RLS Isolation
-- ============================================================================
-- Purpose:
--   1. Validate pre-existing tables, email integrity, role state, and RLS
--      policies (fail closed; NEVER silently drop or overwrite foreign objects).
--   2. Add consistent case- and whitespace-insensitive unique email index on
--      public.customers (without modifying any existing customer rows).
--   3. Add FK supporting indexes for fast RLS checks and scoped customer queries.
--   4. Create (or strictly verify) public.users and public.user_sessions.
--   5. Revoke auto-granted DEFAULT PRIVILEGES from nexus_mcp_reader on auth tables.
--   6. Create (or strictly verify) least-privilege role nexus_customer_reader
--      with NOLOGIN until Stage 4 out-of-band activation.
--   7. Enable Row-Level Security (RLS) on customer-owned tables with:
--        - Full read-only SELECT policy for nexus_mcp_reader (preserves ADMIN BI).
--        - Fail-closed single-customer SELECT policy for nexus_customer_reader.
--
-- Safety:
--   - Does NOT modify, delete, or truncate any existing business rows or columns.
--   - Does NOT create users, set passwords, or alter .env files.
--   - Does NOT silently remove existing RLS policies or coerce role LOGIN flags.
--   - Single transaction (file contains BEGIN ... COMMIT):
--       psql -v ON_ERROR_STOP=1 -f database/migrations/001_user_customer_identity.sql
--   - Take a backup before applying:
--       pg_dump -h localhost -U postgres -d nexus_ai -Fc -f nexus_ai_pre_identity.dump
--
-- Target: PostgreSQL 18.x (database: nexus_ai, schema: public)
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- 0. Pre-flight Guards (Fail Closed on Any Unexpected Database State)
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    v_dup_count          integer;
    v_null_count         integer;
    v_ws_email_count     integer;
    v_relkind            "char";
    v_col_count          integer;
    v_bad_col            text;
    v_pol                record;
    v_expected_role      text;
    v_role               record;
    v_owned_count        integer;
    v_membership_count   integer;
BEGIN
    -- 0a. Existing admin MCP reader role must exist.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_mcp_reader') THEN
        RAISE EXCEPTION 'Pre-flight failed: role nexus_mcp_reader does not exist.';
    END IF;

    -- 0b. Required existing business tables must exist as base tables.
    FOREACH v_bad_col IN ARRAY ARRAY[
        'customers', 'orders', 'order_items', 'payments',
        'products', 'sales', 'support_tickets'
    ] LOOP
        SELECT c.relkind INTO v_relkind
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = v_bad_col;

        IF v_relkind IS DISTINCT FROM 'r' THEN
            RAISE EXCEPTION 'Pre-flight failed: required base table public.% is missing (relkind=%).',
                v_bad_col, COALESCE(v_relkind::text, 'NULL');
        END IF;
    END LOOP;

    -- 0c. Consistent customer email normalization & uniqueness checks (read-only).
    --     Uses btrim(email, E' \t\r\n') + LOWER() to catch ASCII whitespace and case.
    SELECT COUNT(*) INTO v_null_count
    FROM public.customers
    WHERE email IS NULL OR btrim(email, E' \t\r\n') = '';

    IF v_null_count > 0 THEN
        RAISE EXCEPTION 'Pre-flight failed: found % NULL/blank customer email(s).', v_null_count;
    END IF;

    SELECT COUNT(*) INTO v_dup_count
    FROM (
        SELECT LOWER(btrim(email, E' \t\r\n'))
        FROM public.customers
        GROUP BY LOWER(btrim(email, E' \t\r\n'))
        HAVING COUNT(*) > 1
    ) d;

    IF v_dup_count > 0 THEN
        RAISE EXCEPTION
            'Pre-flight failed: found % duplicate customer email group(s) after LOWER(btrim(email)). Resolve manually without auto-modifying records.',
            v_dup_count;
    END IF;

    -- Warn (do NOT auto-modify) if any existing customer emails contain whitespace.
    SELECT COUNT(*) INTO v_ws_email_count
    FROM public.customers
    WHERE email ~ '[[:space:]]';

    IF v_ws_email_count > 0 THEN
        RAISE NOTICE
            'Pre-flight notice: % existing customer email(s) contain whitespace. Existing rows were NOT modified; ux_customers_email_normalized enforces uniqueness on LOWER(btrim(email, E'' \t\r\n'')).',
            v_ws_email_count;
    END IF;

    -- 0d. Inspect ALL existing RLS policies on the 5 protected tables.
    --     Abort on any unexpected policy, PUBLIC policy, or tampered policy so
    --     no pre-existing policy is ever silently removed or weakened.
    FOR v_pol IN
        SELECT
            c.relname AS tablename,
            p.polname AS policyname,
            p.polcmd,
            p.polpermissive,
            p.polroles,
            ARRAY(
                SELECT CASE WHEN r_oid = 0 THEN 'public'::text ELSE pg_get_userbyid(r_oid)::text END
                FROM unnest(p.polroles) AS r_oid
                ORDER BY 1
            ) AS role_names
        FROM pg_policy p
        JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname IN ('customers', 'orders', 'order_items', 'payments', 'support_tickets')
        ORDER BY c.relname, p.polname
    LOOP
        -- Explicitly reject any policy applying to PUBLIC (polroles contains OID 0).
        IF 0::oid = ANY(v_pol.polroles) THEN
            RAISE EXCEPTION
                'Pre-flight failed: RLS policy %.% applies to PUBLIC (cmd=%, permissive=%). Review manually; migration will not remove it.',
                v_pol.tablename, v_pol.policyname, v_pol.polcmd, v_pol.polpermissive;
        END IF;

        -- Only the exact 10 migration-managed policy names are permitted.
        IF v_pol.policyname = v_pol.tablename || '_admin_read' THEN
            v_expected_role := 'nexus_mcp_reader';
        ELSIF v_pol.policyname = v_pol.tablename || '_customer_read' THEN
            v_expected_role := 'nexus_customer_reader';
        ELSE
            RAISE EXCEPTION
                'Pre-flight failed: unexpected existing RLS policy %.% (cmd=%, permissive=%, roles=%). Review manually; migration will not drop it.',
                v_pol.tablename, v_pol.policyname, v_pol.polcmd, v_pol.polpermissive, v_pol.role_names;
        END IF;

        -- Existing migration-named policies must still match expected metadata.
        IF v_pol.polcmd <> 'r'
           OR NOT v_pol.polpermissive
           OR v_pol.role_names <> ARRAY[v_expected_role] THEN
            RAISE EXCEPTION
                'Pre-flight failed: existing policy %.% has unexpected definition (cmd=%, permissive=%, roles=%; expected cmd=r, permissive=true, roles=%).',
                v_pol.tablename, v_pol.policyname, v_pol.polcmd, v_pol.polpermissive,
                v_pol.role_names, ARRAY[v_expected_role];
        END IF;
    END LOOP;

    -- 0e. Validate pre-existing public.users table (if present).
    SELECT c.relkind INTO v_relkind
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'users';

    IF v_relkind IS NOT NULL THEN
        IF v_relkind <> 'r' THEN
            RAISE EXCEPTION 'Pre-flight failed: public.users exists but is not a base table (relkind=%).', v_relkind;
        END IF;

        SELECT COUNT(*) INTO v_col_count
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'users';

        IF v_col_count <> 8 THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users has % columns (expected 8).', v_col_count;
        END IF;

        SELECT string_agg(req.column_name, ', ' ORDER BY req.column_name)
        INTO v_bad_col
        FROM (VALUES
            ('user_id',       'bigint',                   NULL::integer, 'NO'),
            ('email',         'character varying',        254,           'NO'),
            ('password_hash', 'text',                     NULL::integer, 'NO'),
            ('role',          'character varying',        16,            'NO'),
            ('customer_id',   'integer',                  NULL::integer, 'YES'),
            ('is_active',     'boolean',                  NULL::integer, 'NO'),
            ('created_at',    'timestamp with time zone', NULL::integer, 'NO'),
            ('updated_at',    'timestamp with time zone', NULL::integer, 'NO')
        ) AS req(column_name, data_type, max_len, is_nullable)
        WHERE NOT EXISTS (
            SELECT 1
            FROM information_schema.columns col
            WHERE col.table_schema = 'public'
              AND col.table_name = 'users'
              AND col.column_name = req.column_name
              AND col.data_type = req.data_type
              AND col.character_maximum_length IS NOT DISTINCT FROM req.max_len
              AND col.is_nullable = req.is_nullable
        );

        IF v_bad_col IS NOT NULL THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users has mismatched/missing column(s): %.', v_bad_col;
        END IF;

        -- Validate required constraints on pre-existing public.users.
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conrelid = 'public.users'::regclass
              AND con.contype = 'p'
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum)
                  = ARRAY['user_id']::name[]
        ) THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users missing PRIMARY KEY (user_id).';
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conrelid = 'public.users'::regclass
              AND con.contype = 'u'
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum)
                  = ARRAY['customer_id']::name[]
        ) THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users missing UNIQUE (customer_id).';
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conrelid = 'public.users'::regclass
              AND con.contype = 'f'
              AND con.confrelid = 'public.customers'::regclass
              AND con.confdeltype = 'r'
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum)
                  = ARRAY['customer_id']::name[]
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.confkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = u.attnum)
                  = ARRAY['customer_id']::name[]
        ) THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users missing FK (customer_id) REFERENCES public.customers(customer_id) ON DELETE RESTRICT.';
        END IF;

        FOREACH v_bad_col IN ARRAY ARRAY[
            'chk_users_role',
            'chk_users_email_not_blank',
            'chk_users_email_normalized',
            'chk_users_role_customer_mapping'
        ] LOOP
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint con
                WHERE con.conrelid = 'public.users'::regclass
                  AND con.contype = 'c'
                  AND con.conname = v_bad_col
            ) THEN
                RAISE EXCEPTION 'Pre-flight failed: pre-existing public.users missing CHECK constraint %.', v_bad_col;
            END IF;
        END LOOP;
    END IF;

    -- 0f. Validate pre-existing public.user_sessions table (if present).
    SELECT c.relkind INTO v_relkind
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'user_sessions';

    IF v_relkind IS NOT NULL THEN
        IF v_relkind <> 'r' THEN
            RAISE EXCEPTION 'Pre-flight failed: public.user_sessions exists but is not a base table (relkind=%).', v_relkind;
        END IF;

        IF to_regclass('public.users') IS NULL THEN
            RAISE EXCEPTION 'Pre-flight failed: public.user_sessions exists without public.users.';
        END IF;

        SELECT COUNT(*) INTO v_col_count
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'user_sessions';

        IF v_col_count <> 6 THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.user_sessions has % columns (expected 6).', v_col_count;
        END IF;

        SELECT string_agg(req.column_name, ', ' ORDER BY req.column_name)
        INTO v_bad_col
        FROM (VALUES
            ('session_hash', 'character',                64,            'NO'),
            ('user_id',      'bigint',                   NULL::integer, 'NO'),
            ('created_at',   'timestamp with time zone', NULL::integer, 'NO'),
            ('last_seen_at', 'timestamp with time zone', NULL::integer, 'NO'),
            ('expires_at',   'timestamp with time zone', NULL::integer, 'NO'),
            ('revoked_at',   'timestamp with time zone', NULL::integer, 'YES')
        ) AS req(column_name, data_type, max_len, is_nullable)
        WHERE NOT EXISTS (
            SELECT 1
            FROM information_schema.columns col
            WHERE col.table_schema = 'public'
              AND col.table_name = 'user_sessions'
              AND col.column_name = req.column_name
              AND col.data_type = req.data_type
              AND col.character_maximum_length IS NOT DISTINCT FROM req.max_len
              AND col.is_nullable = req.is_nullable
        );

        IF v_bad_col IS NOT NULL THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.user_sessions has mismatched/missing column(s): %.', v_bad_col;
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conrelid = 'public.user_sessions'::regclass
              AND con.contype = 'p'
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum)
                  = ARRAY['session_hash']::name[]
        ) THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.user_sessions missing PRIMARY KEY (session_hash).';
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint con
            WHERE con.conrelid = 'public.user_sessions'::regclass
              AND con.contype = 'f'
              AND con.confrelid = 'public.users'::regclass
              AND con.confdeltype = 'c'
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum)
                  = ARRAY['user_id']::name[]
              AND (SELECT array_agg(a.attname ORDER BY u.ord)
                   FROM unnest(con.confkey) WITH ORDINALITY AS u(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = u.attnum)
                  = ARRAY['user_id']::name[]
        ) THEN
            RAISE EXCEPTION 'Pre-flight failed: pre-existing public.user_sessions missing FK (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE.';
        END IF;

        FOREACH v_bad_col IN ARRAY ARRAY[
            'chk_user_sessions_hash_hex',
            'chk_user_sessions_expiry'
        ] LOOP
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint con
                WHERE con.conrelid = 'public.user_sessions'::regclass
                  AND con.contype = 'c'
                  AND con.conname = v_bad_col
            ) THEN
                RAISE EXCEPTION 'Pre-flight failed: pre-existing public.user_sessions missing CHECK constraint %.', v_bad_col;
            END IF;
        END LOOP;
    END IF;

    -- 0g. Validate pre-existing nexus_customer_reader role (if present).
    --     MUST NOT be LOGIN-enabled, privileged, inheriting, or owning objects.
    SELECT oid, rolsuper, rolinherit, rolcreaterole, rolcreatedb,
           rolreplication, rolbypassrls, rolcanlogin
    INTO v_role
    FROM pg_roles
    WHERE rolname = 'nexus_customer_reader';

    IF FOUND THEN
        IF v_role.rolcanlogin THEN
            RAISE EXCEPTION
                'Pre-flight failed: existing role nexus_customer_reader has LOGIN enabled. Stage 1 requires NOLOGIN until Stage 4 activation; refusing to alter it silently.';
        END IF;

        IF v_role.rolsuper
           OR v_role.rolinherit
           OR v_role.rolcreaterole
           OR v_role.rolcreatedb
           OR v_role.rolreplication
           OR v_role.rolbypassrls THEN
            RAISE EXCEPTION
                'Pre-flight failed: existing role nexus_customer_reader has unsafe attributes (super=%, inherit=%, createrole=%, createdb=%, replication=%, bypassrls=%).',
                v_role.rolsuper, v_role.rolinherit, v_role.rolcreaterole,
                v_role.rolcreatedb, v_role.rolreplication, v_role.rolbypassrls;
        END IF;

        -- Must hold zero role memberships and must not be granted to nexus_mcp_reader.
        SELECT COUNT(*) INTO v_membership_count
        FROM pg_auth_members
        WHERE member = v_role.oid;

        IF v_membership_count > 0
           OR pg_has_role('nexus_customer_reader', 'nexus_mcp_reader', 'MEMBER')
           OR pg_has_role('nexus_mcp_reader', 'nexus_customer_reader', 'MEMBER') THEN
            RAISE EXCEPTION
                'Pre-flight failed: nexus_customer_reader has unexpected role membership (count=%). Reader roles must stay completely isolated.',
                v_membership_count;
        END IF;

        -- Must not own any objects in schema public.
        SELECT COUNT(*) INTO v_owned_count
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relowner = v_role.oid;

        IF v_owned_count > 0 THEN
            RAISE EXCEPTION
                'Pre-flight failed: nexus_customer_reader unexpectedly owns % object(s) in schema public.',
                v_owned_count;
        END IF;
    END IF;
END
$$;

-- ----------------------------------------------------------------------------
-- 1. Additive Indexes on Existing Tables (Non-Destructive)
-- ----------------------------------------------------------------------------
-- Preserves existing case-sensitive customers_email_key constraint while
-- enforcing consistent case- and whitespace-insensitive uniqueness.
-- Does NOT modify existing customer rows.
CREATE UNIQUE INDEX IF NOT EXISTS ux_customers_email_normalized
    ON public.customers (LOWER(btrim(email, E' \t\r\n')));

-- Supporting indexes for foreign keys used by RLS policies and customer queries.
CREATE INDEX IF NOT EXISTS idx_orders_customer_id
    ON public.orders (customer_id);

CREATE INDEX IF NOT EXISTS idx_order_items_order_id
    ON public.order_items (order_id);

CREATE INDEX IF NOT EXISTS idx_payments_order_id
    ON public.payments (order_id);

CREATE INDEX IF NOT EXISTS idx_support_tickets_customer_id
    ON public.support_tickets (customer_id);

CREATE INDEX IF NOT EXISTS idx_support_tickets_order_id
    ON public.support_tickets (order_id);

-- ----------------------------------------------------------------------------
-- 2. Authentication & Identity Mapping Tables
-- ----------------------------------------------------------------------------
-- Separate from public.customers so:
--   - password_hash is isolated from MCP reader roles and customer profiles.
--   - ADMIN accounts do not require synthetic customer rows.
--   - customer_id mapping is explicit (no automatic email-based linking).
--   - password_hash stores PBKDF2-HMAC-SHA256 output matching dashboard_auth.py
--     (format: <salt_hex>:<digest_hex>, 600,000 iterations).
CREATE TABLE IF NOT EXISTS public.users (
    user_id       BIGSERIAL PRIMARY KEY,
    email         VARCHAR(254) NOT NULL,
    password_hash TEXT NOT NULL,
    role          VARCHAR(16) NOT NULL
                  CONSTRAINT chk_users_role CHECK (role IN ('ADMIN', 'CUSTOMER')),
    customer_id   INTEGER NULL
                  CONSTRAINT uq_users_customer_id UNIQUE
                  CONSTRAINT fk_users_customer_id
                      REFERENCES public.customers (customer_id)
                      ON DELETE RESTRICT,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_users_email_not_blank CHECK (email <> ''),
    CONSTRAINT chk_users_email_normalized CHECK (email = LOWER(email) AND email !~ '[[:space:]]'),
    CONSTRAINT chk_users_role_customer_mapping CHECK (
        (role = 'CUSTOMER' AND customer_id IS NOT NULL)
        OR (role = 'ADMIN' AND customer_id IS NULL)
    )
);

-- Consistent normalized expression index matching public.customers.
CREATE UNIQUE INDEX IF NOT EXISTS ux_users_email_normalized
    ON public.users (LOWER(btrim(email, E' \t\r\n')));

-- Server-side sessions for immediate logout revocation and deactivation cut-off.
-- Store ONLY SHA-256 hex digest of the raw opaque session token (never raw tokens).
CREATE TABLE IF NOT EXISTS public.user_sessions (
    session_hash CHAR(64) PRIMARY KEY
                 CONSTRAINT chk_user_sessions_hash_hex CHECK (session_hash ~ '^[0-9a-f]{64}$'),
    user_id      BIGINT NOT NULL
                 CONSTRAINT fk_user_sessions_user_id
                     REFERENCES public.users (user_id)
                     ON DELETE CASCADE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ NULL,
    CONSTRAINT chk_user_sessions_expiry CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id
    ON public.user_sessions (user_id);

CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at
    ON public.user_sessions (expires_at);

-- ----------------------------------------------------------------------------
-- 3. Immediately Revoke Default-Privilege Grants from nexus_mcp_reader
-- ----------------------------------------------------------------------------
-- CRITICAL: postgres has DEFAULT PRIVILEGES granting SELECT on all new public
-- tables to nexus_mcp_reader. Revoke immediately inside the same transaction
-- so nexus_mcp_reader can NEVER read password hashes or session hashes.
--
-- Note: Pre-existing ALTER DEFAULT PRIVILEGES for nexus_mcp_reader is left
-- untouched to preserve existing workflows; future migrations adding sensitive
-- tables MUST explicitly revoke as well (or remove that default rule separately).
REVOKE ALL PRIVILEGES ON TABLE public.users, public.user_sessions
    FROM PUBLIC, nexus_mcp_reader;

REVOKE ALL PRIVILEGES ON SEQUENCE public.users_user_id_seq
    FROM PUBLIC, nexus_mcp_reader;

-- ----------------------------------------------------------------------------
-- 4. Create & Restrict Least-Privilege Customer MCP Role
-- ----------------------------------------------------------------------------
-- Created with NOLOGIN and no password literal in source control.
-- Existing role state was already validated as safe + NOLOGIN in section 0g.
-- During Stage 4 activation, an operator runs out-of-band:
--   ALTER ROLE nexus_customer_reader WITH LOGIN PASSWORD '<strong-secret>';
-- (and sets NEXUS_CUSTOMER_MCP_DB_PASSWORD in the environment).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_customer_reader') THEN
        CREATE ROLE nexus_customer_reader
            NOLOGIN
            NOINHERIT
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOREPLICATION
            NOBYPASSRLS;
    END IF;
END
$$;

-- Start from zero privileges on public schema and tables for nexus_customer_reader.
REVOKE ALL PRIVILEGES ON SCHEMA public FROM nexus_customer_reader;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM nexus_customer_reader;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM nexus_customer_reader;

-- Explicitly revoke sensitive tables and sequence (defense-in-depth).
REVOKE ALL PRIVILEGES ON TABLE public.users, public.user_sessions, public.sales
    FROM nexus_customer_reader;
REVOKE ALL PRIVILEGES ON SEQUENCE public.users_user_id_seq
    FROM nexus_customer_reader;

-- Minimum required read-only grants for customer-scoped queries.
GRANT USAGE ON SCHEMA public TO nexus_customer_reader;

GRANT SELECT ON TABLE
    public.customers,
    public.orders,
    public.order_items,
    public.payments,
    public.support_tickets
TO nexus_customer_reader;

-- Non-PII product catalog columns only (excludes internal stock_quantity).
GRANT SELECT (product_id, product_name, category, price)
    ON TABLE public.products
    TO nexus_customer_reader;

-- ----------------------------------------------------------------------------
-- 5. Enable Row-Level Security (RLS) & Dual-Role SELECT Policies
-- ----------------------------------------------------------------------------
-- NOTE ON TRANSACTION-LOCAL IDENTITY:
--   Application/MCP queries executing as nexus_customer_reader MUST run on the
--   SAME database connection and INSIDE the SAME transaction as:
--       SELECT set_config('app.current_customer_id', :customer_id_text, true);
--   The third argument (is_local = true) guarantees the setting is cleared
--   automatically on COMMIT or ROLLBACK, preventing pooled-connection leaks.
--   Do NOT use session-level SET or set_config(..., false).
--
-- FAIL-CLOSED EXPRESSION:
--   Nested CASE guarantees strict left-to-right evaluation without integer
--   overflow or invalid-cast errors:
--     - NULL / unset / '' / whitespace / '0' / '-1' / '01' / 'abc' /
--       '1 OR 1=1' / >2147483647  ==>  evaluates to NULL  ==>  0 rows.
--   Only canonical positive 32-bit integer strings ('1'..'2147483647') match.
--
-- NOTE ON OWNER / ADMIN ACCESS:
--   FORCE ROW LEVEL SECURITY is intentionally NOT enabled so the table owner
--   (postgres) retains direct access; nexus_mcp_reader (no BYPASSRLS) receives
--   explicit permissive USING (true) SELECT policies below so all existing
--   admin BI and Customer Operations queries continue working unchanged.
--   Section 0d already aborted if any unexpected or PUBLIC policy existed.

ALTER TABLE public.customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.order_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.payments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.support_tickets ENABLE ROW LEVEL SECURITY;

-- ---- 5a. ADMIN MCP reader policies (preserve existing functionality) --------
DROP POLICY IF EXISTS customers_admin_read ON public.customers;
CREATE POLICY customers_admin_read
    ON public.customers
    FOR SELECT
    TO nexus_mcp_reader
    USING (true);

DROP POLICY IF EXISTS orders_admin_read ON public.orders;
CREATE POLICY orders_admin_read
    ON public.orders
    FOR SELECT
    TO nexus_mcp_reader
    USING (true);

DROP POLICY IF EXISTS order_items_admin_read ON public.order_items;
CREATE POLICY order_items_admin_read
    ON public.order_items
    FOR SELECT
    TO nexus_mcp_reader
    USING (true);

DROP POLICY IF EXISTS payments_admin_read ON public.payments;
CREATE POLICY payments_admin_read
    ON public.payments
    FOR SELECT
    TO nexus_mcp_reader
    USING (true);

DROP POLICY IF EXISTS support_tickets_admin_read ON public.support_tickets;
CREATE POLICY support_tickets_admin_read
    ON public.support_tickets
    FOR SELECT
    TO nexus_mcp_reader
    USING (true);

-- ---- 5b. CUSTOMER MCP reader policies (strict fail-closed isolation) --------
DROP POLICY IF EXISTS customers_customer_read ON public.customers;
CREATE POLICY customers_customer_read
    ON public.customers
    FOR SELECT
    TO nexus_customer_reader
    USING (
        customer_id = (
            SELECT CASE
                WHEN current_setting('app.current_customer_id', true) ~ '^[1-9][0-9]{0,9}$' THEN
                    CASE
                        WHEN current_setting('app.current_customer_id', true)::bigint <= 2147483647
                            THEN current_setting('app.current_customer_id', true)::integer
                        ELSE NULL
                    END
                ELSE NULL
            END
        )
    );

DROP POLICY IF EXISTS orders_customer_read ON public.orders;
CREATE POLICY orders_customer_read
    ON public.orders
    FOR SELECT
    TO nexus_customer_reader
    USING (
        customer_id = (
            SELECT CASE
                WHEN current_setting('app.current_customer_id', true) ~ '^[1-9][0-9]{0,9}$' THEN
                    CASE
                        WHEN current_setting('app.current_customer_id', true)::bigint <= 2147483647
                            THEN current_setting('app.current_customer_id', true)::integer
                        ELSE NULL
                    END
                ELSE NULL
            END
        )
    );

DROP POLICY IF EXISTS order_items_customer_read ON public.order_items;
CREATE POLICY order_items_customer_read
    ON public.order_items
    FOR SELECT
    TO nexus_customer_reader
    USING (
        EXISTS (
            SELECT 1
            FROM public.orders o
            WHERE o.order_id = order_items.order_id
              AND o.customer_id = (
                  SELECT CASE
                      WHEN current_setting('app.current_customer_id', true) ~ '^[1-9][0-9]{0,9}$' THEN
                          CASE
                              WHEN current_setting('app.current_customer_id', true)::bigint <= 2147483647
                                  THEN current_setting('app.current_customer_id', true)::integer
                              ELSE NULL
                          END
                      ELSE NULL
                  END
              )
        )
    );

DROP POLICY IF EXISTS payments_customer_read ON public.payments;
CREATE POLICY payments_customer_read
    ON public.payments
    FOR SELECT
    TO nexus_customer_reader
    USING (
        EXISTS (
            SELECT 1
            FROM public.orders o
            WHERE o.order_id = payments.order_id
              AND o.customer_id = (
                  SELECT CASE
                      WHEN current_setting('app.current_customer_id', true) ~ '^[1-9][0-9]{0,9}$' THEN
                          CASE
                              WHEN current_setting('app.current_customer_id', true)::bigint <= 2147483647
                                  THEN current_setting('app.current_customer_id', true)::integer
                              ELSE NULL
                          END
                      ELSE NULL
                  END
              )
        )
    );

-- Filters directly on support_tickets.customer_id so even tickets with NULL
-- order_id are safely scoped to their owning customer.
DROP POLICY IF EXISTS support_tickets_customer_read ON public.support_tickets;
CREATE POLICY support_tickets_customer_read
    ON public.support_tickets
    FOR SELECT
    TO nexus_customer_reader
    USING (
        customer_id = (
            SELECT CASE
                WHEN current_setting('app.current_customer_id', true) ~ '^[1-9][0-9]{0,9}$' THEN
                    CASE
                        WHEN current_setting('app.current_customer_id', true)::bigint <= 2147483647
                            THEN current_setting('app.current_customer_id', true)::integer
                        ELSE NULL
                    END
                ELSE NULL
            END
        )
    );

COMMIT;
