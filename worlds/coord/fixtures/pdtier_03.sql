-- qworld fixture: schema-only DDL for case `pdtier_03` at its base revision.
--
-- alembic revision (down_revision of pdtier_03): coord_agent_worktrees_credentialed_at_01
-- qontinui-web sha:                          0f7d50049aa6ade36a63cb35e80dc049035cf29c
-- built with: pgvector/pgvector:pg16 (server 16.16) + migrator image
--   qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b
--   `alembic upgrade coord_agent_worktrees_credentialed_at_01` on an empty database, then
--   pg_dump (17.11) --schema-only --no-owner --no-privileges -t coord.prompt_documents -t coord.prompt_document_versions
-- tables: coord.prompt_documents, coord.prompt_document_versions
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
-- Name: prompt_document_versions; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.prompt_document_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    document_id uuid NOT NULL,
    version_number integer NOT NULL,
    body text NOT NULL,
    description text,
    edited_by text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    agent_write_tier text,
    agent_writable boolean,
    loosening boolean,
    notification_ref uuid,
    upstream_publication_version integer,
    upstream_tracking text DEFAULT 'track'::text NOT NULL,
    CONSTRAINT ck_prompt_document_versions_agent_write_tier CHECK (((agent_write_tier IS NULL) OR (agent_write_tier = ANY (ARRAY['deny'::text, 'allow'::text, 'allow_with_notification'::text])))),
    CONSTRAINT ck_prompt_document_versions_upstream_tracking CHECK ((upstream_tracking = ANY (ARRAY['track'::text, 'pinned'::text])))
);

--
-- Name: COLUMN prompt_document_versions.agent_write_tier; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.agent_write_tier IS 'Snapshot of the parent''s agent_write_tier at this version. Carried forward by every version write including append, so a tier change is attributable to the operator via this row''s edited_by — which the parent''s mutable updated_by cannot be, since the next agent append overwrites it. A record, not a restore source: restoring an old body deliberately does not restore that version''s tier.';

--
-- Name: COLUMN prompt_document_versions.agent_writable; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.agent_writable IS 'Snapshot of the parent''s agent_writable at this version. Carried forward by every version write including append, so a flip is attributable to the operator via this row''s edited_by — which the parent''s mutable updated_by cannot be, since the next agent append overwrites it.';

--
-- Name: COLUMN prompt_document_versions.loosening; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.loosening IS 'Coord''s direction verdict for the edit that produced THIS version. TRUE = the write granted or widened authority (it landed rather than being held, under the tenant''s policy_write dial at full). FALSE = the classifier ran on this write and found no widening. NULL = no verdict exists — the version came from a path the classifier does not sit on (operator PATCH, clause recompile, seed rewrite) or from a build that predates the classification. That is a statement about what ran, not about the write. NULL is NOT false, and every consumer preserves the difference: coord omits the field rather than serving null, the web proxy omits the key rather than defaulting it, and the operator feed counts TRUE/FALSE only — so it says "none of these was a loosening" exactly when a verdict really arrived.';

--
-- Name: COLUMN prompt_document_versions.notification_ref; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.notification_ref IS 'The coord.findings.finding_id the write call supplied, carried into the emitted notification payload so a landed write reaches its author''s stated reasoning in one click. A SOFT link on purpose — findings expire (FINDINGS_TTL_DEFAULT ~14 days) while a version row is immutable history, so a foreign key would either block TTL expiry or erase the annotation when it fires. An unresolvable ref past the TTL is expected: it still records that a notification existed. NULL = none supplied, or a coord build that does not carry one.';

--
-- Name: COLUMN prompt_document_versions.upstream_publication_version; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.upstream_publication_version IS 'Snapshot of the parent''s upstream_publication_version at this version, so restoring version N restores WHERE ITS BODY CAME FROM as well as the body. Without it a one-click revert would leave the document tracking whatever publication the parent happened to hold.';

--
-- Name: COLUMN prompt_document_versions.upstream_tracking; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_document_versions.upstream_tracking IS 'Snapshot of the parent''s upstream_tracking at this version. Same carry-forward rule as upstream_publication_version and as agent_write_tier before it: widen or change the parent column and this one together.';

--
-- Name: prompt_documents; Type: TABLE; Schema: coord; Owner: -
--

CREATE TABLE coord.prompt_documents (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    name text NOT NULL,
    description text,
    kind text NOT NULL,
    body text NOT NULL,
    format text DEFAULT 'markdown'::text NOT NULL,
    default_source text,
    current_version integer DEFAULT 1 NOT NULL,
    updated_by text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    attrs jsonb,
    agent_write_tier text,
    agent_writable boolean,
    upstream_publication_version integer,
    upstream_tracking text DEFAULT 'track'::text NOT NULL,
    CONSTRAINT ck_prompt_documents_agent_write_tier CHECK (((agent_write_tier IS NULL) OR (agent_write_tier = ANY (ARRAY['deny'::text, 'allow'::text, 'allow_with_notification'::text])))),
    CONSTRAINT ck_prompt_documents_kind CHECK ((kind = ANY (ARRAY['policy'::text, 'response_prompt'::text, 'continuation_rules'::text, 'agent_playbook'::text, 'prompt_template'::text, 'session_briefing'::text, 'claude_settings'::text, 'product_intent'::text, 'initiative'::text, 'success_metric'::text, 'domain_spec'::text, 'audience_profile'::text, 'decision_record'::text]))),
    CONSTRAINT ck_prompt_documents_upstream_tracking CHECK ((upstream_tracking = ANY (ARRAY['track'::text, 'pinned'::text]))),
    CONSTRAINT prompt_documents_format_check CHECK ((format = ANY (ARRAY['markdown'::text, 'rubric'::text])))
);

--
-- Name: COLUMN prompt_documents.agent_write_tier; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_documents.agent_write_tier IS 'May an agent write this document via coord_write_prompt_document, and on what terms? deny / allow / allow_with_notification, or NULL = no operator opinion — fall through to the per-(tenant, kind) setting in coord.prompt_document_kind_tiers, then to coord''s compile-time AGENT_UNWRITABLE_DOCUMENTS default. NULL is NOT deny. Replaces the agent_writable BOOLEAN (pdaw_01), whose true/false map to allow/deny. Operator-settable only, via the admin-gated PATCH /coord/prompt-documents/{kind}/{name}; coord_write_prompt_document has no argument that can reach it, which is what keeps the control non-circular. It cannot lift the compiled-in kind-wide FLOOR (is_kind_wide_agent_deny), which sits ABOVE it in the resolution order — claude_settings stays denied whatever this column says.';

--
-- Name: COLUMN prompt_documents.agent_writable; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_documents.agent_writable IS 'May an agent write this document via coord_write_prompt_document? TRUE = allow, FALSE = deny, NULL = no operator opinion — fall back to coord''s compile-time AGENT_UNWRITABLE_DOCUMENTS default (the three meta-policies deny, every other document allows). NULL is NOT false. Operator-settable only, via the admin-gated PATCH /coord/prompt-documents/{kind}/{name}; coord_write_prompt_document has no argument that can reach it, which is what keeps the control non-circular.';

--
-- Name: COLUMN prompt_documents.upstream_publication_version; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_documents.upstream_publication_version IS 'The coord.prompt_document_publications version this body was last derived from. NULL means NO UPSTREAM (hand-authored, or seeded from a compiled constant before any publication existed) — which is UNKNOWN, NOT "up to date". Advanced by an adopt AND by a "Keep mine" decline, which records "reviewed publication N" without touching the body; that is what clears the update badge. local_modified and update_available are DERIVED from this on read and are deliberately not stored: an UNRESOLVABLE baseline digest is UNKNOWN and must read local_modified = true, so the fan-out notifies instead of adopting. That is the OPPOSITE polarity to is_unedited_seed_by_digest''s None arm, because over-claiming clean here causes an automatic overwrite.';

--
-- Name: COLUMN prompt_documents.upstream_tracking; Type: COMMENT; Schema: coord; Owner: -
--

COMMENT ON COLUMN coord.prompt_documents.upstream_tracking IS 'track = this document accepts upstream publications (subject to the per-tenant policy_upstream dial and to never overwriting a locally modified body); pinned = it never does, at any dial level. Defaults to track, which is the behaviour every pre-existing row already had. The dial cannot un-pin a document.';

--
-- Name: prompt_document_versions prompt_document_versions_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.prompt_document_versions
    ADD CONSTRAINT prompt_document_versions_pkey PRIMARY KEY (id);

--
-- Name: prompt_documents prompt_documents_pkey; Type: CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.prompt_documents
    ADD CONSTRAINT prompt_documents_pkey PRIMARY KEY (id);

--
-- Name: uq_prompt_document_versions_doc_version; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX uq_prompt_document_versions_doc_version ON coord.prompt_document_versions USING btree (document_id, version_number);

--
-- Name: uq_prompt_documents_tenant_kind_name; Type: INDEX; Schema: coord; Owner: -
--

CREATE UNIQUE INDEX uq_prompt_documents_tenant_kind_name ON coord.prompt_documents USING btree (tenant_id, kind, name);

--
-- Name: prompt_document_versions prompt_document_versions_document_id_fkey; Type: FK CONSTRAINT; Schema: coord; Owner: -
--

ALTER TABLE ONLY coord.prompt_document_versions
    ADD CONSTRAINT prompt_document_versions_document_id_fkey FOREIGN KEY (document_id) REFERENCES coord.prompt_documents(id) ON DELETE CASCADE;

--
-- PostgreSQL database dump complete
--
