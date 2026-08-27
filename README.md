# hf2dir

Batch-download Hugging Face repositories into a directory you choose, from a web
UI, with resume, stall detection, verification and an optional release watcher.

It is built for the case where "just run `huggingface-cli download`" stops being
enough: dozens of multi-terabyte repositories, an unreliable link, a destination
on a network filesystem, and several people who need to see what is running.

- **Batch submit.** Paste a list of repository URLs; each becomes a task.
- **Resume.** Interrupted transfers continue where they stopped, across worker
  restarts.
- **Stall detection + retry.** A transfer that stops making progress is killed
  and retried with exponential backoff instead of hanging forever.
- **Disk precheck and verification.** Free space is checked before starting; the
  result is verified against the remote file manifest afterwards.
- **Two download engines**, chosen per repository: `aria2c` for throughput, and
  `huggingface_hub` for repositories with tens of thousands of small files.
- **Gated repositories.** Access is probed before a task is created, and a
  one-time personal token can be supplied for a single submission.
- **Release watcher.** Poll a whitelist of Hub owners and queue new releases
  automatically.
- **Live progress**: percentage, speed, ETA, and a per-task log.

## Quick start

```bash
git clone https://github.com/amanyara/hf2dir.git && cd hf2dir
cp .env.example .env
cp config/config.example.yaml config/config.yaml
```

Edit `.env`. The three settings that matter first:

| Setting | Meaning |
| --- | --- |
| `STORAGE_ROOT_HOST` | host directory downloads land in |
| `STORAGE_ROOT` | where that directory appears inside the container |
| `HF_TOKEN` | only needed for gated or private repositories |

Then:

```bash
docker compose up -d --build
```

- UI: <http://localhost:8080>
- Health: `curl http://localhost:8080/healthz`

The image runs as uid/gid 1000, so `./data`, `./logs` and the storage directory
have to be writable by that user, otherwise the health check returns 500 because
SQLite and the logs cannot be opened:

```bash
mkdir -p data logs storage && sudo chown -R 1000:1000 data logs storage
```

Alternatively set `user: "${UID}:${GID}"` on both services in
`docker-compose.yml` to run as yourself.

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export STORAGE_ROOT="$PWD/storage" DB_PATH=./data/hf2dir.db LOG_DIR=./logs \
       CONFIG_YAML=./config/config.yaml AUTH_ENABLED=false
mkdir -p "$STORAGE_ROOT" data logs

uvicorn app.api.main:app --reload --port 8080   # terminal 1
python -m app.worker.worker                     # terminal 2
```

`aria2c` must be on `PATH` for the default engine; without it, set
`DOWNLOADER=hfhub`.

## Architecture

Hexagonal / ports and adapters. `services` depend only on `ports`, `adapters`
implement them, and `container.py` is the single place that wires everything.
Swapping the download engine, the store, or adding a notification channel is a
new adapter and one line of composition.

```
app/
  config.py             # Settings: .env + config.yaml
  domain/               # Task / TaskStatus / TaskEvent, errors
  ports/                # downloader, repository, hub_index, notifier,
                        # watch_store, watch_config_store
  adapters/             # aria2 + hfhub engines, routing engine, SQLite stores
  services/             # download_service (orchestration), progress_tracker,
                        # hub_watcher, hf_url, paths, storage_mount
  api/                  # FastAPI app, routes, schemas, auth, authz
  worker/               # polling worker + watchdog
  container.py          # dependency injection
  logging_conf.py       # structured logs, per-task log files, secret masking
web/                    # static UI, no build step
```

Two processes share one image and one SQLite database (WAL mode): `web` serves
the API and the UI, `worker` claims queued tasks and runs the transfers. Tasks
are claimed atomically, so more than one worker is safe.

## Download engines

| Engine | Good at | Notes |
| --- | --- | --- |
| `aria2` | large files, high throughput | shells out to `aria2c`, parallel across files |
| `hfhub` | repositories with very many small files | reuses one HTTP session |
| `auto` (default) | both | routes per repository |

`auto` sends a repository to `hfhub` only when it has at least `ROUTE_COUNT_MIN`
files *and* an average file size at or below `ROUTE_AVG_MAX_BYTES` — the
many-tiny-files case where `aria2c`'s per-file connection setup dominates.
Past `ROUTE_COUNT_MAX` files it always uses `hfhub`: at that scale `aria2c`'s
connection churn through a proxy never gets to writing bytes (a 96k-file
repository averaging 1.3 MB burned eight attempts at 0%).

## Downloading onto a network filesystem

If `STORAGE_ROOT` is a local disk, skip this section.

**Sequential writes.** Some network filesystems (several FUSE clients, a few NFS
setups) accept writes only at or before the current end of file. A
multi-connection download writes at several offsets at once, which they reject
with `errno 95` / "Operation not supported" — usually only once the file is large
enough to matter. Set `SEQUENTIAL_WRITE_ONLY=true` and `aria2c` is pinned to one
sequential connection per file, preallocation and its disk cache are disabled,
and a rejected resume is recovered by refetching the affected files from zero.
Throughput then comes from `ARIA2_CONCURRENT_FILES`, not from splitting one file.

**Outages.** When such a mount dies, every path under it starts answering
`ENOTCONN` and each queued task would otherwise fail eight times in a row for no
reason. The worker checks that the storage root is listable before claiming
anything, and a task that hits the condition mid-flight is requeued with its
attempt counter reset rather than failed.

**Mount propagation in Docker.** `docker-compose.yml` binds the storage
directory with `propagation: rslave`. For a FUSE mount, bind its *parent*
directory instead of the mount point: a bind of the mount point pins the
connection that existed when the container started, so after the host remounts
it the container keeps seeing the dead one until it is recreated.

**Keep the mount supervised.** A FUSE daemon that dies takes every download with
it, so run it under a supervisor that restarts it, and consider
`OOMScoreAdjust=-500` on that unit: under memory pressure it is much better to
lose `aria2c` or the worker, which retry, than the mount, which nothing survives.

## Performance notes

Measured on a 4-core machine writing to a FUSE-mounted network filesystem
through a forward proxy:

| Measurement | Result |
| --- | --- |
| Proxy egress, single connection | 30–42 MB/s |
| Proxy egress, 16–24 connections (to `/dev/null`) | 123–126 MB/s |
| Mount, sequential write, single stream (`dd conv=fsync`) | 90 MB/s |
| Mount, sequential write, 4 streams | 139 MB/s combined |
| `aria2` writing to the mount, one stream | 45 MB/s |
| Real downloads, 8 concurrent files | 64–71 MB/s |
| Real downloads, 16 concurrent files | 61–67 MB/s (no gain) |

Neither the network (twice the headroom) nor the filesystem itself was the
ceiling: the FUSE client was, at 0.71 of a core, because every downloaded byte is
written back through it. Raising concurrency past 8 bought nothing and only grew
its write buffers. Useful directions, in order of payoff: more CPU and memory for
the client; stage very large single files on local disk and copy them in
sequentially (a single file is otherwise pinned to one connection's 30–45 MB/s);
and only then the client's own tuning knobs.

## Release watcher

The worker runs a polling thread that scans a whitelist of Hub owners and queues
their new releases. Everyone can view the configuration in the UI; only users
listed in `ADMIN_USERS` can change it, and a change takes effect within 30
seconds without a restart. The `watch:` section of `config.yaml` only provides
the initial defaults — once saved from the UI, the stored configuration wins.

| Setting | Meaning |
| --- | --- |
| `enabled` / `owners` | on/off plus the owner whitelist (the part before `/` in a repo id) |
| `start_at` / `interval_hours` | first slot in local time, and the polling interval |
| `auto_download` | `false` records the release without queueing it |
| `max_new_per_round` | ceiling per round; the rest waits for the next one |
| `min_bytes` | below this the weights are not pushed yet — retry later |
| `warn_bytes` | above this it still downloads, the report just flags the size |
| `quiet_minutes` | skip repos touched this recently, so a running upload is not read |
| `include_patterns` / `exclude_patterns` | repo-name globs, e.g. `*-GGUF` |

Detection uses `lastModified`, not `createdAt`: owners routinely create a repo
weeks ahead and push the weights on launch day, so by creation time the release
is invisible. `start_at` therefore doubles as the baseline — anything untouched
since then is back catalogue and ignored. Handled repositories are recorded, so
restarts and overlapping rounds never download the same thing twice.

Set `HUB_INDEX_ENDPOINT` to the upstream Hub even when `HF_ENDPOINT` is a mirror.
Mirrors serve `/api/models` from a CDN cache: a response six hours old has been
observed (`Age: 21769`, the newest model missing, present on an immediate retry),
which is enough for the watcher to miss a release for a whole day. Listings go
upstream with `no-cache`; file downloads still use the mirror.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/tasks/preflight` | probe download access before submitting |
| `POST` | `/api/tasks` | create tasks (`urls[]`, optional one-time `token`) |
| `GET` | `/api/tasks` | list tasks |
| `GET` | `/api/tasks/{id}` | one task |
| `GET` | `/api/tasks/{id}/logs?tail=N` | tail that task's log |
| `POST` | `/api/tasks/{id}/cancel` | cancel (owner or admin) |
| `POST` | `/api/tasks/{id}/retry` | requeue a `FAILED` / `CANCELLED` task |
| `GET` | `/api/me` | the authenticated caller |
| `GET` | `/api/watch` | watcher configuration (everyone) |
| `PUT` | `/api/watch` | replace it (admins only, else 403) |
| `GET` | `/healthz` | health check |

Only canonical `https://huggingface.co/<owner>/<repo>` URLs are accepted
(`datasets/` prefix included); anything with credentials, a port, a query string
or a fragment is rejected.

## Task lifecycle

```
QUEUED -> RESOLVING -> DOWNLOADING -> VERIFYING -> COMPLETED
```

with `STALLED` (no progress, triggers a retry), `RETRYING`, `FAILED` and
`CANCELLED` as the off-ramps. Only one unfinished task may target a given
directory — a second submission of the same repository is reported as skipped,
not as an error, and the database enforces it too.

## Authentication and authorization

With `AUTH_ENABLED=true` the app expects an SSO/JWT gateway in front of it,
forwarding `Authorization: Bearer <jwt>` whose HS256 payload carries
`{"username": ...}` signed with `JWT_SECRET_KEY`. Everything under `/api` is
guarded; `/`, the static assets and `/healthz` stay public.

With `AUTH_ENABLED=false` the `X-Auth-Username` header is trusted, falling back
to `AUTH_DEV_USER`. This is for local development. The dev header is ignored
whenever `AUTH_ENABLED=true`, so an identity cannot be forged on an exposed port.

Anyone authenticated can view every task and submit new ones. Cancel and retry
are limited to the task's creator and to `ADMIN_USERS`; editing the watcher
configuration is admin-only.

**There is no built-in authentication.** If you expose this beyond a trusted
network, put a gateway or reverse proxy that authenticates in front of it.

## Notifications

None ship with the project. Lifecycle events already reach the per-task log and
the UI, and any real destination is site-specific. To route them somewhere,
implement `app.ports.notifier.Notifier` and add it to the `channels` list in
`Container.build_notifier`; `CompositeNotifier` isolates a failing channel so it
cannot take a download down with it, and the `notifications:` switches in
`config.yaml` decide which events reach it.

## Security notes

- `HF_TOKEN`, proxy credentials and the JWT secret are read from the environment
  only, masked in logs, and never returned by the API.
- A per-submission token is stored with that task alone, masked in logs, and
  never echoed back.
- Every destination path is normalized and must resolve inside `STORAGE_ROOT`,
  so a crafted path cannot write elsewhere.

## Tests

```bash
pip install -r requirements.txt httpx
pytest -q
```

194 tests, no network access required. They cover URL parsing, the full task
state machine (resolve, disk precheck, stall, cancel, retry budget, verification,
storage outage), both download engines including cancellation and resume
recovery, engine routing, the release watcher's schedule and safety caps, the
SQLite stores and their atomic claim, authentication, ownership checks, and path
traversal.

## License

MIT — see [LICENSE](LICENSE).





