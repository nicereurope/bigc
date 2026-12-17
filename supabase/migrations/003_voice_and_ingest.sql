-- Sprint 2: Privacy status, RLS enforcement, and encrypted essence_vault / style samples

-- 1. Enforce Row Level Security on ALL tables (exclusive access via service_role)
alter table public.projects enable row level security;
alter table public.raw_sources enable row level security;
alter table public.memory_atoms enable row level security;
alter table public.decisions_log enable row level security;
alter table public.essence_vault enable row level security;
alter table public.chat_history enable row level security;

-- 2. Extend raw_sources for ingestion chronology and privacy tracking
alter table public.raw_sources
    add column if not exists source_type text;

alter table public.raw_sources
    add column if not exists occurred_at timestamptz;

alter table public.raw_sources
    add column if not exists privacy_status text not null default 'allowed';

do $$
begin
    if not exists (
        select 1
        from pg_constraint
        where conname = 'raw_sources_privacy_status_check'
    ) then
        alter table public.raw_sources
            add constraint raw_sources_privacy_status_check
            check (privacy_status in ('allowed', 'redacted', 'quarantined_local'));
    end if;
end $$;

create index if not exists idx_raw_sources_occurred_at
    on public.raw_sources(occurred_at desc);

create index if not exists idx_raw_sources_privacy_status
    on public.raw_sources(privacy_status);

-- 3. Extend essence_vault for kind, register, source_label, and Fernet encryption
alter table public.essence_vault
    add column if not exists kind text not null default 'reflection';

alter table public.essence_vault
    add column if not exists register text not null default 'operativo';

alter table public.essence_vault
    add column if not exists source_label text;

alter table public.essence_vault
    add column if not exists is_encrypted boolean not null default false;

do $$
begin
    if not exists (
        select 1
        from pg_constraint
        where conname = 'essence_vault_kind_check'
    ) then
        alter table public.essence_vault
            add constraint essence_vault_kind_check
            check (kind in ('reflection', 'legacy_fact', 'style_sample'));
    end if;

    if not exists (
        select 1
        from pg_constraint
        where conname = 'essence_vault_register_check'
    ) then
        alter table public.essence_vault
            add constraint essence_vault_register_check
            check (register in ('operativo', 'social', 'karina'));
    end if;
end $$;

-- Composite index for fast style sample retrieval without vector cost
create index if not exists idx_essence_vault_kind_register
    on public.essence_vault(kind, register);

-- 4. Ensure service_role retains full privileges
grant usage on schema public to service_role;
grant all privileges on table
    public.projects,
    public.raw_sources,
    public.memory_atoms,
    public.decisions_log,
    public.essence_vault,
    public.chat_history
to service_role;
