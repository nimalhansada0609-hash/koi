-- Every company koi knows about, whether or not it can watch it yet.
create table if not exists koi.companies (
  name        text primary key,
  status      text not null,          -- watching | blocked | site_gone | not_useful | no_listings
  window_key  text,                   -- set when status = watching
  url         text,
  note        text,
  updated_at  timestamptz not null default now()
);
alter table koi.companies enable row level security;
revoke all on koi.companies from public, anon, authenticated;
grant select on koi.companies to koi_viewer;
drop policy if exists viewer_reads on koi.companies;
create policy viewer_reads on koi.companies for select to koi_viewer using (true);
