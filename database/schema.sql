-- =============================================================================
-- 个人 AI 复习 Agent —— 第一阶段数据库初始化脚本
-- 文件：database/schema.sql
-- 执行方式：Supabase Dashboard → SQL Editor → 整段粘贴 → Run
-- 特性：幂等（可重复执行），只做「新增」，不 DROP 任何已有对象
--
-- 设计说明：
--   1) 所有表主键统一 uuid；owners.owner_id 是跨表引用的业务主键（text）。
--      其它表的 owner_id 外键指向 owners(owner_id)，保证「同一个人」在
--      所有表里的标识完全一致，第二阶段绑定设备时不需要改结构。
--   2) 每张业务表都冗余 owner_id 并建索引，便于第二阶段做 Owner 隔离查询。
--   3) AI 结构化产物（大纲/题目/答案/评分）统一用 jsonb，后续阶段无需改表。
--   4) 所有删除采用「软删除优先」：chat_sessions.status='deleted'；
--      仅 uploaded_files 允许物理删除元数据（Storage 对象另行删除）。
--   5) RLS 全部开启，且不为 anon/authenticated 建任何 policy —— 默认拒绝。
--      服务端使用 service_role key 时会绕过 RLS，因此真正的权限控制
--      必须由服务端代码强制带 owner_id 过滤（见各 repository 模块）。
-- =============================================================================

create extension if not exists pgcrypto;

-- -----------------------------------------------------------------------------
-- 公共函数：自动维护 updated_at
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
-- 1. owners —— 个人用户（第二阶段会在此基础上加 owner_key_hash 等列）
-- =============================================================================
create table if not exists public.owners (
    id         uuid        primary key default gen_random_uuid(),
    owner_id   text        not null unique,
    created_at timestamptz not null default now(),
    constraint owners_owner_id_len_check
        check (char_length(owner_id) between 6 and 128)
);

comment on table  public.owners          is '个人用户。owner_id 为跨表引用的业务主键。';
comment on column public.owners.owner_id is '唯一 Owner ID，第二阶段用于绑定设备身份。';


-- =============================================================================
-- 2. devices —— 已绑定设备（第二阶段使用，本阶段仅建表）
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

comment on table  public.devices                   is '已绑定设备。device_token_hash 只存哈希，禁止存明文 Token。';
comment on column public.devices.device_token_hash is '设备 Token 的哈希值（第二阶段写入），全局唯一。';

create index if not exists idx_devices_owner
    on public.devices (owner_id);
create index if not exists idx_devices_owner_active
    on public.devices (owner_id) where revoked_at is null;


-- =============================================================================
-- 3. chat_sessions —— 复习会话
-- =============================================================================
create table if not exists public.chat_sessions (
    id            uuid        primary key default gen_random_uuid(),
    owner_id      text        not null
                              references public.owners(owner_id)
                              on delete cascade on update cascade,
    title         text        not null default '新的复习会话',
    current_stage text        not null default 'idle',
    status        text        not null default 'active',
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now(),
    constraint chat_sessions_title_len_check
        check (char_length(title) between 1 and 200),
    constraint chat_sessions_status_check
        check (status in ('active', 'archived', 'deleted'))
);

comment on table  public.chat_sessions               is '复习会话。软删除通过 status=''deleted'' 实现。';
comment on column public.chat_sessions.current_stage is '当前流程阶段标记，第三阶段由 CrewAI Flow 写入。';

create index if not exists idx_chat_sessions_owner_updated
    on public.chat_sessions (owner_id, updated_at desc);
create index if not exists idx_chat_sessions_owner_status
    on public.chat_sessions (owner_id, status);

drop trigger if exists trg_chat_sessions_updated_at on public.chat_sessions;
create trigger trg_chat_sessions_updated_at
    before update on public.chat_sessions
    for each row execute function public.set_updated_at();


-- =============================================================================
-- 4. uploaded_files —— 课件元数据（文件本体在 Storage 私有桶）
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

comment on table  public.uploaded_files               is '课件元数据。storage_path 是私有桶内的对象 key，禁止存公开 URL。';
comment on column public.uploaded_files.storage_path  is 'Bucket 内路径，格式 {owner_id}/{session_id}/{filename}。';
comment on column public.uploaded_files.extracted_text is '解析后的纯文本，供第三阶段 Agent 复用，避免重复解析。';

create index if not exists idx_uploaded_files_owner_created
    on public.uploaded_files (owner_id, created_at desc);
create index if not exists idx_uploaded_files_session
    on public.uploaded_files (session_id);


-- =============================================================================
-- 5. chat_messages —— 聊天消息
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

comment on table public.chat_messages is '会话内消息。多设备共享时按 created_at 升序渲染。';

create index if not exists idx_chat_messages_session_created
    on public.chat_messages (session_id, created_at);
create index if not exists idx_chat_messages_owner_created
    on public.chat_messages (owner_id, created_at desc);


-- =============================================================================
-- 6. review_records —— 复习过程与结果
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

comment on table public.review_records is '一次复习的完整产出：大纲→题目→标准答案→评分标准→用户作答→批改结果。';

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
-- 7. RLS：全部开启，且不建任何 policy —— anon / authenticated 默认零访问
--    注意：service_role（服务端 Secret Key）拥有 BYPASSRLS，会绕过这些限制。
--          RLS 只防「拿着 anon key 直接打 PostgREST 的浏览器/攻击者」，
--          不防「服务端代码忘了带 owner_id 过滤」。后者必须靠代码保证。
-- =============================================================================
alter table public.owners         enable row level security;
alter table public.devices        enable row level security;
alter table public.chat_sessions  enable row level security;
alter table public.chat_messages  enable row level security;
alter table public.review_records enable row level security;
alter table public.uploaded_files enable row level security;

-- 收回 anon / authenticated 的表权限，作为 RLS 之外的第二道锁。
-- 若将来要开放客户端直连（不推荐），需要重新 grant 并配套 policy。
revoke all on public.owners         from anon, authenticated;
revoke all on public.devices        from anon, authenticated;
revoke all on public.chat_sessions  from anon, authenticated;
revoke all on public.chat_messages  from anon, authenticated;
revoke all on public.review_records from anon, authenticated;
revoke all on public.uploaded_files from anon, authenticated;

-- 保留 service_role 的完整权限（Streamlit 服务端使用）
grant all on public.owners         to service_role;
grant all on public.devices        to service_role;
grant all on public.chat_sessions  to service_role;
grant all on public.chat_messages  to service_role;
grant all on public.review_records to service_role;
grant all on public.uploaded_files to service_role;


-- =============================================================================
-- 8. Storage 私有桶 study-materials
--    也可以先在 Dashboard → Storage 手动创建，再执行这一段做幂等校正。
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

-- storage.objects 的 RLS 由 Supabase 默认开启。
-- 这里不添加任何 anon/authenticated 的 policy，确保「无公开访问链接」。
-- service_role 上传/下载/删除不受此限制。


-- =============================================================================
-- 9. 验证查询（执行后可用于自检，不需要可忽略）
-- =============================================================================
-- select table_name from information_schema.tables
--  where table_schema = 'public'
--    and table_name in ('owners','devices','chat_sessions','chat_messages',
--                       'review_records','uploaded_files')
--  order by table_name;
--
-- select id, public, file_size_limit from storage.buckets where id = 'study-materials';
