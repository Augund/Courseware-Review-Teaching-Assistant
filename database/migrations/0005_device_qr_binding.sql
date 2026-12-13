-- =============================================================================
-- 第五阶段增量迁移：扫码绑定设备的票据表
-- 文件：database/migrations/0005_device_qr_binding.sql
-- 执行方式：Supabase Dashboard → SQL Editor → 整段粘贴 → Run
--
-- 安全模型（为什么需要这张表）：
--   1) 二维码里只放一次性**票据**（bt_ 前缀），不含 Owner Key，也不含任何
--      已签发的 Device Token；数据库只存票据的 sha256 哈希。
--   2) 票据有很短的 TTL（默认 5 分钟），且只能使用一次。
--   3) 光有二维码不够：手机扫码后只能“申请”；必须由**发起绑定的那台电脑**
--      在已认证状态下显式批准，服务端才允许签发新设备。
--   4) 手机发起申请时会拿到一个只存在自己浏览器会话里的 claim secret
--      （bc_ 前缀，库里同样只存哈希）。批准之后，只有持有该 secret 的浏览器
--      能领取新设备 Token —— 单纯转发二维码截图的人无法领走设备。
--
-- 原则：只 ADD，不 DROP、不改已有表结构。可重复执行（幂等）。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. device_bind_tickets
-- -----------------------------------------------------------------------------
create table if not exists public.device_bind_tickets (
    id                    uuid        primary key default gen_random_uuid(),
    owner_id              text        not null
                                      references public.owners(owner_id)
                                      on delete cascade on update cascade,
    -- 发起绑定的设备（必须已认证）；该设备被删除时票据一并删除
    initiator_device_id   uuid        not null
                                      references public.devices(id)
                                      on delete cascade on update cascade,
    ticket_hash           text        not null,
    claim_hash            text,
    state                 text        not null default 'pending',
    requested_device_name text,
    requested_user_agent  text,
    requested_at          timestamptz,
    approved_at           timestamptz,
    result_device_id      uuid        references public.devices(id)
                                      on delete set null on update cascade,
    created_at            timestamptz not null default now(),
    expires_at            timestamptz not null,
    closed_at             timestamptz,
    constraint device_bind_tickets_ticket_hash_check
        check (ticket_hash ~ '^[0-9a-f]{64}$'),
    constraint device_bind_tickets_claim_hash_check
        check (claim_hash is null or claim_hash ~ '^[0-9a-f]{64}$'),
    constraint device_bind_tickets_state_check
        check (state in ('pending', 'requested', 'approved',
                         'consumed', 'cancelled', 'expired')),
    constraint device_bind_tickets_device_name_len_check
        check (requested_device_name is null
               or char_length(requested_device_name) between 1 and 100)
);

comment on table  public.device_bind_tickets               is '扫码绑定设备的一次性票据。只存哈希，明文只在二维码/手机会话中出现。';
comment on column public.device_bind_tickets.ticket_hash   is '扫码票据 sha256；二维码链接里携带的是明文票据（bt_ 前缀）。';
comment on column public.device_bind_tickets.claim_hash    is '手机 claim secret 的 sha256；批准后用它对换新设备 Token。';
comment on column public.device_bind_tickets.state         is 'pending→requested→approved→consumed；取消/过期走 cancelled/expired。';

create unique index if not exists uq_device_bind_tickets_ticket_hash
    on public.device_bind_tickets (ticket_hash);

create index if not exists idx_device_bind_tickets_owner_created
    on public.device_bind_tickets (owner_id, created_at desc);

create index if not exists idx_device_bind_tickets_active
    on public.device_bind_tickets (state, expires_at)
    where state in ('pending', 'requested', 'approved');

create index if not exists idx_device_bind_tickets_initiator
    on public.device_bind_tickets (initiator_device_id);


-- -----------------------------------------------------------------------------
-- 2. claim_device_bind_ticket：把「已批准」的票据一次性换成新设备
--
--    必须在一个事务里完成「校验 + 创建设备 + 标记已使用」，否则两个请求
--    可能同时通过校验，各拿一个 Device Token。
--    这里用 SELECT ... FOR UPDATE 锁住票据行，并用条件更新兜底。
--
--    为什么参数里要 record_device_name，而不是直接用票面上的设备名：
--    批准时电脑确认的是“设备名 + UA”；真正落库的名称以批准时的快照为准，
--    避免手机在批准后偷偷改名（这里仍以票面为准，保证一致性）。
-- -----------------------------------------------------------------------------
create or replace function public.claim_device_bind_ticket(
    p_ticket_hash text,
    p_claim_hash  text,
    p_device_token_hash text
)
returns table (
    owner_id    text,
    device_id   uuid,
    device_name text
)
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_now    timestamptz := clock_timestamp();
    v_ticket public.device_bind_tickets%rowtype;
    v_device uuid;
begin
    if p_ticket_hash is null or p_ticket_hash !~ '^[0-9a-f]{64}$' then
        return;
    end if;
    if p_claim_hash is null or p_claim_hash !~ '^[0-9a-f]{64}$' then
        return;
    end if;
    if p_device_token_hash is null or p_device_token_hash !~ '^[0-9a-f]{64}$' then
        return;
    end if;

    -- 锁住票据行，序列化同一张票的并发 claim
    select * into v_ticket
      from public.device_bind_tickets t
     where t.ticket_hash = p_ticket_hash
       for update;

    if not found then
        return;
    end if;

    -- 状态必须恰好是“已批准”，且没过期、claim secret 匹配
    if v_ticket.state <> 'approved'
       or v_ticket.expires_at <= v_now
       or v_ticket.claim_hash is distinct from p_claim_hash then
        return;
    end if;

    -- 同一张票只能产出一台设备：条件更新保证原子性
    update public.device_bind_tickets
       set state = 'consumed', closed_at = v_now
     where id = v_ticket.id
       and state = 'approved';

    if not found then
        return;  -- 并发请求已经领走了
    end if;

    insert into public.devices (owner_id, device_name, device_token_hash, user_agent, created_at)
    values (
        v_ticket.owner_id,
        coalesce(v_ticket.requested_device_name, '扫码设备'),
        p_device_token_hash,
        v_ticket.requested_user_agent,
        v_now
    )
    returning id into v_device;

    update public.device_bind_tickets
       set result_device_id = v_device
     where id = v_ticket.id;

    owner_id    := v_ticket.owner_id;
    device_id   := v_device;
    device_name := coalesce(v_ticket.requested_device_name, '扫码设备');
    return next;
end;
$$;


-- -----------------------------------------------------------------------------
-- 3. 权限：service_role 专享
-- -----------------------------------------------------------------------------
alter table public.device_bind_tickets enable row level security;
revoke all on public.device_bind_tickets from anon, authenticated;
grant  all on public.device_bind_tickets to service_role;

revoke execute on function public.claim_device_bind_ticket(text, text, text)
    from public, anon, authenticated;
grant execute on function public.claim_device_bind_ticket(text, text, text)
    to service_role;


-- =============================================================================
-- 4. 自检查询（可忽略）
-- =============================================================================
-- select state, count(*) from public.device_bind_tickets group by state;
-- select id from public.devices order by created_at desc limit 5;
