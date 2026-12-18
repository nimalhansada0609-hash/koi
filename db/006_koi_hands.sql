-- koi's hands: one place that knows what a tap means.
-- The Telegram listener, the polling fallback in koi.py and the dashboard
-- all call these functions instead of writing to the tables themselves.
--
-- A new role, koi_hands, may run these functions and nothing else: it cannot
-- read, insert, update or delete any table directly. Its password is set separately
-- and never kept in the repo:
--   alter role koi_hands with login password '...';

-- Done or Pass. Done also starts an application (summarised later); Pass drops it.
-- Returns false when the job isn't in the database, so nothing was saved.
create or replace function koi.tap(p_fp text, p_who text, p_verdict text)
returns boolean
language plpgsql security definer
set search_path = pg_catalog, koi
as $$
begin
  if p_verdict not in ('done', 'pass') then
    raise exception 'unknown verdict';
  end if;
  if coalesce(trim(p_who), '') = '' then
    raise exception 'who is missing';
  end if;
  insert into koi.taps (fp, who, verdict)
  select p_fp, p_who, p_verdict where exists (select 1 from koi.jobs where fp = p_fp)
  on conflict (fp, who) do update set verdict = excluded.verdict, at = now();
  if not found then
    return false;
  end if;
  if p_verdict = 'done' then
    insert into koi.applications (fp, who, title, org, link)
    select fp, p_who, title, org, link from koi.jobs where fp = p_fp
    on conflict (fp, who) do nothing;
  else
    delete from koi.applications where fp = p_fp and who = p_who;
  end if;
  return true;
end $$;

-- Undo a tap: forget the verdict and any application it started.
create or replace function koi.untap(p_fp text, p_who text)
returns void
language sql security definer
set search_path = pg_catalog, koi
as $$
  delete from koi.taps where fp = p_fp and who = p_who;
  delete from koi.applications where fp = p_fp and who = p_who;
$$;

-- How an application went: interview | offer | rejected | applied.
-- Picking the status it already has clears it back to 'applied' (same as the Telegram buttons).
-- 'waiting' only notes that the user was asked, so the evening nudge waits a while.
-- Returns the status now stored, or null when there is no such application.
create or replace function koi.set_status(p_fp text, p_who text, p_status text)
returns text
language plpgsql security definer
set search_path = pg_catalog, koi
as $$
declare now_status text;
begin
  if p_status = 'waiting' then
    update koi.applications set nudged_at = now()
    where fp = p_fp and who = p_who returning status into now_status;
    return now_status;
  end if;
  if p_status not in ('applied', 'interview', 'offer', 'rejected') then
    raise exception 'unknown status';
  end if;
  update koi.applications
  set status = case when status = p_status then 'applied' else p_status end,
      status_at = now(), updated_at = now()
  where fp = p_fp and who = p_who
  returning status into now_status;
  return now_status;
end $$;

-- only the owner and the hands may call them
revoke all on function koi.tap(text, text, text), koi.untap(text, text),
                       koi.set_status(text, text, text) from public, anon, authenticated;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'koi_hands') then
    create role koi_hands nologin;
  end if;
end $$;

grant usage on schema koi to koi_hands;
grant execute on function koi.tap(text, text, text), koi.untap(text, text),
                          koi.set_status(text, text, text) to koi_hands;
