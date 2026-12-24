-- One row per price series: a market, a product and a location.
create table public.series (
  id smallint generated always as identity primary key,
  market text not null,
  product text not null,
  location text not null,
  currency text not null,
  unit text not null,
  minutes smallint not null,
  source text not null,
  unique (market, product, location, minutes)
);

-- starts_at is the start of the delivery interval, always in UTC.
create table public.prices (
  starts_at timestamptz not null,
  series_id smallint not null references public.series (id),
  price numeric not null,
  loss numeric,
  congestion numeric,
  primary key (series_id, starts_at)
);

create table public.fuel_availability (
  starts_at timestamptz not null,
  market text not null,
  fuel text not null,
  output_mw real,
  available_mw real,
  primary key (market, fuel, starts_at)
);

create table public.capacity_auctions (
  market text not null,
  auction text not null,
  zone text not null,
  season text not null,
  starts_on date not null,
  ends_on date not null,
  price numeric not null,
  currency text not null,
  unit text not null,
  cleared_mw numeric,
  primary key (market, auction, zone, season)
);

-- What has been fetched, and which published version of it.
create table public.fetched_items (
  source text not null,
  item text not null,
  version text not null,
  fetched_at timestamptz not null default now(),
  primary key (source, item)
);

create table public.fetch_runs (
  id bigint generated always as identity primary key,
  source text not null,
  started_at timestamptz not null,
  finished_at timestamptz not null,
  items_ok integer not null,
  items_failed integer not null,
  items_left integer not null,
  rows_written integer not null,
  error text
);
create index fetch_runs_source_started on public.fetch_runs (source, started_at desc);

create view public.price_history with (security_invoker = true) as
select s.market, s.product, s.location, p.starts_at, p.price, p.loss, p.congestion,
       s.currency, s.unit, s.minutes, s.source
from public.prices p join public.series s on s.id = p.series_id;

-- The job logs in as this role. It has no password until one is set by hand.
create role fetcher with login;
grant usage on schema public to fetcher;
grant select, insert, update on public.series, public.prices, public.fuel_availability,
  public.capacity_auctions, public.fetched_items, public.fetch_runs to fetcher;
grant delete on public.fetched_items, public.fetch_runs to fetcher;
grant select on public.price_history to fetcher;

-- Nothing is readable through the public API: no grants, and no policy for its roles.
revoke all on public.series, public.prices, public.fuel_availability, public.capacity_auctions,
  public.fetched_items, public.fetch_runs, public.price_history from anon, authenticated;

alter table public.series enable row level security;
alter table public.prices enable row level security;
alter table public.fuel_availability enable row level security;
alter table public.capacity_auctions enable row level security;
alter table public.fetched_items enable row level security;
alter table public.fetch_runs enable row level security;

create policy fetcher_all on public.series for all to fetcher using (true) with check (true);
create policy fetcher_all on public.prices for all to fetcher using (true) with check (true);
create policy fetcher_all on public.fuel_availability for all to fetcher using (true) with check (true);
create policy fetcher_all on public.capacity_auctions for all to fetcher using (true) with check (true);
create policy fetcher_all on public.fetched_items for all to fetcher using (true) with check (true);
create policy fetcher_all on public.fetch_runs for all to fetcher using (true) with check (true);
