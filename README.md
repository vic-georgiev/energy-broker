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
  sent to the grid saves only what it is paid. Appliances cost what the hour's mix cost: the grid
  at its price, solar nothing, and the battery what charging it cost, losses included. Gas costs
  are PG&E's own.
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

The gear beside **Energy broker** under **Devices & services** opens them. **How long data stays:**

| Setting | Meaning | At first |
|---|---|---|
| Keep second-by-second readings | 1 to 365 days; older days are deleted for good | 7 days |
| Keep around outages and overloads | Every reading this long around their beginning and end stays | 10 minutes |
| Keep energy by the minute | 0 for ever, or at least 60 days | 0 |

Hourly energy, events and prices always stay.

## Rate plans

The database keeps which plan held from which day on. A change needs SMUD's word:

- **From SMUD:** where its daily costs name the plan (`RT02`, `RTC1`, `RTL1`), a change is recorded
  by itself, from its first day. If the plan is unknown, or its first day is, a notice says so and
  nothing changes.
- **From a bill:** the gear, then **Rate plan from a bill**.

Earlier costs are not touched. `sensor.energy_broker_rate_plan` shows the plan, since when, and what
confirmed it; `assumed` means nothing has yet.

Costs are not stored: they are the hourly energy times the hourly price. To compare another plan, do
the same with its prices. Two exceptions: Home Assistant's Energy dashboard needs the grid's cost as
a statistic, and PG&E's own daily gas costs are kept, because its prices change every month.

`price` also holds `used`: what a kWh used in the house cost with solar and battery counted. It is
kept because the battery's part depends on the hours before.

SMUD's prices are in the code, up to the end of 2027.
SMUD's Critical Peak events are not known to the broker, so their extra price is not counted.

## Reading the data

- `reading`: only changes are recorded, so a value holds until the next one. The battery's power
  is there for every report of Tesla's, also when it is the same.
- `reading_minute`: every minute of the readings, for good. `seconds` is how much of the minute is
  known, so energy is `mean * seconds`, never `mean * 60`. No row: the panel or the Powerwall was not heard.
  Readings are deleted only once their minutes are here.
- `fact`: breaker ratings and other numbers that hardly ever change: the first value, each change.
- `energy`: a total uses one `source` and one `seconds`, never several together. Source
  `house` has the best hours.
- `hourly`: the best hours with their rate period, cost and credit, one row per circuit. The
  place to start for any question about peak use.
- The grid before SMUD's first hours: days without export are spread over their hours by the
  house load (also kept as source `calculated`); other days are whole (`seconds` 86400), without
  a cost, and not in `hourly`.
- `rate_plan`, `price` and `utility_cost`: the plans, the hourly prices that follow from them, and
  PG&E's daily gas costs.
- Source `tesla`: the battery as Tesla counts it, from the Powerwall TEDAPI integration, which is
  only read. It differs from SPAN's battery breaker and is in no total of the house.
- `setting`: what the Powerwall was set to, one row for each change.
- `event` and `event_reading`: what happened, and every reading around outages and overloads.
- The last hour may still be waiting in Home Assistant. Reloading the integration writes it.
- A circuit has the same `spaces` in every source.

## Develop

```bash
uv sync
.venv/bin/python -m pytest
```
