# Energy

The energy screen shows how much energy each freezer used over the last hours, how
often its door was opened, and which freezer stands out. It reads the store API's
energy data (`docs/store-api.md`, "Energy") through the service.

## Using the energy screen

1. Open the dashboard (`make dev` or `make run`, see `README.md`) and choose **Energy**
   in the navigation. The screen is at `#/energy`.
2. The table lists every freezer, sorted by energy use, highest first. Each row shows:
   - energy use over the period, in kWh (two decimals),
   - the share of the store's total energy use, in percent,
   - the number of door openings over the period,
   - the average temperature over the period, in °C.
3. A freezer that stands out is marked with the tag **hot** and its value is highlighted.
   The tag is shown in text, so the mark does not depend on colour alone.
4. Below the table, a bar chart shows the store's energy use per hour, oldest hour first.

The screen shows a message when there is no data for the period, and another message
when the service cannot read the store API.

## Period

The period is the number of hours back from now. The default is 24 hours; the allowed
range is 1 to 168 (one week). The endpoint returns `422` for other values.

## Standout freezers

A freezer **stands out** for a metric when its value is at least 1.5 times the median of
all freezers and it is the highest of them. For each metric (energy use and door
openings) at most one freezer stands out. If no freezer reaches 1.5 times the median,
none is marked.

## HTTP API of the service

`GET /energy?hours=24`

| Parameter | Default | Range |
|---|---|---|
| `hours` | `24` | `1` to `168` |

Response:

```json
{
  "hours": 24,
  "freezers": [
    {
      "freezer_id": "frys-03",
      "name": "Dairy 3",
      "energy_kwh": 31.42,
      "door_openings": 412,
      "avg_temperature_c": -18.2,
      "energy_share_pct": 14.8,
      "standout_energy": true,
      "standout_doors": false
    }
  ],
  "store_by_hour": [
    {"hour": "2026-11-20T08:00:00Z", "energy_kwh": 52.10}
  ]
}
```

- `freezers` is sorted by `energy_kwh`, highest first.
- `energy_kwh` is the sum over the period, rounded to two decimals. `door_openings` is
  the sum over the period.
- `energy_share_pct` is the freezer's share of the total energy use of all freezers.
- `name` is the freezer's name in the database; if there is none, `freezer_id` is used.
- `store_by_hour` is the sum over all freezers per hour, oldest first.
- A store API error gives `502`, as `GET /software` does.

## Source

The service calls `StoreApi.energy(hours)` (`src/storecloud/storeapi.py`). The fake store
serves the same data for development (`src/storecloud/fakestore/`).
