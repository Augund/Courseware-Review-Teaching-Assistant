-- =============================================================================
-- 第三阶段增量迁移：复习流程状态与试卷数据
-- 文件：database/migrations/0003_review_flow.sql
-- 执行方式：Supabase Dashboard → SQL Editor → 整段粘贴 → Run
--
-- 原则：只 ADD，不 DROP、不改已有列类型。可重复执行（幂等）。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. review_records：补充流程所需的 JSONB 字段
--    公开试卷与内部试卷分开存，标准答案不进入 public_exam_data。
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

comment on column public.review_records.public_exam_data   is '公开试卷：题目/选项/题型/分值，绝不含标准答案与评分规则。';
comment on column public.review_records.internal_exam_data is '内部试卷：标准答案、评分规则，仅服务端使用。';
comment on column public.review_records.flow_state         is 'ReviewFlowState 的完整快照，用于跨请求恢复流程。';

-- 百分制分数范围约束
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

-- 阶段取值约束（新增阶段需要一次迁移，换来的是避免拼写错误污染状态）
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
-- 2. flow_states：CrewAI Flow 的状态持久化（替代默认的 SQLite）
--    Streamlit Community Cloud 的本地磁盘不可靠，必须落 Supabase。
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

comment on table  public.flow_states            is 'CrewAI Flow 状态快照。按 flow_uuid 唯一。';
comment on column public.flow_states.method_name is '最后完成的 Flow 方法名，便于诊断恢复点。';

create index if not exists idx_flow_states_owner
    on public.flow_states (owner_id);
create index if not exists idx_flow_states_review
    on public.flow_states (review_id);

drop trigger if exists trg_flow_states_updated_at on public.flow_states;
create trigger trg_flow_states_updated_at
    before update on public.flow_states
    for each row execute function public.set_updated_at();


-- -----------------------------------------------------------------------------
-- 3. 权限沿用前两阶段：service_role 专享
-- -----------------------------------------------------------------------------
alter table public.flow_states enable row level security;
revoke all on public.flow_states from anon, authenticated;
grant  all on public.flow_states to service_role;


-- =============================================================================
-- 4. 自检查询（可忽略）
-- =============================================================================
-- select column_name, data_type from information_schema.columns
--  where table_name = 'review_records' and column_name like '%exam%';
-- select count(*) from public.flow_states;
