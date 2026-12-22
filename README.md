# Energy broker

A Home Assistant integration that keeps the house's full energy record in a TimescaleDB
database. It only reads: it never switches anything or changes a setting.

| Source | How | Table |
|---|---|---|
| SPAN panels, every number as it changes | From the SPAN integration's own connection | `reading` |
| SPAN's metered energy, by the minute | Through the SPAN account linked in that integration, every 6 hours | `energy` |
| SMUD and PG&E | From Home Assistant's Opower statistics, every 6 hours | `energy` |

Readings are written every 5 seconds. While the database is away they wait in memory, for
about a day (60 MB); after that the oldest go first. A gap in the metered energy closes by
itself, up to the 36 days SPAN keeps.

## Install

In Home Assistant, open **Settings > Marketplace**, choose **Add from link**, and enter
`vic-georgiev/energy-broker`. Install it, then add **Energy broker** under **Devices & services** with the database's address, user and password. The user must own
the database, and `timescaledb` must be enabled in it.

## Reading the data

- `reading`: panels publish changes only, so a value holds until the next one.
- `energy`: a total uses one `seconds`, never several together.
- A circuit has the same `spaces` in every source.

## Develop

```bash
uv sync
.venv/bin/python -m pytest
```
