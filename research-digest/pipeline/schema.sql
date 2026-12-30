-- Research Digest: Supabase schema
--
-- Apply this once to a fresh Supabase project (SQL editor, or
-- `psql "$DATABASE_URL" -f schema.sql`). It is idempotent: tables and indexes
-- use IF NOT EXISTS and policies are dropped and recreated.
--
-- Access model:
--   - The pipeline writes with SUPABASE_SERVICE_KEY (the `sb_secret_...` key,
--     or the legacy service_role JWT). service_role bypasses RLS, but it still
--     needs a GRANT for each table.
--   - The browser reads with the publishable (anon) key: digest_papers,
--     digest_grants, dismissed_batches, flagged_grants and the public_papers
--     view. Nothing else, and it can write nothing. That key is in the page, so
--     whatever anon can read is public, whether or not the page shows it.
--   - Admin actions go through the Vercel API routes, which hold the service
--     key server-side: the saved library (papers), save_events and
--     topic_suggestions are closed to anon entirely.
--   - Every permission is written out at the end of this file. Supabase projects
--     differ in what they give these roles by default (older ones: everything on
--     every new table and view; newer ones: nothing), so nothing here may rely
--     on it. A new table, view, sequence or function needs its own REVOKE ALL
--     and GRANT lines; scripts/schema-permissions.test.js checks this.
--
-- Upgrading an older install (from the May 2026 version of this file):
--   1. papers gained synced_to_vault, vault_imported, relevance_score,
--      surprise_score, combined_score, selected_date, batch_week and
--      full_summary; digest_papers gained full_summary (jsonb). Add missing
--      columns with ALTER TABLE ... ADD COLUMN IF NOT EXISTS (the statements
--      at the bottom of this file).
--   2. Run the rest of this file: new tables, the public_papers view, the
--      unique indexes and the RLS/grant section.
--   3. feedback_events is no longer written (the multi-select save flow was
--      retired); keep it for history or drop it.

-- ── digest_papers ──────────────────────────────────────────────────────────
-- Scored papers per weekly run. Frontend reads (anon); pipeline writes (service).

CREATE TABLE IF NOT EXISTS public.digest_papers (
  id                   SERIAL PRIMARY KEY,
  paper_id             TEXT UNIQUE NOT NULL,    -- slugified DOI when present, else pmid_<PMID>
  pmid                 TEXT,
  doi                  TEXT,
  title                TEXT NOT NULL,
  authors              TEXT[],                  -- full author list (the site shows first and last)
  journal              TEXT,
  pub_date             DATE,
  abstract             TEXT,
  tags                 TEXT[],
  source               TEXT,                    -- first discovery: "Journal: <label>", "PubMed: <search label>", "bioRxiv"
  relevance            TEXT,                    -- 'high' / 'medium' / 'low' (from the LLM relevance)
  batch                TEXT,                    -- run date, YYYY-MM-DD
  embedding_core       NUMERIC,
  embedding_methods    NUMERIC,
  embedding_adjacent   NUMERIC,
  embedding_combined   NUMERIC,
  sonnet_relevance     NUMERIC,                 -- LLM relevance 1-10: the ranking and display key
  sonnet_surprise      NUMERIC,                 -- LLM surprise 1-10 (stored, not ranked)
  sonnet_combined      NUMERIC,                 -- 0.7 relevance + 0.3 surprise (kept for stats)
  sonnet_reason        TEXT,
  scoring_method       TEXT,                    -- 'full' | 'embedding-only'
  ai_summary           TEXT,
  why_it_matters       TEXT,
  full_summary         JSONB,                   -- optional structured full-text summary
  is_wildcard          BOOLEAN DEFAULT false,   -- legacy; the wildcard path was removed
  is_preprint          BOOLEAN DEFAULT false,
  added_date           TIMESTAMPTZ DEFAULT now(),
  created_at           TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS digest_papers_batch_idx      ON public.digest_papers (batch);
CREATE INDEX IF NOT EXISTS digest_papers_added_date_idx ON public.digest_papers (added_date DESC);
CREATE INDEX IF NOT EXISTS digest_papers_created_idx    ON public.digest_papers (created_at DESC);

-- ── digest_grants ──────────────────────────────────────────────────────────
-- NIH Reporter grants. Same access pattern as digest_papers.

CREATE TABLE IF NOT EXISTS public.digest_grants (
  id                   SERIAL PRIMARY KEY,
  grant_id             TEXT UNIQUE NOT NULL,    -- core_project_num
  title                TEXT NOT NULL,
  pi                   TEXT,
  organization         TEXT,
  org_city             TEXT,
  org_state            TEXT,
  mechanism            TEXT,                    -- R01, R21, P01, ...
  amount               NUMERIC,
  fiscal_year          INTEGER,
  start_date           DATE,
  end_date             DATE,
  award_date           DATE,
  abstract             TEXT,
  url                  TEXT,
  source               TEXT,                    -- search label(s); drive the grants page filters
  tags                 TEXT[],
  relevance            TEXT,
  embedding_combined   NUMERIC,
  sonnet_relevance     NUMERIC,
  sonnet_surprise      NUMERIC,
  sonnet_combined      NUMERIC,
  sonnet_reason        TEXT,
  scoring_method       TEXT,
  ai_summary           TEXT,
  why_it_matters       TEXT,
  is_new               BOOLEAN DEFAULT false,   -- new award: application type 1 (year 1) or 2
  batch                TEXT,
  study_section        TEXT,
  added_date           TIMESTAMPTZ DEFAULT now(),
  created_at           TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS digest_grants_award_date_idx ON public.digest_grants (award_date DESC);

-- ── papers (saved library) ─────────────────────────────────────────────────
-- The papers you saved from the digest. Written by /api/save (service key);
-- read publicly only through the public_papers view below.
-- paper_id is the PMID when there is one, else the DOI. /api/save resolves an
-- existing row by digest slug, PMID, then case-insensitive DOI, and relies on
-- the unique indexes to serialize two concurrent saves of the same paper.

CREATE TABLE IF NOT EXISTS public.papers (
  id                   SERIAL PRIMARY KEY,
  paper_id             TEXT UNIQUE NOT NULL,
  pmid                 TEXT,
  doi                  TEXT,
  title                TEXT NOT NULL,
  authors              TEXT,                    -- comma-joined
  journal              TEXT,
  pub_date             DATE,
  abstract             TEXT,
  ai_summary           TEXT,
  why_it_matters       TEXT,
  relevance_score      NUMERIC,
  surprise_score       NUMERIC,
  combined_score       NUMERIC,
  status               TEXT NOT NULL DEFAULT 'selected',
  synced_to_vault      BOOLEAN,                 -- queued for import into your vault
  vault_imported       BOOLEAN,                 -- your vault importer sets this when done
  selected_date        TIMESTAMPTZ DEFAULT now(),
  batch_week           TEXT,
  full_summary         JSONB,
  full_text_summary    TEXT,                    -- rendered HTML (sanitized client-side)
  wants_deep_summary   BOOLEAN,                 -- legacy summary queue (suspended)
  summarized_date      TIMESTAMPTZ,
  access_method        TEXT,
  retry_count          INTEGER,
  last_attempt         TIMESTAMPTZ,
  notes                TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS papers_pmid_idx      ON public.papers (pmid)        WHERE pmid IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS papers_doi_lower_idx ON public.papers (lower(doi))  WHERE doi IS NOT NULL;
CREATE INDEX        IF NOT EXISTS papers_selected_idx  ON public.papers (selected_date DESC);

-- Narrow public view: only what the home page shows. Internal workflow
-- columns (notes, retry_count, access_method, ...) stay private.
CREATE OR REPLACE VIEW public.public_papers AS
SELECT
  paper_id, pmid, doi, title, authors, journal, pub_date, abstract,
  ai_summary, why_it_matters, full_text_summary,
  relevance_score, surprise_score, status, selected_date,
  synced_to_vault, wants_deep_summary, vault_imported
FROM public.papers;

-- ── dismissed_batches ──────────────────────────────────────────────────────
-- Server-side "Done reviewing" state for the weekly digest page: one row per
-- dismissed batch. Anon read (every visitor sees the same filtered weeks),
-- service write via /api/dismiss-batch.

CREATE TABLE IF NOT EXISTS public.dismissed_batches (
  batch         TEXT PRIMARY KEY,
  dismissed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── flagged_grants ─────────────────────────────────────────────────────────
-- Admin "flag for follow-up" marks on grants. A sidecar joined to
-- digest_grants by grant_id; no grant data is duplicated. Anon read, service
-- write via /api/flag-grant. Example query:
--   select g.*, f.flagged_at from public.flagged_grants f
--   join public.digest_grants g using (grant_id)
--   where f.flagged_at > now() - interval '12 months' order by f.flagged_at desc;

CREATE TABLE IF NOT EXISTS public.flagged_grants (
  grant_id    TEXT PRIMARY KEY,
  flagged_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── save_events ────────────────────────────────────────────────────────────
-- One row per admin "Save" click, written by /api/save. op_id is a client
-- UUID, so a retried request collapses to one event. digest-stats.js reports
-- clicks vs unique papers vs newly saved. Closed to anon.

CREATE TABLE IF NOT EXISTS public.save_events (
  id             BIGSERIAL PRIMARY KEY,
  op_id          UUID        NOT NULL UNIQUE,
  paper_id       TEXT        NOT NULL,          -- digest_papers.paper_id (slug)
  library_id     TEXT        NOT NULL,          -- papers.paper_id
  batch          TEXT,
  cutoff         NUMERIC(3,1),                  -- display cutoff in effect (e.g. 4.5)
  expander_open  BOOLEAN,                       -- lower-score expander open at click time
  newly_saved    BOOLEAN     NOT NULL DEFAULT false,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS save_events_library_id_idx ON public.save_events (library_id);
CREATE INDEX IF NOT EXISTS save_events_created_at_idx ON public.save_events (created_at);

-- ── topic_suggestions ──────────────────────────────────────────────────────
-- Monthly interest-drift suggestions ("add a topic" / "fade a topic").
-- Written by the pipeline's interest-drift.js (insert with
-- resolution=ignore-duplicates) and topic-apply.js --from-supabase
-- (conditional PATCH on status); read and decided by the admin-only routes
-- /api/topic-suggestions and /api/topic-decision. Closed to anon.
-- (env, op_id) is unique so a retried month never duplicates a row. env
-- separates production from preview/test deployments (TOPIC_SUGGESTIONS_ENV).

CREATE TABLE IF NOT EXISTS public.topic_suggestions (
  id                  UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
  env                 TEXT        NOT NULL DEFAULT 'production',
  op_id               TEXT        NOT NULL,      -- <env>:<month>:<kind>:<theme-key-or-topic-id>
  kind                TEXT        NOT NULL CHECK (kind IN ('add', 'fade')),
  topic_id            TEXT,                      -- target topic for a fade
  theme_key           TEXT,                      -- stable slug for an add
  draft               JSONB,                     -- { label, promptLine, searches: [{label, term}], calibration? }
  draft_hash          TEXT,                      -- sha256 of the canonical draft JSON
  base_config_version TEXT,                      -- contentHash of topics.json at validation (history excluded)
  target_topic_hash   TEXT,                      -- fade: hash of the target topic at validation
  trigger_pmids       TEXT[],
  evidence            JSONB,                     -- papers, weekly volume, sample scores, check file name
  status              TEXT        NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'accepted', 'snoozed', 'never', 'applied', 'failed', 'stale', 'expired')),
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_at          TIMESTAMPTZ,
  snooze_until        TIMESTAMPTZ,
  applied_at          TIMESTAMPTZ,
  error               TEXT,
  UNIQUE (env, op_id)
);

CREATE INDEX IF NOT EXISTS topic_suggestions_env_status_idx  ON public.topic_suggestions (env, status);
CREATE INDEX IF NOT EXISTS topic_suggestions_env_created_idx ON public.topic_suggestions (env, created_at);

-- ── Row Level Security and grants ──────────────────────────────────────────

ALTER TABLE public.digest_papers      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.digest_grants      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.papers             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.dismissed_batches  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.flagged_grants     ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.save_events        ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.topic_suggestions  ENABLE ROW LEVEL SECURITY;

-- Rebuild policies from scratch on every table this file owns.
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT tablename, policyname FROM pg_policies
    WHERE schemaname = 'public'
      AND tablename IN ('digest_papers', 'digest_grants', 'papers', 'dismissed_batches',
                        'flagged_grants', 'save_events', 'topic_suggestions')
  LOOP
    EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', r.policyname, r.tablename);
  END LOOP;
END$$;

-- Public read: the digest, the grants, dismissed weeks and grant flags.
CREATE POLICY "anon read digest_papers"     ON public.digest_papers     FOR SELECT TO anon, authenticated USING (true);
CREATE POLICY "anon read digest_grants"     ON public.digest_grants     FOR SELECT TO anon, authenticated USING (true);
CREATE POLICY "anon read dismissed_batches" ON public.dismissed_batches FOR SELECT TO anon, authenticated USING (true);
CREATE POLICY "anon read flagged_grants"    ON public.flagged_grants    FOR SELECT TO anon, authenticated USING (true);

-- service_role bypasses RLS anyway; explicit policies make the intent auditable.
-- What it may do at all is set by the grants below.
CREATE POLICY "service_role all digest_papers"     ON public.digest_papers     FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "service_role all digest_grants"     ON public.digest_grants     FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "service_role all papers"            ON public.papers            FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "service_role all dismissed_batches" ON public.dismissed_batches FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY "service_role all flagged_grants"    ON public.flagged_grants    FOR ALL TO service_role USING (true) WITH CHECK (true);

-- Start from nothing, whatever the project's defaults gave ...
REVOKE ALL ON TABLE public.digest_papers, public.digest_grants, public.papers,
  public.dismissed_batches, public.flagged_grants, public.save_events,
  public.topic_suggestions
  FROM PUBLIC, anon, authenticated, service_role;
-- The view runs with its owner's rights, so RLS on papers does not protect it:
-- a role that may write to the view writes to the saved library.
REVOKE ALL ON TABLE public.public_papers FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON SEQUENCE public.digest_papers_id_seq, public.digest_grants_id_seq,
  public.papers_id_seq, public.save_events_id_seq
  FROM PUBLIC, anon, authenticated, service_role;

-- ... then give each role what it uses. Visitors only read:
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT SELECT ON TABLE public.digest_papers, public.digest_grants, public.public_papers,
  public.dismissed_batches, public.flagged_grants TO anon, authenticated;

-- The pipeline and the API routes (an upsert needs SELECT, INSERT and UPDATE):
GRANT SELECT, INSERT, UPDATE ON TABLE public.digest_papers     TO service_role;  -- weekly run, backfill
GRANT SELECT, INSERT, UPDATE ON TABLE public.digest_grants     TO service_role;  -- weekly run, backfill
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.papers    TO service_role;  -- save, remove, vault import
GRANT SELECT, INSERT, UPDATE ON TABLE public.dismissed_batches TO service_role;  -- dismiss-batch
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.flagged_grants TO service_role;  -- flag-grant
GRANT SELECT, INSERT ON TABLE public.save_events               TO service_role;  -- save, digest-stats
GRANT SELECT, INSERT, UPDATE ON TABLE public.topic_suggestions TO service_role;  -- interest drift, decisions
GRANT USAGE ON SEQUENCE public.digest_papers_id_seq, public.digest_grants_id_seq,
  public.papers_id_seq, public.save_events_id_seq TO service_role;               -- ids of new rows

-- ── Verify ─────────────────────────────────────────────────────────────────
-- With the publishable key (replace PROJECT_URL and ANON_KEY):
--   curl -s -o /dev/null -w '%{http_code}\n' "PROJECT_URL/rest/v1/public_papers?limit=1" \
--     -H "apikey: ANON_KEY" -H "Authorization: Bearer ANON_KEY"        # expect 200
--   curl -s "PROJECT_URL/rest/v1/papers?limit=1" \
--     -H "apikey: ANON_KEY" -H "Authorization: Bearer ANON_KEY"        # expect 401, code 42501
--   curl -s -o /dev/null -w '%{http_code}\n' -X POST "PROJECT_URL/rest/v1/dismissed_batches" \
--     -H "apikey: ANON_KEY" -H "Authorization: Bearer ANON_KEY" \
--     -H "Content-Type: application/json" -d '{"batch":"probe"}'         # expect 401 or 403
--   curl -s -o /dev/null -w '%{http_code}\n' -X DELETE "PROJECT_URL/rest/v1/public_papers?paper_id=eq.probe" \
--     -H "apikey: ANON_KEY" -H "Authorization: Bearer ANON_KEY"        # expect 401 or 403

-- ── Upgrade helpers (older installs only; harmless on a fresh one) ─────────
-- ALTER TABLE public.digest_papers ADD COLUMN IF NOT EXISTS full_summary JSONB;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS synced_to_vault BOOLEAN;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS vault_imported BOOLEAN;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS relevance_score NUMERIC;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS surprise_score NUMERIC;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS combined_score NUMERIC;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS selected_date TIMESTAMPTZ DEFAULT now();
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS batch_week TEXT;
-- ALTER TABLE public.papers ADD COLUMN IF NOT EXISTS full_summary JSONB;
-- (papers.authors changed from TEXT[] to TEXT: /api/save writes a comma-joined
-- string. Convert with: ALTER TABLE public.papers ALTER COLUMN authors TYPE TEXT
-- USING array_to_string(authors, ', ');)
