# power-market-archive

An hourly job that saves free power market data for Ontario, Great Britain and Germany to your own Postgres database. Some of this data disappears: Ontario's system operator (IESO) deletes its hourly price files after about 90 days.

The repo holds the code and a few small samples for its tests, not the data itself. No source needs an API key.

## What it collects

| Market | Prices | Also |
|---|---|---|
| Ontario (IESO) | Real-time (5 min) and day-ahead (hourly) energy for Ontario and 9 zones; operating reserve at chosen nodes | Generator output and available capacity by fuel; capacity auctions |
| Great Britain (Elexon, NESO) | Day-ahead, intraday index, frequency response and reserve auctions | Generator output and forecast usable capacity by fuel; Capacity Market auctions |
| Germany (SMARD, regelleistung.net) | Day-ahead; FCR, aFRR and mFRR capacity | Generator output by fuel |

[PRD.md](PRD.md) lists every dataset with its resolution and start date.

## How it works

- **Fetch** runs hourly on GitHub Actions. It fetches whatever has been published but not yet stored, including revised files, so a late or missed run catches up by itself.
- **Alerts** are GitHub issues labelled `data-alert`. One opens when a source stops working, its data gets too old or the database gets large. It closes on recovery. Each one mentions the repo's owner, so GitHub notifies them.
- **Coverage** runs monthly and commits `COVERAGE.md`, a list of dates and row counts. The commit also stops GitHub from turning off the schedule after 60 days without activity.

All times are in UTC and mark the start of the period. Query the views `price_history` and `fuel_history`, and use their `starts_at_utc` column: every SQL tool shows it unchanged, while some convert `starts_at` to your own time zone. Use `starts_at` in filters, because it is indexed.

## Setup

1. Fork this repo. In the fork, turn on issues (Settings) and workflows (Actions tab), because GitHub turns both off in forks. Then open **Fetch** and **Coverage** in the Actions tab and choose **Enable workflow** on each: scheduled workflows start disabled. Without Coverage's monthly commit, GitHub stops Fetch after 60 days.
2. Create a [Supabase](https://supabase.com) project. The free plan works.
3. In Supabase's SQL editor, run [migrations/0001_init.sql](migrations/0001_init.sql) and then [migrations/0002_utc_views.sql](migrations/0002_utc_views.sql). They create the tables, the views and a limited login called `fetcher`.
4. Give that login a long random password. Letters and digits only, so it needs no escaping in the next step:

   ```sql
   alter role fetcher with password 'your-long-random-password';
   ```

5. In Supabase, click **Connect** and copy the **Session pooler** address (port 5432). Change the user from `postgres` to `fetcher` and put in the new password:

   ```
   postgresql://fetcher.<project-ref>:<password>@<pooler-host>:5432/postgres
   ```

6. Save it as a GitHub Actions repository secret named `DATABASE_URL`.
7. Load the history: open the Fetch workflow, choose **Run workflow** and enter up to 300 minutes. Repeat until each source's latest row in `fetch_runs` shows `items_left` as 0 and no `error`. The German reserve sources can show 1 left until the next day's results are out. Do this soon, because Ontario files expire daily.

## Running locally

You need Python 3.12 or newer.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"

export DATABASE_URL='postgresql://...'
power-archive run --minutes 20
power-archive check
power-archive coverage COVERAGE.md

python -m pytest
```

The database tests start their own temporary Postgres if the server programs are installed. Otherwise set `TEST_DATABASE_URL` to a throwaway database.

## Example queries

Ontario's real-time price by hour, over the last week:

```sql
select date_trunc('hour', starts_at_utc) as hour_utc, round(avg(price), 2) as cad_per_mwh
from price_history
where market = 'ON' and product = 'real_time' and location = 'ONTARIO'
  and starts_at >= now() - interval '7 days'
group by 1
order by 1;
```

Day-ahead against real-time in Toronto:

```sql
with real_time as (
  select date_trunc('hour', starts_at_utc) as starts_at_utc, avg(price) as price
  from price_history
  where market = 'ON' and product = 'real_time' and location = 'TORONTO'
  group by 1
)
select starts_at_utc, day_ahead.price as day_ahead, round(real_time.price, 2) as real_time
from price_history as day_ahead
join real_time using (starts_at_utc)
where day_ahead.market = 'ON' and day_ahead.product = 'day_ahead' and day_ahead.location = 'TORONTO'
order by starts_at_utc;
```

Germany's average, lowest and highest day-ahead price for each of the last 30 days, in UTC days:

```sql
select starts_at_utc::date as day_utc,
       round(avg(price), 2) as average, min(price) as lowest, max(price) as highest
from price_history
where market = 'DE' and product = 'day_ahead'
group by 1
order by 1 desc
limit 30;
```

Units differ between series, so check the `unit` column before comparing them.

## Adding a reserve node

Ontario publishes operating reserve prices only by node. To collect another one, add its name to `src/power_archive/reserve_nodes.txt`, one per line, spelled as in IESO's reserve price reports. The next runs then read the roughly 90 days of files IESO still publishes, so the new node gets that history too. Each node adds roughly 30 MB a year.

## Known gaps

- **Ontario prices from 1 May 2025 to 24 September 2026** are no longer in IESO's free directory, so a new copy of this archive starts after that. Prices from before May 2025 are a different kind and aren't collected.
- **Ontario regulation prices:** IESO's public directory has no report for them.
- **German intraday prices, available capacity and capacity auctions:** no source was found that is free, needs no account and is machine-readable.
- **UK available capacity** is a forecast made two days ahead, not a measurement.

## Storage limit

Supabase's free plan allows 500 MB across your organization. Going over it brings a notice and a grace period, after which requests can be refused. The first full load took 227 MB. New data should add about 285 MB a year, which would reach the limit after about 11 months. An alert opens at 400 MB. You can then drop reserve nodes, average old 5-minute prices by hour or move to a paid plan. The job never deletes prices itself.

## Licence and data terms

The code is under the [MIT licence](LICENSE). The data isn't: each source's own terms apply to its data, and this project hasn't confirmed them. UK day-ahead (N2EX) prices belong to Nord Pool, which sells redistribution rights. Check the terms before you share any data.
