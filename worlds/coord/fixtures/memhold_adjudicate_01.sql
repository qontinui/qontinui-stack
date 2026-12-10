-- qworld fixture: schema-only DDL for case `memhold_adjudicate_01` at its base revision.
--
-- alembic revision (down_revision of memhold_adjudicate_01): scheduler_ticks_proposal_id_01
-- qontinui-web sha:                          0f7d50049aa6ade36a63cb35e80dc049035cf29c
-- built with: pgvector/pgvector:pg16 (server 16.16) + migrator image
--   qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b
--   `alembic upgrade scheduler_ticks_proposal_id_01` on an empty database, then
--   pg_dump (17.11) --schema-only --no-owner --no-privileges -t coord.memory_records -t coord.tenants
-- tables: coord.memory_records, coord.tenants
--   (the case's scope tables and their declared FK parents; none of them has a further FK parent)
--
-- Edits to the pg_dump output, all mechanical (README-hard.md, "Fixtures"):
--   * the `\restrict` / `\unrestrict` psql meta-commands (pg_dump >= 17.6) are removed, so an older psql runs it;
--   * `SET transaction_timeout` (a PG17 setting the PG16 server refuses) is removed;
--   * `ALTER COLUMN ... SET (pg_attver=N)` lines are removed: the build server stamped that attribute
--     option on every column it created (run-specific numbers, not schema);
--   * the preamble below is added, because `pg_dump -t` emits neither the schema nor the extension.
-- No data. Applies to an EMPTY database.

CREATE SCHEMA IF NOT EXISTS coord;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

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
-- Name: memory_records; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.memory_records (
    memory_id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    scope text DEFAULT 'tenant'::text NOT NULL,
    scope_ref text,
    kind text NOT NULL,
    title text NOT NULL,
    content text NOT NULL,
    content_hash text NOT NULL,
    embedding public.vector(384),
    embedding_model text,
    content_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, ((title || ' '::text) || content))) STORED,
    importance real DEFAULT 0.5 NOT NULL,
    access_count integer DEFAULT 0 NOT NULL,
    last_accessed_at timestamp with time zone,
    valid_from timestamp with time zone DEFAULT now() NOT NULL,
    valid_until timestamp with time zone,
    superseded_by uuid,
    consolidated_from uuid[],
    source jsonb DEFAULT '{}'::jsonb NOT NULL,
    is_tombstone boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT memory_records_kind_check CHECK ((kind = ANY (ARRAY['observation'::text, 'fact'::text, 'mental_model'::text, 'episode'::text, 'feedback'::text, 'reference'::text, 'rule'::text, 'library'::text]))),
    CONSTRAINT memory_records_scope_check CHECK ((scope = ANY (ARRAY['tenant'::text, 'runner'::text, 'agent'::text, 'session'::text])))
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
-- Name: memory_records memory_records_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.memory_records
    ADD CONSTRAINT memory_records_pkey PRIMARY KEY (memory_id);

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
-- Name: idx_memory_records_content_tsv; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_memory_records_content_tsv ON coord.memory_records USING gin (content_tsv);

--
-- Name: idx_memory_records_embedding_hnsw; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_memory_records_embedding_hnsw ON coord.memory_records USING hnsw (embedding public.vector_cosine_ops) WITH (m='16', ef_construction='64');

--
-- Name: idx_memory_records_tenant_kind_created; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_memory_records_tenant_kind_created ON coord.memory_records USING btree (tenant_id, kind, created_at DESC);

--
-- Name: idx_memory_records_tenant_model_scorable; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_memory_records_tenant_model_scorable ON coord.memory_records USING btree (tenant_id, embedding_model) WHERE ((is_tombstone = false) AND (embedding IS NOT NULL));

--
-- Name: idx_memory_records_tenant_scope; Type: INDEX; Schema: coord; Owner: -
--

CREATE INDEX idx_memory_records_tenant_scope ON coord.memory_records USING btree (tenant_id, scope, scope_ref);

--
-- Name: uq_memory_records_tenant_content_hash_live; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX uq_memory_records_tenant_content_hash_live ON coord.memory_records USING btree (tenant_id, content_hash) WHERE ((is_tombstone = false) AND (superseded_by IS NULL) AND (valid_until IS NULL));

--
-- Name: memory_records memory_records_superseded_by_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.memory_records
    ADD CONSTRAINT memory_records_superseded_by_fkey FOREIGN KEY (superseded_by) REFERENCES coord.memory_records(memory_id);

--
-- Name: memory_records memory_records_tenant_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.memory_records
    ADD CONSTRAINT memory_records_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES coord.tenants(tenant_id) ON DELETE RESTRICT;

--
-- PostgreSQL database dump complete
--
