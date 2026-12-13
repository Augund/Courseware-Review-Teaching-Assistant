-- =============================================================================
-- 第四阶段增量迁移：单 Bucket（study-materials）项目总容量管理
-- 文件：database/migrations/0004_storage_quota.sql
-- 执行方式：Supabase Dashboard → SQL Editor → 整段粘贴 → Run
--
-- 设计前提（与需求一致）：
--   * 项目**只有一个 Bucket**：study-materials（已存在，保持 private，不迁移不删除）。
--   * 应用级总容量上限 1 GB、单文件上限 50 MB，均由应用配置执行。
--   * 1 GB 是本应用的**应用级限制**，不是 Supabase 官方配额；
--     实际已用空间以 storage.objects 中的真实对象为准。
--
-- 原则：只 ADD，不 DROP、不改已有列类型。可重复执行（幂等）。
-- 不新增 bucket_id、不新增多桶相关表、不改 uploaded_files 结构。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. storage_reservations：上传过程中的临时「容量预留」
--
--    为什么需要它：1 GB 是跨请求的总量限制，两个设备同时上传时，
--    若只在 Python 里判断「已用 + 本次大小 <= 1 GB」，两个请求会同时通过，
--    真实写入后就超限。因此在开始上传前，先在数据库里原子地占住这份字节数。
--
--    生命周期：
--      reserved  —— 预留中（已占容量，尚未写入对象）
--      committed —— 上传 + 元数据都成功（不再占用「未落地」额度，改为按真实对象计入）
--      released  —— 上传失败/被取消，已归还额度
--    过期：reserved 且 expires_at < now() 的记录视为失效，下次预留时自动回收。
-- -----------------------------------------------------------------------------
create table if not exists public.storage_reservations (
    id           uuid        primary key default gen_random_uuid(),
    owner_id     text        not null
                             references public.owners(owner_id)
                             on delete cascade on update cascade,
    storage_path text        not null,
    file_size    bigint      not null,
    status       text        not null default 'reserved',
    file_id      uuid        references public.uploaded_files(id)
                             on delete set null on update cascade,
    created_at   timestamptz not null default now(),
    expires_at   timestamptz not null,
    closed_at    timestamptz,
    constraint storage_reservations_size_check
        check (file_size > 0),
    constraint storage_reservations_status_check
        check (status in ('reserved', 'committed', 'released'))
);

comment on table  public.storage_reservations            is '上传过程中的容量预留，用于在并发上传时原子占用 1 GB 项目额度。';
comment on column public.storage_reservations.status     is 'reserved=预留中；committed=已成功落地；released=失败/取消已归还。';
comment on column public.storage_reservations.expires_at is '预留失效时间，进程崩溃后由下一次预留自动回收。';

create index if not exists idx_storage_reservations_active
    on public.storage_reservations (status, expires_at)
    where status = 'reserved';

create index if not exists idx_storage_reservations_owner_created
    on public.storage_reservations (owner_id, created_at desc);

create index if not exists idx_storage_reservations_path
    on public.storage_reservations (storage_path);


-- -----------------------------------------------------------------------------
-- 2. 用量统计函数（SECURITY DEFINER）
--
--    PostgREST 默认只暴露 public schema，storage.objects 无法直接查询。
--    这里用定义者权限的函数在数据库内部统计，只读、不返回任何对象路径，
--    调用方拿到的是「对象数量 + 总字节数」。
-- -----------------------------------------------------------------------------
create or replace function public.storage_usage_total(p_bucket text)
returns table (object_count bigint, total_bytes bigint)
language plpgsql
security definer
set search_path = storage, public, pg_temp
as $$
begin
    return query
    select count(*)::bigint,
           coalesce(sum(
               case
                   when o.metadata ? 'size' then (o.metadata ->> 'size')::bigint
                   else (o.metadata ->> 'contentLength')::bigint
               end
           ), 0)::bigint
      from storage.objects o
     where o.bucket_id = p_bucket;
end;
$$;

create or replace function public.storage_usage_by_prefix(p_bucket text, p_prefix text)
returns table (object_count bigint, total_bytes bigint)
language plpgsql
security definer
set search_path = storage, public, pg_temp
as $$
declare
    v_prefix text := coalesce(nullif(trim(p_prefix), ''), '');
begin
    return query
    select count(*)::bigint,
           coalesce(sum(
               case
                   when o.metadata ? 'size' then (o.metadata ->> 'size')::bigint
                   else (o.metadata ->> 'contentLength')::bigint
               end
           ), 0)::bigint
      from storage.objects o
     where o.bucket_id = p_bucket
       and (v_prefix = '' or o.name like v_prefix || '%');
end;
$$;


-- -----------------------------------------------------------------------------
-- 3. 原子预留
--
--    在事务级 advisory lock 下：
--      a) 回收已过期的预留；
--      b) 读取真实已用字节（storage.objects）；
--      c) 累加仍有效的未落地预留；
--      d) 若 used + reserved + 本次大小 > p_total_bytes → 返回空（拒绝）；
--      e) 否则插入预留并返回预留行。
--
--    1 GB 是全局额度，因此锁键是**固定常量**而不是按 owner 分桶——
--    不同 Owner 的并发上传也必须串行化这一段「检查 + 占用」。
-- -----------------------------------------------------------------------------
create or replace function public.reserve_storage_slot(
    p_owner_id   text,
    p_bucket     text,
    p_storage_path text,
    p_file_size  bigint,
    p_total_bytes bigint,
    p_ttl_seconds integer default 900
)
returns table (reservation_id uuid, expires_at timestamptz)
language plpgsql
security definer
set search_path = public, storage, pg_temp
as $$
declare
    v_lock_key   bigint := 820041;   -- 固定锁键：全局 1 GB 额度
    v_now        timestamptz := clock_timestamp();
    v_used       bigint := 0;
    v_reserved   bigint := 0;
    v_ttl        integer := greatest(60, least(coalesce(p_ttl_seconds, 900), 3600));
    v_id         uuid;
    v_expires    timestamptz;
begin
    if p_file_size is null or p_file_size <= 0 then
        raise exception 'reserve_storage_slot: file_size 必须大于 0';
    end if;
    if p_total_bytes is null or p_total_bytes <= 0 then
        raise exception 'reserve_storage_slot: total_bytes 必须大于 0';
    end if;

    perform pg_advisory_xact_lock(v_lock_key);

    -- a) 回收过期预留（不上传了就不要占额度）
    update public.storage_reservations r
       set status = 'released', closed_at = v_now
     where r.status = 'reserved'
       and r.expires_at <= v_now;

    -- b) 真实已用字节
    select coalesce(sum(t.total_bytes), 0)
      into v_used
      from public.storage_usage_total(p_bucket) t;

    -- c) 未落地的有效预留
    select coalesce(sum(r.file_size), 0)
      into v_reserved
      from public.storage_reservations r
     where r.status = 'reserved'
       and r.expires_at > v_now;

    -- d) 超限即拒绝：调用方拿到空结果
    if v_used + v_reserved + p_file_size > p_total_bytes then
        return;
    end if;

    -- e) 占住这份额度
    insert into public.storage_reservations (
        owner_id, storage_path, file_size, status, expires_at
    )
    values (
        p_owner_id, p_storage_path, p_file_size, 'reserved', v_now + make_interval(secs => v_ttl)
    )
    returning id, storage_reservations.expires_at into v_id, v_expires;

    reservation_id := v_id;
    expires_at := v_expires;
    return next;
end;
$$;


-- -----------------------------------------------------------------------------
-- 4. 提交 / 释放预留（均为幂等）
-- -----------------------------------------------------------------------------
create or replace function public.commit_storage_reservation(
    p_reservation_id uuid,
    p_file_id        uuid default null
)
returns boolean
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_updated integer := 0;
begin
    update public.storage_reservations r
       set status    = 'committed',
           file_id   = coalesce(p_file_id, r.file_id),
           closed_at = clock_timestamp()
     where r.id = p_reservation_id
       and r.status = 'reserved';
    get diagnostics v_updated = row_count;
    return v_updated > 0;
end;
$$;

create or replace function public.release_storage_reservation(p_reservation_id uuid)
returns boolean
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_updated integer := 0;
begin
    update public.storage_reservations r
       set status    = 'released',
           closed_at = clock_timestamp()
     where r.id = p_reservation_id
       and r.status = 'reserved';
    get diagnostics v_updated = row_count;
    return v_updated > 0;
end;
$$;


-- -----------------------------------------------------------------------------
-- 5. 全局未落地预留汇总
--
--    1 GB 是跨 Owner 的全局额度，所以 UI 与并发检查都需要「当前所有仍有效、
--    尚未落地的预留」总和。把它放在函数里，避免 PostgREST 全表扫描。
-- -----------------------------------------------------------------------------
create or replace function public.storage_reserved_total()
returns bigint
language sql
security definer
set search_path = public, pg_temp
as $$
    select coalesce(sum(r.file_size), 0)::bigint
      from public.storage_reservations r
     where r.status = 'reserved'
       and r.expires_at > now();
$$;


-- -----------------------------------------------------------------------------
-- 6. 权限：沿用前几阶段的做法 —— service_role 专享
--    浏览器端的 anon / authenticated 即使拿到 key 也无法调用这些函数。
-- -----------------------------------------------------------------------------
alter table public.storage_reservations enable row level security;
revoke all on public.storage_reservations from anon, authenticated;
grant  all on public.storage_reservations to service_role;

revoke execute on function public.storage_usage_total(text)          from public, anon, authenticated;
revoke execute on function public.storage_usage_by_prefix(text, text) from public, anon, authenticated;
revoke execute on function public.reserve_storage_slot(text, text, text, bigint, bigint, integer)
    from public, anon, authenticated;
revoke execute on function public.commit_storage_reservation(uuid, uuid) from public, anon, authenticated;
revoke execute on function public.release_storage_reservation(uuid)     from public, anon, authenticated;
revoke execute on function public.storage_reserved_total()             from public, anon, authenticated;

grant execute on function public.storage_usage_total(text)           to service_role;
grant execute on function public.storage_usage_by_prefix(text, text) to service_role;
grant execute on function public.reserve_storage_slot(text, text, text, bigint, bigint, integer)
    to service_role;
grant execute on function public.commit_storage_reservation(uuid, uuid) to service_role;
grant execute on function public.release_storage_reservation(uuid)      to service_role;
grant execute on function public.storage_reserved_total()              to service_role;


-- =============================================================================
-- 6. 自检查询（执行后可用，不需要可忽略）
-- =============================================================================
-- 当前 study-materials 的真实占用（应与 Storage 面板一致）
-- select * from public.storage_usage_total('study-materials');
--
-- 某个 Owner 的占用
-- select * from public.storage_usage_by_prefix('study-materials', '<owner_id>/');
--
-- 预留表状态分布
-- select status, count(*), sum(file_size) from public.storage_reservations group by status;
--
-- 桶仍为 private 且单文件上限 50MB
-- select id, public, file_size_limit from storage.buckets where id = 'study-materials';
