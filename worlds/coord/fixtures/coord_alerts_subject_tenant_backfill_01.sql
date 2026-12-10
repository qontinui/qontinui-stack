-- qworld fixture: coord_alerts_subject_tenant_backfill_01
-- Schema-only DDL for the case's scope tables and their declared FK parents, at the case's
-- down_revision. It holds no rows, so it carries no production value.
--   qontinui-web sha      : 0f7d50049aa6ade36a63cb35e80dc049035cf29c (origin/main, 2026-12-08)
--   alembic revision      : tagpurge_01_phantom_tag_branch_rows   (public.alembic_version read back: tagpurge_01_phantom_tag_branch_rows)
--   migrator image        : qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b
--                           sha256:3c299ee0f929ce0fc775139adc2e3f4c0193ed41d72f80bed9a8055626751736
--                           run as: alembic upgrade tagpurge_01_phantom_tag_branch_rows   (entrypoint overridden; /app)
--   server                : PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1) (pgvector/pgvector:pg16)
--   dumped by             : pg_dump (PostgreSQL) 17.11 (Debian 17.11-0+deb13u1), --schema-only --no-owner --no-privileges
--   scope tables          : coord.alerts coord.gates coord.work_units coord.tenants coord.devices coord.tenant_devices
--   FK parents added      : coord.agent_sessions auth.users
-- Post-processing: removed \restrict/\unrestrict (random key), SET transaction_timeout (PG17-only),
-- and per-column SET (pg_attver=N) (a server-assigned, build-history-dependent column option of this
-- PG 16.16 build). Added CREATE SCHEMA IF NOT EXISTS for: auth coord 
-- Rebuild: _build/pgserver.sh start; _build/migrate_to.sh base_tagpurge_01 tagpurge_01_phantom_tag_branch_rows; _build/build_fixtures.sh

CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS coord;

--
-- PostgreSQL database dump
--



SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: users; Type: TABLE; Schema: auth; Owner: -
--

CREATE TABLE auth.users (
    username character varying NOT NULL,
    full_name character varying,
    is_beta boolean NOT NULL,
    created_at timestamp without time zone NOT NULL,
    updated_at timestamp without time zone NOT NULL,
    company character varying,
    phone character varying,
    avatar_url character varying,
    email_verification_token character varying,
    subscription_tier character varying NOT NULL,
    login_count integer NOT NULL,
    remember_me_usage_count integer NOT NULL,
    last_login_at timestamp without time zone,
    last_device_fingerprint text,
    automation_streaming_enabled boolean NOT NULL,
    automation_sessions_limit integer,
    automation_sessions_used integer NOT NULL,
    automation_sessions_reset_at timestamp with time zone,
    id uuid NOT NULL,
    email character varying(320) NOT NULL,
    is_active boolean NOT NULL,
    is_superuser boolean NOT NULL,
    is_verified boolean NOT NULL,
    preferences jsonb,
    cognito_sub character varying,
    github_user_id character varying,
    github_login character varying
);


--
-- Name: COLUMN users.preferences; Type: COMMENT; Schema: auth; Owner: -
--

COMMENT ON COLUMN auth.users.preferences IS 'User preferences (product_mode, theme, etc.)';


--
-- Name: agent_sessions; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.agent_sessions (
    id uuid NOT NULL,
    user_id uuid,
    first_seen timestamp with time zone DEFAULT now() NOT NULL,
    last_seen timestamp with time zone DEFAULT now() NOT NULL,
    device_id uuid,
    label text,
    closed_at timestamp with time zone,
    derived_name text,
    search_text text
);


--
-- Name: alerts; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.alerts (
    id bigint NOT NULL,
    alert_key text NOT NULL,
    severity text NOT NULL,
    kind text NOT NULL,
    device_id uuid,
    summary text NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    occurrences integer DEFAULT 1 NOT NULL,
    resolved_at timestamp with time zone,
    page_due_at timestamp with time zone,
    paged_at timestamp with time zone,
    tenant_id uuid,
    resolution_action text,
    resolution_by uuid,
    CONSTRAINT alerts_severity_chk CHECK ((severity = ANY (ARRAY['info'::text, 'warning'::text, 'critical'::text])))
);


--
-- Name: alerts_id_seq; Type: SEQUENCE; Schema: coord; Owner: -
--

CREATE SEQUENCE coord.alerts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: alerts_id_seq; Type: SEQUENCE OWNED BY; Schema: coord; Owner: -
--

ALTER SEQUENCE coord.alerts_id_seq OWNED BY coord.alerts.id;


--
-- Name: devices; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.devices (
    device_id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id uuid,
    name text NOT NULL,
    hostname text NOT NULL,
    os text,
    os_version text,
    port integer,
    capability_coord_target boolean DEFAULT false NOT NULL,
    capability_user_paired boolean DEFAULT false NOT NULL,
    capability_web_controlled boolean DEFAULT false NOT NULL,
    capabilities jsonb DEFAULT '[]'::jsonb NOT NULL,
    state text DEFAULT 'healthy'::text NOT NULL,
    state_changed_at timestamp with time zone DEFAULT now() NOT NULL,
    health_url text,
    last_probe_at timestamp with time zone,
    last_probe_ok boolean,
    consecutive_failures integer DEFAULT 0 NOT NULL,
    derived_status text DEFAULT 'offline'::text NOT NULL,
    ui_error jsonb,
    recent_crash jsonb,
    restate_enabled boolean DEFAULT false NOT NULL,
    restate_healthy boolean DEFAULT false NOT NULL,
    ws_session_id bigint,
    ws_connected_at timestamp with time zone,
    role text,
    cpu_cores integer,
    memory_gb integer,
    disk_total_gb bigint,
    disk_reserved_gb bigint DEFAULT 0 NOT NULL,
    max_concurrent_agents integer,
    max_concurrent_builds integer,
    budget_updated_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone,
    last_heartbeat timestamp with time zone,
    paired_at timestamp with time zone,
    last_ip_address text,
    last_user_agent text,
    agent_session_id uuid,
    tenant_id uuid NOT NULL,
    claude_code_available boolean DEFAULT false NOT NULL,
    ci_runner_labels text[],
    ci_runner_status text DEFAULT 'offline'::text,
    ci_runner_last_job_at timestamp with time zone,
    capture_preview_count bigint DEFAULT 0 NOT NULL,
    monitor_crop_count bigint DEFAULT 0 NOT NULL,
    last_capture_fallback_at timestamp with time zone,
    renderer_memory_bytes bigint DEFAULT 0 NOT NULL,
    renderer_reload_total bigint DEFAULT 0 NOT NULL,
    renderer_reload_storming boolean DEFAULT false NOT NULL,
    CONSTRAINT devices_role_chk CHECK (((role IS NULL) OR (role = ANY (ARRAY['agent'::text, 'build'::text, 'cache'::text, 'coord'::text])))),
    CONSTRAINT devices_state_chk CHECK ((state = ANY (ARRAY['healthy'::text, 'degraded'::text, 'partitioned'::text, 'abandoned'::text])))
);


--
-- Name: COLUMN devices.user_id; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.devices.user_id IS 'Owning user when paired; NULL for system devices (coord-only registration).';


--
-- Name: gates; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.gates (
    gate_id uuid DEFAULT gen_random_uuid() NOT NULL,
    claim_kind text,
    resource_key text,
    phase_name text,
    predicate jsonb NOT NULL,
    verdict text DEFAULT 'open'::text NOT NULL,
    verdict_reason text,
    continuation_spawn jsonb,
    registered_by uuid,
    tenant_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    evaluated_at timestamp with time zone,
    cleared_at timestamp with time zone,
    condition_met_since timestamp with time zone,
    muted boolean DEFAULT false NOT NULL,
    snoozed_until timestamp with time zone,
    clearance_audience text DEFAULT 'operator'::text NOT NULL,
    continuation_dispatched_at timestamp with time zone,
    continuation_dispatched_payload jsonb,
    continuation_consumed_at timestamp with time zone,
    continuation_consumed_by uuid,
    continuation_cancelled_at timestamp with time zone,
    continuation_cancelled_by text,
    continuation_cancel_reason text,
    continuation_consumed_outcome text,
    work_unit_id uuid,
    archived_at timestamp with time zone,
    reaped_reason text,
    reaped_by text,
    expires_at timestamp with time zone,
    progress_basis text,
    progress_current double precision,
    progress_target double precision,
    progress_unit text,
    progress_fraction double precision,
    progress_eta timestamp with time zone,
    progress_eta_confidence text,
    progress_computed_at timestamp with time zone,
    shadow_reap_signal text,
    shadow_reap_at timestamp with time zone,
    CONSTRAINT ck_gates_anchor CHECK ((((claim_kind IS NOT NULL) AND (resource_key IS NOT NULL) AND (work_unit_id IS NULL) AND (phase_name IS NULL)) OR ((claim_kind IS NULL) AND (resource_key IS NULL) AND (work_unit_id IS NOT NULL) AND (phase_name IS NOT NULL)))),
    CONSTRAINT coord_gates_clearance_audience_check CHECK ((clearance_audience = ANY (ARRAY['operator'::text, 'agent'::text]))),
    CONSTRAINT gates_verdict_check CHECK ((verdict = ANY (ARRAY['open'::text, 'cleared'::text, 'failed'::text, 'misconfigured'::text])))
);


--
-- Name: tenant_devices; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.tenant_devices (
    tenant_id uuid NOT NULL,
    device_id uuid NOT NULL,
    paired_by_user_id uuid,
    paired_at timestamp with time zone DEFAULT now() NOT NULL,
    last_active_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: tenants; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.tenants (
    tenant_id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug text NOT NULL,
    display_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: work_units; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.work_units (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug text NOT NULL,
    tenant_id uuid,
    status text NOT NULL,
    title text,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    owner_actor_key text
);


--
-- Name: alerts id; Type: DEFAULT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.alerts ALTER COLUMN id SET DEFAULT nextval('coord.alerts_id_seq'::regclass);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: auth; Owner: -
--

ALTER TABLE ONLY auth.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);


--
-- Name: agent_sessions agent_sessions_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.agent_sessions
    ADD CONSTRAINT agent_sessions_pkey PRIMARY KEY (id);


--
-- Name: alerts alerts_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.alerts
    ADD CONSTRAINT alerts_pkey PRIMARY KEY (id);


--
-- Name: devices devices_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.devices
    ADD CONSTRAINT devices_pkey PRIMARY KEY (device_id);


--
-- Name: gates gates_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.gates
    ADD CONSTRAINT gates_pkey PRIMARY KEY (gate_id);


--
-- Name: tenant_devices tenant_devices_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.tenant_devices
    ADD CONSTRAINT tenant_devices_pkey PRIMARY KEY (tenant_id, device_id);


--
-- Name: tenants tenants_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.tenants
    ADD CONSTRAINT tenants_pkey PRIMARY KEY (tenant_id);


--
-- Name: tenants tenants_slug_key; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.tenants
    ADD CONSTRAINT tenants_slug_key UNIQUE (slug);


--
-- Name: work_units work_units_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.work_units
    ADD CONSTRAINT work_units_pkey PRIMARY KEY (id);


--
-- Name: ix_auth_users_cognito_sub; Type: INDEX; Schema: auth; Owner: -
--

CREATE UNIQUE INDEX ix_auth_users_cognito_sub ON auth.users USING btree (cognito_sub);


--
-- Name: ix_auth_users_github_user_id; Type: INDEX; Schema: auth; Owner: -
--

CREATE INDEX ix_auth_users_github_user_id ON auth.users USING btree (github_user_id);


--
-- Name: ix_users_automation_streaming_enabled; Type: INDEX; Schema: auth; Owner: -
--

CREATE INDEX ix_users_automation_streaming_enabled ON auth.users USING btree (automation_streaming_enabled);


--
-- Name: ix_users_email; Type: INDEX; Schema: auth; Owner: -
--

CREATE UNIQUE INDEX ix_users_email ON auth.users USING btree (email);


--
-- Name: ix_users_last_login_at; Type: INDEX; Schema: auth; Owner: -
--

CREATE INDEX ix_users_last_login_at ON auth.users USING btree (last_login_at);


--
-- Name: ix_users_username; Type: INDEX; Schema: auth; Owner: -
--

CREATE UNIQUE INDEX ix_users_username ON auth.users USING btree (username);


--
-- Name: devices_hostname_idx; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX devices_hostname_idx ON coord.devices USING btree (hostname);


--
-- Name: devices_last_heartbeat_idx; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX devices_last_heartbeat_idx ON coord.devices USING btree (last_heartbeat);


--
-- Name: devices_state_idx; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX devices_state_idx ON coord.devices USING btree (state);


--
-- Name: devices_user_id_idx; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX devices_user_id_idx ON coord.devices USING btree (user_id) WHERE (user_id IS NOT NULL);


--
-- Name: devices_user_paired_idx; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX devices_user_paired_idx ON coord.devices USING btree (user_id, capability_user_paired) WHERE (capability_user_paired = true);


--
-- Name: idx_agent_sessions_derived_name; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_sessions_derived_name ON coord.agent_sessions USING btree (derived_name);


--
-- Name: idx_agent_sessions_device; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_sessions_device ON coord.agent_sessions USING btree (device_id);


--
-- Name: idx_agent_sessions_fts; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_sessions_fts ON coord.agent_sessions USING gin (to_tsvector('english'::regconfig, ((((COALESCE(label, ''::text) || ' '::text) || COALESCE(derived_name, ''::text)) || ' '::text) || COALESCE(search_text, ''::text))));


--
-- Name: idx_agent_sessions_live; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_sessions_live ON coord.agent_sessions USING btree (last_seen DESC) WHERE (closed_at IS NULL);


--
-- Name: idx_agent_sessions_user; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_sessions_user ON coord.agent_sessions USING btree (user_id);


--
-- Name: idx_alerts_active_severity; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_alerts_active_severity ON coord.alerts USING btree (severity, last_seen_at) WHERE (resolved_at IS NULL);


--
-- Name: idx_alerts_machine; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_alerts_machine ON coord.alerts USING btree (device_id) WHERE (device_id IS NOT NULL);


--
-- Name: idx_alerts_tenant_id; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_alerts_tenant_id ON coord.alerts USING btree (tenant_id) WHERE (tenant_id IS NOT NULL);


--
-- Name: idx_devices_agent_session; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_devices_agent_session ON coord.devices USING btree (agent_session_id) WHERE (agent_session_id IS NOT NULL);


--
-- Name: idx_devices_ci_runner_status; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_devices_ci_runner_status ON coord.devices USING btree (ci_runner_status) WHERE (ci_runner_status IS NOT NULL);


--
-- Name: idx_devices_claude_capable; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_devices_claude_capable ON coord.devices USING btree (tenant_id, last_seen_at DESC) WHERE (claude_code_available = true);


--
-- Name: idx_devices_tenant_id; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_devices_tenant_id ON coord.devices USING btree (tenant_id);


--
-- Name: idx_gates_claim; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_gates_claim ON coord.gates USING btree (claim_kind, resource_key) WHERE (claim_kind IS NOT NULL);


--
-- Name: idx_gates_live; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_gates_live ON coord.gates USING btree (tenant_id) WHERE (archived_at IS NULL);


--
-- Name: idx_gates_open; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_gates_open ON coord.gates USING btree (verdict) WHERE (verdict = 'open'::text);


--
-- Name: idx_gates_shadow_reap; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_gates_shadow_reap ON coord.gates USING btree (tenant_id) WHERE (shadow_reap_signal IS NOT NULL);


--
-- Name: idx_gates_work_unit_anchor; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_gates_work_unit_anchor ON coord.gates USING btree (work_unit_id, phase_name) WHERE (work_unit_id IS NOT NULL);


--
-- Name: idx_tenant_devices_device; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_tenant_devices_device ON coord.tenant_devices USING btree (device_id);


--
-- Name: idx_work_units_owner_actor; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_work_units_owner_actor ON coord.work_units USING btree (tenant_id, owner_actor_key);


--
-- Name: idx_work_units_slug; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX idx_work_units_slug ON coord.work_units USING btree (slug) WHERE (slug IS NOT NULL);


--
-- Name: idx_work_units_tenant; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_work_units_tenant ON coord.work_units USING btree (tenant_id);


--
-- Name: ix_gates_continuation_pending; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX ix_gates_continuation_pending ON coord.gates USING btree (continuation_dispatched_at) WHERE ((continuation_dispatched_at IS NOT NULL) AND (continuation_consumed_at IS NULL));


--
-- Name: uq_alerts_active_key; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX uq_alerts_active_key ON coord.alerts USING btree (alert_key) WHERE (resolved_at IS NULL);


--
-- Name: agent_sessions agent_sessions_device_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.agent_sessions
    ADD CONSTRAINT agent_sessions_device_id_fkey FOREIGN KEY (device_id) REFERENCES coord.devices(device_id);


--
-- Name: agent_sessions agent_sessions_user_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.agent_sessions
    ADD CONSTRAINT agent_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES auth.users(id);


--
-- Name: alerts alerts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.alerts
    ADD CONSTRAINT alerts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES coord.tenants(tenant_id) ON DELETE SET NULL;


--
-- Name: devices devices_agent_session_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.devices
    ADD CONSTRAINT devices_agent_session_id_fkey FOREIGN KEY (agent_session_id) REFERENCES coord.agent_sessions(id) ON DELETE SET NULL;


--
-- Name: devices devices_tenant_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.devices
    ADD CONSTRAINT devices_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES coord.tenants(tenant_id) ON DELETE RESTRICT;


--
-- Name: devices devices_user_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.devices
    ADD CONSTRAINT devices_user_id_fkey FOREIGN KEY (user_id) REFERENCES auth.users(id) ON DELETE SET NULL;


--
-- Name: tenant_devices tenant_devices_device_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.tenant_devices
    ADD CONSTRAINT tenant_devices_device_id_fkey FOREIGN KEY (device_id) REFERENCES coord.devices(device_id) ON DELETE CASCADE;


--
-- Name: tenant_devices tenant_devices_tenant_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.tenant_devices
    ADD CONSTRAINT tenant_devices_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES coord.tenants(tenant_id) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--

