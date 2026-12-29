# LaMetric SolarEdge (local)

Shows live SolarEdge values on a LaMetric display. Reads the inverter over your
own network with Modbus TCP, so it needs no SolarEdge API key or cloud access.
It only reads; it never changes inverter settings.

| Frame | Name | Needs |
|---|---|---|
| Solar power now | `solar` | |
| Solar energy today | `today` | |
| House consumption | `house` | SolarEdge import/export meter |
| Grid import (red, down) or export (green, up) | `grid` | SolarEdge import/export meter |
| Battery charge | `battery` | battery that reports over Modbus |
| Solar power and energy today in one scrolling frame (off by default) | `solar_today` | |
| House consumption with a battery bar in the icon (off by default) | `house_battery` | meter and battery |

Frames without the needed hardware are left out.

## Setup

1. Enable **Modbus TCP** on the inverter (Site Communication menu) and give the
   inverter a fixed IP address.
2. Download `compose.yaml` and `.env.example` into a folder, rename
   `.env.example` to `.env`, and set `INVERTER_HOST` and `TZ`.
3. Run `docker compose up -d`. The image supports Intel/AMD and ARM (64-bit).
4. Open `http://<docker-host>:8765/status` and check the values.
5. On the LaMetric, install **My Data DIY** and set:
   - Communication: **HTTP Poll**
   - URL: `http://<docker-host>:8765/lametric.json`
   - Data format: **Predefined (LaMetric Format)**

To update, run `docker compose up -d` again. It fetches the newest image and keeps
your data.

To build the image yourself, clone the repository, replace the `image` and
`pull_policy` lines in `compose.yaml` with `build: .`, and run
`docker compose up -d --build`.

## Choosing frames

Open `http://<docker-host>:8765/` to pick the frames and their order. The choice
is stored in the data volume and takes priority over `FRAMES`.

In the `house_battery` icon, the length of the bar shows the battery charge. It is
green while charging, orange while discharging and white when idle.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `INVERTER_HOST` | required | Inverter IP address |
| `TZ` | UTC | Decides when "today" starts |
| `INVERTER_PORT` | `1502` | Some older models use `502` |
| `INVERTER_UNIT` | `1` | Modbus device ID |
| `POLL_SECONDS` | `10` | Time between readings |
| `FRAMES` | `solar,today,house,grid,battery` | Frames to show until you choose on the web page, in order, separated by commas |
| `BATTERY` | `auto` | `off` skips the battery; try it if readings time out |
| `HOST_PORT` | `8765` | Port on the Docker host |

## Good to know

- Energy today is added up from power readings while the service runs. The first
  day is incomplete, and pauses longer than 5 minutes are not counted.
- With a battery, solar power is measured on the DC side, before inverter
  losses, so it can read slightly higher than the SolarEdge app.
- The inverter may accept only one Modbus client at a time. Another client,
  such as Home Assistant, can block this service.
- One inverter is supported, with up to two batteries.
- Early version, so far tried only with an SE10K-RWS48BEN4, a SolarEdge
  import/export meter and an LG 48V battery. Solar and battery charging values
  have not been compared with the SolarEdge app yet.
- There is no login on the web page, so anyone on your network can change the
  frames. Modbus has no login either. Keep both inside your own network.

## Tests

`python3 -m unittest`

## License

[MIT](LICENSE)

Not affiliated with SolarEdge or LaMetric.
