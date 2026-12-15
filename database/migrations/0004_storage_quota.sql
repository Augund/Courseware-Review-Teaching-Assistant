-- =============================================================================
-- Phase 4 incremental migration: single bucket (study-materials) project capacity management
-- File: database/migrations/0004_storage_quota.sql
-- How to run: Supabase Dashboard → SQL Editor → paste the whole block → Run
--
-- Design premise (matching the requirements):
--   * The project has **only one bucket**: study-materials (already exists; keep it private; do not migrate or delete).
--   * The application-level total capacity of 1 GB and the per-file limit of 50 MB are both enforced by application config.
--   * 1 GB is an **application-level limit** of this app, not a Supabase official quota;
--     actual used space is the real objects in storage.objects.
--
-- Principle: only ADD; never DROP or change the type of existing columns. Re-runnable (idempotent).
-- No new bucket_id, no multi-bucket tables, and no uploaded_files schema changes.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. storage_reservations: temporary "capacity reservations" during upload
--
--    Why it is needed: 1 GB is a cross-request total limit. When two devices upload at the same time,
--    checking "used + this size <= 1 GB" only in Python lets both requests pass, and after the real writes
--    the limit is exceeded. So before starting the upload, this file's bytes are atomically claimed in the database.
--
--    Lifecycle:
--      reserved  — reserved (capacity claimed, object not yet written)
--      committed — upload + metadata both succeeded (no longer counted as "uncommitted", counted by real objects instead)
--      released  — upload failed/cancelled, quota returned
--    Expiry: records that are reserved and have expires_at < now() are considered invalid and reclaimed on the next reservation.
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

comment on table  public.storage_reservations            is 'Capacity reservations during upload, used to atomically claim the 1 GB project quota under concurrent uploads.';
comment on column public.storage_reservations.status     is 'reserved=reserved; committed=successfully committed; released=failed/cancelled, quota returned.';
comment on column public.storage_reservations.expires_at is 'Reservation expiry time; reclaimed automatically by the next reservation after a process crash.';

create index if not exists idx_storage_reservations_active
    on public.storage_reservations (status, expires_at)
    where status = 'reserved';

create index if not exists idx_storage_reservations_owner_created
    on public.storage_reservations (owner_id, created_at desc);

create index if not exists idx_storage_reservations_path
    on public.storage_reservations (storage_path);


-- -----------------------------------------------------------------------------
-- 2. Usage statistics functions (SECURITY DEFINER)
--
--    PostgREST exposes only the public schema by default, so storage.objects cannot be queried directly.
--    These functions count inside the database with definer privileges, read-only, returning no object paths;
--    the caller gets "object count + total bytes".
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
-- 3. Atomic reservation
--
--    Under a transaction-level advisory lock:
--      a) reclaim expired reservations;
--      b) read real used bytes (storage.objects);
--      c) add still-valid uncommitted reservations;
--      d) if used + reserved + this size > p_total_bytes → return empty (reject);
--      e) otherwise insert the reservation and return the reservation row.
--
--    The 1 GB is a global quota, so the lock key is a **fixed constant** rather than bucketed by owner —
--    concurrent uploads from different Owners must also serialize this "check + claim".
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
    v_lock_key   bigint := 820041;   -- fixed lock key: global 1 GB quota
    v_now        timestamptz := clock_timestamp();
    v_used       bigint := 0;
    v_reserved   bigint := 0;
    v_ttl        integer := greatest(60, least(coalesce(p_ttl_seconds, 900), 3600));
    v_id         uuid;
    v_expires    timestamptz;
begin
    if p_file_size is null or p_file_size <= 0 then
        raise exception 'reserve_storage_slot: file_size must be greater than 0';
    end if;
    if p_total_bytes is null or p_total_bytes <= 0 then
        raise exception 'reserve_storage_slot: total_bytes must be greater than 0';
    end if;

    perform pg_advisory_xact_lock(v_lock_key);

    -- a) Reclaim expired reservations (no upload in progress → do not hold quota)
    update public.storage_reservations r
       set status = 'released', closed_at = v_now
     where r.status = 'reserved'
       and r.expires_at <= v_now;

    -- b) Real used bytes
    select coalesce(sum(t.total_bytes), 0)
      into v_used
      from public.storage_usage_total(p_bucket) t;

    -- c) Still-valid uncommitted reservations
    select coalesce(sum(r.file_size), 0)
      into v_reserved
      from public.storage_reservations r
     where r.status = 'reserved'
       and r.expires_at > v_now;

    -- d) Reject when over the limit: the caller receives an empty result
    if v_used + v_reserved + p_file_size > p_total_bytes then
        return;
    end if;

    -- e) Claim this slice of quota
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
-- 4. Commit / release reservation (both idempotent)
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
-- 5. Global sum of uncommitted reservations
--
--    The 1 GB is a global quota across Owners, so both the UI and the concurrency check need the sum of
--    "all reservations currently valid and not yet committed". Putting it in a function avoids a PostgREST full-table scan.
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
-- 6. Privileges: follow the earlier phases — service_role only
--    anon / authenticated in the browser cannot call these functions even with a key.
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
-- 6. Self-check queries (usable after running; ignore if not needed)
-- =============================================================================
-- Current real usage of study-materials (should match the Storage panel)
-- select * from public.storage_usage_total('study-materials');
--
-- Usage of a given Owner
-- select * from public.storage_usage_by_prefix('study-materials', '<owner_id>/');
--
-- State distribution of the reservations table
-- select status, count(*), sum(file_size) from public.storage_reservations group by status;
--
-- Bucket is still private and the per-file limit is 50MB
-- select id, public, file_size_limit from storage.buckets where id = 'study-materials';
