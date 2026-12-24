<h1 align="center">FreeCreds</h1>

<p align="center">
  <em>Find the community-college course that transfers for the class you need.</em>
</p>

<p align="center">
  <a href="https://github.com/ivan-grebe/freecreds/actions/workflows/ci.yml"><img src="https://github.com/ivan-grebe/freecreds/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="MIT License"></a>
</p>

FreeCreds helps California students find community-college courses that articulate to a selected university course, with optional term and online-offering filters.

> [!IMPORTANT]
> FreeCreds is an independent planning aid, not an official advising service. Results can be delayed, incomplete, or interpreted differently by an institution. Confirm decisions with the relevant colleges and an academic counselor.

## Features

- Look up reverse articulation for CSU, UC, and participating private schools.
- Handle standalone equivalents and multi-course AND bundles correctly.
- Filter by current and upcoming terms for CVC-listed online offerings.
- Serve fast Cloudflare Pages Functions backed by D1.
- Refresh data on a schedule through GitHub Actions.

## Run locally

Requirements: Python 3.10+, Node.js 22.13+, npm, and SQLite.

```bash
git clone https://github.com/ivan-grebe/freecreds.git
cd freecreds
python -m pip install -c config/requirements-dev.lock -e ".[dev]"
npm ci
```

Run the site and API locally through Cloudflare Pages:

```bash
npm run cf:dev
```

## Testing

```bash
npm run check
```

That runs Python and JavaScript lint, TypeScript typechecking, and both test suites. Database tests apply the real migrations; API query tests execute against SQLite. GitHub Actions runs the same checks on every pull request and each push to `main`.

## Deployment

Pushing to `main` deploys automatically: once CI passes, the [deploy workflow](.github/workflows/deploy.yml) applies database migrations and publishes the Pages site. You can also trigger it manually from the Actions tab, in which case it runs the full check suite first.

To deploy by hand instead:

```bash
npm run cf:db:schema
npm run cf:deploy
```

The migration baseline represents the production schema as of September 5, 2026.
Older local SQLite databases should be regenerated before running ingestion.

### First-time database setup

Create a D1 database, put its ID in `wrangler.toml`, then apply every migration:

```bash
npm run cf:db:create
npm run cf:db:schema
```

Build a local database and export it in D1-sized chunks:

```bash
python -m freecreds.ingester --all
python -m freecreds.cvc_fetcher
npm run cf:db:dump
npm run cf:db:import
```

### Data refresh

The [refresh workflow](.github/workflows/refresh-data.yml) updates CVC offerings at 09:00 UTC on the 1st and 15th of each month. To refresh on demand, run it from the Actions tab and choose `cvc` or `assist`; an `assist` run can also refresh CVC offerings afterward.

### Secrets

Repository secrets used by the deploy and refresh workflows:

| Secret | Purpose |
| --- | --- |
| `CLOUDFLARE_API_TOKEN` | Pages deploys, plus D1 read/write and export |
| `CLOUDFLARE_ACCOUNT_ID` | Account that owns the database |

For production, configure Cloudflare rate limiting or WAF rules for `/api/*`, and review logging, caching, analytics, and retention settings.

## API

| Endpoint | Description |
| --- | --- |
| `GET /universities.json` | Supported universities |
| `GET /api/terms` | Current and upcoming terms |
| `GET /api/courses?university=CSUFULL` | Courses at a university |
| `GET /api/reverse?university=CSUFULL&prefix=MATH&number=170A` | Articulating community-college courses |

The reverse endpoint also supports `term`, `async_only`, and `standalone_only`.

## License

Released under the [MIT License](LICENSE). That license does not grant rights to third-party data, names, marks, APIs, or website content.
