# HiSky fare tracker

A personal tracker for HiSky's nonstop JFK-Bucharest round trip: one adult, Basic
fare, no extras. It runs locally on Windows. See README.md for the commands.

## Commands

- Call the virtual environment directly: `.venv\Scripts\python.exe -m tracker ...`
- Run the tests: `.venv\Scripts\python.exe -m unittest -b`

## Key decisions

### Price source

- **Never request `booking.hisky.aero`.** Its robots.txt disallows all bots. Only a
  person checks prices there.
- Prices come from the fare calendar embedded in `https://hisky.aero/en`. One request
  returns every date in both directions, so never request dates one by one.
- Don't bypass CAPTCHAs or blocks, and don't retry a 403 or 429. Keep the
  User-Agent generic, with no personal details.

### Calendar prices can be wrong

- The calendar has shown a fare that the booking page didn't honor. Reading the
  calendar again doesn't confirm a price, because it's the same source. Only the
  booking page does.
- Alerts must say that it's a calendar price to confirm on HiSky.

### Rejected fares

- A rejection rejects the calendar price, not the flight. Its trips stay in the lists
  at the booking price the user entered, labeled "checked by hand" with the date, or
  last with "price unknown" if they entered none.
- Neither the rejected price nor the hand-entered one counts toward monthly lows, the
  overall low, target alerts or the price history. Use `with_booking_prices` only for
  lists of trips, and `without_rejected` for everything else.
- A rejection covers one flight at one price. It ends only when the calendar changes or
  the user takes it back. After 24 hours there's one reminder to look again, and the
  price stays rejected. It used to count again by itself, so one missed reminder let a
  wrong price hide real drops.
- `expired` in `end_reason` means that the user rejected the same price again after the
  reminder, and a newer row took over.
- A wrong price can be gone before the user rejects it. `reject --was PRICE` rejects it
  afterwards. Only suggest an earlier price, never reject it automatically: it may have
  been real.
- Rejections live in `rejected_fares`. Never edit or delete rows in `fares` to correct
  a price: they record what the calendar said.

### Saved results

- Keep `fare_found`, `no_flight`, `sold_out` and `check_failed` apart. A failed check
  says nothing about whether flights exist.
- If the page can't be read completely, fail the check. Don't skip dates silently.
- A page can be readable and still be missing flights. If at least 10% of the listed
  flights (and at least 5) are gone since the last handled check, warn, but don't fail
  the check. A real schedule cut would make every later check fail.
- Money is stored as whole euro cents, and times as UTC.
- `data/fares.db` is what the tracker uses. `history/*.csv` is a copy of the fares from
  successful checks, identified by `checked_at`. Keep the `no_flight` rows: the alert
  for new dates needs them after a rebuild.
- `history/rejections.csv` is merged, not replaced: rejections missing from the current
  database stay in the file, so a new empty database can't wipe them.
- A failed export warns the user but never fails the check. Never commit or push
  `history/` automatically.
- Lows are calculated from `fares` with the current `config.toml`, not stored.
- Nights are counted from arrival by default. The outbound flight lands the next day.

### Alerts

- Each departure month has its own low, so a cheap April can't hide a drop in July.
- A price alert names the flight that dropped, so the user knows what to check, and says
  "Only" when no other flight in the calendar dropped. The first two false prices were
  lone drops of about 20% before tax. That's a hint, not proof, so never hold back an
  alert because of it.
- Send at most one notification per check.
- A scheduled check that can't run must notify the user every time. A site that can't be
  reached is different: it is saved as `check_failed` and alerts once after 3 in a row.
- A duplicate alert is better than a missed one. Mark a check as handled only after
  Windows confirms the notification.

## Working on this project

- `data/` holds the real history. Tests and experiments use `:memory:` or a copy,
  never `data/fares.db`.
- The GitHub repo is public. Keep personal details, `data/` and secrets out of it.
