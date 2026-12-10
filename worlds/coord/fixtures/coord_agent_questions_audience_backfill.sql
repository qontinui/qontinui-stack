-- qworld fixture: coord_agent_questions_audience_backfill
-- Schema-only DDL for the case's scope tables and their declared FK parents, at the case's
-- down_revision. It holds no rows, so it carries no production value.
--   qontinui-web sha      : 0f7d50049aa6ade36a63cb35e80dc049035cf29c (origin/main, 2026-12-08)
--   alembic revision      : require_review_cols_01   (public.alembic_version read back: require_review_cols_01)
--   migrator image        : qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b
--                           sha256:3c299ee0f929ce0fc775139adc2e3f4c0193ed41d72f80bed9a8055626751736
--                           run as: alembic upgrade require_review_cols_01   (entrypoint overridden; /app)
--   server                : PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1) (pgvector/pgvector:pg16)
--   dumped by             : pg_dump (PostgreSQL) 17.11 (Debian 17.11-0+deb13u1), --schema-only --no-owner --no-privileges
--   scope tables          : coord.agent_questions
--   FK parents added      : coord.tenants
-- Post-processing: removed \restrict/\unrestrict (random key), SET transaction_timeout (PG17-only),
-- and per-column SET (pg_attver=N) (a server-assigned, build-history-dependent column option of this
-- PG 16.16 build). Added CREATE SCHEMA IF NOT EXISTS for: coord 
-- Rebuild: _build/pgserver.sh start; _build/migrate_to.sh base_require_review_cols_01 require_review_cols_01; _build/build_fixtures.sh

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
-- Name: agent_questions; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.agent_questions (
    question_id uuid DEFAULT gen_random_uuid() NOT NULL,
    agent_id uuid NOT NULL,
    agent_session_id uuid,
    device_id uuid,
    plan_phase text,
    question text NOT NULL,
    options jsonb NOT NULL,
    context text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    responded_at timestamp with time zone,
    response text,
    responded_by_operator text,
    tenant_id uuid NOT NULL,
    audience text DEFAULT 'operator'::text NOT NULL,
    CONSTRAINT coord_agent_questions_audience_check CHECK ((audience = ANY (ARRAY['operator'::text, 'agent'::text])))
);


--
-- Name: tenants; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.tenants (
    tenant_id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug text NOT NULL,
    display_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    is_system boolean DEFAULT false NOT NULL
);


--
-- Name: agent_questions agent_questions_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.agent_questions
    ADD CONSTRAINT agent_questions_pkey PRIMARY KEY (question_id);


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
-- Name: idx_agent_questions_agent_pending; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_questions_agent_pending ON coord.agent_questions USING btree (tenant_id, created_at DESC) WHERE ((responded_at IS NULL) AND (audience = 'agent'::text));


--
-- Name: idx_agent_questions_pending; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_questions_pending ON coord.agent_questions USING btree (created_at DESC) WHERE (responded_at IS NULL);


--
-- Name: idx_agent_questions_session; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_questions_session ON coord.agent_questions USING btree (agent_session_id) WHERE (agent_session_id IS NOT NULL);


--
-- Name: idx_agent_questions_tenant_id; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_agent_questions_tenant_id ON coord.agent_questions USING btree (tenant_id) WHERE (tenant_id IS NOT NULL);


--
-- Name: uq_tenants_is_system; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX uq_tenants_is_system ON coord.tenants USING btree (is_system) WHERE is_system;


--
-- Name: agent_questions agent_questions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.agent_questions
    ADD CONSTRAINT agent_questions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES coord.tenants(tenant_id) ON DELETE SET NULL;


--
-- PostgreSQL database dump complete
--

