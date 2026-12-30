# TelcoSense web application backend

Flask API for station observations, microwave link telemetry, map layers
and account management. See the [VM deployment guide](deploy/README.md).

The public `GET /api/version` endpoint reports the release from
`backend/version.py` with a seven-character Git revision on the VM or
`-dev` in a checkout. The local `/healthz` endpoint returns the full revision.

## Local setup

Use Python 3.10 through 3.13. The tests use temporary settings, SQLite
and simulated upstream responses. No credentials are required for tests.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
bash deploy/test-deploy.sh
```

## Live development over VPN

Use a private `config.dev.ini` in the backend directory. On a new checkout
create it once with `install -m 600 config.ini.dist config.dev.ini`.
Never replace an existing credentials file. Connect the VPN and configure
these fields in the private file.

* Under `[mariadb]`, use the VPN host and port, application schema, and a
  dedicated account with SELECT access to `users` and the mapped tables in
  `chmi_metadata` and `cml_metadata`.
* Set `CHMI_IMG_API` to the radar HTTP origin on the private network, port
  5000. Leave `CORS_ORIGINS` blank and `TRUST_LOCAL_PROXY=false`.
* Set the same two InfluxDB URLs and organization used by production.
  Use separate read tokens. `TOKEN_PUBLIC_READ` reads `chmi_data` on
  `URL_PUBLIC`. `TOKEN_INTERNAL_READ` reads `realtime_cbl` and
  `telcorain_output` on `URL_INTERNAL`.
* Generate a development-only signing key with
  `python -c 'import secrets; print(secrets.token_urlsafe(48))'`.
  Set `JWT_COOKIE_SECURE=false` only for local HTTP.

Install Bun and prepare the sibling frontend as described in its README.
Run these commands from the backend checkout.

```sh
./dev.sh --check
./dev.sh
```

Open http://127.0.0.1:3001/login and enter your existing web application
credentials. The MariaDB service password and InfluxDB tokens stay in the
backend. The API requests read-only MariaDB transactions,
blocks account changes, and stores local session revocations in
`instance/dev-security.sqlite`. Production sessions are separate.

Use `./dev.sh --radar-only` for live maps without database credentials.
Stop both servers with Ctrl+C. To run just the API use `python dev.py`.
The frontend proxies `/api` to `127.0.0.1:5001`.

## Production settings

Use `TELCOSENSE_CONFIG` to point `python serve.py` at a private configuration
file. It defaults to `config.ini`. See the [VM guide](deploy/README.md).
The development file is never loaded automatically by the production service.
Run `python db_check.py` with a configured database account for read-only
schema and aggregate checks.

## Map layers

All map images come from [chmi-radar-data](https://github.com/TelcoSense/chmi-radar-data)
on the same VM. Configure one loopback origin with `CHMI_IMG_API`.

| Web layer | Upstream product |
| --- | --- |
| `maxz`, `pseudocappi2km`, `merge1h` | Same name |
| `tempchmi` and `temperature` | `temperature` |
| `raincz`, `rainsum`, `tempcz`, `tempref` | Same name |

Use `/api/maxz/list?day=latest` or supply ISO timestamps in `start` and `end`.
Use `/api/maxz/latest` for the newest PNG. Frame URLs are relative to the
frontend API base. Image lists keep scores and omit server paths. The authenticated
`/api/drywet` returns an empty array on an upstream 404.

For each public layer, `/api/<layer>/availability` returns the radar service's
expected slots per UTC day and the occupied slot counts by date from 2025.
An empty archive has an empty `days` object. An unavailable source returns
an error. The web app never needs direct access to the image folders.

Historic rain jobs are paused. Signed-in users see an empty calculation
list. Starting or deleting a job returns HTTP 503. Historic file routes
are unavailable. No Celery worker, Redis instance or local output paths
are needed. Stored calculations and account flags remain in the database.
Time series and archived radar observations remain available.

## License

This project is licensed under the MIT License. See the `LICENSE` file for details.

## Acknowledgements

This output was financed through the projects “Precipitation Detection and Quantification System Based on Networks of Microwave Links” (SS06020416) and “Spatial Air Temperature Monitoring Using Microwave Links Data” (SS07020434), which are co-funded with state support from the Technology Agency of the Czech Republic under the Environment for Life Programme and further funded within the National Recovery Plan from the European Recovery and Resilience Facility.

<p align="center">
  <img src="assets/tacr.png" alt="Technology Agency of the Czech Republic" height="64" />
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="assets/eu.png" alt="European Union" height="64" />
</p>
