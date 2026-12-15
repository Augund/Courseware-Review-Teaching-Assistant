-- =============================================================================
-- Phase 3 incremental migration: review flow state and exam data
-- File: database/migrations/0003_review_flow.sql
-- How to run: Supabase Dashboard → SQL Editor → paste the whole block → Run
--
-- Principle: only ADD; never DROP or change the type of existing columns. Re-runnable (idempotent).
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. review_records: add the JSONB fields the flow needs
--    The public and internal exams are stored separately; standard answers never enter public_exam_data.
-- -----------------------------------------------------------------------------
alter table public.review_records
    add column if not exists exam_settings     jsonb not null default '{}'::jsonb,
    add column if not exists public_exam_data  jsonb not null default '{}'::jsonb,
    add column if not exists internal_exam_data jsonb not null default '{}'::jsonb,
    add column if not exists recommendations   jsonb not null default '[]'::jsonb,
    add column if not exists percent_score     numeric(6, 2),
    add column if not exists current_stage     text  not null default 'idle',
    add column if not exists extracted_text    text,
    add column if not exists flow_state        jsonb not null default '{}'::jsonb;

comment on column public.review_records.public_exam_data   is 'Public exam: question/options/type/marks; never contains standard answers or grading rubrics.';
comment on column public.review_records.internal_exam_data is 'Internal exam: standard answers and grading rubrics, server-side only.';
comment on column public.review_records.flow_state         is 'Complete snapshot of ReviewFlowState, used to recover the flow across requests.';

-- Constraint on the range of the 100-point score
do $$
begin
    if not exists (
        select 1 from pg_constraint where conname = 'review_records_percent_score_check'
    ) then
        alter table public.review_records
            add constraint review_records_percent_score_check
            check (percent_score is null or (percent_score >= 0 and percent_score <= 100));
    end if;
end $$;

-- Constraint on allowed stage values (adding a stage needs a migration, which pays off by preventing typos from polluting state)
do $$
begin
    if not exists (
        select 1 from pg_constraint where conname = 'review_records_current_stage_check'
    ) then
        alter table public.review_records
            add constraint review_records_current_stage_check
            check (current_stage in (
                'idle', 'outline', 'awaiting_outline_confirm',
                'exam', 'awaiting_answers', 'grading',
                'recommendation', 'completed', 'failed'
            ));
    end if;
end $$;

create index if not exists idx_review_records_owner_stage
    on public.review_records (owner_id, current_stage);


-- -----------------------------------------------------------------------------
-- 2. flow_states: CrewAI Flow state persistence (replaces the default SQLite)
--    The Streamlit Community Cloud local disk is unreliable, so it must be stored in Supabase.
-- -----------------------------------------------------------------------------
create table if not exists public.flow_states (
    id          uuid        primary key default gen_random_uuid(),
    owner_id    text        not null
                            references public.owners(owner_id)
                            on delete cascade on update cascade,
    review_id   uuid        references public.review_records(id)
                            on delete cascade on update cascade,
    flow_uuid   text        not null unique,
    method_name text,
    state       jsonb       not null default '{}'::jsonb,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);

comment on table  public.flow_states            is 'CrewAI Flow state snapshots. Unique by flow_uuid.';
comment on column public.flow_states.method_name is 'Name of the last completed Flow method, to help diagnose recovery points.';

create index if not exists idx_flow_states_owner
    on public.flow_states (owner_id);
create index if not exists idx_flow_states_review
    on public.flow_states (review_id);

drop trigger if exists trg_flow_states_updated_at on public.flow_states;
create trigger trg_flow_states_updated_at
    before update on public.flow_states
    for each row execute function public.set_updated_at();


-- -----------------------------------------------------------------------------
-- 3. Privileges follow the previous phases: service_role only
-- -----------------------------------------------------------------------------
alter table public.flow_states enable row level security;
revoke all on public.flow_states from anon, authenticated;
grant  all on public.flow_states to service_role;


-- =============================================================================
-- 4. Self-check queries (can be ignored)
-- =============================================================================
-- select column_name, data_type from information_schema.columns
--  where table_name = 'review_records' and column_name like '%exam%';
-- select count(*) from public.flow_states;
