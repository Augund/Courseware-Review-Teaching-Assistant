-- =============================================================================
-- 第二阶段增量迁移：Owner Key 与设备绑定
-- 文件：database/migrations/0002_device_auth.sql
-- 执行方式：Supabase Dashboard → SQL Editor → 整段粘贴 → Run
--
-- 原则：只 ADD，不 DROP、不改已有列类型。第一阶段已通过测试的结构保持不动。
-- 可重复执行（幂等）。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. owners：增加 Owner Key 哈希与活跃时间（只存哈希，绝不存明文）
-- -----------------------------------------------------------------------------
alter table public.owners
    add column if not exists owner_key_hash       text,
    add column if not exists owner_key_created_at timestamptz,
    add column if not exists last_seen_at         timestamptz;

comment on column public.owners.owner_key_hash is
    'Owner Key 的 sha256 十六进制摘要。明文只在生成时展示一次，永不落库。';

create unique index if not exists uq_owners_owner_key_hash
    on public.owners (owner_key_hash)
    where owner_key_hash is not null;

do $$
begin
    if not exists (
        select 1 from pg_constraint where conname = 'owners_owner_key_hash_format_check'
    ) then
        alter table public.owners
            add constraint owners_owner_key_hash_format_check
            check (owner_key_hash is null or owner_key_hash ~ '^[0-9a-f]{64}$');
    end if;
end $$;


-- -----------------------------------------------------------------------------
-- 2. devices：补充 User-Agent，并强制 Token 哈希格式
-- -----------------------------------------------------------------------------
alter table public.devices
    add column if not exists user_agent text;

comment on column public.devices.user_agent is '绑定时的 User-Agent，仅用于辅助识别设备。';

do $$
begin
    if not exists (
        select 1 from pg_constraint where conname = 'devices_token_hash_format_check'
    ) then
        alter table public.devices
            add constraint devices_token_hash_format_check
            check (device_token_hash ~ '^[0-9a-f]{64}$');
    end if;
end $$;

create index if not exists idx_devices_owner_last_seen
    on public.devices (owner_id, last_seen_at desc nulls last);


-- -----------------------------------------------------------------------------
-- 3. 权限沿用第一阶段：service_role 专享，anon 无权限
-- -----------------------------------------------------------------------------
revoke all on public.owners  from anon, authenticated;
revoke all on public.devices from anon, authenticated;
grant  all on public.owners  to service_role;
grant  all on public.devices to service_role;


-- =============================================================================
-- 4. 自检查询（可忽略）
-- =============================================================================
-- select owner_id, owner_key_hash is not null as has_key from public.owners;
-- select device_name, revoked_at, last_seen_at from public.devices order by created_at;