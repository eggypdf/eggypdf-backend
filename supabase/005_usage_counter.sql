-- EggyPDF usage counter: daily totals only. No visitor ids, IP addresses, file names or contents.
-- Run once in Supabase > SQL Editor. Safe to run again.
create table if not exists public.usage_daily (
  day date not null,
  tool text not null,
  action text not null,
  device text not null,
  uses bigint not null default 0,
  people bigint not null default 0,
  returning_people bigint not null default 0,
  primary key (day, tool, action, device)
);

alter table public.usage_daily enable row level security;
-- No policies on purpose: only the EggyPDF server (service role) can read or write.
revoke all on public.usage_daily from anon, authenticated;
grant all on public.usage_daily to service_role;

create or replace function public.usage_bump(p_tool text, p_action text, p_device text, p_new boolean, p_back boolean)
returns void language sql security invoker set search_path = '' as $$
  insert into public.usage_daily as u (day, tool, action, device, uses, people, returning_people)
  values ((now() at time zone 'Asia/Dubai')::date, p_tool, p_action, p_device, 1, p_new::int, p_back::int)
  on conflict (day, tool, action, device) do update
    set uses = u.uses + 1,
        people = u.people + excluded.people,
        returning_people = u.returning_people + excluded.returning_people;
$$;

create or replace function public.usage_report(p_days int)
returns json language sql stable security invoker set search_path = '' as $$
  with r as (
    select * from public.usage_daily
    where day > (now() at time zone 'Asia/Dubai')::date - p_days
  )
  select json_build_object(
    'rows', coalesce((select json_agg(t) from (
      select tool, action, device, sum(uses)::bigint as uses, sum(people)::bigint as people,
             sum(returning_people)::bigint as back
      from r group by tool, action, device) t), '[]'::json),
    'days', coalesce((select json_agg(d order by d.day) from (
      select day, sum(uses) filter (where action = 'open')::bigint as opens,
             sum(uses) filter (where action not in ('open', 'share') and action not like 'import%')::bigint as files
      from r group by day) d), '[]'::json),
    'since', (select min(day) from public.usage_daily));
$$;

revoke all on function public.usage_bump(text, text, text, boolean, boolean) from public, anon, authenticated;
revoke all on function public.usage_report(int) from public, anon, authenticated;
grant execute on function public.usage_bump(text, text, text, boolean, boolean) to service_role;
grant execute on function public.usage_report(int) to service_role;
