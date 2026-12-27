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

## Notifications

A check sends at most one Windows notification, covering:

- a new lowest total for any departure month
- a total below your `target_price`
- new dates on sale
- several failed checks in a row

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

It stops counting towards lows and alerts until the calendar shows something else
for that flight. The saved history keeps the original price.

Run the tests:

```powershell
.\.venv\Scripts\python.exe -m unittest
```
