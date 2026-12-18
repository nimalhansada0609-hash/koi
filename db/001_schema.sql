-- koi's database: where it keeps what it has seen.
-- Lives in its own schema, which is not exposed through the project's web API.
-- Row level security is on with no policies, so only the owner connection used by koi can touch it.

create schema if not exists koi;
revoke all on schema koi from public, anon, authenticated;

-- windows (sources) koi watches
create table if not exists koi.windows (
  key        text primary key,
  label      text not null,
  kind       text not null,
  updated_at timestamptz not null default now()
);

-- one row per run
create table if not exists koi.runs (
  id         bigint generated always as identity primary key,
  ran_at     timestamptz not null default now(),
  checks     int not null default 0,
  errors     int not null default 0,
  fresh      int not null default 0,
  sent       int not null default 0
);

-- one row per window visited in a run
create table if not exists koi.visits (
  id         bigint generated always as identity primary key,
  run_id     bigint references koi.runs(id) on delete cascade,
  window_key text not null,
  at         timestamptz not null default now(),
  ok         boolean not null,
  items      int,
  error      text
);
create index if not exists visits_window_at on koi.visits (window_key, at desc);
create index if not exists visits_run on koi.visits (run_id);

-- every job koi has spotted
create table if not exists koi.jobs (
  fp            text primary key,          -- same fingerprint as seen.json
  window_key    text not null,
  title         text not null,
  org           text,
  place         text,
  kind          text,
  link          text,
  published_at  timestamptz,
  first_seen_at timestamptz not null default now(),
  last_seen_at  timestamptz not null default now(),
  liked         boolean,                   -- passed the filters
  stars         smallint,
  tags          text[],
  sent_at      timestamptz                -- when it was sent
);
create index if not exists jobs_first_seen on koi.jobs (first_seen_at desc);
create index if not exists jobs_sent on koi.jobs (sent_at desc) where sent_at is not null;

-- what each user did with an alert (button taps)
create table if not exists koi.taps (
  id         bigint generated always as identity primary key,
  fp         text not null references koi.jobs(fp) on delete cascade,
  who        text not null,
  verdict    text not null,
  at         timestamptz not null default now(),
  unique (fp, who)
);

-- small key/value notes (e.g. where it left off reading taps)
create table if not exists koi.notes (
  key   text primary key,
  value jsonb not null,
  at    timestamptz not null default now()
);

alter table koi.windows enable row level security;
alter table koi.runs enable row level security;
alter table koi.visits  enable row level security;
alter table koi.jobs  enable row level security;
alter table koi.taps   enable row level security;
alter table koi.notes   enable row level security;
revoke all on all tables in schema koi from public, anon, authenticated;
