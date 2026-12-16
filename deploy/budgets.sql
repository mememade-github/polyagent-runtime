-- Optional. Install or update on a migrated database under an administrator.
BEGIN;
SET LOCAL search_path TO pg_catalog, polyagent, pg_temp;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='polyagent_budget'
         AND NOT (rolsuper OR rolcanlogin OR rolbypassrls OR rolcreaterole))
       OR EXISTS (SELECT FROM pg_auth_members WHERE roleid='polyagent_budget'::regrole
                  OR member='polyagent_budget'::regrole) THEN
        RAISE EXCEPTION 'Use an isolated NOLOGIN budget role';
    END IF;
END $$;
-- Retain installed ceilings and visibility policies on upgrade.
DO $$
BEGIN
    IF to_regclass('polyagent.tenant_budgets') IS NULL THEN
        CREATE TABLE polyagent.tenant_budgets (
            tenant_id text PRIMARY KEY,
            seconds bigint NOT NULL CHECK (seconds>=0),
            requests bigint NOT NULL CHECK (requests>=0),
            tokens bigint NOT NULL CHECK (tokens>=0)
        );
        CREATE POLICY budget_read ON polyagent.runs FOR SELECT TO polyagent_budget USING (true);
        CREATE POLICY budget_read ON polyagent.events FOR SELECT TO polyagent_budget USING (true);
        CREATE POLICY budget_read ON polyagent.model_attempts FOR SELECT TO polyagent_budget USING (true);
        CREATE INDEX budget_roots ON polyagent.runs(tenant_id,created_at) WHERE plan_id IS NULL;
    END IF;
END $$;
ALTER TABLE polyagent.tenant_budgets
    ADD COLUMN IF NOT EXISTS owner_seconds bigint CHECK (owner_seconds>=0),
    ADD COLUMN IF NOT EXISTS owner_requests bigint CHECK (owner_requests>=0),
    ADD COLUMN IF NOT EXISTS owner_tokens bigint CHECK (owner_tokens>=0);
GRANT USAGE, CREATE ON SCHEMA polyagent TO polyagent_budget;
GRANT SELECT ON polyagent.tenant_budgets TO polyagent_budget;
GRANT SELECT(id,tenant_id,user_id,created_at,deadline,generation,plan_id,status)
    ON polyagent.runs TO polyagent_budget;
GRANT SELECT(run_id,kind,created_at,data) ON polyagent.events TO polyagent_budget;
GRANT SELECT(run_id,reserved,tokens) ON polyagent.model_attempts TO polyagent_budget;
SET LOCAL ROLE polyagent_budget;

-- All amounts derive from a single statement snapshot, including the current
-- admission. Charge each plan once. Children share its clock and model limits.
CREATE OR REPLACE FUNCTION polyagent.budget_usage(org text, month_start date)
RETURNS TABLE (root_id text, owner_id text, allocated_seconds numeric, allocated_requests numeric,
    allocated_tokens numeric, attempts bigint, reported numeric, unresolved numeric, held boolean)
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
WITH roots AS (
    SELECT r.id,r.user_id,r.status,r.deadline,r.generation,
           q.run_id IS NULL AS missing, q.data ? 'planning' AS planning,
           coalesce((q.data->'limits'->>'seconds')::integer,3600) AS seconds,
           coalesce((q.data->'limits'->>'requests')::integer,32) AS requests,
           coalesce((q.data->'limits'->>'tokens')::integer,262144) AS tokens
    FROM polyagent.runs r
    LEFT JOIN polyagent.events q ON q.run_id=r.id AND q.kind='run.queued'
    WHERE r.tenant_id=org AND r.plan_id IS NULL
      AND r.created_at>=month_start::timestamp AT TIME ZONE 'UTC'
      AND r.created_at<(month_start+interval '1 month') AT TIME ZONE 'UTC'
), members AS (
    SELECT id AS root,id,status FROM roots
    UNION ALL
    SELECT r.id,c.id,c.status FROM roots r JOIN polyagent.runs c ON c.plan_id=r.id
), usage AS (
    SELECT root,count(*) AS calls,sum(m.tokens) AS measured,
           coalesce(sum(m.reserved) FILTER (WHERE m.tokens IS NULL),0) AS pending
    FROM members JOIN polyagent.model_attempts m ON m.run_id=members.id GROUP BY root
), ends AS (
    SELECT root,max(e.created_at) AS ended,
           bool_or(members.status IN ('queued','running','awaiting_approval')) AS open_member
    FROM members LEFT JOIN polyagent.events e ON e.run_id=members.id
        AND e.kind IN ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')
    GROUP BY root
), state AS (
    SELECT r.*,e.ended,coalesce(u.calls,0) AS calls,u.measured,coalesce(u.pending,0) AS pending,
           (e.open_member OR e.ended IS NULL
            OR (r.generation>0 AND r.deadline IS NULL)
            OR (r.planning AND r.status='succeeded' AND r.deadline>statement_timestamp())) AS active
    FROM roots r LEFT JOIN usage u ON u.root=r.id LEFT JOIN ends e ON e.root=r.id
)
SELECT id,user_id,
       CASE WHEN missing THEN NULL WHEN active THEN seconds
            WHEN deadline IS NULL THEN 0
            ELSE greatest(0,ceil(seconds+extract(epoch FROM ended-deadline))) END,
       greatest(CASE WHEN active THEN requests ELSE 0 END,calls)::numeric,
       greatest(CASE WHEN active THEN tokens ELSE 0 END,coalesce(measured,0)+pending),
       calls,measured,pending,active
FROM state
$$;
REVOKE EXECUTE ON FUNCTION polyagent.budget_usage(text,date) FROM PUBLIC;

CREATE OR REPLACE FUNCTION polyagent.check_budget() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    cap polyagent.tenant_budgets%ROWTYPE;
    month_start date;
    scope record;
BEGIN
    IF TG_RELID <> 'polyagent.events'::regclass OR row_security_active('polyagent.tenant_budgets') THEN
        RAISE EXCEPTION 'Invalid budget source';
    END IF;
    SELECT * INTO cap FROM polyagent.tenant_budgets WHERE tenant_id=NEW.tenant_id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' OR
       (SELECT count(*) FROM pg_policies WHERE schemaname='polyagent'
            AND tablename IN ('events','runs','model_attempts')
            AND policyname='budget_read' AND permissive='PERMISSIVE' AND cmd='SELECT'
            AND current_user=ANY(roles) AND qual='true')<>3 OR
       EXISTS (SELECT FROM pg_policies WHERE schemaname='polyagent'
            AND tablename IN ('events','runs','model_attempts')
            AND permissive='RESTRICTIVE' AND cmd IN ('ALL','SELECT')
            AND ('public'=ANY(roles) OR EXISTS (
                SELECT FROM pg_roles WHERE rolname=ANY(roles) AND pg_has_role(oid,'USAGE')))) THEN
        RAISE EXCEPTION 'Incomplete budget visibility';
    END IF;
    SELECT date_trunc('month',created_at AT TIME ZONE 'UTC')::date INTO month_start
        FROM polyagent.runs WHERE id=NEW.run_id AND plan_id IS NULL;
    IF NOT FOUND THEN
        -- The parent already holds the full allowance for a confirmed child.
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('polyagent.admission.tenant'),hashtext(NEW.tenant_id));
    SELECT sum(allocated_seconds) AS seconds,sum(allocated_requests) AS requests,
           sum(allocated_tokens) AS tokens, bool_or(allocated_seconds IS NULL) AS missing,
           sum(allocated_seconds) FILTER (WHERE owner_id=NEW.user_id) AS owner_seconds,
           sum(allocated_requests) FILTER (WHERE owner_id=NEW.user_id) AS owner_requests,
           sum(allocated_tokens) FILTER (WHERE owner_id=NEW.user_id) AS owner_tokens,
           bool_or(root_id=NEW.run_id AND owner_id=NEW.user_id) AS present
        INTO scope FROM polyagent.budget_usage(NEW.tenant_id,month_start);
    IF scope.missing OR scope.present IS NOT TRUE THEN
        RAISE EXCEPTION 'Incomplete root ledger';
    END IF;
    IF scope.seconds>cap.seconds OR scope.requests>cap.requests OR scope.tokens>cap.tokens
       OR (cap.owner_seconds IS NOT NULL AND scope.owner_seconds>cap.owner_seconds)
       OR (cap.owner_requests IS NOT NULL AND scope.owner_requests>cap.owner_requests)
       OR (cap.owner_tokens IS NOT NULL AND scope.owner_tokens>cap.owner_tokens) THEN
        RAISE EXCEPTION 'tenant_budget' USING ERRCODE='PA002';
    END IF;
    RETURN NULL;
END $$;
REVOKE EXECUTE ON FUNCTION polyagent.check_budget() FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA polyagent FROM polyagent_budget;
CREATE OR REPLACE TRIGGER enforce_budget AFTER INSERT ON polyagent.events
    FOR EACH ROW WHEN (NEW.kind='run.queued') EXECUTE FUNCTION polyagent.check_budget();
COMMIT;
