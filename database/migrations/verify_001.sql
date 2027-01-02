-- ============================================================================
-- NEXUS-AI Read-Only Verification Suite for Migration 001
-- ============================================================================
-- Purpose:
--   Verifies schema integrity, email normalization rules, role hardening
--   (including NOLOGIN for Stage 1), exact RLS policy inventory (no PUBLIC or
--   unexpected policies), ADMIN (nexus_mcp_reader) access preservation,
--   CUSTOMER (nexus_customer_reader) fail-closed RLS isolation, and
--   transaction-local reset semantics.
--
-- Safety:
--   - Strictly read-only: performs NO persistent writes.
--   - Uses separate BEGIN ... ROLLBACK blocks specifically to verify that
--     set_config('app.current_customer_id', ..., true) does NOT leak across
--     transaction boundaries on the same connection.
--   - Pure PostgreSQL SQL (no psql meta-commands required).
--
-- Usage (after Migration 001 is applied):
--   psql -h localhost -U postgres -d nexus_ai -v ON_ERROR_STOP=1 -f database/migrations/verify_001.sql
--
-- IMPORTANT:
--   - Do NOT pass --single-transaction when running verify_001.sql, because
--     separate transactions are required to prove transaction-local GUC reset.
--   - Run as a privileged role (e.g., postgres) so SET LOCAL ROLE works.
--   - After Stage 4 intentionally enables LOGIN on nexus_customer_reader, update
--     check [2] accordingly if re-running this Stage 1 baseline verifier.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. Schema, Exact Constraints, Indexes, Email Normalization & RLS Flags
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    v_relkind         "char";
    v_col_count       integer;
    v_bad_col         text;
    v_missing_indexes integer;
    v_rls_disabled    integer;
    v_policy_count    integer;
    v_pol             record;
    v_expected_role   text;
    v_idx_def         text;
BEGIN
    -- Verify base tables (not views).
    SELECT c.relkind INTO v_relkind
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'users';
    IF v_relkind IS DISTINCT FROM 'r' THEN
        RAISE EXCEPTION 'FAIL [1]: public.users base table is missing (relkind=%).', v_relkind;
    END IF;

    SELECT c.relkind INTO v_relkind
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'user_sessions';
    IF v_relkind IS DISTINCT FROM 'r' THEN
        RAISE EXCEPTION 'FAIL [1]: public.user_sessions base table is missing (relkind=%).', v_relkind;
    END IF;

    -- Verify exact column count and definitions on public.users.
    SELECT COUNT(*) INTO v_col_count
    FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'users';
    IF v_col_count <> 8 THEN
        RAISE EXCEPTION 'FAIL [1]: public.users has % columns (expected 8).', v_col_count;
    END IF;

    SELECT string_agg(req.column_name, ', ' ORDER BY req.column_name) INTO v_bad_col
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
        SELECT 1 FROM information_schema.columns col
        WHERE col.table_schema = 'public' AND col.table_name = 'users'
          AND col.column_name = req.column_name
          AND col.data_type = req.data_type
          AND col.character_maximum_length IS NOT DISTINCT FROM req.max_len
          AND col.is_nullable = req.is_nullable
    );
    IF v_bad_col IS NOT NULL THEN
        RAISE EXCEPTION 'FAIL [1]: public.users mismatched/missing column(s): %.', v_bad_col;
    END IF;

    -- Verify exact column count and definitions on public.user_sessions.
    SELECT COUNT(*) INTO v_col_count
    FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'user_sessions';
    IF v_col_count <> 6 THEN
        RAISE EXCEPTION 'FAIL [1]: public.user_sessions has % columns (expected 6).', v_col_count;
    END IF;

    SELECT string_agg(req.column_name, ', ' ORDER BY req.column_name) INTO v_bad_col
    FROM (VALUES
        ('session_hash', 'character',                64,            'NO'),
        ('user_id',      'bigint',                   NULL::integer, 'NO'),
        ('created_at',   'timestamp with time zone', NULL::integer, 'NO'),
        ('last_seen_at', 'timestamp with time zone', NULL::integer, 'NO'),
        ('expires_at',   'timestamp with time zone', NULL::integer, 'NO'),
        ('revoked_at',   'timestamp with time zone', NULL::integer, 'YES')
    ) AS req(column_name, data_type, max_len, is_nullable)
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns col
        WHERE col.table_schema = 'public' AND col.table_name = 'user_sessions'
          AND col.column_name = req.column_name
          AND col.data_type = req.data_type
          AND col.character_maximum_length IS NOT DISTINCT FROM req.max_len
          AND col.is_nullable = req.is_nullable
    );
    IF v_bad_col IS NOT NULL THEN
        RAISE EXCEPTION 'FAIL [1]: public.user_sessions mismatched/missing column(s): %.', v_bad_col;
    END IF;

    -- Verify required constraints on public.users and public.user_sessions.
    FOREACH v_bad_col IN ARRAY ARRAY[
        'chk_users_role',
        'uq_users_customer_id',
        'fk_users_customer_id',
        'chk_users_email_not_blank',
        'chk_users_email_normalized',
        'chk_users_role_customer_mapping'
    ] LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'public.users'::regclass AND conname = v_bad_col
        ) THEN
            RAISE EXCEPTION 'FAIL [1]: public.users missing constraint %.', v_bad_col;
        END IF;
    END LOOP;

    FOREACH v_bad_col IN ARRAY ARRAY[
        'chk_user_sessions_hash_hex',
        'fk_user_sessions_user_id',
        'chk_user_sessions_expiry'
    ] LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'public.user_sessions'::regclass AND conname = v_bad_col
        ) THEN
            RAISE EXCEPTION 'FAIL [1]: public.user_sessions missing constraint %.', v_bad_col;
        END IF;
    END LOOP;

    -- Verify FK delete actions (RESTRICT on users, CASCADE on user_sessions).
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.users'::regclass
          AND conname = 'fk_users_customer_id'
          AND confdeltype = 'r'
    ) THEN
        RAISE EXCEPTION 'FAIL [1]: fk_users_customer_id is not ON DELETE RESTRICT.';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.user_sessions'::regclass
          AND conname = 'fk_user_sessions_user_id'
          AND confdeltype = 'c'
    ) THEN
        RAISE EXCEPTION 'FAIL [1]: fk_user_sessions_user_id is not ON DELETE CASCADE.';
    END IF;

    -- Verify all 9 required indexes exist.
    SELECT COUNT(*) INTO v_missing_indexes
    FROM (VALUES
        ('ux_customers_email_normalized'),
        ('idx_orders_customer_id'),
        ('idx_order_items_order_id'),
        ('idx_payments_order_id'),
        ('idx_support_tickets_customer_id'),
        ('idx_support_tickets_order_id'),
        ('ux_users_email_normalized'),
        ('idx_user_sessions_user_id'),
        ('idx_user_sessions_expires_at')
    ) AS req(idx_name)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE schemaname = 'public' AND indexname = req.idx_name
    );
    IF v_missing_indexes > 0 THEN
        RAISE EXCEPTION 'FAIL [1]: % required index(es) missing.', v_missing_indexes;
    END IF;

    -- Verify both normalized email indexes are UNIQUE and use lower() + btrim().
    FOREACH v_bad_col IN ARRAY ARRAY[
        'ux_customers_email_normalized',
        'ux_users_email_normalized'
    ] LOOP
        SELECT pg_get_indexdef(i.indexrelid) INTO v_idx_def
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = v_bad_col
          AND i.indisunique = TRUE;

        IF v_idx_def IS NULL
           OR lower(v_idx_def) NOT LIKE '%lower(%'
           OR lower(v_idx_def) NOT LIKE '%btrim(%' THEN
            RAISE EXCEPTION 'FAIL [1]: index % must be UNIQUE on lower(btrim(email, ...)); got: %.',
                v_bad_col, COALESCE(v_idx_def, 'NULL');
        END IF;
    END LOOP;

    -- RLS must be enabled on all 5 customer-owned tables.
    SELECT COUNT(*) INTO v_rls_disabled
    FROM (VALUES
        ('customers'),
        ('orders'),
        ('order_items'),
        ('payments'),
        ('support_tickets')
    ) AS t(tablename)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_tables
        WHERE schemaname = 'public'
          AND pg_tables.tablename = t.tablename
          AND rowsecurity = TRUE
    );
    IF v_rls_disabled > 0 THEN
        RAISE EXCEPTION 'FAIL [1]: % customer-owned table(s) do not have RLS enabled.', v_rls_disabled;
    END IF;

    -- Exact RLS policy audit: exactly 10 policies, NO PUBLIC, NO unexpected roles/cmds.
    v_policy_count := 0;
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
    LOOP
        v_policy_count := v_policy_count + 1;

        IF 0::oid = ANY(v_pol.polroles) THEN
            RAISE EXCEPTION 'FAIL [1]: RLS policy %.% applies to PUBLIC.', v_pol.tablename, v_pol.policyname;
        END IF;

        IF v_pol.policyname = v_pol.tablename || '_admin_read' THEN
            v_expected_role := 'nexus_mcp_reader';
        ELSIF v_pol.policyname = v_pol.tablename || '_customer_read' THEN
            v_expected_role := 'nexus_customer_reader';
        ELSE
            RAISE EXCEPTION 'FAIL [1]: unexpected RLS policy %.% (roles=%).',
                v_pol.tablename, v_pol.policyname, v_pol.role_names;
        END IF;

        IF v_pol.polcmd <> 'r'
           OR NOT v_pol.polpermissive
           OR v_pol.role_names <> ARRAY[v_expected_role] THEN
            RAISE EXCEPTION 'FAIL [1]: RLS policy %.% has unexpected definition (cmd=%, permissive=%, roles=%).',
                v_pol.tablename, v_pol.policyname, v_pol.polcmd, v_pol.polpermissive, v_pol.role_names;
        END IF;
    END LOOP;

    IF v_policy_count <> 10 THEN
        RAISE EXCEPTION 'FAIL [1]: expected exactly 10 RLS policies on the 5 protected tables, found %.', v_policy_count;
    END IF;

    RAISE NOTICE 'PASS [1]: Schema, email normalization, constraints, indexes, RLS flags and exact policy inventory verified.';
END
$$;

-- ----------------------------------------------------------------------------
-- 2. Role Attributes & Privilege Matrix Checks
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    v_cust_role        record;
    v_table            text;
    v_membership_count integer;
    v_owned_count      integer;
BEGIN
    SELECT oid, rolsuper, rolinherit, rolcreaterole, rolcreatedb,
           rolreplication, rolbypassrls, rolcanlogin
    INTO v_cust_role
    FROM pg_roles
    WHERE rolname = 'nexus_customer_reader';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'FAIL [2]: role nexus_customer_reader does not exist.';
    END IF;

    -- Stage 1 baseline requirement: role must remain NOLOGIN until Stage 4.
    IF v_cust_role.rolcanlogin THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader has LOGIN enabled in Stage 1 baseline (expected NOLOGIN).';
    END IF;

    IF v_cust_role.rolsuper
       OR v_cust_role.rolinherit
       OR v_cust_role.rolcreaterole
       OR v_cust_role.rolcreatedb
       OR v_cust_role.rolreplication
       OR v_cust_role.rolbypassrls THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader has unsafe role attributes.';
    END IF;

    SELECT COUNT(*) INTO v_membership_count
    FROM pg_auth_members
    WHERE member = v_cust_role.oid;

    IF v_membership_count > 0
       OR pg_has_role('nexus_customer_reader', 'nexus_mcp_reader', 'MEMBER')
       OR pg_has_role('nexus_mcp_reader', 'nexus_customer_reader', 'MEMBER') THEN
        RAISE EXCEPTION 'FAIL [2]: reader roles must have zero unexpected role memberships.';
    END IF;

    SELECT COUNT(*) INTO v_owned_count
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relowner = v_cust_role.oid;

    IF v_owned_count > 0 THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader unexpectedly owns % object(s) in public.', v_owned_count;
    END IF;

    -- nexus_mcp_reader MUST NOT have any privilege on auth tables or sequence.
    FOREACH v_table IN ARRAY ARRAY['public.users', 'public.user_sessions'] LOOP
        IF has_table_privilege('nexus_mcp_reader', v_table, 'SELECT')
           OR has_table_privilege('nexus_mcp_reader', v_table, 'INSERT')
           OR has_table_privilege('nexus_mcp_reader', v_table, 'UPDATE')
           OR has_table_privilege('nexus_mcp_reader', v_table, 'DELETE') THEN
            RAISE EXCEPTION 'FAIL [2]: nexus_mcp_reader has forbidden privilege on %.', v_table;
        END IF;
    END LOOP;

    IF has_sequence_privilege('nexus_mcp_reader', 'public.users_user_id_seq', 'USAGE')
       OR has_sequence_privilege('nexus_mcp_reader', 'public.users_user_id_seq', 'SELECT') THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_mcp_reader has forbidden privilege on public.users_user_id_seq.';
    END IF;

    -- nexus_mcp_reader MUST retain SELECT on all 7 existing business tables.
    FOREACH v_table IN ARRAY ARRAY[
        'public.customers', 'public.orders', 'public.order_items',
        'public.payments', 'public.products', 'public.sales',
        'public.support_tickets'
    ] LOOP
        IF NOT has_table_privilege('nexus_mcp_reader', v_table, 'SELECT') THEN
            RAISE EXCEPTION 'FAIL [2]: nexus_mcp_reader lost SELECT privilege on %.', v_table;
        END IF;
    END LOOP;

    -- nexus_customer_reader MUST NOT have access to auth tables or sales.
    FOREACH v_table IN ARRAY ARRAY['public.users', 'public.user_sessions', 'public.sales'] LOOP
        IF has_table_privilege('nexus_customer_reader', v_table, 'SELECT')
           OR has_table_privilege('nexus_customer_reader', v_table, 'INSERT')
           OR has_table_privilege('nexus_customer_reader', v_table, 'UPDATE')
           OR has_table_privilege('nexus_customer_reader', v_table, 'DELETE') THEN
            RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader has forbidden privilege on %.', v_table;
        END IF;
    END LOOP;

    IF has_sequence_privilege('nexus_customer_reader', 'public.users_user_id_seq', 'USAGE')
       OR has_sequence_privilege('nexus_customer_reader', 'public.users_user_id_seq', 'SELECT') THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader has forbidden privilege on public.users_user_id_seq.';
    END IF;

    -- nexus_customer_reader MUST be read-only (no write privileges anywhere).
    FOREACH v_table IN ARRAY ARRAY[
        'public.customers', 'public.orders', 'public.order_items',
        'public.payments', 'public.products', 'public.support_tickets'
    ] LOOP
        IF has_table_privilege('nexus_customer_reader', v_table, 'INSERT')
           OR has_table_privilege('nexus_customer_reader', v_table, 'UPDATE')
           OR has_table_privilege('nexus_customer_reader', v_table, 'DELETE')
           OR has_table_privilege('nexus_customer_reader', v_table, 'TRUNCATE') THEN
            RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader has write privilege on %.', v_table;
        END IF;
    END LOOP;

    -- nexus_customer_reader MUST only see non-internal product columns.
    IF NOT has_column_privilege('nexus_customer_reader', 'public.products', 'product_id', 'SELECT')
       OR NOT has_column_privilege('nexus_customer_reader', 'public.products', 'product_name', 'SELECT')
       OR NOT has_column_privilege('nexus_customer_reader', 'public.products', 'category', 'SELECT')
       OR NOT has_column_privilege('nexus_customer_reader', 'public.products', 'price', 'SELECT') THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader is missing catalog column SELECT on public.products.';
    END IF;

    IF has_column_privilege('nexus_customer_reader', 'public.products', 'stock_quantity', 'SELECT') THEN
        RAISE EXCEPTION 'FAIL [2]: nexus_customer_reader must not have SELECT on products.stock_quantity.';
    END IF;

    -- Schema CREATE must be denied for both reader roles.
    IF has_schema_privilege('nexus_customer_reader', 'public', 'CREATE')
       OR has_schema_privilege('nexus_mcp_reader', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'FAIL [2]: reader role has CREATE privilege on schema public.';
    END IF;

    RAISE NOTICE 'PASS [2]: Role attributes (including NOLOGIN) and privilege matrix verified.';
END
$$;

-- ----------------------------------------------------------------------------
-- 3. Inventory of Active RLS Policies (Informational Output)
-- ----------------------------------------------------------------------------
SELECT tablename, policyname, cmd, permissive, roles, qual
FROM pg_policies
WHERE schemaname = 'public'
ORDER BY tablename, policyname;

-- ----------------------------------------------------------------------------
-- 4. ADMIN (nexus_mcp_reader) Live Read Verification + Auth Table Denial
-- ----------------------------------------------------------------------------
BEGIN;
DO $$
DECLARE
    v_exp_customers   bigint;
    v_exp_orders      bigint;
    v_exp_order_items bigint;
    v_exp_payments    bigint;
    v_exp_products    bigint;
    v_exp_sales       bigint;
    v_exp_tickets     bigint;

    v_got_customers   bigint;
    v_got_orders      bigint;
    v_got_order_items bigint;
    v_got_payments    bigint;
    v_got_products    bigint;
    v_got_sales       bigint;
    v_got_tickets     bigint;
    v_denied          boolean;
BEGIN
    SELECT COUNT(*) INTO v_exp_customers FROM public.customers;
    SELECT COUNT(*) INTO v_exp_orders FROM public.orders;
    SELECT COUNT(*) INTO v_exp_order_items FROM public.order_items;
    SELECT COUNT(*) INTO v_exp_payments FROM public.payments;
    SELECT COUNT(*) INTO v_exp_products FROM public.products;
    SELECT COUNT(*) INTO v_exp_sales FROM public.sales;
    SELECT COUNT(*) INTO v_exp_tickets FROM public.support_tickets;

    EXECUTE 'SET LOCAL ROLE nexus_mcp_reader';

    SELECT COUNT(*) INTO v_got_customers FROM public.customers;
    SELECT COUNT(*) INTO v_got_orders FROM public.orders;
    SELECT COUNT(*) INTO v_got_order_items FROM public.order_items;
    SELECT COUNT(*) INTO v_got_payments FROM public.payments;
    SELECT COUNT(*) INTO v_got_products FROM public.products;
    SELECT COUNT(*) INTO v_got_sales FROM public.sales;
    SELECT COUNT(*) INTO v_got_tickets FROM public.support_tickets;

    IF v_got_customers <> v_exp_customers
       OR v_got_orders <> v_exp_orders
       OR v_got_order_items <> v_exp_order_items
       OR v_got_payments <> v_exp_payments
       OR v_got_products <> v_exp_products
       OR v_got_sales <> v_exp_sales
       OR v_got_tickets <> v_exp_tickets THEN
        RAISE EXCEPTION
            'FAIL [4]: nexus_mcp_reader counts differ from baseline (expected c=%, o=%, oi=%, p=%, pr=%, s=%, t=%; got c=%, o=%, oi=%, p=%, pr=%, s=%, t=%).',
            v_exp_customers, v_exp_orders, v_exp_order_items, v_exp_payments, v_exp_products, v_exp_sales, v_exp_tickets,
            v_got_customers, v_got_orders, v_got_order_items, v_got_payments, v_got_products, v_got_sales, v_got_tickets;
    END IF;

    v_denied := FALSE;
    BEGIN
        PERFORM 1 FROM public.users LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [4]: nexus_mcp_reader was able to read public.users.';
    END IF;

    v_denied := FALSE;
    BEGIN
        PERFORM 1 FROM public.user_sessions LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [4]: nexus_mcp_reader was able to read public.user_sessions.';
    END IF;

    RAISE NOTICE 'PASS [4]: ADMIN (nexus_mcp_reader) retains full read access and is blocked from auth tables.';
END
$$;
ROLLBACK;

-- ----------------------------------------------------------------------------
-- 5. CUSTOMER (nexus_customer_reader): Fail-Closed Checks & Isolation (Cust A)
-- ----------------------------------------------------------------------------
BEGIN;
DO $$
DECLARE
    v_cust_a         integer;
    v_cust_b         integer;
    v_order_b        integer;
    v_payment_b      integer;

    v_exp_a_orders   bigint;
    v_exp_a_items    bigint;
    v_exp_a_payments bigint;
    v_exp_a_tickets  bigint;

    v_cnt            bigint;
    v_bad_value      text;
    v_denied         boolean;
    v_persisted      text;
BEGIN
    SELECT o.customer_id INTO v_cust_a
    FROM public.orders o
    JOIN public.payments p ON p.order_id = o.order_id
    ORDER BY o.customer_id
    LIMIT 1;

    SELECT o.customer_id, o.order_id, p.payment_id
    INTO v_cust_b, v_order_b, v_payment_b
    FROM public.orders o
    JOIN public.payments p ON p.order_id = o.order_id
    WHERE o.customer_id <> v_cust_a
    ORDER BY o.customer_id, o.order_id
    LIMIT 1;

    IF v_cust_a IS NULL OR v_cust_b IS NULL THEN
        RAISE EXCEPTION 'FAIL [5]: could not find two distinct customers with orders and payments.';
    END IF;

    SELECT COUNT(*) INTO v_exp_a_orders FROM public.orders WHERE customer_id = v_cust_a;
    SELECT COUNT(*) INTO v_exp_a_items
    FROM public.order_items oi JOIN public.orders o ON o.order_id = oi.order_id
    WHERE o.customer_id = v_cust_a;
    SELECT COUNT(*) INTO v_exp_a_payments
    FROM public.payments p JOIN public.orders o ON o.order_id = p.order_id
    WHERE o.customer_id = v_cust_a;
    SELECT COUNT(*) INTO v_exp_a_tickets FROM public.support_tickets WHERE customer_id = v_cust_a;

    EXECUTE 'SET LOCAL ROLE nexus_customer_reader';

    -- 5a. Unset identity MUST fail closed.
    IF (SELECT COUNT(*) FROM public.customers) <> 0
       OR (SELECT COUNT(*) FROM public.orders) <> 0
       OR (SELECT COUNT(*) FROM public.order_items) <> 0
       OR (SELECT COUNT(*) FROM public.payments) <> 0
       OR (SELECT COUNT(*) FROM public.support_tickets) <> 0 THEN
        RAISE EXCEPTION 'FAIL [5a]: nexus_customer_reader returned rows with unset app.current_customer_id.';
    END IF;

    -- 5b. Empty / invalid / overflow / injection-shaped identities MUST return 0 rows.
    FOREACH v_bad_value IN ARRAY ARRAY[
        '', '   ', '0', '-1', '01', ' 1', '1 ', 'abc', '1 OR 1=1', '9999999999', '2147483648'
    ] LOOP
        PERFORM set_config('app.current_customer_id', v_bad_value, true);
        IF (SELECT COUNT(*) FROM public.customers) <> 0
           OR (SELECT COUNT(*) FROM public.orders) <> 0
           OR (SELECT COUNT(*) FROM public.order_items) <> 0
           OR (SELECT COUNT(*) FROM public.payments) <> 0
           OR (SELECT COUNT(*) FROM public.support_tickets) <> 0 THEN
            RAISE EXCEPTION 'FAIL [5b]: invalid identity % leaked rows.', quote_literal(v_bad_value);
        END IF;
    END LOOP;

    -- 5c. Set transaction-local identity for Customer A (same connection & txn).
    PERFORM set_config('app.current_customer_id', v_cust_a::text, true);

    SELECT current_setting('app.current_customer_id', true) INTO v_persisted;
    IF v_persisted <> v_cust_a::text THEN
        RAISE EXCEPTION 'FAIL [5c]: transaction-local identity did not persist within transaction.';
    END IF;

    SELECT COUNT(*) INTO v_cnt FROM public.customers;
    IF v_cnt <> 1 OR NOT EXISTS (SELECT 1 FROM public.customers WHERE customer_id = v_cust_a) THEN
        RAISE EXCEPTION 'FAIL [5c]: expected exactly 1 customer row (%), got %.', v_cust_a, v_cnt;
    END IF;

    IF (SELECT COUNT(*) FROM public.orders) <> v_exp_a_orders
       OR (SELECT COUNT(*) FROM public.orders WHERE customer_id <> v_cust_a) <> 0 THEN
        RAISE EXCEPTION 'FAIL [5c]: orders RLS mismatch for customer %.', v_cust_a;
    END IF;

    IF (SELECT COUNT(*) FROM public.order_items) <> v_exp_a_items THEN
        RAISE EXCEPTION 'FAIL [5c]: order_items RLS mismatch for customer %.', v_cust_a;
    END IF;

    IF (SELECT COUNT(*) FROM public.payments) <> v_exp_a_payments THEN
        RAISE EXCEPTION 'FAIL [5c]: payments RLS mismatch for customer %.', v_cust_a;
    END IF;

    IF (SELECT COUNT(*) FROM public.support_tickets) <> v_exp_a_tickets
       OR (SELECT COUNT(*) FROM public.support_tickets WHERE customer_id <> v_cust_a) <> 0 THEN
        RAISE EXCEPTION 'FAIL [5c]: support_tickets RLS mismatch for customer %.', v_cust_a;
    END IF;

    IF EXISTS (SELECT 1 FROM public.orders WHERE order_id = v_order_b)
       OR EXISTS (SELECT 1 FROM public.payments WHERE payment_id = v_payment_b)
       OR EXISTS (SELECT 1 FROM public.customers WHERE customer_id = v_cust_b) THEN
        RAISE EXCEPTION 'FAIL [5c]: Customer A accessed Customer B record.';
    END IF;

    -- 5d. Forbidden tables, columns, and writes MUST raise insufficient_privilege.
    v_denied := FALSE;
    BEGIN
        PERFORM 1 FROM public.sales LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [5d]: nexus_customer_reader accessed public.sales.';
    END IF;

    v_denied := FALSE;
    BEGIN
        PERFORM 1 FROM public.users LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [5d]: nexus_customer_reader accessed public.users.';
    END IF;

    v_denied := FALSE;
    BEGIN
        PERFORM 1 FROM public.user_sessions LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [5d]: nexus_customer_reader accessed public.user_sessions.';
    END IF;

    v_denied := FALSE;
    BEGIN
        PERFORM stock_quantity FROM public.products LIMIT 1;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [5d]: nexus_customer_reader accessed products.stock_quantity.';
    END IF;

    PERFORM product_id, product_name, category, price FROM public.products LIMIT 1;

    v_denied := FALSE;
    BEGIN
        UPDATE public.customers SET full_name = full_name WHERE customer_id = v_cust_a;
    EXCEPTION WHEN insufficient_privilege THEN
        v_denied := TRUE;
    END;
    IF NOT v_denied THEN
        RAISE EXCEPTION 'FAIL [5d]: nexus_customer_reader had write access on public.customers.';
    END IF;

    RAISE NOTICE 'PASS [5]: CUSTOMER (nexus_customer_reader) fail-closed & isolation verified for customer_id=%.', v_cust_a;
END
$$;
ROLLBACK;

-- ----------------------------------------------------------------------------
-- 6. Transaction-Boundary Reset Verification (New Transaction, Same Connection)
-- ----------------------------------------------------------------------------
BEGIN;
SET LOCAL ROLE nexus_customer_reader;
DO $$
DECLARE
    v_setting text;
BEGIN
    v_setting := current_setting('app.current_customer_id', true);
    IF v_setting IS NOT NULL AND v_setting <> '' THEN
        RAISE EXCEPTION 'FAIL [6]: app.current_customer_id leaked across transaction boundary: %.', quote_literal(v_setting);
    END IF;

    IF (SELECT COUNT(*) FROM public.customers) <> 0
       OR (SELECT COUNT(*) FROM public.orders) <> 0
       OR (SELECT COUNT(*) FROM public.order_items) <> 0
       OR (SELECT COUNT(*) FROM public.payments) <> 0
       OR (SELECT COUNT(*) FROM public.support_tickets) <> 0 THEN
        RAISE EXCEPTION 'FAIL [6]: nexus_customer_reader returned rows in fresh transaction without identity.';
    END IF;

    RAISE NOTICE 'PASS [6]: Transaction-local customer identity cleared cleanly across transactions.';
END
$$;
ROLLBACK;

-- ----------------------------------------------------------------------------
-- 7. Cross-Customer Switch Verification (Customer B in New Transaction)
-- ----------------------------------------------------------------------------
BEGIN;
DO $$
DECLARE
    v_cust_a  integer;
    v_cust_b  integer;
    v_order_a integer;
BEGIN
    SELECT o.customer_id, o.order_id INTO v_cust_a, v_order_a
    FROM public.orders o
    ORDER BY o.customer_id, o.order_id
    LIMIT 1;

    SELECT o.customer_id INTO v_cust_b
    FROM public.orders o
    WHERE o.customer_id <> v_cust_a
    ORDER BY o.customer_id
    LIMIT 1;

    EXECUTE 'SET LOCAL ROLE nexus_customer_reader';
    PERFORM set_config('app.current_customer_id', v_cust_b::text, true);

    IF (SELECT COUNT(*) FROM public.customers) <> 1
       OR NOT EXISTS (SELECT 1 FROM public.customers WHERE customer_id = v_cust_b)
       OR EXISTS (SELECT 1 FROM public.customers WHERE customer_id = v_cust_a)
       OR EXISTS (SELECT 1 FROM public.orders WHERE order_id = v_order_a) THEN
        RAISE EXCEPTION 'FAIL [7]: Customer B isolation failed (cust_a=%, cust_b=%).', v_cust_a, v_cust_b;
    END IF;

    RAISE NOTICE 'PASS [7]: Cross-customer switch verified (customer_id=% cannot see customer_id=%).', v_cust_b, v_cust_a;
END
$$;
ROLLBACK;

-- ----------------------------------------------------------------------------
-- 8. Mapping & Email Normalization Constraints (Inside Rolled-Back Transaction)
-- ----------------------------------------------------------------------------
BEGIN;
DO $$
DECLARE
    v_cust_id   integer;
    v_rejected  boolean;
    v_bad_email text;
BEGIN
    SELECT customer_id INTO v_cust_id FROM public.customers ORDER BY customer_id LIMIT 1;

    -- ADMIN with non-NULL customer_id must fail.
    v_rejected := FALSE;
    BEGIN
        INSERT INTO public.users (email, password_hash, role, customer_id)
        VALUES ('_verify_admin_bad@example.com', '00:00', 'ADMIN', v_cust_id);
    EXCEPTION WHEN check_violation THEN
        v_rejected := TRUE;
    END;
    IF NOT v_rejected THEN
        RAISE EXCEPTION 'FAIL [8]: ADMIN user with customer_id was unexpectedly allowed.';
    END IF;

    -- CUSTOMER with NULL customer_id must fail.
    v_rejected := FALSE;
    BEGIN
        INSERT INTO public.users (email, password_hash, role, customer_id)
        VALUES ('_verify_customer_bad@example.com', '00:00', 'CUSTOMER', NULL);
    EXCEPTION WHEN check_violation THEN
        v_rejected := TRUE;
    END;
    IF NOT v_rejected THEN
        RAISE EXCEPTION 'FAIL [8]: CUSTOMER user without customer_id was unexpectedly allowed.';
    END IF;

    -- Case and whitespace variants must fail normalization CHECK on public.users.
    FOREACH v_bad_email IN ARRAY ARRAY[
        '',
        'BadCase@example.com',
        '  leading@example.com',
        'trailing@example.com  ',
        'internal space@example.com',
        E'tab\t@example.com',
        E'newline\n@example.com'
    ] LOOP
        v_rejected := FALSE;
        BEGIN
            INSERT INTO public.users (email, password_hash, role, customer_id)
            VALUES (v_bad_email, '00:00', 'ADMIN', NULL);
        EXCEPTION WHEN check_violation THEN
            v_rejected := TRUE;
        END;
        IF NOT v_rejected THEN
            RAISE EXCEPTION 'FAIL [8]: un-normalized email % was unexpectedly allowed in public.users.', quote_literal(v_bad_email);
        END IF;
    END LOOP;

    -- Invalid role must fail.
    v_rejected := FALSE;
    BEGIN
        INSERT INTO public.users (email, password_hash, role, customer_id)
        VALUES ('_verify_role_bad@example.com', '00:00', 'SUPERUSER', NULL);
    EXCEPTION WHEN check_violation THEN
        v_rejected := TRUE;
    END;
    IF NOT v_rejected THEN
        RAISE EXCEPTION 'FAIL [8]: invalid role was unexpectedly allowed in public.users.';
    END IF;

    RAISE NOTICE 'PASS [8]: users role/customer mapping and email normalization constraints verified.';
END
$$;
ROLLBACK;
