# PillPal server (`api/`)

Express + TypeScript + Prisma + PostgreSQL. The phone app and the dispenser both talk to this.
Setup and day-to-day use are in the [project README](../README.md); this page is the reference for this folder.

```
prisma/schema.prisma   the database tables (edit, then `npm run db:migrate`)
prisma/migrations/     generated SQL history (commit it)
prisma/seed.ts         demo data
src/index.ts           entry point: HTTP server + scheduler
src/app.ts             Express app, mounts the routes under /api/v1
src/routes/            one file per URL group (auth, medications, schedules, doses, devices, device, vitals,
                       notifications, caregivers, dashboard, system)
src/services/          business logic: doseEngine, notifications, devices, inventory, vitals
src/jobs/scheduler.ts  every 60 s: generate doses, reminders, missed doses, offline devices
src/middleware/        auth (user JWT / device key), error handler
src/lib/               prisma client, logger, timezone helpers, crypto, validation
tests/                 vitest + supertest (23 tests)
requests.http          click-to-run requests (VS Code REST Client)
```

| Command (inside `api/`) | What it does |
|---|---|
| `npm run dev` | start with auto-reload |
| `npm run build` / `npm start` | compile and run (production) |
| `npm test` | tests, against a separate `<db>_test` database |
| `npm run db:deploy` | create/update tables from `prisma/migrations` (cloud databases such as Neon) |
| `npm run db:migrate` | after editing `schema.prisma`: create + apply a new migration |
| `npm run db:seed` | load demo data (safe to repeat) |
| `npm run db:studio` | browse the data |
| `npm run db:up` / `db:down` | optional local PostgreSQL in Docker |

Settings live in `.env` (see `.env.example`; every value has a development default except `DATABASE_URL`).
Endpoint reference: [docs/API.md](../docs/API.md). Tables: [docs/DATABASE.md](../docs/DATABASE.md).

Deploying (so nobody needs a laptop running): `render.yaml` in the project root describes the service for Render
(New → Blueprint → pick the repo → paste the Neon `DATABASE_URL`). It builds and runs this `api` folder.
