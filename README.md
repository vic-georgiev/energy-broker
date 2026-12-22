# Energy broker

A Home Assistant integration that keeps the house's full energy record in a TimescaleDB
database. It only reads: it never switches anything or changes a setting.

| Source | How | Table |
|---|---|---|
| SPAN panels, every number as it changes | From the SPAN integration's own connection | `reading` |
| SPAN's metered energy, by the minute | Through the SPAN account linked in that integration, every hour | `energy` |
| SMUD and PG&E | From Home Assistant's Opower statistics, every 6 hours | `energy` |

Everything is written together once an hour, three minutes past, and when Home Assistant
stops. Until then the readings wait in memory, and each minute in a file on Home
Assistant's disk, so a power cut loses a minute at most. While the database is away they
wait for about a day (60 MB); after that the oldest go first. A gap in the metered energy
closes by itself, up to the 36 days SPAN keeps.

Home Assistant gets:

- **Power, as one-minute averages:** a sensor for every circuit, both panels, the grid, the
  battery, and the calculated solar and house load.
- **Energy, by the hour:** a statistic for each, for as far back as the record goes, ready for the
  Energy dashboard.

Solar is what the main meter counts beyond the grid; house load is the main meter without
the battery. Both are calculated, not measured.

## Install

In Home Assistant, open **Settings > Marketplace**, choose **Add from link**, and enter
`vic-georgiev/energy-broker`. Install it, then add **Energy broker** under **Devices & services** with the database's address, user and password. The user must own
the database, and `timescaledb` must be enabled in it.

## Reading the data

- `reading`: panels publish changes only, so a value holds until the next one.
- `energy`: a total uses one `source` and one `seconds`, never several together. Source
  `house` has the best hours.
- The last hour may still be waiting in Home Assistant. Reloading the integration writes it.
- A circuit has the same `spaces` in every source.

## Develop

```bash
uv sync
.venv/bin/python -m pytest
```
