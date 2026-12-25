-- EggyPDF stats, full setup: hourly totals (Dubai time), country, traffic source, language and the live view.
-- No visitor ids or IP addresses. Live rows are deleted after 48 hours.
-- Run once in Supabase > SQL Editor. Safe to run again. Existing numbers are kept.
create table if not exists public.usage_hourly (
  day date not null,
  hour smallint not null check (hour between 0 and 23),
  tool text not null,
  action text not null,
  uses bigint not null default 0,
  primary key (day, hour, tool, action)
);

alter table public.usage_hourly enable row level security;
revoke all on public.usage_hourly from anon, authenticated;
grant all on public.usage_hourly to service_role;

create table if not exists public.usage_detail (
  day date not null,
  tool text not null,
  action text not null,
  kind text not null check (kind in ('country', 'source', 'lang')),
  value text not null,
  uses bigint not null default 0,
  primary key (day, tool, action, kind, value)
);

alter table public.usage_detail enable row level security;
revoke all on public.usage_detail from anon, authenticated;
grant all on public.usage_detail to service_role;

create table if not exists public.usage_live (
  id bigint generated always as identity primary key,
  at timestamptz not null default now(),
  tool text not null,
  action text not null,
  device text not null,
  country text not null default '',
  source text not null default ''
);
create index if not exists usage_live_at on public.usage_live (at);

alter table public.usage_live enable row level security;
revoke all on public.usage_live from anon, authenticated;
grant all on public.usage_live to service_role;

create or replace function public.usage_ping(p_tool text, p_action text, p_device text, p_country text, p_source text)
returns void language sql security invoker set search_path = '' as $$
  insert into public.usage_live (tool, action, device, country, source)
  values (p_tool, p_action, p_device, coalesce(p_country, ''), coalesce(p_source, ''));
  delete from public.usage_live where random() < 0.02 and at < now() - interval '48 hours';
$$;

create or replace function public.usage_live_view()
returns json language sql stable security invoker set search_path = '' as $$
  with l as (select * from public.usage_live where at > now() - interval '48 hours')
  select json_build_object(
    'now', coalesce((select json_agg(x) from (
      select tool, country, source, device, count(*)::int as n from l
      where at > now() - interval '60 seconds' and tool <> 'site' and action in ('open', 'ping')
      group by tool, country, source, device order by 5 desc limit 200) x), '[]'::json),
    'minutes', coalesce((select json_agg(x) from (
      select floor(extract(epoch from now() - at) / 60)::int as ago,
             count(*) filter (where tool = 'site')::int as visitors,
             count(*) filter (where tool <> 'site' and action = 'open')::int as opens
      from l where at > now() - interval '60 minutes' and action = 'open' group by 1) x), '[]'::json),
    'feed', coalesce((select json_agg(x) from (
      select to_char(at at time zone 'Asia/Dubai', 'HH12:MI am') as time, floor(extract(epoch from now() - at))::int as ago,
             tool, action, device, country, source
      from l where action <> 'ping' and tool <> 'site' order by at desc limit 40) x), '[]'::json),
    'today', coalesce((select json_agg(x) from (
      select day, hour, tool, action, uses from public.usage_hourly
      where day = (now() at time zone 'Asia/Dubai')::date) x), '[]'::json),
    'day', (now() at time zone 'Asia/Dubai')::date);
$$;

create or replace function public.usage_bump(p_tool text, p_action text, p_device text, p_new boolean, p_back boolean)
returns void language sql security invoker set search_path = '' as $$
  insert into public.usage_daily as u (day, tool, action, device, uses, people, returning_people)
  values ((now() at time zone 'Asia/Dubai')::date, p_tool, p_action, p_device, 1, p_new::int, p_back::int)
  on conflict (day, tool, action, device) do update
    set uses = u.uses + 1,
        people = u.people + excluded.people,
        returning_people = u.returning_people + excluded.returning_people;
  insert into public.usage_hourly as h (day, hour, tool, action, uses)
  values ((now() at time zone 'Asia/Dubai')::date, extract(hour from now() at time zone 'Asia/Dubai')::smallint, p_tool, p_action, 1)
  on conflict (day, hour, tool, action) do update set uses = h.uses + 1;
$$;

create or replace function public.usage_track(p_tool text, p_action text, p_device text, p_new boolean, p_back boolean,
  p_country text, p_source text, p_lang text)
returns void language sql security invoker set search_path = '' as $$
  select public.usage_bump(p_tool, p_action, p_device, p_new, p_back);
  insert into public.usage_detail as d (day, tool, action, kind, value, uses)
  select (now() at time zone 'Asia/Dubai')::date, p_tool, p_action, v.kind, v.value, 1
  from (values ('country', p_country), ('source', p_source), ('lang', p_lang)) as v(kind, value)
  where v.value <> ''
  on conflict (day, tool, action, kind, value) do update set uses = d.uses + 1;
  select public.usage_ping(p_tool, p_action, p_device, p_country, p_source);
$$;

create or replace function public.usage_report(p_days int)
returns json language sql stable security invoker set search_path = '' as $$
  with r as (
    select * from public.usage_daily
    where day > (now() at time zone 'Asia/Dubai')::date - p_days
  ), h as (
    select * from public.usage_hourly
    where day > (now() at time zone 'Asia/Dubai')::date - p_days
  )
  , c as (
    select tool, kind, value,
           case when action = 'open' then 'open'
                when action = 'share' or action like 'import%' then 'other' else 'file' end as what, uses
    from public.usage_detail where day > (now() at time zone 'Asia/Dubai')::date - p_days
  ), old as (
    select * from public.usage_daily
    where day > (now() at time zone 'Asia/Dubai')::date - 2 * p_days
      and day <= (now() at time zone 'Asia/Dubai')::date - p_days
  ), goal as (
    select * from public.usage_daily
    where day > (now() at time zone 'Asia/Dubai')::date - 30 and tool = 'studio' and action in ('word', 'excel')
  )
  select json_build_object(
    'rows', coalesce((select json_agg(t) from (
      select tool, action, device, sum(uses)::bigint as uses, sum(people)::bigint as people,
             sum(returning_people)::bigint as back
      from r group by tool, action, device) t), '[]'::json),
    'days', coalesce((select json_agg(d order by d.day) from (
      select day, sum(uses) filter (where tool = 'site')::bigint as visitors,
             sum(uses) filter (where tool <> 'site' and action = 'open')::bigint as opens,
             sum(uses) filter (where action not in ('open', 'share') and action not like 'import%')::bigint as files
      from r group by day) d), '[]'::json),
    'since', (select min(day) from public.usage_daily),
    'hours', coalesce((select json_agg(x) from (
      select hour, sum(uses) filter (where tool = 'site')::bigint as visitors,
             sum(uses) filter (where tool <> 'site' and action = 'open')::bigint as opens,
             sum(uses) filter (where action not in ('open', 'share') and action not like 'import%')::bigint as files
      from h group by hour) x), '[]'::json),
    'timetable', coalesce((select json_agg(x) from (
      select day, hour, tool, action, uses from h
      where day > (now() at time zone 'Asia/Dubai')::date - 31
      order by day desc, hour desc limit 12000) x), '[]'::json),
    'hours_since', (select min(day) from public.usage_hourly),
    'tool_hours', coalesce((select json_agg(x) from (
      select tool, hour, sum(uses)::bigint as uses from h where tool <> 'site' and action = 'open'
      group by tool, hour) x), '[]'::json),
    'details', coalesce((select json_agg(x) from (
      select tool, kind, value, what, sum(uses)::bigint as uses from c where what <> 'other'
      group by tool, kind, value, what order by 5 desc limit 6000) x), '[]'::json),
    'details_since', (select min(day) from public.usage_detail),
    'prev', (select json_build_object(
      'visitors', coalesce(sum(uses) filter (where tool = 'site'), 0),
      'opens', coalesce(sum(uses) filter (where tool <> 'site' and action = 'open'), 0),
      'files', coalesce(sum(uses) filter (where action not in ('open', 'share') and action not like 'import%'), 0),
      'days', count(distinct day)) from old),
    'goal', (select json_build_object('people', coalesce(sum(people), 0), 'back', coalesce(sum(returning_people), 0)) from goal));
$$;

revoke all on function public.usage_bump(text, text, text, boolean, boolean) from public, anon, authenticated;
revoke all on function public.usage_ping(text, text, text, text, text) from public, anon, authenticated;
revoke all on function public.usage_live_view() from public, anon, authenticated;
revoke all on function public.usage_track(text, text, text, boolean, boolean, text, text, text) from public, anon, authenticated;
revoke all on function public.usage_report(int) from public, anon, authenticated;
grant execute on function public.usage_bump(text, text, text, boolean, boolean) to service_role;
grant execute on function public.usage_report(int) to service_role;
grant execute on function public.usage_track(text, text, text, boolean, boolean, text, text, text) to service_role;
grant execute on function public.usage_ping(text, text, text, text, text) to service_role;
grant execute on function public.usage_live_view() to service_role;
