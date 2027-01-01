# PolyGlot Refactor AI

**An autonomous agent that migrates C/C++ repositories to safe Rust.** Give it a repo. It maps the code, plans the migration, translates it file by file, runs `cargo test`, repairs what breaks, and hands you a Rust crate to review, optionally as a GitHub pull request.

Built for the Nebius × NVIDIA Global AI Hackathon, track **Best Apps and Agents**. Live UI: https://polyglot-seven-sepia.vercel.app (private: starting a migration needs the owner's API token; to use PolyGlot yourself, [run your own copy](#quick-start)).

**Contents:** [Why](#why) · [How it works](#how-it-works) · [Quick start](#quick-start) · [Using the UI](#using-the-ui) · [Configuration](#configuration) · [API](#api) · [Headless runs](#headless-runs) · [Security](#security) · [Deployment](#deployment) · [Development](#development) · [Limitations](#limitations) · [Troubleshooting](#troubleshooting)

## Why

C code is prone to memory bugs that safe Rust rules out at compile time, but rewriting by hand is slow and risky. Pasting files into a chatbot loses the links between them and proves nothing about the result. PolyGlot works on the whole repository and checks its own output:

- **Planned as a graph.** Files are migrated in include order, so each module is written against dependencies that already exist in Rust.
- **The model proposes, the code decides.** File paths the model invents are dropped, and the order comes from the real include graph.
- **Verified by `cargo test`.** Compile errors and failing tests go back to the model for repair.
- **Revert, don't force.** A step that cannot be verified is reverted together with everything that depends on it, and flagged for a human.
- **Your C stays untouched.** All Rust goes into a new `rust-port/` folder.

## How it works

```
repo ─► ingest ─► analyze ─► research ─► plan ─► translate ─► verify ─► deliver
                                                                │  ▲
                                                                └──┘ repair
```

| Stage | What happens | Code |
|---|---|---|
| 1. Ingest | Clone the repo and run `make test` to record how the C behaves today | `ingest/`, `adapters/cpp.py` |
| 2. Analyze | Build the include graph and list functions, structs and enums | `analysis/` |
| 3. Research | Search Rust migration docs with Tavily and extract C → Rust mappings (skipped without a key) | `research/tavily.py` |
| 4. Plan | The deep model proposes steps; the plan is checked against the real graph | `planner/` |
| 5. Translate | Independent steps run in parallel "waves"; each step is its own git commit | `executor/` |
| 6. Verify | Run `cargo test`, repair (by default up to 4 rounds for compile errors and 4 for failing tests), then revert the modules that still have errors. Warnings alone never cause a revert | `verify/loop.py` |
| 7. Deliver | Save the report, diff and side-by-side code; open a PR if asked | `orchestrator.py`, `vcs/pr.py` |

A `.c` file and its matching header become one Rust module. Files with the same name in different folders stay separate (`net/util.c` → `net_util.rs`), and names Rust reserves get a prefix (`type.c` → `mod_type.rs`).

### Models

All model calls go through [Nebius Token Factory](https://api.tokenfactory.nebius.com/v1). There are three tiers, each with its own setting. A rejected translation is retried on the next tier up.

| Tier | Model | Used for |
|---|---|---|
| Deep | Nemotron 3.5 Super VL | Planning, high-risk steps, repairs after the first round |
| Balanced | Nemotron 3.5 Super VL | Most translation, extracting mappings, the first repair |
| Fast | Nemotron 3.5 Lightning | Low-risk steps |

The Nemotron 3 models (Ultra, Super and Nano) used at first were [retired by Nebius](https://docs.tokenfactory.nebius.com/model-deprecations-december-2026) in December 2026, and its recommended replacement for both Ultra and Super is the same model. Until you set a larger one for `LLM_DEEP`, moving from Balanced to Deep is just another attempt with the same model. Any other Token Factory model can be set for each tier, see [Configuration](#configuration).

The C repo's `make test` is run for the baseline, but its test files are not translated unless you ask for it (or other code includes them). Instead, the model is shown the C tests that use each module (up to 24,000 characters per module) and asked to port them as Rust tests named `c_…`, next to tests of its own. A repair that drops a ported test is rejected.

### Run results

| Status | Meaning |
|---|---|
| `success` | `cargo test` passes with at least one test. Some steps may still have been reverted and flagged, so check the step list |
| `partial` | Some Rust was produced, but tests fail or the crate has no tests |
| `failed` | Nothing could be migrated and verified, or the run hit an error |

Pull requests are only opened for `success`.

## Quick start

You need Python 3.11+, Node.js 20.9+, Docker, and a Nebius Token Factory API key.

```bash
git clone https://github.com/CentEyee/Polyglot.git
cd Polyglot

python3 -m venv .venv && source .venv/bin/activate
make dev                       # install the backend
cp .env.example .env           # then set NEBIUS_API_KEY and API_TOKEN
make sandbox                   # build the image that repo code runs in
make api                       # backend on http://localhost:8000
```

In a second terminal:

```bash
make web                       # frontend on http://localhost:3000
```

Generate a value for `API_TOKEN` with `openssl rand -hex 32`. To check the backend:

```bash
curl -s http://localhost:8000/health
```

It should show `"token_factory": true`, meaning a Nebius key is loaded (the key itself is not tested).

**With Docker Compose:** fill in `.env`, then run `docker compose up --build`. This uses `SANDBOX=local` inside the API container, so only migrate repos you trust.

## Using the UI

1. Paste your `API_TOKEN` into the **API token** field. It is stored only in your browser.
2. Click **Load bundled satadd example**, or enter an `https://` repo URL. Leave the branch empty to use the repo's default.
3. Adjust the instruction if you want, for example "keep the public function names".
4. Tick the pull request box if you want one. This needs `GITHUB_TOKEN` on the server. A second box also translates the C test files, which uses more credit.
5. Click **Start C → Rust** and follow the live log.

When the run finishes you get three views: **C vs Rust** side by side, the **Git diff**, and a **Signatures** table matching C functions to Rust ones. Finished runs are listed under **History** in the sidebar, and **projects** save a repo and its settings in your browser.

The example, `examples/c-satadd`, is a tiny library whose saturating add and subtract must clamp at `INT_MAX`/`INT_MIN` instead of overflowing.

## Configuration

Settings come from environment variables or `.env` in the repository root.

| Variable | Default | Purpose |
|---|---|---|
| `NEBIUS_API_KEY` | none, **required** | Token Factory key |
| `API_TOKEN` | none, **required** | Password for the API |
| `SANDBOX` | `local` (`docker` in `.env.example`) | Where repo code runs, see [Security](#security) |
| `CORS_ORIGINS` | `http://localhost:3000` | Frontend origins allowed to call the API, comma-separated |
| `TAVILY_API_KEY` | none | Turns on documentation search |
| `GITHUB_TOKEN` | none | Opens pull requests; needs contents and pull requests write access |
| `NEBIUS_BASE_URL` | `https://api.tokenfactory.nebius.com/v1` | Token Factory endpoint |
| `LLM_DEEP` | `nvidia/Nemotron-3.5-Super-VL` | Deep model |
| `LLM_BALANCED` | `nvidia/Nemotron-3.5-Super-VL` | Balanced model |
| `LLM_FAST` | `nvidia/Nemotron-3_5-Lightning` | Fast model |
| `WORKDIR` | `/tmp/polyglot` | Temporary clones and saved runs |
| `MAX_PARALLEL_WORKERS` | `6` | Files translated at the same time |
| `ALLOW_LOCAL_REPOS` | `false` | Accept any local folder as a repo |
| `ALLOW_UNAUTHENTICATED` | `false` | Turn off the token check; only for a machine nobody else can reach |

The frontend has one setting, `NEXT_PUBLIC_API_URL` (default `http://localhost:8000`). Anything named `NEXT_PUBLIC_` is visible to every visitor, so never put a key or token there.

## API

Every route in this table except `/health` needs the header `Authorization: Bearer <API_TOKEN>`. FastAPI's generated API reference at `/docs` is public, but its "Try it out" buttons cannot send the token, so use `curl` for real requests.

| Route | Returns |
|---|---|
| `GET /health` | Which keys are loaded, and the model ids |
| `GET /demo` | Settings for the bundled example |
| `POST /runs` | Starts a migration, returns `run_id` |
| `GET /runs` | Past runs, newest first |
| `GET /runs/{id}` | Whether a live run has finished |
| `GET /runs/{id}/events` | Live events (server-sent events), replayed from the start |
| `GET /runs/{id}/report` | Final report |
| `GET /runs/{id}/diff` | Git diff |
| `GET /runs/{id}/pairs` | C source next to the generated Rust |

```bash
curl -X POST http://localhost:8000/runs \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "https://github.com/owner/repo", "open_pr": false}'
```

Optional fields: `ref` (branch or tag, default: the repo's default branch; pull requests for a tag go to the default branch), `instruction`, `max_repair_iters` (default 4, counted separately for compile errors and failing tests), `open_pr` and `include_tests` (both default false).

## Headless runs

For a single migration without the API, such as in a Nebius Serverless Job, put the same fields in a JSON file:

```bash
./scripts/serverless-job.sh request.json out/
```

Events are printed as JSON lines, and `out/` receives `report.json` and `migration.diff`. To run the cases in `eval/cases.json` and write a results table to `eval/results.md`:

```bash
python eval/benchmark.py
```

Both call the real models and use credit. They read the same settings as the API, including `SANDBOX`, but don't need `API_TOKEN`.

## Security

A migration runs the target repo's `make test` and the Rust generated from it. **That is someone else's code running on your machine**, so choose the sandbox deliberately:

| `SANDBOX` | Isolation | Use for |
|---|---|---|
| `docker` | A throwaway container per command: no network, no capabilities, read-only `.git`, memory and CPU limits | Any repo |
| `local` | **Not a security boundary.** Keys are kept out of the command's environment, but it can read files the API can read and use the network | Repos you trust, or a single-use container |

Also:

- The API refuses all requests until `API_TOKEN` is set.
- Over HTTP, only `https://` repo URLs and the bundled examples are accepted. Symlinked source files are ignored.
- The GitHub token is only used to push and open the PR, and is stripped from error messages.
- Source code is sent to Nebius Token Factory, and your instruction text to Tavily if enabled. Don't migrate code you may not share with them.

## Deployment

**Backend on Render** (web service):

- Build command: `pip install -e .`
- Start command: `exec uvicorn polyglot.api.main:app --host 0.0.0.0 --port $PORT`
- Set `NEBIUS_API_KEY`, `API_TOKEN`, and `CORS_ORIGINS` to your frontend URL
- `make`, `gcc` and `cargo` must be available; deploying the included `Dockerfile` takes care of that
- Render web services cannot start Docker containers, so this runs with `SANDBOX=local`: **trusted repos only**
- Without a persistent disk, a redeploy clears the server's run history. The UI keeps its own copy of the last 50 finished runs in your browser. For history shared between browsers, add a disk and point `WORKDIR` at it

**Frontend on Vercel:** set the root directory to `frontend` and `NEXT_PUBLIC_API_URL` to the backend URL, then redeploy.

Afterwards, `/health` on the backend should show `"token_factory": true` and `"auth_required": true`.

## Development

```bash
make test                      # backend tests: no network, no API keys
cd frontend && npm run build   # type-check and build the UI
```

GitHub Actions runs both, plus the C example's tests and a Docker build, on every pull request and every push to `main`.

```
backend/polyglot/
  api/            HTTP API
  orchestrator.py the pipeline, start to finish
  adapters/       language-specific parsing and test output
  analysis/       include graph and signature matching
  planner/        migration plan and its validation
  executor/       translation and crate scaffolding
  verify/         test, repair and revert loop
  sandbox/        running repo code
  llm/            Token Factory client and model tiers
  research/       Tavily search
  vcs/            git commits and pull requests
  jobs/           headless entry point
backend/tests/    tests
frontend/         Next.js UI
examples/         bundled C library
eval/             benchmark
docs/             architecture and hackathon notes
```

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/HACKATHON.md](docs/HACKATHON.md).

## Limitations

- **Passing tests are not proof of equal behavior.** The model ports the C project's tests and writes its own, and it can get either wrong. Review the result before relying on it.
- Each module is translated in one request, so very large source files may not come out well.
- C is parsed with patterns, not a compiler, so heavy macros and complex C++ templates may be misread.
- The C baseline only understands `make test`. Other build systems still migrate, but without a baseline.
- The Docker sandbox has no network, so a generated crate cannot download other crates.
- Restarting the API drops runs in progress. Finished runs are kept in `WORKDIR/runs`, and copied to your browser when the UI next loads the history.

## Troubleshooting

| Message | Fix |
|---|---|
| `API_TOKEN is not set on the server` | Set `API_TOKEN` and restart the backend |
| `missing or wrong API token` | Enter the same value in the UI's API token field |
| `NEBIUS_API_KEY is missing` | Set it in `.env`, and start the API from the repository root |
| `cargo is not available in the docker sandbox` | Run `make sandbox`, and check that Docker is running |
| `cargo is not available in the local sandbox` | Install Rust, or use `SANDBOX=docker` |
| `repo_url must be an https:// URL…` | Use an `https://` URL, or set `ALLOW_LOCAL_REPOS=true` on your own machine |
| `branch '…' does not exist in this repo` | Leave the branch empty to use the default |
| ``The model `…` does not exist`` | Nebius retired it. Set `LLM_DEEP`, `LLM_BALANCED` and `LLM_FAST` to current Token Factory models |
| UI shows **API offline** | Wait a minute and click **refresh**: the backend may be restarting or waking up. If it stays offline, check `NEXT_PUBLIC_API_URL`, and that `CORS_ORIGINS` contains the UI's exact address |
| `no pull request opened: …` | Tests were not clean, or `GITHUB_TOKEN` is not set |

## License

[MIT](LICENSE)
