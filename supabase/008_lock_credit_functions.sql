-- Only the EggyPDF server may run the credit and creator-code functions.
-- Postgres lets everyone run a new function by default, so that is taken away here.
-- Applied to the live database on 1 January 2027. Safe to run again.
do $$
declare f regprocedure;
begin
  for f in
    select p.oid::regprocedure from pg_proc p
    where p.pronamespace = 'public'::regnamespace
      and p.proname in ('refresh_career_credit_cycle', 'consume_career_credits',
                        'refund_career_credits', 'redeem_creator_code')
  loop
    execute format('revoke all on function %s from public, anon, authenticated', f);
    execute format('grant execute on function %s to service_role', f);
  end loop;
end $$;
