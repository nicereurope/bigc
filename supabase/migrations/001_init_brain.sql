-- Sprint 0: Initial brain schema for dearbigC TWIN (miniC)
create extension if not exists vector;
create extension if not exists pgcrypto;

create table if not exists public.projects (
    id uuid primary key default gen_random_uuid(),
    slug text not null unique,
    name text not null,
    description text,
    status text not null default 'active',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.raw_sources (
    id uuid primary key default gen_random_uuid(),
    project_id uuid references public.projects(id) on delete set null,
    source_type text not null,
    source_uri text,
    content_hash text not null unique,
    content_text text,
    metadata jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);

create index if not exists idx_raw_sources_project_id on public.raw_sources(project_id);
create index if not exists idx_raw_sources_source_type on public.raw_sources(source_type);

create table if not exists public.memory_atoms (
    id uuid primary key default gen_random_uuid(),
    project_id uuid references public.projects(id) on delete set null,
    raw_source_id uuid references public.raw_sources(id) on delete set null,
    atom_type text not null default 'fact',
    content text not null,
    metadata jsonb not null default '{}'::jsonb,
    embedding vector(768),
    fts tsvector generated always as (
        to_tsvector('spanish', coalesce(content, ''))
    ) stored,
    superseded_by uuid references public.memory_atoms(id) on delete set null,
    created_at timestamptz not null default now()
);

create index if not exists idx_memory_atoms_project_id on public.memory_atoms(project_id);
create index if not exists idx_memory_atoms_raw_source_id on public.memory_atoms(raw_source_id);
create index if not exists idx_memory_atoms_superseded_by on public.memory_atoms(superseded_by);
create index if not exists idx_memory_atoms_fts_gin on public.memory_atoms using gin (fts);
create index if not exists idx_memory_atoms_embedding_hnsw
    on public.memory_atoms using hnsw (embedding vector_cosine_ops);

create table if not exists public.decisions_log (
    id uuid primary key default gen_random_uuid(),
    project_id uuid references public.projects(id) on delete set null,
    raw_source_id uuid references public.raw_sources(id) on delete set null,
    title text not null,
    decision text not null,
    alternatives_rejected text[] not null default '{}',
    rationale text not null,
    metadata jsonb not null default '{}'::jsonb,
    embedding vector(768),
    fts tsvector generated always as (
        to_tsvector(
            'spanish',
            coalesce(title, '') || ' ' || coalesce(decision, '') || ' ' || coalesce(rationale, '')
        )
    ) stored,
    created_at timestamptz not null default now()
);

create index if not exists idx_decisions_log_project_id on public.decisions_log(project_id);
create index if not exists idx_decisions_log_raw_source_id on public.decisions_log(raw_source_id);
create index if not exists idx_decisions_log_fts_gin on public.decisions_log using gin (fts);
create index if not exists idx_decisions_log_embedding_hnsw
    on public.decisions_log using hnsw (embedding vector_cosine_ops);

create table if not exists public.essence_vault (
    id uuid primary key default gen_random_uuid(),
    raw_source_id uuid references public.raw_sources(id) on delete set null,
    title text,
    content text,
    for_karina boolean not null default false,
    audio_path text,
    metadata jsonb not null default '{}'::jsonb,
    embedding vector(768),
    created_at timestamptz not null default now()
);

create index if not exists idx_essence_vault_raw_source_id on public.essence_vault(raw_source_id);
create index if not exists idx_essence_vault_for_karina on public.essence_vault(for_karina);
create index if not exists idx_essence_vault_embedding_hnsw
    on public.essence_vault using hnsw (embedding vector_cosine_ops);

create or replace function public.search_brain(
    query_text text,
    query_embedding vector(768),
    match_count int default 8,
    filter_project_slug text default null
)
returns table (
    source_table text,
    id uuid,
    project_slug text,
    content text,
    metadata jsonb,
    vector_score float8,
    text_score float8,
    combined_score float8,
    created_at timestamptz
)
language sql
stable
as $$
    with parsed_query as (
        select
            case
                when nullif(btrim(query_text), '') is not null
                then websearch_to_tsquery('spanish', btrim(query_text))
                else null::tsquery
            end as tsq
    ),
    atom_matches as (
        select
            'memory_atoms'::text as source_table,
            ma.id,
            p.slug as project_slug,
            ma.content,
            ma.metadata,
            case
                when query_embedding is not null and ma.embedding is not null
                then 1.0 - (ma.embedding <=> query_embedding)
                else 0.0
            end as vector_score,
            case
                when pq.tsq is not null and ma.fts @@ pq.tsq
                then ts_rank_cd(ma.fts, pq.tsq)::float8
                else 0.0
            end as text_score,
            ma.created_at
        from public.memory_atoms ma
        cross join parsed_query pq
        left join public.projects p on p.id = ma.project_id
        where ma.superseded_by is null
          and (filter_project_slug is null or p.slug = filter_project_slug)
          and (
              (query_embedding is not null and ma.embedding is not null)
              or (pq.tsq is not null and ma.fts @@ pq.tsq)
          )
    ),
    decision_matches as (
        select
            'decisions_log'::text as source_table,
            dl.id,
            p.slug as project_slug,
            dl.title || ': ' || dl.decision || ' | Rationale: ' || dl.rationale as content,
            dl.metadata || jsonb_build_object(
                'title', dl.title,
                'alternatives_rejected', dl.alternatives_rejected
            ) as metadata,
            case
                when query_embedding is not null and dl.embedding is not null
                then 1.0 - (dl.embedding <=> query_embedding)
                else 0.0
            end as vector_score,
            case
                when pq.tsq is not null and dl.fts @@ pq.tsq
                then ts_rank_cd(dl.fts, pq.tsq)::float8
                else 0.0
            end as text_score,
            dl.created_at
        from public.decisions_log dl
        cross join parsed_query pq
        left join public.projects p on p.id = dl.project_id
        where (filter_project_slug is null or p.slug = filter_project_slug)
          and (
              (query_embedding is not null and dl.embedding is not null)
              or (pq.tsq is not null and dl.fts @@ pq.tsq)
          )
    ),
    combined as (
        select
            source_table,
            id,
            project_slug,
            content,
            metadata,
            vector_score,
            text_score,
            case
                when query_embedding is not null and nullif(btrim(query_text), '') is not null
                then (0.7 * vector_score) + (0.3 * least(text_score, 1.0))
                when query_embedding is not null
                then vector_score
                else text_score
            end as combined_score,
            created_at
        from (
            select * from atom_matches
            union all
            select * from decision_matches
        ) all_hits
    )
    select
        source_table,
        id,
        project_slug,
        content,
        metadata,
        vector_score,
        text_score,
        combined_score,
        created_at
    from combined
    order by combined_score desc, created_at desc
    limit greatest(match_count, 1);
$$;

-- Enable RLS on all tables (service_role bypasses RLS; anon/authenticated blocked by default)
alter table public.projects enable row level security;
alter table public.raw_sources enable row level security;
alter table public.memory_atoms enable row level security;
alter table public.decisions_log enable row level security;
alter table public.essence_vault enable row level security;

-- Ensure service_role has full access to schema, tables, and RPC
grant usage on schema public to service_role;
grant all privileges on table
    public.projects,
    public.raw_sources,
    public.memory_atoms,
    public.decisions_log,
    public.essence_vault
to service_role;
grant execute on function public.search_brain(text, vector, int, text) to service_role;


