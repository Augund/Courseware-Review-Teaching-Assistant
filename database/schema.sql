-- =============================================================================
-- Personal AI Study Review Agent — Phase 1 database initialization script
-- File: database/schema.sql
-- How to run: Supabase Dashboard → SQL Editor → paste the whole block → Run
-- Characteristics: idempotent (can be re-run repeatedly); only adds, never DROPs any existing object
--
-- Design notes:
--   1) All table primary keys are uuid; owners.owner_id is the business key referenced across tables (text).
--      Other tables' owner_id foreign key points to owners(owner_id), guaranteeing "the same person" has a
--      fully consistent identifier across all tables, so Phase 2 device binding needs no schema changes.
--   2) Every business table redundantly stores owner_id with an index, for Phase 2 owner-isolated queries.
--   3) AI structured artifacts (outline/questions/answers/grading) all use jsonb, so later phases need no schema changes.
--   4) All deletes prefer soft delete: chat_sessions.status='deleted';
--      only uploaded_files allows physical deletion of metadata (the Storage object is deleted separately).
--   5) RLS is enabled everywhere, with no policy for anon/authenticated — deny by default.
--      The server's service_role key bypasses RLS, so real access control
--      must be enforced by server code always filtering on owner_id (see each repository module).
-- =============================================================================

create extension if not exists pgcrypto;

-- -----------------------------------------------------------------------------
-- Shared function: automatically maintain updated_at
-- -----------------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
    new.updated_at = now();
    return new;
end;
$$;


-- =============================================================================
-- 1. owners — personal user (Phase 2 will add owner_key_hash and other columns on top of this)
-- =============================================================================
create table if not exists public.owners (
    id         uuid        primary key default gen_random_uuid(),
    owner_id   text        not null unique,
    created_at timestamptz not null default now(),
    constraint owners_owner_id_len_check
        check (char_length(owner_id) between 6 and 128)
);

comment on table  public.owners          is 'Personal users. owner_id is the business key referenced across tables.';
comment on column public.owners.owner_id is 'Unique Owner ID, used in Phase 2 for device identity binding.';


-- =============================================================================
-- 2. devices — bound devices (used from Phase 2; only created in Phase 1)
-- =============================================================================
create table if not exists public.devices (
    id                uuid        primary key default gen_random_uuid(),
    owner_id          text        not null
                                  references public.owners(owner_id)
                                  on delete cascade on update cascade,
    device_name       text        not null,
    device_token_hash text        not null unique,
    created_at        timestamptz not null default now(),
    last_seen_at      timestamptz,
    revoked_at        timestamptz,
    constraint devices_device_name_len_check
        check (char_length(device_name) between 1 and 100)
);

comment on table  public.devices                   is 'Bound devices. device_token_hash stores only the hash; plaintext Tokens are forbidden.';
comment on column public.devices.device_token_hash is 'Hash of the device Token (written from Phase 2), globally unique.';

create index if not exists idx_devices_owner
    on public.devices (owner_id);
create index if not exists idx_devices_owner_active
    on public.devices (owner_id) where revoked_at is null;


-- =============================================================================
-- 3. chat_sessions — study sessions
-- =============================================================================
create table if not exists public.chat_sessions (
    id            uuid        primary key default gen_random_uuid(),
    owner_id      text        not null
                              references public.owners(owner_id)
                              on delete cascade on update cascade,
    title         text        not null default 'New study session',
    current_stage text        not null default 'idle',
    status        text        not null default 'active',
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now(),
    constraint chat_sessions_title_len_check
        check (char_length(title) between 1 and 200),
    constraint chat_sessions_status_check
        check (status in ('active', 'archived', 'deleted'))
);

comment on table  public.chat_sessions               is 'Study sessions. Soft delete is implemented via status=''deleted''.';
comment on column public.chat_sessions.current_stage is 'Current flow stage marker, written by the CrewAI Flow from Phase 3.';

create index if not exists idx_chat_sessions_owner_updated
    on public.chat_sessions (owner_id, updated_at desc);
create index if not exists idx_chat_sessions_owner_status
    on public.chat_sessions (owner_id, status);

drop trigger if exists trg_chat_sessions_updated_at on public.chat_sessions;
create trigger trg_chat_sessions_updated_at
    before update on public.chat_sessions
    for each row execute function public.set_updated_at();


-- =============================================================================
-- 4. uploaded_files — courseware metadata (the file body lives in the Storage private bucket)
-- =============================================================================
create table if not exists public.uploaded_files (
    id                uuid        primary key default gen_random_uuid(),
    owner_id          text        not null
                                   references public.owners(owner_id)
                                   on delete cascade on update cascade,
    session_id        uuid        references public.chat_sessions(id)
                                   on delete set null on update cascade,
    original_filename text        not null,
    storage_path      text        not null unique,
    file_type         text        not null,
    file_size         bigint      not null,
    extracted_text    text,
    created_at        timestamptz not null default now(),
    constraint uploaded_files_file_type_check
        check (file_type in ('pdf', 'docx', 'pptx', 'txt', 'md')),
    constraint uploaded_files_file_size_check
        check (file_size > 0 and file_size <= 52428800),
    constraint uploaded_files_filename_len_check
        check (char_length(original_filename) between 1 and 255)
);

comment on table  public.uploaded_files               is 'Courseware metadata. storage_path is the object key inside the private bucket; public URLs are forbidden.';
comment on column public.uploaded_files.storage_path  is 'Path inside the bucket, format {owner_id}/{session_id}/{filename}.';
comment on column public.uploaded_files.extracted_text is 'Extracted plain text, reused by Phase 3 Agents to avoid re-parsing.';

create index if not exists idx_uploaded_files_owner_created
    on public.uploaded_files (owner_id, created_at desc);
create index if not exists idx_uploaded_files_session
    on public.uploaded_files (session_id);


-- =============================================================================
-- 5. chat_messages — chat messages
-- =============================================================================
create table if not exists public.chat_messages (
    id           uuid        primary key default gen_random_uuid(),
    owner_id     text        not null
                             references public.owners(owner_id)
                             on delete cascade on update cascade,
    session_id   uuid        not null
                             references public.chat_sessions(id)
                             on delete cascade on update cascade,
    role         text        not null,
    content      text        not null,
    message_type text        not null default 'text',
    created_at   timestamptz not null default now(),
    constraint chat_messages_role_check
        check (role in ('system', 'user', 'assistant', 'tool')),
    constraint chat_messages_message_type_check
        check (message_type in ('text', 'outline', 'quiz', 'grading', 'system_event'))
);

comment on table public.chat_messages is 'Messages within a session. When shared across devices, rendered in ascending created_at order.';

create index if not exists idx_chat_messages_session_created
    on public.chat_messages (session_id, created_at);
create index if not exists idx_chat_messages_owner_created
    on public.chat_messages (owner_id, created_at desc);


-- =============================================================================
-- 6. review_records — review process and results
-- =============================================================================
create table if not exists public.review_records (
    id                    uuid        primary key default gen_random_uuid(),
    owner_id              text        not null
                                      references public.owners(owner_id)
                                      on delete cascade on update cascade,
    session_id            uuid        references public.chat_sessions(id)
                                      on delete cascade on update cascade,
    file_id               uuid        references public.uploaded_files(id)
                                      on delete set null on update cascade,
    course_outline        jsonb       not null default '{}'::jsonb,
    exam_questions        jsonb       not null default '[]'::jsonb,
    standard_answers      jsonb       not null default '[]'::jsonb,
    grading_rubrics       jsonb       not null default '[]'::jsonb,
    user_answers          jsonb       not null default '[]'::jsonb,
    grading_results       jsonb       not null default '[]'::jsonb,
    total_score           numeric(6, 2),
    weak_knowledge_points jsonb       not null default '[]'::jsonb,
    status                text        not null default 'draft',
    created_at            timestamptz not null default now(),
    updated_at            timestamptz not null default now(),
    constraint review_records_status_check
        check (status in ('draft', 'outline_ready', 'quiz_ready',
                          'awaiting_answers', 'graded', 'completed', 'failed')),
    constraint review_records_total_score_check
        check (total_score is null or total_score >= 0)
);

comment on table public.review_records is 'Full output of one review: outline → questions → standard answers → grading criteria → user answers → grading results.';

create index if not exists idx_review_records_owner_created
    on public.review_records (owner_id, created_at desc);
create index if not exists idx_review_records_session
    on public.review_records (session_id);
create index if not exists idx_review_records_file
    on public.review_records (file_id);

drop trigger if exists trg_review_records_updated_at on public.review_records;
create trigger trg_review_records_updated_at
    before update on public.review_records
    for each row execute function public.set_updated_at();


-- =============================================================================
-- 7. RLS: enabled everywhere, with no policy created — anon / authenticated have zero access by default
--    Note: service_role (the server-side Secret Key) has BYPASSRLS and bypasses these limits.
--          RLS only stops "a browser/attacker hitting PostgREST directly with the anon key",
--          not "server code forgetting to filter on owner_id". The latter must be guaranteed by code.
-- =============================================================================
alter table public.owners         enable row level security;
alter table public.devices        enable row level security;
alter table public.chat_sessions  enable row level security;
alter table public.chat_messages  enable row level security;
alter table public.review_records enable row level security;
alter table public.uploaded_files enable row level security;

-- Revoke table privileges from anon / authenticated as a second lock on top of RLS.
-- If direct client access is ever opened up (not recommended), re-grant and add matching policies.
revoke all on public.owners         from anon, authenticated;
revoke all on public.devices        from anon, authenticated;
revoke all on public.chat_sessions  from anon, authenticated;
revoke all on public.chat_messages  from anon, authenticated;
revoke all on public.review_records from anon, authenticated;
revoke all on public.uploaded_files from anon, authenticated;

-- Keep full privileges for service_role (used by the Streamlit server side)
grant all on public.owners         to service_role;
grant all on public.devices        to service_role;
grant all on public.chat_sessions  to service_role;
grant all on public.chat_messages  to service_role;
grant all on public.review_records to service_role;
grant all on public.uploaded_files to service_role;


-- =============================================================================
-- 8. Storage private bucket study-materials
--    You may also create it manually in Dashboard → Storage first, then run this block for idempotent correction.
-- =============================================================================
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values (
    'study-materials',
    'study-materials',
    false,
    52428800,
    array[
        'application/pdf',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation',
        'text/plain',
        'text/markdown'
    ]
)
on conflict (id) do update
    set public             = false,
        file_size_limit    = excluded.file_size_limit,
        allowed_mime_types = excluded.allowed_mime_types;

-- RLS on storage.objects is enabled by default in Supabase.
-- No anon/authenticated policy is added here, ensuring "no public access links".
-- service_role upload/download/delete is not subject to this limit.


-- =============================================================================
-- 9. Verification queries (can be used for self-check after running; ignore if not needed)
-- =============================================================================
-- select table_name from information_schema.tables
--  where table_schema = 'public'
--    and table_name in ('owners','devices','chat_sessions','chat_messages',
--                       'review_records','uploaded_files')
--  order by table_name;
--
-- select id, public, file_size_limit from storage.buckets where id = 'study-materials';
