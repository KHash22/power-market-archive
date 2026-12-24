-- Views for reading the data. SQL tools may convert starts_at to the reader's own time zone.
-- starts_at_utc carries no zone, so every tool shows it unchanged, in UTC.
drop view public.price_history;
create view public.price_history with (security_invoker = true) as
select s.market, s.product, s.location, p.starts_at at time zone 'UTC' as starts_at_utc,
       p.price, p.loss, p.congestion, s.currency, s.unit, s.minutes, s.source, p.starts_at
from public.prices p join public.series s on s.id = p.series_id;

create view public.fuel_history with (security_invoker = true) as
select market, fuel, starts_at at time zone 'UTC' as starts_at_utc, output_mw, available_mw, starts_at
from public.fuel_availability;

comment on column public.price_history.starts_at_utc is 'Start of the period in UTC. Read and group by this.';
comment on column public.price_history.starts_at is 'The same moment with its zone. Filter by this: it is indexed.';
comment on column public.fuel_history.starts_at_utc is 'Start of the period in UTC. Read and group by this.';
comment on column public.fuel_history.starts_at is 'The same moment with its zone. Filter by this: it is indexed.';

-- Supabase gives its public API roles every new view, so take that back.
revoke all on public.price_history, public.fuel_history from anon, authenticated;
grant select on public.price_history, public.fuel_history to fetcher;
