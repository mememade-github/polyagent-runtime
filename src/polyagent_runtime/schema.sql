-- Bootstrap with a database owner. Service logins need membership in the
-- roles they use, never table ownership, CREATEROLE, SUPERUSER or BYPASSRLS.
CREATE SCHEMA IF NOT EXISTS polyagent;
SET LOCAL search_path TO polyagent, pg_catalog, pg_temp;
DO $$
DECLARE
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['polyagent_api', 'polyagent_worker', 'polyagent_approver']
    LOOP
        BEGIN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOBYPASSRLS', name);
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name
                           AND NOT (rolcanlogin OR rolsuper OR rolbypassrls)) THEN
                RAISE EXCEPTION 'Unsafe runtime role %', name;
            END IF;
        END;
        -- PostgreSQL 16 grants a role creator membership without SET by default.
        IF NOT pg_has_role(current_user, name, 'SET') THEN
            EXECUTE format('GRANT %I TO CURRENT_USER', name);
        END IF;
    END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS sessions (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    seq bigint NOT NULL DEFAULT 0,
    UNIQUE (id, tenant_id, user_id)
);

-- Only a submission that opens a session reserves an owner-wide key.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS opening text;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS history_after bigint NOT NULL DEFAULT 0;
GRANT UPDATE(history_after) ON sessions TO polyagent_api;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS handling text[];
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS origins text[] NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS model_policies (
    version bigint PRIMARY KEY CHECK (version > 0),
    body jsonb NOT NULL
);
GRANT SELECT ON model_policies TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT UPDATE(handling, origins) ON sessions TO polyagent_api, polyagent_worker;

CREATE UNIQUE INDEX IF NOT EXISTS session_opening
    ON sessions(tenant_id,user_id,opening);

-- Queue and lease metadata. Inputs, tool calls and answers live in events.
CREATE TABLE IF NOT EXISTS runs (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    request_key text NOT NULL,
    request_digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','awaiting_approval','cancelled','succeeded','failed')),
    worker text,
    generation bigint NOT NULL DEFAULT 0,
    lease_until timestamptz,
    CHECK ((status = 'running') = (worker IS NOT NULL AND lease_until IS NOT NULL)),
    FOREIGN KEY (session_id, tenant_id, user_id) REFERENCES sessions(id, tenant_id, user_id),
    UNIQUE (session_id, request_key),
    UNIQUE (id, session_id, tenant_id, user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_run ON runs (session_id)
    WHERE status IN ('queued','running','awaiting_approval');
CREATE INDEX IF NOT EXISTS claim_queue ON runs (created_at)
    WHERE status IN ('queued','running');

CREATE TABLE IF NOT EXISTS events (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    run_id text NOT NULL,
    seq bigint NOT NULL,
    kind text NOT NULL,
    data jsonb NOT NULL,
    generation bigint NOT NULL,
    actor text NOT NULL,
    policy_version text NOT NULL,
    schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version = 1),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (session_id, seq),
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);
-- A legacy request has no ordinal and represents step one.
CREATE UNIQUE INDEX IF NOT EXISTS run_event ON events (run_id, kind)
    WHERE kind IN ('run.queued','run.succeeded','run.failed','run.cancelled');
CREATE INDEX IF NOT EXISTS memory_index_pages ON events (session_id,seq)
    WHERE kind='run.queued' AND data ? 'memory_index';
CREATE INDEX IF NOT EXISTS memory_read_proposals ON events (session_id, seq)
    WHERE kind IN ('approval.requested','approval.revised')
      AND data#>>'{call,name}'='read_document';
CREATE UNIQUE INDEX IF NOT EXISTS requested_step ON events
    (run_id, (coalesce((data->>'step')::integer, 1))) WHERE kind='approval.requested';
-- A correction consumes the old decision slot and proposes a new call in
-- the same step. A stale grant must conflict even from an older client.
CREATE UNIQUE INDEX IF NOT EXISTS review_outcome ON events (
    run_id, (CASE WHEN kind='approval.revised' THEN data->>'replaces' ELSE data->>'id' END)
) WHERE kind IN ('approval.revised','approval.granted','approval.rejected','approval.expired');
CREATE UNIQUE INDEX IF NOT EXISTS proposal_call ON events (run_id, (data->'call'->>'id'))
    WHERE kind IN ('approval.requested','approval.revised');
CREATE UNIQUE INDEX IF NOT EXISTS proposal_id ON events (run_id, (data->>'id'))
    WHERE kind IN ('approval.requested','approval.revised');
-- The three replacements cover the existing request and decision rows.
DROP INDEX IF EXISTS polyagent.requested_call;
DROP INDEX IF EXISTS polyagent.requested_id;
DROP INDEX IF EXISTS polyagent.decided_id;
CREATE UNIQUE INDEX IF NOT EXISTS input_step ON events(run_id,(data->>'step'))
    WHERE kind='input.requested';
CREATE UNIQUE INDEX IF NOT EXISTS input_resolution ON events(run_id,(data->>'id'))
    WHERE kind IN ('input.answered','approval.expired');
CREATE UNIQUE INDEX IF NOT EXISTS completed_id ON events (run_id, (data->>'approval_id'))
    WHERE kind='tool.completed';
CREATE UNIQUE INDEX IF NOT EXISTS completed_call ON events (run_id, (data->>'call_id'))
    WHERE kind='tool.completed';
CREATE UNIQUE INDEX IF NOT EXISTS started_call ON events (run_id, (data->>'call_id'))
    WHERE kind='tool.started';
CREATE UNIQUE INDEX IF NOT EXISTS terminal_action ON events(run_id, kind, (data->>'id'))
    WHERE kind IN ('terminal.input','terminal.dispatch','terminal.ack');
CREATE UNIQUE INDEX IF NOT EXISTS cell_result ON events(run_id,(data->>'id'))
    WHERE kind='terminal.cell';
CREATE INDEX IF NOT EXISTS event_order ON events (run_id, seq);

-- A worker claims only runs of its own mode. Earlier runs take the mode of their
-- queued event. The owner is subject to row security, so lift it for this
-- transaction only; the loop below forces it again before commit.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS mode text CHECK (mode IN ('demo','local','agent'));
ALTER TABLE runs NO FORCE ROW LEVEL SECURITY;
ALTER TABLE events NO FORCE ROW LEVEL SECURITY;
UPDATE runs r SET mode = e.data->>'mode' FROM events e
    WHERE r.mode IS NULL AND e.run_id = r.id AND e.kind = 'run.queued';
ALTER TABLE runs ALTER COLUMN mode SET NOT NULL;

-- Immutable expiry and digest. The request and decision events hold the
-- proposed arguments and record who approved, rejected or cancelled them.
CREATE TABLE IF NOT EXISTS approvals (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    digest text NOT NULL,
    expires_at timestamptz NOT NULL,
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);

-- The replacement indexes above must exist before retiring the two legacy
-- restrictions. The migration transaction preserves all approvals and events
-- and rolls both changes back together on any subsequent error.
ALTER TABLE approvals DROP CONSTRAINT IF EXISTS approvals_run_id_key;
DROP INDEX IF EXISTS polyagent.one_per_run;

-- The queue exposes only a deadline to the worker before it binds an owner.
-- Look up the exact approval again after locking the run, including on upgrades.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS approval_until timestamptz;
ALTER TABLE approvals NO FORCE ROW LEVEL SECURITY;
UPDATE runs r SET approval_until=(
    SELECT a.expires_at FROM events e JOIN approvals a ON a.id=e.data->>'id' AND a.run_id=e.run_id
    WHERE e.run_id=r.id AND e.kind IN ('approval.requested','approval.revised','input.requested') ORDER BY e.seq DESC LIMIT 1
) WHERE status='awaiting_approval' AND approval_until IS NULL;
CREATE INDEX IF NOT EXISTS pending_deadlines ON runs (mode, approval_until)
    WHERE status='awaiting_approval';

ALTER TABLE runs ADD COLUMN IF NOT EXISTS workspace_image text CHECK (
    mode='agent' AND workspace_image ~ '^sha256:[0-9a-f]{64}$' OR workspace_image IS NULL);
-- A claimant cannot see the submitted event before binding its owner.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS browser boolean NOT NULL DEFAULT false
    CHECK (NOT browser OR workspace_image IS NOT NULL);
-- A pre-repair worker must not interpret a pinned repair as an ordinary agent run.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS repair boolean NOT NULL DEFAULT false
    CHECK (NOT repair OR workspace_image IS NOT NULL);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS desktop_binding text
    CHECK (desktop_binding IS NULL OR (mode='agent' AND workspace_image IS NULL));
-- Only a grant can route a call to the command supervisor. Keep routing
-- visible to the queue before the claimant learns the owner of the run.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS background_approval text
    CHECK (background_approval IS NULL OR (workspace_image IS NOT NULL AND mode='agent'));
CREATE UNIQUE INDEX IF NOT EXISTS command_handoff ON events (run_id,(data->>'approval_id'))
    WHERE kind='command.returned';
CREATE UNIQUE INDEX IF NOT EXISTS plan_task ON events
    (session_id,(data->'task'->>'plan_id'),(data->'task'->>'id'))
    WHERE kind='run.queued' AND data ? 'task';
CREATE UNIQUE INDEX IF NOT EXISTS plan_control ON events(run_id,(data->>'action'),(data->>'id'))
    WHERE kind='plan.controlled';
CREATE UNIQUE INDEX IF NOT EXISTS plan_revision ON events(run_id,(data->>'base'))
    WHERE kind='plan.confirmed';
CREATE UNIQUE INDEX IF NOT EXISTS task_review ON events(run_id) WHERE kind='task.reviewed';
CREATE TABLE IF NOT EXISTS workspace_revisions (
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    version bigint NOT NULL CHECK (version > 0),
    digest text NOT NULL,
    files jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (session_id, version),
    FOREIGN KEY (session_id, tenant_id, user_id) REFERENCES sessions(id, tenant_id, user_id)
);

ALTER TABLE workspace_revisions ADD COLUMN IF NOT EXISTS git_source jsonb;

-- One explicit branch creates one independently editable session. Retain
-- the source event even after the source or branch has newer revisions.
CREATE TABLE IF NOT EXISTS workspace_branches (
    session_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    source_session text NOT NULL,
    source_run text NOT NULL,
    source_event text NOT NULL REFERENCES events(id),
    request_key text NOT NULL,
    actor text NOT NULL,
    checkpoint jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (source_run, request_key),
    CHECK (source_session <> session_id),
    FOREIGN KEY (session_id,tenant_id,user_id) REFERENCES sessions(id,tenant_id,user_id),
    FOREIGN KEY (source_run,source_session,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

-- Register the inspected container before boot. A replacement worker can
-- reconcile a lost launcher only on the original Docker daemon.
CREATE TABLE IF NOT EXISTS guests (
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    call_id text NOT NULL,
    generation bigint NOT NULL,
    daemon_id text NOT NULL,
    container_id text NOT NULL CHECK (container_id ~ '^[a-f0-9]{64}$'),
    released_at timestamptz,
    PRIMARY KEY (run_id,call_id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);
ALTER TABLE guests ADD COLUMN IF NOT EXISTS last_check timestamptz;
ALTER TABLE guests ADD COLUMN IF NOT EXISTS terminal_until timestamptz;
-- Leave pre-upgrade registration times unknown.
ALTER TABLE guests ADD COLUMN IF NOT EXISTS registered_at timestamptz;
ALTER TABLE guests ALTER COLUMN registered_at SET DEFAULT clock_timestamp();
ALTER TABLE guests ADD COLUMN IF NOT EXISTS reading jsonb;
CREATE UNIQUE INDEX IF NOT EXISTS one_live_guest ON guests(session_id) WHERE released_at IS NULL;
DO $$
BEGIN
    CREATE POLICY cleanup_queue ON guests FOR SELECT TO polyagent_worker USING (released_at IS NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$
BEGIN
    CREATE POLICY release_once ON guests AS RESTRICTIVE FOR UPDATE
        USING (released_at IS NULL) WITH CHECK (released_at IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER POLICY release_once ON guests WITH CHECK
    (released_at IS NOT NULL OR last_check IS NOT NULL OR terminal_until IS NOT NULL);

-- The original queued or approval state still occupies its session.
-- Only a confirmed pause fences claiming. An unfinished command must settle first.
CREATE TABLE IF NOT EXISTS pauses (
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    id text NOT NULL,
    requested_by text NOT NULL,
    confirmed_at timestamptz,
    resumed_at timestamptz,
    PRIMARY KEY (run_id,id),
    CHECK (resumed_at IS NULL OR confirmed_at IS NOT NULL),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_pause ON pauses(run_id) WHERE resumed_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pause_transition ON events(run_id,kind,(data->>'id'))
    WHERE kind IN ('pause.requested','run.paused','run.resumed');
DO $$
BEGIN
    CREATE POLICY paused_queue ON pauses FOR SELECT TO polyagent_worker
        USING (confirmed_at IS NOT NULL AND resumed_at IS NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$
BEGIN
    CREATE POLICY confirm_once ON pauses AS RESTRICTIVE FOR UPDATE TO polyagent_worker
        USING (confirmed_at IS NULL) WITH CHECK (confirmed_at IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$
BEGIN
    CREATE POLICY resume_once ON pauses AS RESTRICTIVE FOR UPDATE TO polyagent_api
        USING (resumed_at IS NULL) WITH CHECK (confirmed_at IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Losing this exchange invalidates the address. Durable grants and receipt
-- metadata remain in events. Never reconstruct a live grant from a backup.
CREATE UNLOGGED TABLE IF NOT EXISTS previews (
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    grant_id text NOT NULL,
    call_id text NOT NULL,
    generation bigint NOT NULL,
    viewer text NOT NULL,
    port integer NOT NULL CHECK (port BETWEEN 1024 AND 65535),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    request_id text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    dispatched text,
    answered text,
    status text CHECK (status IN ('ready','ok','unavailable')),
    body text CHECK (octet_length(body) <= 2048),
    PRIMARY KEY (run_id,grant_id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id),
    FOREIGN KEY (run_id,call_id) REFERENCES guests(run_id,call_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS preview_grant ON events(run_id,(data->>'id'))
    WHERE kind='preview.granted';

DO $$
BEGIN
    CREATE POLICY live_preview ON previews AS RESTRICTIVE FOR UPDATE TO polyagent_api
        USING (revoked_at IS NULL) WITH CHECK (body IS NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Start the clock at first claim. Neither a review nor reclaim resets it.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS deadline timestamptz;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS mcp_poll_at timestamptz;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS mcp_cancel text
    CHECK (mcp_cancel IN ('unconfirmed','acknowledged','blocked'));
CREATE UNIQUE INDEX IF NOT EXISTS mcp_sample_once ON events (run_id, (data->>'call_id'),kind)
    WHERE kind IN ('mcp.sampling','mcp.sample','mcp.release');
CREATE UNIQUE INDEX IF NOT EXISTS mcp_interaction ON events (run_id, (data->>'call_id'),kind)
    WHERE kind IN ('mcp.prompt','mcp.answer','mcp.decision','mcp.sending','mcp.sent');
CREATE UNIQUE INDEX IF NOT EXISTS mcp_task_origin ON events ((data->>'server_task'))
    WHERE kind='mcp.created';
-- A verification task shares the original planning allowance. Retain even
-- failed attempts and cap the deadline of existing active assignments.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS plan_id text REFERENCES runs(id);
-- Verification branches keep their own queue and workspace. Their request
-- keys and task labels are unique at the point of submission in the parent.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS parent_session text
    REFERENCES sessions(id) CHECK (parent_session IS NULL OR (parent_session <> session_id AND plan_id IS NOT NULL));
ALTER TABLE runs ADD COLUMN IF NOT EXISTS followup boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX IF NOT EXISTS submitted_request ON runs
    (coalesce(parent_session,session_id),request_key);
CREATE UNIQUE INDEX IF NOT EXISTS assigned_label ON events
    ((data->'task'->>'plan_id'), (data->'task'->>'id'))
    WHERE kind='run.queued' AND data ? 'task';
UPDATE runs child SET plan_id=parent.id,
    deadline=CASE WHEN child.status IN ('queued','running','awaiting_approval')
        THEN least(child.deadline,parent.deadline) ELSE child.deadline END
    FROM events q JOIN runs parent ON parent.id=q.data->'task'->>'plan_id'
    WHERE q.run_id=child.id AND q.kind='run.queued' AND q.data ? 'task'
      AND child.plan_id IS NULL AND child.session_id=parent.session_id;
CREATE INDEX IF NOT EXISTS plan_members ON runs(plan_id) WHERE plan_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS waiting_run_deadlines ON runs (mode, deadline)
    WHERE status='awaiting_approval';

-- Reserve before dispatch. A lost response leaves its reservation in force.
CREATE TABLE IF NOT EXISTS model_attempts (
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    generation bigint NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    reserved integer NOT NULL CHECK (reserved > 0),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    dispatch_at timestamptz,
    finished_at timestamptz,
    tokens numeric CHECK (tokens >= 0 AND tokens=trunc(tokens)),
    CHECK (tokens IS NULL OR finished_at IS NOT NULL),
    CHECK (finished_at IS NULL OR dispatch_at IS NOT NULL),
    PRIMARY KEY (run_id, ordinal),
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);
DO $$
BEGIN
    CREATE POLICY settle_once ON model_attempts AS RESTRICTIVE FOR UPDATE
        USING (finished_at IS NULL) WITH CHECK (dispatch_at IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Reading events never consumes a result. A receipt is immutable and cannot
-- advance the session cursor or contend with a new run for an event number.
CREATE TABLE IF NOT EXISTS delivery_receipts (
    run_id text PRIMARY KEY,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    recipient text NOT NULL,
    event_id text NOT NULL REFERENCES events(id),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);
DO $$
BEGIN
    CREATE POLICY terminal_receipt ON delivery_receipts AS RESTRICTIVE FOR INSERT
        WITH CHECK (EXISTS (
            SELECT FROM events q JOIN events e ON e.run_id=q.run_id
                JOIN runs r ON r.id=q.run_id
             WHERE q.run_id=delivery_receipts.run_id AND q.kind='run.queued'
               AND q.data->>'recipient'=delivery_receipts.recipient
               AND e.id=delivery_receipts.event_id
               AND ((r.status='succeeded' AND e.kind='run.succeeded')
                 OR (r.status='failed' AND e.kind='run.failed')
                 OR (r.status='cancelled' AND e.kind IN (
                       'run.cancelled','approval.rejected','approval.expired')))
        ));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Only an explicit export produces a stored body. The event holds the
-- immutable reference. Removing a body must never remove its provenance.
CREATE TABLE IF NOT EXISTS artifacts (
    id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    run_id text NOT NULL,
    session_id text NOT NULL,
    event_id text NOT NULL UNIQUE REFERENCES events(id),
    ref jsonb NOT NULL,
    size integer NOT NULL CHECK (size BETWEEN 1 AND 49152),
    body bytea,
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp()+ interval '1 hour'),
    retired_at timestamptz,
    retired_by text CHECK (retired_by IS NULL OR retired_at IS NOT NULL),
    CHECK (ref->>'id'=id AND (ref->>'bytes')::integer=size),
    CHECK ((body IS NULL)=(retired_at IS NOT NULL)),
    CHECK (octet_length(body)=size AND encode(sha256(body),'hex')=ref->>'sha256'),
    UNIQUE (id,tenant_id,user_id),
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);
CREATE INDEX IF NOT EXISTS artifact_expiry ON artifacts(expires_at) WHERE retired_at IS NULL;
CREATE TABLE IF NOT EXISTS artifact_grants (
    id text NOT NULL,
    artifact_id text NOT NULL,
    PRIMARY KEY(artifact_id,id),
    classification text NOT NULL CHECK (classification='synthetic'),
    seconds integer NOT NULL CHECK (seconds BETWEEN 1 AND 3600),
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    viewer text NOT NULL,
    approved_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    revoked_by text,
    revoked_at timestamptz,
    CHECK ((revoked_by IS NULL)=(revoked_at IS NULL)),
    FOREIGN KEY (artifact_id,tenant_id,user_id) REFERENCES artifacts(id,tenant_id,user_id)
);
DO $$
BEGIN
    CREATE POLICY artifact_queue ON artifacts FOR SELECT TO polyagent_worker
        USING (retired_at IS NULL AND expires_at<=statement_timestamp());
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$
BEGIN
    CREATE POLICY retire_once ON artifacts AS RESTRICTIVE FOR UPDATE
        USING (retired_at IS NULL) WITH CHECK (retired_at IS NOT NULL AND body IS NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$
BEGIN
    CREATE POLICY revoke_once ON artifact_grants AS RESTRICTIVE FOR UPDATE
        USING (revoked_at IS NULL) WITH CHECK (revoked_at IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Separate from session events. Only the named reviewer can authorize a new
-- effect after the originating run has ended. The API never queues a resend.
CREATE TABLE IF NOT EXISTS submissions (
    id text PRIMARY KEY,
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    recipient text NOT NULL,
    original text REFERENCES submissions(id),
    intent jsonb NOT NULL,
    digest text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','expired','cancelled','unknown','applied','declined','not_sent')),
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp()+interval '5 minutes'),
    decided_by text,
    decided_at timestamptz,
    receipt jsonb,
    settled_at timestamptz,
    CHECK ((status IN ('pending','expired')) = (decided_at IS NULL)),
    CHECK ((status IN ('pending','expired')) = (decided_by IS NULL)),
    CHECK ((status IN ('applied','declined')) = (receipt IS NOT NULL)),
    CHECK ((status IN ('applied','declined','not_sent')) = (settled_at IS NOT NULL)),
    FOREIGN KEY (run_id, session_id, tenant_id, user_id)
        REFERENCES runs(id, session_id, tenant_id, user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS submission_source ON submissions(run_id)
    WHERE original IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS submission_compensation ON submissions(original)
    WHERE original IS NOT NULL AND status NOT IN ('cancelled','expired','not_sent');
CREATE UNIQUE INDEX IF NOT EXISTS unknown_submission ON submissions(tenant_id,user_id,recipient)
    WHERE status='unknown';
DO $$
BEGIN
    CREATE POLICY open_submission ON submissions AS RESTRICTIVE FOR UPDATE
        USING (status IN ('pending','unknown')) WITH CHECK (status<>'pending');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- A direct user upload creates a new, independently addressable revision.
CREATE TABLE IF NOT EXISTS memories (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    path text NOT NULL CHECK (path ~ '^/memories/[a-zA-Z0-9_-]{1,64}\.txt$'),
    version bigint NOT NULL CHECK (version > 0),
    content text NOT NULL CHECK (length(content) <= 8192),
    content_hash text NOT NULL,
    source_id text NOT NULL DEFAULT gen_random_uuid()::text,
    policy_version text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, user_id, path, version)
);

-- NULL distinguishes a historical attempt without recorded context.
ALTER TABLE model_attempts ADD COLUMN IF NOT EXISTS history_ids text[];
ALTER TABLE model_attempts
    ADD COLUMN IF NOT EXISTS policy_seq bigint,
    ADD COLUMN IF NOT EXISTS prompt_tokens numeric CHECK (prompt_tokens>=0 AND prompt_tokens=trunc(prompt_tokens)),
    ADD COLUMN IF NOT EXISTS completion_tokens numeric CHECK (completion_tokens>=0 AND completion_tokens=trunc(completion_tokens)),
    ADD COLUMN IF NOT EXISTS cached_tokens numeric CHECK (cached_tokens>=0 AND cached_tokens=trunc(cached_tokens)),
    ADD COLUMN IF NOT EXISTS invalid_detail boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS response_id_sha256 text
        CHECK (
            response_id_sha256 IS NULL
            OR (
                length(response_id_sha256)=64
                AND response_id_sha256 ~ '^[0-9a-f]{64}$'
                AND finished_at IS NOT NULL
            )
        );
CREATE INDEX IF NOT EXISTS model_attempts_response_id
    ON model_attempts (response_id_sha256, dispatch_at)
    WHERE response_id_sha256 IS NOT NULL;

-- Revisions and reviews are immutable. A retirement is another revision.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS retired boolean NOT NULL DEFAULT false;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS author text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS change_id text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS sources text[] NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS remote_tasks (
    id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    run_id text NOT NULL,
    session_id text NOT NULL,
    proposal jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id,tenant_id,user_id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id) REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS remote_steps (
    task text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    seq integer NOT NULL,
    kind text NOT NULL,
    data jsonb NOT NULL,
    binding text UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (task,seq),
    FOREIGN KEY (task,tenant_id,user_id) REFERENCES remote_tasks(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS remote_notices (
    task text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    seq integer NOT NULL,
    PRIMARY KEY(task,seq),
    FOREIGN KEY (task,tenant_id,user_id) REFERENCES remote_tasks(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS remote_reviews (
    task text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    digest text NOT NULL,
    reviewer text NOT NULL,
    approved boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(task,digest),
    FOREIGN KEY (task,tenant_id,user_id) REFERENCES remote_tasks(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS procedures (
    id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    author text NOT NULL,
    name text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    run_id text NOT NULL,
    session_id text NOT NULL,
    body jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (tenant_id,user_id,author,name,revision),
    UNIQUE (id,tenant_id,user_id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS procedure_trials (
    procedure_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    run_id text NOT NULL UNIQUE,
    session_id text NOT NULL,
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id),
    FOREIGN KEY (procedure_id,tenant_id,user_id) REFERENCES procedures(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS procedure_reviews (
    procedure_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    reviewer text NOT NULL,
    digest text NOT NULL,
    approved boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (procedure_id,tenant_id,user_id) REFERENCES procedures(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS memory_changes (
    id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    run_id text NOT NULL,
    session_id text NOT NULL,
    event_id text NOT NULL REFERENCES events(id),
    author text NOT NULL,
    policy bigint NOT NULL,
    handling text[] NOT NULL,
    proposal jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(id,tenant_id,user_id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS memory_decisions (
    change_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    reviewer text NOT NULL,
    accepted boolean NOT NULL,
    withdrawn text REFERENCES events(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(tenant_id,user_id,withdrawn),
    FOREIGN KEY(change_id,tenant_id,user_id) REFERENCES memory_changes(id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS result_shares (
    run_id text NOT NULL,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    id text NOT NULL,
    scope jsonb NOT NULL,
    digest text NOT NULL,
    approved_by text NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    revoked_by text,
    PRIMARY KEY (run_id,id),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS speech_turns (
    run_id text PRIMARY KEY,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    actor text NOT NULL,
    stream text NOT NULL,
    position bigint NOT NULL,
    observed bigint NOT NULL,
    playback jsonb,
    UNIQUE(tenant_id,user_id,actor,stream,position),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS visual_inputs (
    run_id text PRIMARY KEY,
    session_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    actor text NOT NULL,
    stream text NOT NULL,
    position bigint NOT NULL,
    observed bigint NOT NULL,
    pixels bytea,
    UNIQUE(tenant_id,user_id,actor,stream,position),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

CREATE TABLE IF NOT EXISTS schedules (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    actor text NOT NULL,
    revision bigint NOT NULL,
    envelope jsonb NOT NULL,
    source jsonb NOT NULL,
    labels text[] NOT NULL,
    policy_version bigint NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,user_id,actor,revision)
);

CREATE TABLE IF NOT EXISTS occurrences (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    actor text NOT NULL,
    revision bigint NOT NULL,
    slot integer NOT NULL,
    due bigint NOT NULL,
    decision text NOT NULL CHECK (decision IN ('held','skipped','expired','queued')),
    held boolean GENERATED ALWAYS AS (decision='held') STORED,
    run_id text REFERENCES runs(id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((decision='queued') = (run_id IS NOT NULL)),
    PRIMARY KEY (tenant_id,user_id,actor,revision,slot,held),
    FOREIGN KEY (tenant_id,user_id,actor,revision)
        REFERENCES schedules(tenant_id,user_id,actor,revision)
);

CREATE TABLE IF NOT EXISTS station_transfers (
    session_id text PRIMARY KEY,
    run_id text NOT NULL UNIQUE,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    operation text NOT NULL UNIQUE,
    approver text NOT NULL,
    cursor bigint NOT NULL CHECK (cursor > 0),
    receipt jsonb,
    sealed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (run_id,session_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);

-- The schema owner fences a session. Service roles cannot create or undo a stop.
CREATE TABLE IF NOT EXISTS emergency_stops (
    stop_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    stopped_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    operator_name text NOT NULL DEFAULT session_user,
    incident text NOT NULL,
    active_run text,
    prior_lease timestamptz,
    FOREIGN KEY (stop_id,tenant_id,user_id) REFERENCES sessions(id,tenant_id,user_id),
    FOREIGN KEY (active_run,stop_id,tenant_id,user_id)
        REFERENCES runs(id,session_id,tenant_id,user_id)
);
GRANT SELECT ON emergency_stops TO polyagent_api,polyagent_worker,polyagent_approver;

DO $$
DECLARE
    t text;
BEGIN
    -- Retain the ledger for operator reconciliation and worker cleanup. Deny
    -- normal session access even through direct event, grant and result paths.
    FOREACH t IN ARRAY ARRAY['sessions','runs','events','approvals','workspace_revisions',
        'workspace_branches','guests','pauses','previews','model_attempts','delivery_receipts',
        'artifacts','submissions','station_transfers','result_shares','remote_tasks',
        'speech_turns','visual_inputs']
    LOOP
        BEGIN
            EXECUTE format($policy$
                CREATE POLICY session_live ON %I AS RESTRICTIVE
                TO polyagent_api, polyagent_approver
                USING (NOT EXISTS (SELECT FROM emergency_stops e WHERE e.stop_id=%I.%I))
            $policy$,t,t,CASE WHEN t='sessions' THEN 'id' ELSE 'session_id' END);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END;
    END LOOP;
END $$;

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['emergency_stops', 'sessions', 'runs', 'events', 'approvals', 'memories','remote_tasks','remote_steps','remote_notices','remote_reviews','procedures','procedure_trials','procedure_reviews','memory_changes','memory_decisions', 'model_attempts', 'workspace_revisions', 'guests', 'delivery_receipts', 'previews', 'pauses', 'workspace_branches', 'submissions', 'artifacts', 'artifact_grants', 'station_transfers', 'result_shares','schedules','occurrences','visual_inputs','speech_turns']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        BEGIN
            EXECUTE format($policy$
                CREATE POLICY own_rows ON %I USING (
                    tenant_id = current_setting('app.tenant_id', true)
                    AND user_id = current_setting('app.user_id', true))
            $policy$, t);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END;
    END LOOP;
    BEGIN
        CREATE POLICY pending_revision ON approvals AS RESTRICTIVE FOR INSERT TO polyagent_approver
            WITH CHECK (EXISTS (
                SELECT FROM runs r WHERE r.id=approvals.run_id AND r.mode='agent'
                   AND r.status='awaiting_approval' AND r.approval_until=approvals.expires_at
                   AND NOT EXISTS (SELECT FROM pauses p WHERE p.run_id=r.id AND p.resumed_at IS NULL)
            ));
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    -- A trusted worker discovers tenant/user via the queue, then binds the
    -- transaction to that owner before accessing any session data.
    BEGIN
        CREATE POLICY queue_access ON runs TO polyagent_worker USING (true);
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    BEGIN
        CREATE POLICY repair_worker ON runs AS RESTRICTIVE FOR SELECT TO polyagent_worker
            USING (NOT repair OR current_setting('app.repair_worker', true) = 'v1');
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    BEGIN
        CREATE POLICY approval_view ON events AS RESTRICTIVE FOR SELECT TO polyagent_approver
            USING (kind IN ('approval.requested','input.requested','approval.revised','approval.granted','approval.rejected','approval.expired'));
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    BEGIN
        CREATE POLICY queue_insert ON runs AS RESTRICTIVE FOR INSERT TO polyagent_api
            WITH CHECK (status = 'queued' AND generation = 0);
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    BEGIN
        CREATE POLICY state_update ON runs AS RESTRICTIVE FOR UPDATE WITH CHECK (false);
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
    BEGIN
        CREATE POLICY event_writer ON events AS RESTRICTIVE FOR INSERT WITH CHECK (false);
    EXCEPTION WHEN duplicate_object THEN NULL;
    END;
END $$;

-- Apply these changes to existing service roles as well as new installations.
ALTER POLICY queue_insert ON runs WITH CHECK (
    status='queued' AND generation=0 AND background_approval IS NULL AND mcp_poll_at IS NULL AND mcp_cancel IS NULL);
ALTER POLICY approval_view ON events USING (
    kind IN ('approval.requested','input.requested','approval.revised','approval.granted','approval.rejected','approval.expired','run.resumed')
    OR (kind='limit.exceeded' AND data='{"error":"time_limit"}'::jsonb)
    OR (kind='run.failed' AND data='{"error":"time_limit","usage":null}'::jsonb
        AND actor=user_id));
CREATE UNIQUE INDEX IF NOT EXISTS limit_once ON events(run_id) WHERE kind='limit.exceeded';
ALTER POLICY state_update ON runs
USING (current_user <> 'polyagent_approver' OR (status='awaiting_approval'
    AND NOT EXISTS (SELECT FROM pauses p WHERE p.run_id=runs.id AND p.resumed_at IS NULL)))
WITH CHECK (
    CASE current_user
        WHEN 'polyagent_api' THEN status = 'cancelled'
        WHEN 'polyagent_approver' THEN status IN ('queued','cancelled')
            OR (status='failed' AND deadline <= clock_timestamp() AND deadline <= approval_until
                AND EXISTS (SELECT FROM events e WHERE e.run_id=runs.id AND e.kind='limit.exceeded')
                AND EXISTS (SELECT FROM events e WHERE e.run_id=runs.id AND e.kind='run.failed'))
        WHEN 'polyagent_worker' THEN status IN ('running','awaiting_approval','succeeded','failed')
            OR (status='queued' AND EXISTS (SELECT FROM pauses p WHERE p.run_id=runs.id
                AND p.confirmed_at IS NOT NULL AND p.resumed_at IS NULL))
            OR (status='queued' AND mcp_poll_at IS NOT NULL AND background_approval IS NULL
                AND EXISTS (SELECT FROM events e JOIN events t ON t.run_id=e.run_id
                    AND t.kind='tool.started' AND t.data->>'digest'=e.data->>'digest'
                    WHERE e.run_id=runs.id AND e.kind IN ('mcp.created','mcp.progress')
                    AND e.generation=runs.generation))
            OR (status='cancelled' AND mcp_cancel IS NOT NULL AND mcp_poll_at IS NOT NULL
                AND EXISTS (SELECT FROM events e WHERE e.run_id=runs.id AND e.kind='run.cancelled'))
            OR (status='queued' AND background_approval IS NULL AND EXISTS (
                SELECT FROM events e WHERE e.run_id=runs.id AND e.kind='command.returned'
                    AND e.generation=runs.generation))
            OR (status='cancelled' AND approval_until <= clock_timestamp() AND EXISTS (
                SELECT FROM events e WHERE e.run_id=runs.id AND e.kind='approval.expired'))
        ELSE false
    END);
ALTER POLICY event_writer ON events WITH CHECK (
    CASE current_user
        WHEN 'polyagent_api' THEN kind IN ('run.queued', 'run.cancelled', 'preview.read',
            'pause.requested', 'run.paused', 'run.resumed')
        WHEN 'polyagent_approver' THEN kind IN (
            'mcp.answer', 'mcp.decision', 'mcp.release', 'plan.controlled', 'plan.confirmed', 'task.reviewed', 'preview.granted', 'preview.revoked', 'terminal.input', 'input.answered', 'approval.revised', 'approval.granted', 'approval.rejected', 'approval.expired')
            OR (actor=user_id AND (
                    (kind='limit.exceeded' AND data='{"error":"time_limit"}'::jsonb)
                 OR (kind='run.failed' AND data='{"error":"time_limit","usage":null}'::jsonb))
                AND EXISTS (SELECT FROM runs r WHERE r.id=events.run_id
                    AND r.status='awaiting_approval' AND r.deadline <= r.approval_until
                    AND r.deadline <= clock_timestamp()))
        WHEN 'polyagent_worker' THEN kind IN (
            'run.paused', 'answer.deferred', 'preview.dispatch', 'preview.result', 'terminal.ready', 'terminal.output', 'terminal.dispatch', 'terminal.ack', 'terminal.withheld', 'terminal.cell',
            'hook.started', 'hook.checked', 'mcp.created', 'mcp.progress', 'mcp.sampling', 'mcp.sample', 'mcp.prompt', 'mcp.sending', 'mcp.sent', 'policy.model', 'model.overload', 'context.compacted', 'model.partial', 'run.claimed', 'approval.requested', 'input.requested', 'tool.started', 'tool.completed', 'command.returned', 'run.succeeded', 'run.failed', 'limit.exceeded')
            OR (kind='approval.expired' AND EXISTS (
                SELECT FROM approvals a WHERE a.id=events.data->>'id' AND a.run_id=events.run_id
                  AND a.digest=events.data->>'digest' AND a.expires_at <= clock_timestamp()))
        ELSE false
    END);

GRANT USAGE ON SCHEMA polyagent TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT SELECT ON result_shares TO polyagent_api, polyagent_approver;
GRANT INSERT, UPDATE(revoked_at,revoked_by) ON result_shares TO polyagent_approver;
GRANT SELECT ON station_transfers TO polyagent_api, polyagent_approver;
GRANT INSERT, UPDATE(receipt) ON station_transfers TO polyagent_approver;
GRANT SELECT ON sessions, runs, approvals, events TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT UPDATE(seq) ON sessions TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT INSERT ON events TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT INSERT ON sessions, runs, memories TO polyagent_api;
GRANT SELECT ON pauses TO polyagent_api, polyagent_worker, polyagent_approver;
GRANT INSERT ON pauses TO polyagent_api;
GRANT UPDATE(confirmed_at,resumed_at) ON pauses TO polyagent_api;
GRANT UPDATE(confirmed_at) ON pauses TO polyagent_worker;
GRANT SELECT ON previews TO polyagent_api, polyagent_worker;
GRANT INSERT ON previews TO polyagent_approver;
GRANT UPDATE(request_id,requested_at,revoked_at,body) ON previews TO polyagent_api;
GRANT UPDATE(dispatched,answered,status,body) ON previews TO polyagent_worker;
GRANT SELECT ON artifacts,artifact_grants TO polyagent_api;
GRANT SELECT(id,tenant_id,user_id,run_id,session_id,event_id,ref,size,expires_at,retired_at)
    ON artifacts TO polyagent_worker,polyagent_approver;
GRANT INSERT ON artifacts TO polyagent_worker;
GRANT UPDATE(retired_by) ON artifacts TO polyagent_approver;
GRANT UPDATE(body,retired_at) ON artifacts TO polyagent_worker,polyagent_approver;
GRANT SELECT,INSERT,UPDATE(revoked_by,revoked_at) ON artifact_grants TO polyagent_approver;
GRANT SELECT, INSERT, UPDATE(status,decided_by,decided_at,receipt,settled_at) ON submissions
    TO polyagent_approver;
GRANT SELECT, INSERT, UPDATE(playback) ON speech_turns TO polyagent_api;
GRANT INSERT ON visual_inputs TO polyagent_api;
GRANT SELECT (run_id,actor,stream,position,observed) ON visual_inputs TO polyagent_api;
GRANT SELECT (run_id) ON visual_inputs TO polyagent_approver;
GRANT SELECT ON visual_inputs TO polyagent_worker;
GRANT UPDATE (pixels) ON visual_inputs TO polyagent_api,polyagent_worker,polyagent_approver;
GRANT SELECT, INSERT ON delivery_receipts, workspace_branches, schedules, occurrences TO polyagent_api;
GRANT UPDATE(status, worker, lease_until) ON runs TO polyagent_api, polyagent_worker;
GRANT UPDATE(status) ON runs TO polyagent_approver;
GRANT UPDATE(background_approval) ON runs TO polyagent_approver, polyagent_worker;
GRANT UPDATE(generation, approval_until, deadline, followup, mcp_poll_at, mcp_cancel) ON runs TO polyagent_worker;
GRANT SELECT ON model_attempts TO polyagent_api, polyagent_worker;
GRANT INSERT, UPDATE(dispatch_at, finished_at, tokens, prompt_tokens, completion_tokens, cached_tokens, invalid_detail, response_id_sha256) ON model_attempts TO polyagent_worker;
GRANT INSERT ON approvals TO polyagent_worker, polyagent_approver;
GRANT SELECT, INSERT, UPDATE(released_at,last_check,reading,terminal_until) ON guests TO polyagent_worker;
GRANT SELECT(session_id,run_id,tenant_id,user_id,call_id,released_at,terminal_until) ON guests TO polyagent_api;
GRANT SELECT, INSERT ON workspace_revisions TO polyagent_api, polyagent_worker;
GRANT SELECT(session_id, version, digest, tenant_id, user_id) ON workspace_revisions
    TO polyagent_approver;
GRANT SELECT ON memories TO polyagent_api, polyagent_worker;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS handling text[] NOT NULL DEFAULT '{}';
GRANT SELECT,INSERT ON remote_tasks,remote_steps,remote_notices TO polyagent_api;
GRANT SELECT ON remote_reviews TO polyagent_api;
GRANT INSERT ON remote_reviews TO polyagent_approver;
GRANT SELECT,INSERT ON procedures,procedure_trials,memory_changes TO polyagent_api;
GRANT SELECT ON procedure_reviews TO polyagent_api;
GRANT INSERT ON procedure_reviews TO polyagent_approver;
GRANT SELECT ON memory_decisions TO polyagent_api,polyagent_worker;
GRANT INSERT ON memory_decisions TO polyagent_approver;
GRANT SELECT(path, version, tenant_id, user_id, handling, retired) ON memories TO polyagent_approver;

-- Empty until the operator sets limits. The queue worker already sees all
-- run headers. Only its trigger can count across owners on an API insert.
CREATE TABLE IF NOT EXISTS admission_limits (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    per_tenant integer NOT NULL CHECK (per_tenant>=0),
    agent integer NOT NULL CHECK (agent>=0),
    local_runs integer NOT NULL CHECK (local_runs>=0),
    demo integer NOT NULL CHECK (demo>=0)
);
ALTER TABLE admission_limits ADD COLUMN IF NOT EXISTS per_owner integer CHECK (per_owner>=0);
CREATE INDEX IF NOT EXISTS pending_tenant ON runs(tenant_id)
    WHERE status IN ('queued','running','awaiting_approval');
CREATE INDEX IF NOT EXISTS pending_mode ON runs(mode)
    WHERE status IN ('queued','running','awaiting_approval');
GRANT SELECT ON admission_limits TO polyagent_worker;
-- Confine schema creation to this migration transaction.
GRANT CREATE ON SCHEMA polyagent TO polyagent_worker;
SET LOCAL ROLE polyagent_worker;
CREATE OR REPLACE FUNCTION polyagent.check_admission() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    prior_visibility text;
    caps polyagent.admission_limits%ROWTYPE;
    pool integer;
    occupied record;
BEGIN
    IF TG_RELID <> 'polyagent.runs'::regclass THEN
        RAISE EXCEPTION 'Unexpected admission source';
    END IF;
    IF TG_OP='UPDATE' AND OLD.status IN ('queued','running','awaiting_approval') THEN
        RETURN NULL;
    END IF;
    IF row_security_active('polyagent.admission_limits') THEN
        RAISE EXCEPTION 'Admission settings may be filtered';
    END IF;
    SELECT * INTO caps FROM polyagent.admission_limits;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Admission requires READ COMMITTED';
    END IF;
    -- An owner-only view can still include the new run and omit earlier
    -- admissions. Require the full queue grant and reject additional filters.
    IF NOT EXISTS (SELECT FROM pg_policies WHERE schemaname='polyagent' AND tablename='runs'
             AND policyname='queue_access' AND permissive='PERMISSIVE' AND cmd IN ('ALL','SELECT')
             AND current_user=ANY(roles) AND qual='true')
       -- Only the shipped compatibility filter becomes transparent when
       -- counting. Reject a replacement even under the same name.
       OR NOT EXISTS (SELECT FROM pg_policies WHERE schemaname='polyagent' AND tablename='runs'
             AND policyname='repair_worker' AND permissive='RESTRICTIVE' AND cmd='SELECT'
             AND roles=ARRAY[current_user]::name[]
             AND qual=$policy$((NOT repair) OR (current_setting('app.repair_worker'::text, true) = 'v1'::text))$policy$)
       OR EXISTS (SELECT FROM pg_policies WHERE schemaname='polyagent' AND tablename='runs'
             AND policyname<>'repair_worker'
             AND permissive='RESTRICTIVE' AND cmd IN ('ALL','SELECT')
             AND ('public'=ANY(roles) OR EXISTS (
                 SELECT FROM pg_roles WHERE rolname=ANY(roles) AND pg_has_role(oid,'USAGE')))) THEN
        RAISE EXCEPTION 'Incomplete admission visibility';
    END IF;
    pool := CASE NEW.mode WHEN 'agent' THEN caps.agent WHEN 'local' THEN caps.local_runs
                          WHEN 'demo' THEN caps.demo END;
    -- Every contender holds the same pair in the same order through commit.
    -- Separate volatile queries see both this insert and earlier winners.
    PERFORM pg_advisory_xact_lock(hashtext('polyagent.admission.tenant'), hashtext(NEW.tenant_id));
    PERFORM pg_advisory_xact_lock(hashtext('polyagent.admission.mode'), hashtext(NEW.mode));
    prior_visibility := current_setting('app.repair_worker', true);
    PERFORM set_config('app.repair_worker', 'v1', true);
    SELECT count(*) AS tenant, count(*) FILTER (WHERE user_id=NEW.user_id) AS owner
        INTO occupied FROM polyagent.runs WHERE tenant_id=NEW.tenant_id
        AND status IN ('queued','running','awaiting_approval');
    IF occupied.tenant > caps.per_tenant
       OR (caps.per_owner IS NOT NULL AND occupied.owner > caps.per_owner)
       OR (SELECT count(*) FROM polyagent.runs WHERE mode=NEW.mode
          AND status IN ('queued','running','awaiting_approval')) > pool THEN
        RAISE EXCEPTION 'queue_full' USING ERRCODE='PA001';
    END IF;
    PERFORM set_config('app.repair_worker', prior_visibility, true);
    RETURN NULL;
END $$;
REVOKE EXECUTE ON FUNCTION polyagent.check_admission() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION polyagent.check_admission() TO SESSION_USER;
RESET ROLE;
REVOKE CREATE ON SCHEMA polyagent FROM polyagent_worker;
CREATE OR REPLACE TRIGGER enforce_admission AFTER INSERT OR UPDATE OF status ON runs
    FOR EACH ROW WHEN (NEW.status IN ('queued','running','awaiting_approval'))
    EXECUTE FUNCTION check_admission();

-- Both writes and the state transition must be visible at commit. This also
-- covers a direct role inserting one event and omitting the other two writes.
CREATE OR REPLACE FUNCTION check_limit_failure() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, polyagent, pg_temp AS $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM runs r
        JOIN events l ON l.run_id=r.id AND l.kind='limit.exceeded'
        JOIN events f ON f.run_id=r.id AND f.kind='run.failed' AND f.seq=l.seq+1
        WHERE r.id=NEW.run_id AND r.status='failed'
          AND f.data->>'error'=l.data->>'error'
    ) THEN
        RAISE EXCEPTION 'Incomplete limit failure' USING ERRCODE='check_violation';
    END IF;
    RETURN NULL;
END $$;
DO $$
BEGIN
    CREATE CONSTRAINT TRIGGER complete_limit_failure AFTER INSERT ON events
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (NEW.kind='limit.exceeded' OR (NEW.kind='run.failed'
              AND NEW.data->>'error' IN ('request_limit','token_limit','time_limit')))
        EXECUTE FUNCTION check_limit_failure();
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
