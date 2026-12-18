-- A read-only role for the dashboard.
-- Its password is set separately and never kept in the repo:
--   alter role koi_viewer with login password '...';
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'koi_viewer') then
    create role koi_viewer nologin;
  end if;
end $$;

grant usage on schema koi to koi_viewer;
grant select on all tables in schema koi to koi_viewer;
alter default privileges in schema koi grant select on tables to koi_viewer;

-- row level security is on, so the viewer needs its own read-only policies
do $$
declare t text;
begin
  foreach t in array array['windows','runs','visits','jobs','taps','notes'] loop
    execute format('drop policy if exists viewer_reads on koi.%I', t);
    execute format('create policy viewer_reads on koi.%I for select to koi_viewer using (true)', t);
  end loop;
end $$;
