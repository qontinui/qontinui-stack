-- qworld fixture: coord_wu_authored_at_02
-- Schema-only DDL for the case's scope tables and their declared FK parents, at the case's
-- down_revision. It holds no rows, so it carries no production value.
--   qontinui-web sha      : 0f7d50049aa6ade36a63cb35e80dc049035cf29c (origin/main, 2026-12-08)
--   alembic revision      : devconn_inst_01_device_connections_instance   (public.alembic_version read back: devconn_inst_01_device_connections_instance)
--   migrator image        : qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b
--                           sha256:3c299ee0f929ce0fc775139adc2e3f4c0193ed41d72f80bed9a8055626751736
--                           run as: alembic upgrade devconn_inst_01_device_connections_instance   (entrypoint overridden; /app)
--   server                : PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1) (pgvector/pgvector:pg16)
--   dumped by             : pg_dump (PostgreSQL) 17.11 (Debian 17.11-0+deb13u1), --schema-only --no-owner --no-privileges
--   scope tables          : coord.work_units
--   FK parents added      : none
-- Post-processing: removed \restrict/\unrestrict (random key), SET transaction_timeout (PG17-only),
-- and per-column SET (pg_attver=N) (a server-assigned, build-history-dependent column option of this
-- PG 16.16 build). Added CREATE SCHEMA IF NOT EXISTS for: coord 
-- Rebuild: _build/pgserver.sh start; _build/migrate_to.sh base_devconn_inst_01 devconn_inst_01_device_connections_instance; _build/build_fixtures.sh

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
    owner_actor_key text,
    owner_agent_session_id uuid,
    vet_state text,
    vet_checked_at timestamp with time zone,
    authored_at timestamp with time zone,
    derive_checked_at timestamp with time zone,
    CONSTRAINT work_units_vet_state_check CHECK (((vet_state IS NULL) OR (vet_state = ANY (ARRAY['none'::text, 'fresh'::text, 'moved'::text, 'gone'::text]))))
);


--
-- Name: COLUMN work_units.owner_agent_session_id; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.work_units.owner_agent_session_id IS 'Claude Code session UUID owning this work unit (the id space keying coord.agent_sessions, NOT coord.sessions.id). Server-stamped from the verified auth context, never caller-supplied. Finest tier of the separation-of-duties ladder, below owner_actor_key. Nullable and DELIBERATELY NEVER BACKFILLED: the only retroactive fill is the (device,tenant) -> most-recent-session heuristic coord explicitly refuses as naming the wrong parent under concurrency. NULL means unknown, not no-session, and lands on the ladder tier that refuses.';


--
-- Name: COLUMN work_units.vet_state; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.work_units.vet_state IS 'DERIVED — written only by coord''s vet re-verify worker. none|fresh|moved|gone, or NULL for never-checked. NULL and none are DISTINCT: none means checked with an empty manifest. Only a positively observed moved/gone withholds ready.';


--
-- Name: COLUMN work_units.vet_checked_at; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.work_units.vet_checked_at IS 'DERIVED — when the re-verify worker last produced a verdict for this unit; lets a reader tell a fresh verdict from a stale one';


--
-- Name: COLUMN work_units.derive_checked_at; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.work_units.derive_checked_at IS 'Stamped by coord''s derive worker each time it evaluates this unit, so the derive sweep can rotate through units that nothing else touches, independent of updated_at. NULL = never evaluated by the derive worker (the rotation reaches these first). Plan 2026-09-12-admin-coord-plans-shows-a-rotating-3-minute-slice-so-plans-get-lost.';


--
-- Name: work_units work_units_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.work_units
    ADD CONSTRAINT work_units_pkey PRIMARY KEY (id);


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
-- Name: idx_work_units_tenant_vet_state; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_work_units_tenant_vet_state ON coord.work_units USING btree (tenant_id, vet_state) WHERE (vet_state IS NOT NULL);


--
-- Name: ix_coord_work_units_derive_checked_at; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX ix_coord_work_units_derive_checked_at ON coord.work_units USING btree (derive_checked_at NULLS FIRST);


--
-- Name: ix_coord_work_units_tenant_authored_slug; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX ix_coord_work_units_tenant_authored_slug ON coord.work_units USING btree (tenant_id, authored_at DESC NULLS LAST, slug);


--
-- PostgreSQL database dump complete
--

