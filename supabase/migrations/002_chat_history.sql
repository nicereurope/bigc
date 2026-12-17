-- Sprint 1: Persistent chat history for recent conversational context
create table if not exists public.chat_history (
    id uuid primary key default gen_random_uuid(),
    chat_id bigint not null,
    role text not null check (role in ('user', 'assistant')),
    content text not null,
    raw_source_id uuid references public.raw_sources(id) on delete set null,
    created_at timestamptz not null default now()
);

create index if not exists idx_chat_history_chat_created
    on public.chat_history(chat_id, created_at desc);

alter table public.chat_history enable row level security;

grant all privileges on table public.chat_history to service_role;
