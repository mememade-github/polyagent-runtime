-- Optional, once per database after the normal migration. Use a dedicated
-- NOLOGIN role. No application role may inherit or assume this role.
BEGIN;
SET LOCAL search_path TO pg_catalog, polyagent, pg_temp;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='polyagent_metrics'
                   AND NOT (rolsuper OR rolcanlogin OR rolbypassrls OR rolcreaterole))
       OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN
             ('polyagent_api','polyagent_worker','polyagent_approver')
             AND pg_has_role(oid,'polyagent_metrics','MEMBER')) THEN
        RAISE EXCEPTION 'Expected a separate metrics role';
    END IF;
END $$;
GRANT USAGE ON SCHEMA polyagent TO polyagent_metrics;
GRANT SELECT(id,mode,plan_id,workspace_image,status,created_at,lease_until)
    ON runs TO polyagent_metrics;
GRANT SELECT(run_id,kind,created_at) ON events TO polyagent_metrics;
GRANT SELECT(run_id,reserved,dispatch_at,finished_at,tokens,invalid_detail)
    ON model_attempts TO polyagent_metrics;
GRANT SELECT(released_at) ON guests TO polyagent_metrics;
GRANT SELECT(version) ON model_policies TO polyagent_metrics;
CREATE POLICY metrics_read ON runs FOR SELECT TO polyagent_metrics USING (true);
CREATE POLICY metrics_read ON events FOR SELECT TO polyagent_metrics USING (true);
CREATE POLICY metrics_read ON model_attempts FOR SELECT TO polyagent_metrics USING (true);
CREATE POLICY metrics_read ON guests FOR SELECT TO polyagent_metrics USING (true);
COMMIT;
