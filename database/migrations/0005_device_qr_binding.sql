-- =============================================================================
-- Phase 5 incremental migration: ticket table for QR-code device binding
-- File: database/migrations/0005_device_qr_binding.sql
-- How to run: Supabase Dashboard → SQL Editor → paste the whole block → Run
--
-- Security model (why this table is needed):
--   1) The QR code contains only a one-time **ticket** (bt_ prefix), never the Owner Key, and never any
--      issued Device Token; the database stores only the ticket's sha256 hash.
--   2) Tickets have a very short TTL (5 minutes by default) and can be used only once.
--   3) A QR code alone is not enough: after scanning, the phone can only "request"; **the desktop that
--      initiated the binding** must explicitly approve it in an authenticated state before the server issues a new device.
--   4) When the phone submits the request it receives a claim secret kept only in its own browser session
--      (bc_ prefix; the database also stores only the hash). After approval, only the browser holding that secret
--      can claim the new device Token — someone who merely forwarded a screenshot of the QR code cannot claim the device.
--
-- Principle: only ADD; never DROP or change existing table structures. Re-runnable (idempotent).
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. device_bind_tickets
-- -----------------------------------------------------------------------------
create table if not exists public.device_bind_tickets (
    id                    uuid        primary key default gen_random_uuid(),
    owner_id              text        not null
                                      references public.owners(owner_id)
                                      on delete cascade on update cascade,
    -- The device that initiated binding (must be authenticated); its tickets are deleted when the device is deleted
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

comment on table  public.device_bind_tickets               is 'One-time tickets for QR-code device binding. Only hashes are stored; plaintext appears only in the QR code / phone session.';
comment on column public.device_bind_tickets.ticket_hash   is 'sha256 of the QR ticket; the QR link carries the plaintext ticket (bt_ prefix).';
comment on column public.device_bind_tickets.claim_hash    is 'sha256 of the phone claim secret; exchanged for the new device Token after approval.';
comment on column public.device_bind_tickets.state         is 'pending→requested→approved→consumed; cancel/expire go to cancelled/expired.';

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
-- 2. claim_device_bind_ticket: exchange an "approved" ticket one-time for a new device
--
--    "Verify + create device + mark used" must happen in one transaction, otherwise two requests
--    could pass verification at the same time and each get a Device Token.
--    Here SELECT ... FOR UPDATE locks the ticket row, with a conditional update as a safety net.
--
--    Why the parameters do not include record_device_name and the ticket's device name is used directly:
--    the desktop confirmed "device name + UA" at approval; the stored name follows the ticket
--    (avoiding the phone secretly renaming after approval; the ticket remains the source of truth for consistency).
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

    -- Lock the ticket row to serialize concurrent claims of the same ticket
    select * into v_ticket
      from public.device_bind_tickets t
     where t.ticket_hash = p_ticket_hash
       for update;

    if not found then
        return;
    end if;

    -- The state must be exactly "approved", not expired, and the claim secret must match
    if v_ticket.state <> 'approved'
       or v_ticket.expires_at <= v_now
       or v_ticket.claim_hash is distinct from p_claim_hash then
        return;
    end if;

    -- One ticket produces only one device: the conditional update guarantees atomicity
    update public.device_bind_tickets
       set state = 'consumed', closed_at = v_now
     where id = v_ticket.id
       and state = 'approved';

    if not found then
        return;  -- a concurrent request already claimed it
    end if;

    insert into public.devices (owner_id, device_name, device_token_hash, user_agent, created_at)
    values (
        v_ticket.owner_id,
        coalesce(v_ticket.requested_device_name, 'Scanned device'),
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
    device_name := coalesce(v_ticket.requested_device_name, 'Scanned device');
    return next;
end;
$$;


-- -----------------------------------------------------------------------------
-- 3. Privileges: service_role only
-- -----------------------------------------------------------------------------
alter table public.device_bind_tickets enable row level security;
revoke all on public.device_bind_tickets from anon, authenticated;
grant  all on public.device_bind_tickets to service_role;

revoke execute on function public.claim_device_bind_ticket(text, text, text)
    from public, anon, authenticated;
grant execute on function public.claim_device_bind_ticket(text, text, text)
    to service_role;


-- =============================================================================
-- 4. Self-check queries (can be ignored)
-- =============================================================================
-- select state, count(*) from public.device_bind_tickets group by state;
-- select id from public.devices order by created_at desc limit 5;
