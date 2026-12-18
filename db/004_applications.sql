-- What each user actually applied for, with a short summary of the ad kept for later.
create table if not exists koi.applications (
  id            bigint generated always as identity primary key,
  fp            text not null references koi.jobs(fp) on delete cascade,
  who           text not null,
  title         text not null,
  org           text,
  link          text,
  applied_at    timestamptz not null default now(),
  status        text not null default 'applied',
  summary_company text,
  summary_role    text,
  skills          text[],
  closing         text,
  raw_text        text,
  summary_state   text not null default 'pending',   -- pending | done | failed
  attempts        int not null default 0,
  updated_at      timestamptz not null default now(),
  unique (fp, who)
);
create index if not exists applications_who on koi.applications (who, applied_at desc);

-- what Gemini thought of each job it was asked about (one answer per job)
create table if not exists koi.opinions (
  fp        text primary key references koi.jobs(fp) on delete cascade,
  fit       text not null,          -- strong | maybe | no
  stars     smallint,
  reason    text,
  at        timestamptz not null default now()
);

alter table koi.applications enable row level security;
alter table koi.opinions enable row level security;
revoke all on koi.applications, koi.opinions from public, anon, authenticated;
grant select on koi.applications, koi.opinions to koi_viewer;
drop policy if exists viewer_reads on koi.applications;
create policy viewer_reads on koi.applications for select to koi_viewer using (true);
drop policy if exists viewer_reads on koi.opinions;
create policy viewer_reads on koi.opinions for select to koi_viewer using (true);

-- every Applied tap so far becomes an application
insert into koi.applications (fp, who, title, org, link, applied_at)
select p.fp, p.who, c.title, c.org, c.link, p.at
from koi.taps p join koi.jobs c using (fp)
where p.verdict = 'done' and c.window_key <> 'practice'
on conflict (fp, who) do nothing;
