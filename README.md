# Energy broker

A Home Assistant integration that keeps the house's full energy record in a TimescaleDB
database. It only reads: it never switches anything or changes a setting.

| Source | How | Table |
|---|---|---|
| SPAN panels, every number as it changes | From the SPAN integration's own connection | `reading` |
| SPAN's metered energy, by the minute | Through the SPAN account linked in that integration, every hour | `energy` |
| SMUD and PG&E | From Home Assistant's Opower statistics, every 6 hours | `energy` |

Everything is written together once an hour, three minutes past, and when an event happens
or Home Assistant stops. Until then the readings wait in memory, and each minute in a file on Home
Assistant's disk, so a power cut loses a minute at most. While the database is away they
wait for about a day (60 MB); after that the oldest go first. A gap in the metered energy
closes by itself, up to the 36 days SPAN keeps.

Home Assistant gets:

- **Power, as one-minute averages:** a sensor for every circuit, both panels, the grid, the
  battery, and the calculated solar and house load.
- **Energy, by the hour:** a statistic for each, for as far back as the record goes, ready for the
  Energy dashboard.
- **Prices:** what a kWh costs and earns now, the rate period, and when it changes next.
- **Costs, by the hour:** `Grid cost` and `Credit for energy sent to the grid`. Fixed charges and
  taxes are not in them.
- **A card for dashboards,** `custom:energy-broker-costs`: what electricity and gas cost by day,
  month or year, what solar and battery save, and every appliance's cost by rate period. Solar
  sent to the grid saves only what it is paid. Appliances are priced as if the grid supplied
  them. Gas costs are PG&E's own.
- **Power events:** `event.energy_broker_power_event` tells of outages, grid services, overloads
  and panels that fall silent. Overloads need the SPAN integration's current monitoring to be
  on and to send its alerts to the event bus.

Solar is what the main meter counts beyond the grid; house load is the main meter without
the battery. Both are calculated, not measured. Where the main meter's readings are missing, it is rebuilt
from the circuits.

## Install

In Home Assistant, open **Settings > Marketplace**, choose **Add from link**, and enter
`vic-georgiev/energy-broker`. Install it, then add **Energy broker** under **Devices & services** with the database's address, user and password. The user must own
the database, and `timescaledb` must be enabled in it.

## Settings

The gear beside **Energy broker** under **Devices & services** opens them.

| Setting | Meaning | At first |
|---|---|---|
| SMUD rate plan | Time of Day (5-8 p.m.), with Critical Peak Pricing, or Low Use | Time of Day |
| Keep second-by-second readings | 1 to 90 days; older days are deleted for good | 7 days |
| Keep around outages and overloads | Every reading this long around their beginning and end stays | 10 minutes |
| Keep energy by the minute | 0 for ever, or at least 60 days | 0 |

Hourly energy, events and prices always stay. Prices are in the code, up to the end of 2027.
SMUD's Critical Peak events are not known to the broker, so their extra price is not counted.

## Reading the data

- `reading`: panels publish changes only, so a value holds until the next one.
- `energy`: a total uses one `source` and one `seconds`, never several together. Source
  `house` has the best hours.
- `hourly`: the best hours with their rate period, cost and credit, one row per circuit. The
  place to start for any question about peak use.
- The grid before SMUD's first hours: days without export are spread over their hours by the
  house load (also kept as source `calculated`); other days are whole (`seconds` 86400), without
  a cost, and not in `hourly`.
- `event` and `event_reading`: what happened, and every reading around outages and overloads.
- The last hour may still be waiting in Home Assistant. Reloading the integration writes it.
- A circuit has the same `spaces` in every source.

## Develop

```bash
uv sync
.venv/bin/python -m pytest
```
