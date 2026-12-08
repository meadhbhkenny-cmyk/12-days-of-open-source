# 12 Days of Open Source on Aiven Runtime

A small app that serves the game and gives it server time, saved progress and event tracking. All tracking stays inside this app. A click-by-click guide for non-engineers is in the Google Doc "12 Days of Open Source: hosting and tracking guide".

## What is here

| File | What it is |
|---|---|
| `index.html` | The game. Rebuilt from `../12-days-src/street.tpl.html` by `python3 ../12-days-src/build_street.py`. |
| `server.py` | The server. Python standard library, plus `psycopg` for PostgreSQL. It also adds the link preview tags to the game page. |
| `og.png` | The link preview image, 1200 × 630 pixels. A screenshot of the game's title screen. |
| `Dockerfile` | Builds the container Runtime runs. |
| `requirements.txt` | The one dependency. |
| `compose.yaml` | Tells Runtime the app needs a PostgreSQL service, so it attaches one and passes its address as `DATABASE_URL`. |

## Deploy on Aiven Runtime

1. Put this folder in a GitHub repository.
2. In the Aiven Console, create a Runtime app from that repository and branch. Choose `compose.yaml` as the manifest and scan it.
3. Expose port `8080` to public networks. Runtime gives the app an HTTPS address.
4. Add the custom domain `12-days-of-open-source.aiven.io` and create the DNS record Runtime shows.
5. Runtime attaches an Aiven for PostgreSQL service from `compose.yaml` and sets `DATABASE_URL`. If it does not, create one and set `DATABASE_URL` to its service URI yourself.
6. Set `ADMIN_KEY` to a long random value.

Without `DATABASE_URL` the app uses a local SQLite file. That is fine for a trial, but the data is lost when the container restarts.

## Settings

| Variable | What it does |
|---|---|
| `PORT` | Port to listen on. Default `8080`. |
| `DATABASE_URL` | PostgreSQL service URI. |
| `ADMIN_KEY` | Secret for the two reporting addresses. They are switched off when it is not set. |
| `FAKE_NOW` | For testing only: an ISO time such as `2026-12-09T10:00:00Z`. |

## How a player is identified

Each email link carries the lead's id: `https://12-days-of-open-source.aiven.io/?lid=<lead id>`. The id can be letters, numbers, `-` and `_`, up to 64 characters. Progress is saved against it, so the player can return on any device. With no `lid`, the game still works and saves in that browser only.

## What it records

| Address | What it does |
|---|---|
| `GET /og.png` | The image shown when someone shares the game's address in Slack, Teams, LinkedIn, or X. |
| `GET /healthz` | Says whether the app is up, and whether it is saving to PostgreSQL. |
| `GET /api/time` | The server's time. The game uses it for which houses are open, the 36-hour "on its day" window, and closing at 12:00 GMT on 24 December. |
| `GET` and `PUT /api/progress/<lid>` | Load and save one player's progress. |
| `POST /api/events` | One row per event: house visited, house lit, answer chosen, present opened, content opened, stocking filled, code copied, gift card claimed or donated, demo requested. |
| `GET /report?key=<ADMIN_KEY>` | A page of live numbers: players, houses lit by night, stockings filled, content opened, demo requests, and one row per player. |
| `GET /api/leads.csv?key=<ADMIN_KEY>` | One row per player, for import into Pardot. |
| `GET /api/summary?key=<ADMIN_KEY>` | Counts per event, and how many leads did each. |
| `GET /api/export.csv?key=<ADMIN_KEY>` | Every event as a spreadsheet file. |

Two tables are created on first run: `progress` and `events`.

## Before launch

- Open the survey Google Form for responses (it was closed when checked on 7 December).
- Remove the review panel (opened with Shift+D) and the "Start again" link.
- Replace the sample name "Sam" with the lead's first name.
- There is no rate limiting. Put the app behind Aiven's usual protection if the address will be public.
