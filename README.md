# PillPal

One project, three programs that work together:

```
 app/      phone app (Expo / React Native)  ─┐
                                             ├──▶  api/   server + database (Node, Express, Prisma, PostgreSQL)
 station/  the dispenser's Raspberry Pi     ─┘            schedules doses, stores vitals, sends alerts, keeps the history
           ├─▶ touchscreen
           ├─▶ pills:  5 servos + break beams, buzzer, scale          (wired straight to the Pi - no Arduino)
           └─▶ vitals: finger sensor (heart rate, oxygen), skin temperature, Bluetooth blood pressure cuff
```

| Folder | Runs on | What it is |
|---|---|---|
| `api/` | your laptop (later: a hosted server) | The brain. Accounts, medications, schedules, dose history, notifications. |
| `app/` | a phone, through Expo Go | The companion app: add medications and times, mark doses, pair the dispenser, caregivers. |
| `station/` | the Raspberry Pi 5 with the 7" touchscreen (or your laptop, with pretend hardware) | Shows the screen, drops the pills at the scheduled time, takes vitals, reports back. |
| `docs/` | – | Wiring guide, API reference, database tables, integration notes, change log of the app. |
| `scripts/` | – | The helper behind `npm run setup` / `npm start`. |

## First time on a computer

You need **Node.js 20+** (nodejs.org, LTS) and **Python 3** (already on Macs and the Pi).
Open this folder in VS Code, open a terminal (Terminal → New Terminal), then:

```bash
npm run setup
```

That installs everything and creates the three settings files. One thing it cannot guess is your database:

- **An earlier copy of PillPal is in a folder next to this one** (for example `pillpal` beside `pillpal 2`) → setup
  finds its `api/.env` and copies it, and says so. Nothing else to do: same database, same accounts.
- **Otherwise** → open `api/.env`, paste your Neon connection string into `DATABASE_URL="..."` and save. For a
  brand-new database also run `npm run db:deploy` (creates the tables) and `npm run db:seed` (demo data), once.

## Every day

```bash
npm start
```

One command, one terminal. It:

1. checks your laptop's Wi‑Fi address and updates the phone app's setting if it changed
2. starts the **server** (log in `logs/api.log`)
3. starts the **touchscreen program** with pretend hardware → open **http://localhost:8080** in Chrome
   (a dose dispenses by itself when it is due; tap **Check vitals** to try the vitals screens)
4. starts the **phone app** and shows the QR code → scan it with your phone (Expo Go)
5. prints the `api_url` line the Pi needs

**Ctrl+C** stops all of it. In VS Code you can also press **Cmd+Shift+B** ("PillPal: Start everything").

Demo login: `demo@pillpal.app` / `Password123!` (caregiver: `caregiver@pillpal.app`, same password).

| Command | Use it when |
|---|---|
| `npm start` | start everything (add `-- --no-app` or `-- --no-station` to leave one out) |
| `npm run api` / `npm run app` / `npm run station` | start just one piece, in its own terminal |
| `npm run ip` | your Wi‑Fi changed: updates the phone app and prints the address for the Pi |
| `npm run db:studio` | look inside the database |
| `npm run db:seed` | reload the demo data |
| `npm test` | run the server's tests (needs a PostgreSQL you may create databases on; Neon works) |
| `npm run test:station` | run the touchscreen program's tests (no hardware or database needed) |
| `npm run typecheck` | check the TypeScript of the server and the app |

## The real dispenser (Raspberry Pi 5)

Copy the **`station` folder** to the Pi; it is self-contained. Then on the Pi:

```bash
cd ~/station
bash scripts/install.sh              # once: packages, I2C, Bluetooth, start at boot, full-screen page
nano config.json                     # set "api_url" to the line "npm start" printed on the laptop
sudo systemctl stop pillpal-station  # free the pins for the checks
python3 -m station.tools check       # says for every part whether it answers
sudo reboot
```

On the Pi, `config.json` says `"hardware": "pi"`: the servos, break beams, buzzer, scale, finger sensor,
temperature sensor and Bluetooth cuff are driven for real, and doses dispense by themselves (`"auto_dispense": true`).

- **[docs/HARDWARE.md](docs/HARDWARE.md)** – which wire goes to which pin, trying one part at a time, pairing the cuff,
  and an honest list of what has and has not been tested on real parts.
- [station/README.md](station/README.md) – the screens, every setting, useful commands.

## Settings files (created by `npm run setup`, never committed)

| File | What it holds | Who writes it |
|---|---|---|
| `api/.env` | database address, secret keys | you (database address), once |
| `app/.env` | where the phone finds the server | `npm start` / `npm run ip`, automatically |
| `station/config.json` | where the station finds the server; pretend or real hardware; pins | setup (laptop); `install.sh` + you, on the Pi |

The phone and the Pi must use the laptop's **Wi‑Fi address**, not `localhost`, and be on the same network.
School Wi‑Fi often blocks devices from talking to each other; a phone hotspot works. Once the server is deployed
(`render.yaml`), put its web address in `app/.env` and the Pi's `config.json` once and the address problem goes away.

## If something goes wrong

| What you see | Fix |
|---|---|
| `npm start` says the server did not start | The message shows the end of `logs/api.log`. Usually `DATABASE_URL` in `api/.env` is wrong, or run `npm run db:deploy`. |
| Phone: "Cannot reach the PillPal server" | Same Wi‑Fi? Run `npm run ip`, then `npm start` again. On campus Wi‑Fi use a hotspot. |
| Phone: "Project is incompatible with this version of Expo Go" | Expo released a new SDK: in `app/` run `npm install expo@latest && npx expo install --fix`. |
| Phone login fails | `npm run db:seed` |
| Touchscreen page stuck on "Connecting…" | The server is not running, or `api_url` in the station's `config.json` is wrong. |
| Touchscreen shows a pairing code again | Pair it in the app: Settings → Pair a dispenser. |
| Touchscreen: red bar "Dispenser problem" | The motors could not start; the bar says why. On the Pi: `python3 -m station.tools check`. |
| Vitals card: a sensor "is not answering" / cuff not paired | [docs/HARDWARE.md](docs/HARDWARE.md) – the table under "First power-up". |
| A dose did not drop by itself | `"auto_dispense": true` in the station's `config.json`? An older config file may still say `false`. |
| "Packages are not installed" | `npm run setup` |

## More

- [docs/HARDWARE.md](docs/HARDWARE.md) – wiring, first power-up, vitals sensors, what is tested
- [docs/API.md](docs/API.md) – every endpoint · [docs/DATABASE.md](docs/DATABASE.md) – tables and diagram
- [docs/PI_INTEGRATION.md](docs/PI_INTEGRATION.md) – how the station talks to the server
- [docs/APP_INTEGRATION.md](docs/APP_INTEGRATION.md) – which screen calls which endpoint
- [docs/APP_CHANGES.md](docs/APP_CHANGES.md) – what changed when the app moved from Supabase to this server
- [api/README.md](api/README.md) · [app/README.md](app/README.md) · [station/README.md](station/README.md)
