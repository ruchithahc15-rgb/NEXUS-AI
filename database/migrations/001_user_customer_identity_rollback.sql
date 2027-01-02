-- ============================================================================
-- NEXUS-AI Rollback for Migration 001: User-to-Customer Identity Mapping & RLS
-- ============================================================================
-- Purpose:
--   Reverses database objects added by 001_user_customer_identity.sql without
--   modifying any rows in existing business tables (customers, orders,
--   order_items, payments, products, sales, support_tickets).
--
-- Usage:
--   psql -v ON_ERROR_STOP=1 -f database/migrations/001_user_customer_identity_rollback.sql
--
-- SAFETY LATCHES:
--   1. Non-empty public.users protection: if public.users contains ANY rows,
--      this script ABORTS to prevent accidental deletion of provisioned user
--      accounts. To explicitly override after taking a verified backup:
--        PGOPTIONS="-c nexus.allow_drop_users=true" psql -v ON_ERROR_STOP=1 \
--          -f database/migrations/001_user_customer_identity_rollback.sql
--        (PowerShell: $env:PGOPTIONS='-c nexus.allow_drop_users=true'; psql ...)
--   2. Unexpected RLS policy protection: if ANY non-migration RLS policy or
--      PUBLIC policy exists on the 5 protected tables, rollback ABORTS rather
--      than silently disabling RLS enforcement for foreign policies.
--
-- LIMITATIONS (Read Carefully):
--   1. Existing business rows are untouched, but rolling back while public.users
--      is populated requires exporting public.users first; dropping users also
--      drops all user_sessions.
--   2. Rolling back while application/MCP processes are still configured to use
--      users, user_sessions, or nexus_customer_reader will break customer login
--      and customer-scoped queries. Revert application code first.
--   3. DROP ROLE nexus_customer_reader is attempted ONLY if the role has zero
--      active sessions in pg_stat_activity and zero external owned/dependent
--      objects in pg_shdepend. Otherwise the role is forced to NOLOGIN, all
--      public privileges are revoked, and a NOTICE is emitted so the DBA can
--      drop it manually after disconnecting clients/removing dependencies.
--   4. Does NOT alter pre-existing DEFAULT PRIVILEGES for nexus_mcp_reader.
--   5. Disabling RLS returns the 5 customer-owned tables to their pre-001 state
--      (relying solely on role grants and application-layer filtering).
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- 0. Safety Latches
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    v_relkind     "char";
    v_user_count  bigint;
    v_allow_drop  text;
    v_pol         record;
BEGIN
    -- 0a. Refuse to drop populated public.users without explicit override.
    SELECT c.relkind INTO v_relkind
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'users';

    IF v_relkind = 'r' THEN
        SELECT COUNT(*) INTO v_user_count FROM public.users;
        v_allow_drop := current_setting('nexus.allow_drop_users', true);

        IF v_user_count > 0 AND COALESCE(v_allow_drop, '') <> 'true' THEN
            RAISE EXCEPTION
                'Rollback aborted: public.users contains % row(s). Export a backup and pass nexus.allow_drop_users=true to proceed.',
                v_user_count;
        END IF;
    ELSIF v_relkind IS NOT NULL THEN
        RAISE EXCEPTION
            'Rollback aborted: public.users exists but is not a base table (relkind=%).', v_relkind;
    END IF;

    -- 0b. Refuse to disable RLS if unexpected or PUBLIC policies exist.
    FOR v_pol IN
        SELECT c.relname AS tablename, p.polname AS policyname, p.polroles
        FROM pg_policy p
        JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname IN ('customers', 'orders', 'order_items', 'payments', 'support_tickets')
        ORDER BY c.relname, p.polname
    LOOP
        IF 0::oid = ANY(v_pol.polroles)
           OR v_pol.policyname NOT IN (
               v_pol.tablename || '_admin_read',
               v_pol.tablename || '_customer_read'
           ) THEN
            RAISE EXCEPTION
                'Rollback aborted: unexpected or PUBLIC RLS policy %.% detected. Review manually before disabling RLS.',
                v_pol.tablename, v_pol.policyname;
        END IF;
    END LOOP;
END
$$;

-- ----------------------------------------------------------------------------
-- 1. Drop Migration 001 RLS Policies & Disable RLS on Customer-Owned Tables
-- ----------------------------------------------------------------------------
DO $$
BEGIN
    IF to_regclass('public.customers') IS NOT NULL THEN
        DROP POLICY IF EXISTS customers_customer_read ON public.customers;
        DROP POLICY IF EXISTS customers_admin_read ON public.customers;
        ALTER TABLE public.customers DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.orders') IS NOT NULL THEN
        DROP POLICY IF EXISTS orders_customer_read ON public.orders;
        DROP POLICY IF EXISTS orders_admin_read ON public.orders;
        ALTER TABLE public.orders DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.order_items') IS NOT NULL THEN
        DROP POLICY IF EXISTS order_items_customer_read ON public.order_items;
        DROP POLICY IF EXISTS order_items_admin_read ON public.order_items;
        ALTER TABLE public.order_items DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.payments') IS NOT NULL THEN
        DROP POLICY IF EXISTS payments_customer_read ON public.payments;
        DROP POLICY IF EXISTS payments_admin_read ON public.payments;
        ALTER TABLE public.payments DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.support_tickets') IS NOT NULL THEN
        DROP POLICY IF EXISTS support_tickets_customer_read ON public.support_tickets;
        DROP POLICY IF EXISTS support_tickets_admin_read ON public.support_tickets;
        ALTER TABLE public.support_tickets DISABLE ROW LEVEL SECURITY;
    END IF;
END
$$;

-- ----------------------------------------------------------------------------
-- 2. Revoke Grants from nexus_customer_reader & Conditionally Drop Role
-- ----------------------------------------------------------------------------
DO $$
DECLARE
    v_role_oid        oid;
    v_active_sessions integer;
    v_other_deps      integer;
BEGIN
    SELECT oid INTO v_role_oid
    FROM pg_roles
    WHERE rolname = 'nexus_customer_reader';

    IF v_role_oid IS NOT NULL THEN
        -- Revoke all privileges in public schema before attempting DROP ROLE.
        EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM nexus_customer_reader';
        EXECUTE 'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM nexus_customer_reader';
        EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA public FROM nexus_customer_reader';
        EXECUTE 'ALTER ROLE nexus_customer_reader NOLOGIN';

        SELECT COUNT(*) INTO v_active_sessions
        FROM pg_stat_activity
        WHERE usename = 'nexus_customer_reader';

        SELECT COUNT(*) INTO v_other_deps
        FROM pg_shdepend
        WHERE refobjid = v_role_oid;

        IF v_active_sessions > 0 THEN
            RAISE NOTICE
                'Role nexus_customer_reader disabled (NOLOGIN) and privileges revoked, but NOT dropped (% active session(s)). Disconnect clients and drop manually.',
                v_active_sessions;
        ELSIF v_other_deps > 0 THEN
            RAISE NOTICE
                'Role nexus_customer_reader disabled (NOLOGIN) and privileges revoked, but NOT dropped (% shared dependency object(s) remain). Inspect pg_shdepend and drop manually.',
                v_other_deps;
        ELSE
            EXECUTE 'DROP ROLE nexus_customer_reader';
        END IF;
    END IF;
END
$$;

-- ----------------------------------------------------------------------------
-- 3. Drop New Authentication Tables
-- ----------------------------------------------------------------------------
DROP TABLE IF EXISTS public.user_sessions;
DROP TABLE IF EXISTS public.users;

-- ----------------------------------------------------------------------------
-- 4. Drop Additive Indexes Created by Migration 001
-- ----------------------------------------------------------------------------
DROP INDEX IF EXISTS public.idx_support_tickets_order_id;
DROP INDEX IF EXISTS public.idx_support_tickets_customer_id;
DROP INDEX IF EXISTS public.idx_payments_order_id;
DROP INDEX IF EXISTS public.idx_order_items_order_id;
DROP INDEX IF EXISTS public.idx_orders_customer_id;
DROP INDEX IF EXISTS public.ux_customers_email_normalized;

COMMIT;
