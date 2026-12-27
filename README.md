# hisky-tracker
track prices for hisky fares

Prices HiSky's nonstop JFK–Bucharest round trip using the fare calendar on
hisky.aero. Prices are in euros: 1 adult, Basic fare, taxes included, no extras.
Always confirm on HiSky before booking.

## Set up (once)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Use

List every trip that fits `config.toml`, cheapest first, and save the check:

```powershell
.\.venv\Scripts\python.exe -m tracker check
```

See the saved checks, or the saved prices for one flight date:

```powershell
.\.venv\Scripts\python.exe -m tracker history
.\.venv\Scripts\python.exe -m tracker history 2027-07-21
```

The history is one file, `data/fares.db`. Deleting it erases every saved price.

Price one trip without saving it (outbound date, then return date):

```powershell
.\.venv\Scripts\python.exe -m tracker pair 2027-03-29 2027-04-05
```

Change your dates, trip length and target price in `config.toml`.

## Price page

Every check rebuilds `data/report.html`, a page with the price history and the
cheapest date pairs. It works offline. To rebuild it and open it in your browser:

```powershell
.\.venv\Scripts\python.exe -m tracker report
```

## Notifications

A check sends at most one Windows notification, covering:

- a new lowest total for any departure month
- a total below your `target_price`
- new dates on sale
- several failed checks in a row

A price alert also says which flight dropped, so you know what to check on HiSky. "Only
the Apr 5 return dropped" means that no other flight in the calendar got cheaper. Be
extra careful with those: the first wrong prices looked like that.

You also get a warning when at least 10% of the flights disappear from the calendar at
once. HiSky may have cut them, or the page may have been incomplete.

The full list is kept in `data/alerts.log`. Try it with made-up data:

```powershell
.\.venv\Scripts\python.exe -m tracker test-notify
```

Add `low`, `target`, `dates` or `failures` to try one kind at a time.

If the booking page charges more than the calendar price, reject that price. Use
`out` (JFK to OTP) or `back`, the flight date, and what the booking page charges:

```powershell
.\.venv\Scripts\python.exe -m tracker reject out 2027-05-21 302.99
```

The flight's trips stay in the lists at your price, labeled "checked by hand" with the
date. If you leave the price out, they are listed last, with "price unknown". Neither
price counts towards lows, alerts or the price history.

This lasts until the calendar shows something else for that flight. If the price is still
there after 24 hours, you get one reminder to look again:

- Still wrong? Do nothing, and it stays rejected. Reject it again if you want your newer
  price and date in the lists, and another reminder a day later.
- Does HiSky now charge that price? Take the rejection back, as shown below.

The saved history always keeps the original price.

If the calendar has already changed, add the wrong price it showed. Otherwise that price
stays the lowest on record, and can hide a real drop:

```powershell
.\.venv\Scripts\python.exe -m tracker reject out 2027-05-14 302.99 --was 246.99
```

Rejected the wrong fare? Take it back, with `--was` if the calendar has changed since:

```powershell
.\.venv\Scripts\python.exe -m tracker unreject out 2027-05-21
```

## Run it twice a day

This adds a Windows scheduled task that checks at 8:00 and 20:00 while you are signed
in. If the computer was off, it checks soon after it is on again. A small window
appears while it runs. If a check can't run, for example because of a typo in
`config.toml`, you get a notification with the reason.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_task.ps1
```

To stop it:

```powershell
Unregister-ScheduledTask -TaskName "HiSky fare tracker"
```

## CSV history

Each successful check is also added to `history/fares-YYYY-MM.csv`, one file per month
in UTC. The tracker never commits or pushes these files. If one can't be written, for
example because it is open in Excel, you get a warning and the next check catches up.

To make a new `data/fares.db` from the CSV files:

```powershell
.\.venv\Scripts\python.exe -m tracker rebuild
```

The old database is renamed, not deleted. Prices you rejected are restored from
`history/rejections.csv`. Failed checks and sent alerts aren't in the CSV files.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest
```
