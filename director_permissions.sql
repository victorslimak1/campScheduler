-- =============================================================================
--  Director permissions: run once on an EXISTING database (the schema file already
--  contains these changes for new installs).
--
--  What changes
--    * Directors may start the solver on their camp while it is a draft (before: OMs/admins only).
--    * Directors may publish their camp, through a function (they still cannot rename, re-date,
--      archive or change the roster of the camp).
--  Directors already see their camp, draft or not, as soon as the OM adds them to the roster.
--  Safe to run more than once.
-- =============================================================================
create or replace function app.can_run_solver(c uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select (app.is_om_or_admin() or app.is_camp_director(c))
     and app.camp_is_open(c) and app.camp_status(c) = 'draft'
$$;

create or replace function app.publish_camp(c uuid) returns void
language plpgsql security definer set search_path = public as $$
begin
  if not (app.is_om_or_admin() or app.is_camp_director(c)) then
    raise exception 'You are not allowed to publish this camp' using errcode = '42501';
  end if;
  if app.camp_status(c) is distinct from 'draft' then
    raise exception 'Only draft camps can be published';
  end if;
  if not exists (select 1 from public.assignments where camp_id = c) then
    raise exception 'There is nothing to publish yet: generate or add assignments first';
  end if;
  update public.camps set status = 'published' where id = c;
end $$;

create or replace function public.publish_camp(camp uuid) returns void
language sql security invoker set search_path = public as $$
  select app.publish_camp(camp)
$$;

grant execute on function app.publish_camp(uuid) to authenticated;
grant execute on function app.can_run_solver(uuid) to authenticated;
revoke all on function public.publish_camp(uuid) from public, anon;
grant execute on function public.publish_camp(uuid) to authenticated;
