# PRD: power-market-archive

Status: live since 24 December 2026, in its first 7 days of unattended running. Last updated 24 December 2026.

## 1. Problem and goal

Power market data is published free, but it is scattered across sites, comes in different formats, and some of it disappears. Ontario's system operator (IESO) deletes its hourly price files after about 90 days. Anything not saved by then is gone from its public directory.

**Goal:** a job that runs every hour, unattended, and builds a gap-free history of power market data for Ontario, Great Britain and Germany in a Supabase (Postgres) database.

## 2. Users and use

- **Primary user:** the repo owner, querying the database with SQL for historical analysis.
- **Secondary users:** anyone who forks the repo and points it at their own database.
- **Not a live feed:** data arrives hourly, sometimes later, so it isn't suitable for acting on current prices.

## 3. Scope

No source below needs an API key. "History from" is the earliest data this project will load.

### Ontario (IESO public reports)

| Data | Resolution | History from |
|---|---|---|
| Real-time energy price: Ontario and 9 zones, with loss and congestion | 5 min | 24 Sept 2026 |
| Day-ahead energy price: Ontario and 9 zones, with loss and congestion | Hourly | 25 Sept 2026 |
| Hourly energy prices for the missing months, Ontario and 9 zones, loaded once from copies on GitHub | Hourly | 3 May 2025 (zones: 20 May 2025) |
| Real-time operating reserve price: 3 products at 4 nodes, with congestion | 5 min | 24 Sept 2026 |
| Day-ahead operating reserve price: 3 products at 4 nodes, with congestion | Hourly | 25 Sept 2026 |
| Generator output and available capacity by fuel type | Hourly | Jan 2024 |
| Capacity Auction clearing prices by zone and season | Per auction | 2021 auction |

- **Zones:** East, Essa, Niagara, Northeast, Northwest, Ottawa, Southwest, Toronto, West.
- **Reserve products:** 10-minute spinning (10S), 10-minute non-spinning (10N), 30-minute (30R).
- **Reserve nodes:** `RICHVIEW-230.REFERENCE:LMP`, `NEXTSTAR-LT.T12`, `PARRYSOUND-LT.T12`, `LAKESUPERIOR-LT.STG1`. The list is a config setting.
- **Toronto:** requested as a reserve location, but IESO publishes reserve prices only by node. Toronto's energy price is covered as a zone.

### Great Britain (Elexon and NESO)

| Data | Source | Resolution | History from |
|---|---|---|---|
| N2EX day-ahead price | NESO | Hourly | 20 Sept 2021 |
| Intraday market index price (APX) | Elexon | 30 min | 12 Sept 2016 |
| Response auctions: Dynamic Containment, Moderation, Regulation | NESO | 4-hour blocks | Sept 2021 |
| Balancing Reserve | NESO | 30 min | March 2024 |
| Quick Reserve, Slow Reserve | NESO | 30 min | first auction in the archives |
| Static Firm Frequency Response auctions | NESO | 4-hour blocks | first auction in the archive |
| STOR auctions (history only, ended 31 March 2026) | NESO | Daily | 1 April 2021 |
| Capacity Market clearing prices | NESO | Per auction | 2016-17 delivery year |
| Generator output by fuel type | Elexon | Hourly, from 30 min | Jan 2024 |
| Forecast usable capacity by fuel type | Elexon | Daily | Jan 2024 |

### Germany (SMARD and regelleistung.net)

| Data | Source | Resolution | History from |
|---|---|---|---|
| Day-ahead price, DE-LU zone | SMARD | Hourly, then 15 min from 1 Oct 2025 | Oct 2018 |
| FCR capacity price | regelleistung.net | 4-hour blocks | Jan 2021 |
| aFRR and mFRR capacity prices, up and down, average and marginal | regelleistung.net | 4-hour blocks | Jan 2021 |
| Generator output by fuel type | SMARD | Hourly | Jan 2024 |

The German day-ahead auction moved to 15-minute prices on 1 October 2025. SMARD repeats the hourly price four times before that date, so earlier data is stored hourly to save space.

### Out of scope

- Ontario prices from before the May 2025 market redesign (a different kind of price).
- UK and German imbalance prices, and activation energy prices.
- Measured grid frequency in Hz.
- Individual generators and outage events.
- A dashboard, a public API, or publishing the data itself.

## 4. Known gaps

- **Ontario prices, 1 May 2025 to 24 Sept 2026:** no longer in IESO's free directory, apart from two single hours in September. Hourly energy prices were filled from two copies on GitHub: [Ontario-wide](https://github.com/SoushiantF/rodan-battery-scheduling) and [zones](https://github.com/lulopdz/lrg-dashboard).
  - They were loaded once by the owner, outside this code, so a fork doesn't get them.
  - They are stored as separate products, `day_ahead_backfill` and `real_time_backfill`, and the `source` column names the copy. Real-time is the average of the hour's 5-minute prices. Loss and congestion are missing.
  - **Still missing:** 1 and 2 May 2025, day-ahead for 22 May 2025, Ontario-wide real-time at 23:00 UTC on 24 July 2025, zones before 20 May 2025, and all reserve prices.
  - **Checked** against IESO's own live and archived files: 240 of 240 day-ahead hours and 43 of 44 real-time hours matched within a cent for Ontario, as did 1,440 zone prices from September 2026. In 15 of 11,808 real-time hours the Ontario price falls outside its zones' range, so one of the copies is slightly off. The largest differences are at 23:00 UTC on 4 December 2025 and the hour after.
- **Short gaps at the source:** IESO leaves some five-minute prices blank and never fills them. Elexon's intraday index has no value for 2,996 of its 180,252 half-hours. Nine STOR days have no clearing price.
- **Ontario regulation prices:** IESO's public directory has no price report for regulation service.
- **German intraday prices:** none. The one licence-free source found, the ID-AEP index on netztransparenz.de, needs an account and was dropped.
- **German available capacity:** output only. Outage data needs an ENTSO-E account.
- **German capacity auctions:** the first closed on [8 September 2026](https://bundesnetzagentur.de/SharedDocs/Pressemitteilungen/EN/2026/20260721_StromVKG.html). No machine-readable results source has been found yet.
- **Ontario generator output can be understated.** Some units, mostly gas, publish no output reading for some hours, and the fuel total adds up only what is published.
- **UK available capacity is a forecast,** published 2 to 14 days ahead, not a measured value. The 2-day-ahead figure, from the last forecast issued before midnight in London, is used for every hour of the day.
- **UK generator output has false zeros at the source.** Elexon sometimes reports 0 MW for every generator at once. Those half-hours are treated as missing, and so is the hour they belong to. Half-hours next to them can be far too low, and are stored as published.

## 5. Architecture and data flow

```
GitHub Actions (hourly, or started by hand for backfill)
  -> for each source: list what is published
  -> compare with fetched_items: what is new or changed?
  -> download and parse
  -> write rows and the fetched_items entry in one transaction
  -> log to fetch_runs, then check freshness and database size
```

- **One module per provider** handles listing, downloading and parsing. A shared step handles all database writes.
- **Failures are isolated:** one source failing doesn't stop the others. Each source is held to its share of the run, and time left over goes back to those with a backlog.
- **Partly readable files:** what can be read is stored, but the file counts as failed and is tried again.
- **Requests are limited per site:** at most four at a time, and spaced out for sites that ask for it or need it, with timeouts and retries.
- **Stack:** Python 3.12 and plain Postgres SQL.

### Data model

| Table | Holds | Unique by |
|---|---|---|
| `series` | One row per price series: market, product, location, currency, unit, resolution, source | market, product, location, resolution |
| `prices` | Start time, price, and loss and congestion where published | series, start time |
| `fuel_availability` | Output MW and available MW | market, fuel, start time |
| `capacity_auctions` | Clearing price, unit, cleared MW, delivery period | market, auction, zone, season |
| `fetched_items` | Which file or time window was fetched, and which published version | source, item |
| `fetch_runs` | Start, finish, rows written and errors for each source and run, kept for 90 days | run |

Two views are meant for reading: `price_history` joins prices to their series, and `fuel_history` shows generator data. Both give times in UTC (see Time handling).

Prices are stored as exact decimals. Units differ and are recorded per series: for example, FCR is priced in EUR/MW per 4-hour block, but aFRR and mFRR in EUR/MW per hour.

### Time handling

**Rule: every time series is stored and shown in UTC,** so clock changes never cause confusion. Each time marks the **start** of the period.

- **Local times are converted once,** when a source is read, and are never stored.
- **Reading the data:** some SQL tools convert times to the reader's own time zone. The views `price_history` and `fuel_history` therefore have a `starts_at_utc` column that every tool shows unchanged. Read and group by that column. Filter by `starts_at`, which is indexed.
- **Reports, alerts and the README's example queries** also use UTC. A day in them is a UTC day, which starts a few hours apart from the local market day.
- **Not affected:** capacity auction delivery periods are calendar dates, not times.

How each market's published times are converted:

- **Ontario:** Eastern Standard Time all year, with no clock changes. Delivery hour 14 covers 13:00 to 14:00, and interval 1 is its first five minutes.
- **UK:** Elexon and NESO auction times are already in UTC. N2EX periods are read as UTC within the stated calendar date.
- **Germany:** SMARD times are absolute timestamps. Reserve blocks such as `00_04` are read as German local time, so a block lasts 3 or 5 hours when the clocks change.

## 6. Scheduling, catch-up and revisions

- **Schedule:** hourly, away from the top of the hour. The same job can be started by hand with a longer time limit for backfill.
- **Catch-up:** a run fetches whatever is published but not recorded, however old. Late, failed or skipped runs repair themselves, provided Ontario is caught up before IESO's roughly 90-day deletion.
- **Revisions:** IESO reissues prices. In about 90 days, 22 or so hourly files per report were changed more than a day after delivery, some about 10 days later. IESO numbers every issue of a file. `fetched_items` records that number, and a higher one triggers a new fetch. File times aren't used, because IESO's two mirrors disagree about them.
- **Reruns are safe:** existing rows are updated only when a value has changed, so there are no duplicates.
- **Keeping the schedule on:** GitHub [disables schedules in public repos after 60 days without activity](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows). A monthly job commits a short coverage report (dates and row counts, no prices), which counts as activity.

## 7. Alerts

The job opens a GitHub issue, and closes it on recovery, when:

- a source has had no successful run for 6 hours. A new source is counted from its first run.
- a source's newest data is too old. Starting limits are 6 hours for hourly sources and 36 hours for daily ones. If a source has several products, locations or fuels, the one furthest behind counts, apart from those known to have ended. The UK capacity forecast must always reach past the current time.
- the database passes 400 MB.

Each issue mentions the repo's owner, because GitHub emails only people who watch a repo or are mentioned. Issues are public, so apart from that they contain only the source name and the error. If the whole job fails, GitHub's own workflow failure notice is the fallback.

## 8. Security

- The job logs in as a limited `fetcher` role that can only read and write these tables. It never uses the admin login.
- The credential is stored in GitHub Secrets and never in code, logs or issues.
- Row-level security is on, with no public access through Supabase's API.
- Workflows that hold the credential never run on pull requests.

## 9. Storage budget

Supabase's free plan has a [500 MB database quota](https://supabase.com/docs/guides/platform/database-size.md), counted across the whole organization and averaged over the billing period. Going over it brings a notice, then a grace period, then possibly a restriction in which requests are refused. It doesn't make the database read-only by itself.

**Measured after the first full load on 24 December 2026:** 247 MB in total, including 20 MB for the filled Ontario months, with 1.58M price rows at 95 bytes each and 0.72M generator rows at 119 bytes each, indexes included. The yearly figures below apply those sizes to the expected number of rows.

| Data | Working | Rows a year | MB a year |
|---|---|---|---|
| Ontario real-time energy | 10 locations x 105,120 intervals | 1.05M | 99 |
| Ontario real-time reserve | 4 nodes x 3 products x 105,120 | 1.26M | 119 |
| Ontario day-ahead energy and reserve | 22 series x 8,760 hours | 0.19M | 18 |
| UK prices | 120k auction rows + 26k others | 0.15M | 14 |
| German prices | 35k day-ahead + 20k reserve | 0.05M | 5 |
| Fuel types, all markets | 28 x 8,760 hours | 0.25M | 29 |
| **Total** | | **2.95M** | **about 285** |

- **Result:** the 400 MB warning would come after about 6 months, and the 500 MB limit after about 10 and a half.
- **Main driver:** each reserve node costs about 30 MB a year.
- **Options when the warning fires:** drop nodes, reduce old 5-minute data to hourly averages, or move to a paid plan. This is the owner's decision; the job never deletes prices by itself.

## 10. Hosting

**Choice: GitHub Actions.** It is [free on standard runners for public repos](https://docs.github.com/en/actions/reference/usage-limits-billing-and-administration), needs no server, and keeps code, schedule, logs and alerts together. Its weakness is that runs can start late, which the catch-up design absorbs.

| Alternative | Why not |
|---|---|
| Oracle Always Free server | Can be reclaimed when idle, and is a machine to maintain |
| Small paid server | Reliable, but costs money and upkeep that an hourly job doesn't justify |
| Supabase scheduled functions | Not tested. Large files and long backfills looked like a poor fit |
| Cloudflare Workers, Google Cloud Run | Not evaluated: no reliable information found on their free limits |

A server becomes the better choice only if data is needed within minutes.

**Database:** a new Supabase project on the free plan, in us-east-1. The job connects through Supabase's connection pooler, because the direct address wasn't reachable in testing.

## 11. What is verified and what is not

**Verified against live sources in December 2026**
- Every source in section 3 returned data without a key.
- IESO's retention of about 90 days, its late revisions, and 24 delivery hours on a clock-change day.
- The four reserve nodes appear in both the real-time and day-ahead reports.
- German reserve results go back to January 2021. The site serves only whole years, whole finished months and single days, and returns an empty file for any other range.
- Elexon's intraday index starts on 12 September 2016. Requests are limited to 7 days.
- IESO quotes Capacity Auction prices in dollars per MW per business day.
- German 15-minute prices first differ within an hour on 1 October 2025, local time.
- N2EX periods are UTC. NESO labels them GMT, and over 672 hours in July 2026 UTC fitted the intraday index better (correlation 0.907) than UK local time (0.872) or central European time (0.774).

**Estimated or unconfirmed**
- How fast storage will grow. The size of a row is measured, but the yearly totals are calculated.
- **Licensing:** reuse terms haven't been confirmed for any source. The N2EX prices belong to Nord Pool, which sells redistribution rights separately. The two GitHub copies used for Ontario's missing months state no licence. The database therefore stays private, and the repo contains no data beyond the small samples its tests need.
- **German reserve blocks:** local time is assumed from the product names.

## 12. Acceptance criteria

1. Every source in section 3 has data from its stated start to its latest publication, apart from the known gaps.
2. An immediate second run adds no duplicate rows.
3. After a deliberately skipped run, the next one fills the hole.
4. A higher published version number causes a re-fetch and updates the stored price.
5. Parser tests pass on small saved real samples from every source, and time tests cover both clock changes. The views show the same UTC times whatever time zone the reader's tool uses. N2EX is the exception: its test uses made-up prices in the real format, because the data belongs to Nord Pool.
6. A forced failure opens an issue, and recovery closes it.
7. The database can't be read with Supabase's public key, and no secret appears in the repo or logs.
8. The scheduled job runs unattended for 7 days with no gaps.

## 13. Risks

| Risk | Response |
|---|---|
| Ontario data expires before it is saved | Build and backfill Ontario first; alert within hours |
| The database fills up in 10 to 11 months | Warning at 400 MB, options in section 9 |
| A provider changes its format or address | Fail loudly for that source, alert, keep the others running |
| A provider blocks shared GitHub addresses | Throttle requests; move the same job to a small server if needed |
| NESO starts new files each financial year | Find files by name in NESO's listing, not by fixed ID |
| Supabase pauses inactive free projects | Hourly writes should keep it active |

## 14. Build order

1. **Foundation:** repo, database, `fetcher` role, shared fetch and write steps.
2. **Ontario:** all reports, then backfill straight away because files expire daily.
3. **Great Britain,** then **Germany,** each with its backfill.
4. **Operations:** schedule, alerts, monthly coverage report.
5. **Finish:** README, MIT licence, removal of the old prototype files, and the acceptance checks.

## 15. Change log

Facts can be corrected here when a live test gives new evidence. Scope, cost, sources and security change only by the owner's decision.

- **24 Dec 2026, after publishing:** the test alert opened and closed but sent no email, because nobody was watching the repo. Alerts now mention the owner.
- **24 Dec 2026, published:** acceptance criteria 1 to 7 checked, on the live system wherever that was possible. A run after a gap of two and a half hours filled every missing Ontario interval. A forced alert opened one issue, didn't repeat it, and closed on recovery. Criterion 8, 7 days unattended, is still running.
- **24 Dec 2026, owner's decision:** Ontario's missing months, May 2025 to September 2026, are filled with hourly prices from two copies on GitHub. Prices from before May 2025 stay out of scope.
- **24 Dec 2026, after the final audit:** a source that runs out of time before storing anything now counts as failed, so the alert can see it. A UK hour with a false-zero half is left out. One fuel that stops is no longer hidden by the others.
- **24 Dec 2026, after the independent audit:** IESO files are now tracked by version number, because its two mirrors show different file times. Time limits are shared fairly, and one unreadable file or silent provider no longer holds up the rest. The repo does hold small samples for tests, as criterion 5 says, so section 11 no longer claims otherwise.
- **24 Dec 2026, after the first full load:** storage estimates replaced by measurements, which shorten the free plan's life from about 14 months to about 11. Exact start dates and gaps at the source added.
- **24 Dec 2026, after the independent audit:** UK capacity was missing for most summer days and is now requested by London time. False UK zeros are skipped. German FCR prices for 3 October 2021, the one day with only a second tender, are kept. Section 7 now covers sources with several series, the UK forecast and new sources.
- **24 Dec 2026, owner's decision:** all time series are stored and shown in UTC. Storage already was. The `starts_at_utc` column and the `fuel_history` view were added because some SQL tools display times in the reader's own zone.
- **24 Dec 2026:** Section 5 now says the run log is kept for 90 days, which the build already did to save space. No market data is ever deleted.
- **24 Dec 2026:** N2EX clock moved from unconfirmed to verified. Static FFR records checked, in 4-hour blocks. The N2EX test sample noted as made-up.
- **24 Dec 2026:** The 500 MB limit is a quota with a grace period, not a read-only switch. German reserve history extended to January 2021 and the UK index start fixed at 12 September 2016, both after retesting. Ontario capacity unit and the gap in generator output added. Section 7 now lists the failed-run alert that criterion 6 and section 13 already implied.
