-- =============================================================================
-- Phase 2 incremental migration: Owner Key and device binding
-- File: database/migrations/0002_device_auth.sql
-- How to run: Supabase Dashboard → SQL Editor → paste the whole block → Run
--
-- Principle: only ADD; never DROP or change the type of existing columns. Phase 1 structures that passed tests stay untouched.
-- Re-runnable (idempotent).
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. owners: add the Owner Key hash and activity time (store only the hash, never plaintext)
-- -----------------------------------------------------------------------------
alter table public.owners
    add column if not exists owner_key_hash       text,
    add column if not exists owner_key_created_at timestamptz,
    add column if not exists last_seen_at         timestamptz;

comment on column public.owners.owner_key_hash is
    'sha256 hex digest of the Owner Key. The plaintext is shown once at generation and never stored.';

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
-- 2. devices: add User-Agent and enforce the Token hash format
-- -----------------------------------------------------------------------------
alter table public.devices
    add column if not exists user_agent text;

comment on column public.devices.user_agent is 'User-Agent at binding time, used only to help identify the device.';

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
-- 3. Privileges follow Phase 1: service_role only, no anon access
-- -----------------------------------------------------------------------------
revoke all on public.owners  from anon, authenticated;
revoke all on public.devices from anon, authenticated;
grant  all on public.owners  to service_role;
grant  all on public.devices to service_role;


-- =============================================================================
-- 4. Self-check queries (can be ignored)
-- =============================================================================
-- select owner_id, owner_key_hash is not null as has_key from public.owners;
-- select device_name, revoked_at, last_seen_at from public.devices order by created_at;
