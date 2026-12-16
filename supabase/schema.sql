-- Supabase Schema, Indexes, and RLS Policies for AI Career Co-Pilot (Job Search OS)
-- Run in Supabase SQL Editor for staging & production environments.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. User Profiles (cloud-synced resume)
CREATE TABLE IF NOT EXISTS user_profiles (
  id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
  resume_text text,
  resume_skills text[] DEFAULT '{}',
  updated_at timestamptz DEFAULT now()
);

-- 2. Saved Searches
CREATE TABLE IF NOT EXISTS saved_searches (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  job_query text NOT NULL,
  location text DEFAULT '',
  created_at timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_saved_searches_user_created ON saved_searches (user_id, created_at DESC);

-- 3. Saved Jobs
CREATE TABLE IF NOT EXISTS saved_jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  job_id text NOT NULL,
  title text,
  company text,
  link text,
  location text,
  score int DEFAULT 0,
  created_at timestamptz DEFAULT now(),
  UNIQUE (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_saved_jobs_user_created ON saved_jobs (user_id, created_at DESC);

-- 4. Application Kanban Tracker
CREATE TABLE IF NOT EXISTS applications (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  job_id text NOT NULL,
  title text NOT NULL,
  company text NOT NULL,
  link text DEFAULT '',
  stage text NOT NULL DEFAULT 'saved',
  notes text DEFAULT '',
  applied_at text,
  created_at timestamptz DEFAULT now(),
  updated_at timestamptz DEFAULT now(),
  UNIQUE (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_applications_user_updated ON applications (user_id, updated_at DESC);

-- 5. Daily Digest Settings & Sent History
CREATE TABLE IF NOT EXISTS digest_settings (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email text NOT NULL UNIQUE,
  job_query text NOT NULL,
  location text DEFAULT '',
  min_score int DEFAULT 40,
  skills text[] DEFAULT '{}',
  active boolean DEFAULT true,
  verified boolean DEFAULT false,
  verification_token text,
  unsubscribe_token text,
  timezone text DEFAULT 'UTC',
  delivery_time_utc text DEFAULT '07:00',
  keyword_only boolean DEFAULT false,
  last_sent_at timestamptz,
  last_sent_count int,
  created_at timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_digest_settings_active ON digest_settings (active) WHERE active = true;
CREATE INDEX IF NOT EXISTS idx_digest_settings_verify_tok ON digest_settings (verification_token) WHERE verification_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_digest_settings_unsub_tok ON digest_settings (unsubscribe_token) WHERE unsubscribe_token IS NOT NULL;

-- Ensure newer digest_settings columns exist on pre-existing tables
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS verified boolean DEFAULT false;
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS verification_token text;
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS unsubscribe_token text;
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS timezone text DEFAULT 'UTC';
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS delivery_time_utc text DEFAULT '07:00';
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS keyword_only boolean DEFAULT false;
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS last_sent_at timestamptz;
ALTER TABLE digest_settings ADD COLUMN IF NOT EXISTS last_sent_count int;

CREATE TABLE IF NOT EXISTS sent_jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  settings_id uuid NOT NULL REFERENCES digest_settings(id) ON DELETE CASCADE,
  job_id text NOT NULL,
  sent_at timestamptz DEFAULT now(),
  UNIQUE (settings_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_sent_jobs_settings ON sent_jobs (settings_id);

-- 6. Job Scam / Broken Link Reports
CREATE TABLE IF NOT EXISTS job_reports (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  job_id text NOT NULL,
  title text,
  company text,
  link text,
  reason text NOT NULL,
  details text DEFAULT '',
  created_at timestamptz DEFAULT now(),
  UNIQUE (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_job_reports_job_id ON job_reports (job_id);

-- 7. User Feedback & Support
CREATE TABLE IF NOT EXISTS user_feedback (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  email text,
  category text NOT NULL DEFAULT 'other',
  message text NOT NULL,
  created_at timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_feedback_created ON user_feedback (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_user_feedback_user_id ON user_feedback (user_id);

-- Enable Row Level Security (RLS)
ALTER TABLE user_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE saved_searches ENABLE ROW LEVEL SECURITY;
ALTER TABLE saved_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE applications ENABLE ROW LEVEL SECURITY;
ALTER TABLE digest_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE sent_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE job_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_feedback ENABLE ROW LEVEL SECURITY;

-- Policies (idempotent own-row policies using (select auth.uid()) for performance)
DROP POLICY IF EXISTS "own rows" ON user_profiles;
DROP POLICY IF EXISTS "own_profile" ON user_profiles;
CREATE POLICY "own_profile" ON user_profiles FOR ALL TO authenticated USING (id = (select auth.uid())) WITH CHECK (id = (select auth.uid()));

DROP POLICY IF EXISTS "own rows" ON saved_searches;
DROP POLICY IF EXISTS "own_searches" ON saved_searches;
CREATE POLICY "own_searches" ON saved_searches FOR ALL TO authenticated USING (user_id = (select auth.uid())) WITH CHECK (user_id = (select auth.uid()));

DROP POLICY IF EXISTS "own rows" ON saved_jobs;
DROP POLICY IF EXISTS "own_saved_jobs" ON saved_jobs;
CREATE POLICY "own_saved_jobs" ON saved_jobs FOR ALL TO authenticated USING (user_id = (select auth.uid())) WITH CHECK (user_id = (select auth.uid()));

DROP POLICY IF EXISTS "Users manage their own applications" ON applications;
DROP POLICY IF EXISTS "own_applications" ON applications;
CREATE POLICY "own_applications" ON applications FOR ALL TO authenticated USING (user_id = (select auth.uid())) WITH CHECK (user_id = (select auth.uid()));

DROP POLICY IF EXISTS "own_job_reports" ON job_reports;
CREATE POLICY "own_job_reports" ON job_reports FOR ALL TO authenticated USING (user_id = (select auth.uid())) WITH CHECK (user_id = (select auth.uid()));

DROP POLICY IF EXISTS "own_feedback" ON user_feedback;
CREATE POLICY "own_feedback" ON user_feedback FOR ALL TO authenticated USING (user_id = (select auth.uid())) WITH CHECK (user_id = (select auth.uid()));

DROP POLICY IF EXISTS "Allow read and write on digest_settings" ON digest_settings;
DROP POLICY IF EXISTS "Anyone can manage digest_settings" ON digest_settings;
DROP POLICY IF EXISTS "own_digest" ON digest_settings;
CREATE POLICY "own_digest" ON digest_settings FOR ALL TO authenticated USING (email = ((select auth.jwt()) ->> 'email')) WITH CHECK (email = ((select auth.jwt()) ->> 'email'));

DROP POLICY IF EXISTS "Allow read and write on sent_jobs" ON sent_jobs;
DROP POLICY IF EXISTS "Anyone can manage sent_jobs" ON sent_jobs;
DROP POLICY IF EXISTS "own_sent_jobs" ON sent_jobs;
CREATE POLICY "own_sent_jobs" ON sent_jobs
  FOR ALL TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM digest_settings d
      WHERE d.id = sent_jobs.settings_id
        AND d.email = ((select auth.jwt()) ->> 'email')
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1 FROM digest_settings d
      WHERE d.id = sent_jobs.settings_id
        AND d.email = ((select auth.jwt()) ->> 'email')
    )
  );
