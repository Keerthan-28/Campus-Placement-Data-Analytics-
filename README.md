# Campus Placement Management & Agentic Analytics System

An officials-only campus placement analytics, record validation, and prediction platform built with **FastAPI**, **LangGraph**, **PostgreSQL**, **scikit-learn**, **Ollama (`qwen2.5:7b`)**, and **React**.

> [!IMPORTANT]
> This repository contains application source code, database migrations, container definitions, and automated tests only. Private institutional datasets, uploaded spreadsheets, trained model binaries, and environment secrets (`.env`) are excluded from version control via `.gitignore`.

## Key Features

- **Officials-only authentication & RBAC**: Argon2id password hashing, opaque SHA-256 hashed server-side sessions (`auth_sessions`), `HttpOnly` / `SameSite=Strict` cookies, `X-CSRF-Token` validation, and separate permissions for **Placement Officer**, **Authorized Reviewer**, and **Administrator** roles.
- **Agentic dataset ingestion (`LangGraph` + local LLM)**: Durable background worker (`app.agent_worker`) executes a multi-stage LangGraph pipeline over CSV, XLS, and XLSX uploads:
  1. Sheet/header inspection & structural ambiguity detection
  2. Intelligent canonical column mapping (`student_id`, `cohort`, `branch`, `cgpa`, `grading_scale`, `internship_count`, `skills`, `placement_status`, `annual_salary`) with automatic reuse of previously approved mappings, grading scales, and salary units for matching schemas
  3. Transactional Pandera validation and row-level quarantine (`data_validation_issues`) with reviewer pause/resume clarification interrupts
  4. Normalized PostgreSQL storage (`students`, `skills`, `student_skills`, `recruitments`, `placement_records`, `salary_details`) linked by upload provenance (`imported_placement_records` and `external_reference`), preserving missing attributes as unavailable (`None`) rather than fabricating `0` or empty lists
- **Allowlisted SQL analytics & automated approved requirements**:
  - `PlacementAnalyticsService` serves deduplicated student counts, placement rates, branch/cohort breakdowns, scale-separated CGPA stats, unit-separated salary stats, skill frequencies, internship statistics, and explicit `unavailable_attributes` flags.
  - `RequirementManager` compiles natural-language analytical requests into structured specifications; once approved by an Authorized Reviewer, approved configurations automatically and idempotently execute on every subsequent upload (`approved_requirements` node) and publish to `dashboard_snapshots`.
  - Qwen converts natural-language dashboard queries into structured requests for allowlisted read-only analytics tools.
- **Model evaluation and baseline comparison**:
  - Trains per-grading-scale `RandomForestClassifier` (placement status) and per-(scale, salary-unit) `RandomForestRegressor` (annual CTC) pipelines with configurable pre-placement features (`ssc_p`, `hsc_p`, `degree_p`, `mba_p`, `etest_p`, `workex`, `degree_t`, `specialisation`), deduplicating any extra column that shares a source mapping or observed values with canonical `cgpa`/`branch`.
  - Hyperparameter tuning and CV comparisons (`DummyClassifier`/`LogisticRegression` via 5-fold `StratifiedKFold`; `DummyRegressor`/`Ridge` via 5-fold `KFold`) run strictly on the 75% training split, keeping the 25% held-out evaluation split independent.
  - SHA-256 verified model artifacts (`model_versions`) and grouped permutation importance scores.
- **Grounded AI insights**: Local `qwen2.5:7b` selects facts for the dashboard from server-rendered placement and model evaluation statements. Invalid selections or unavailable Ollama fall back to verified server-rendered statements.
- **Interactive React UI**: Vite + Tailwind CSS + Recharts + Lucide React dashboard featuring 9 analytical panels, explicit unavailability states, server-side filters, validation review queue, workflow clarification controls, requirement approvals, student predictions, and audit logs.

## Architecture

```text
Browser ──► Nginx (frontend :5173)
               ├── Static React / Vite / Recharts / Lucide bundle
               └── /api/* reverse proxy (timeout = OLLAMA_REQUEST_TIMEOUT_SECONDS + 30s)
                      │
                      ▼
               FastAPI (backend :8000, non-root UID 10001)
                      ├── PostgreSQL 16 (postgres :5432, internal Docker network)
                      ├── Durable job & workflow tables ──► LangGraph Worker (agent-worker)
                      │                                        ├── Pandas / Pandera / scikit-learn
                      │                                        └── Ollama (ollama :11434, qwen2.5:7b)
                      └── Alembic one-shot migrator (migrate)
```

- Multi-stage Dockerfiles:
  - [`backend/Dockerfile`](backend/Dockerfile): builds Python 3.12 dependencies into `/opt/venv` (`dependencies` stage) and copies only the venv, `app/`, and `migrations/` into a non-root `runtime` image (`UID 10001`).
  - [`frontend/Dockerfile`](frontend/Dockerfile): installs Node dependencies (`npm ci`), builds the Vite bundle (`build` stage), and serves static assets via `nginx:alpine` (`runtime` stage) or live Vite HMR (`development` stage).

## Repository Layout

```text
campus-placement/
├── backend/
│   ├── Dockerfile
│   ├── alembic.ini
│   ├── requirements.txt
│   ├── app/              # FastAPI routers, LangGraph orchestrator, ML & analytics services
│   ├── migrations/       # Alembic schema revisions (18 domain tables)
│   └── tests/            # Backend unit & API test suite (98 tests)
├── frontend/
│   ├── Dockerfile
│   ├── nginx.conf
│   ├── upload-limit-entrypoint.sh
│   ├── package.json
│   └── src/              # React components (Dashboard, DatasetUpload, ValidationReview, main)
├── compose.yaml          # Production stack (Nginx + FastAPI + Worker + PostgreSQL + Ollama)
├── compose.dev.yaml      # Development stack (Vite HMR + FastAPI --reload)
├── compose.gpu.yaml      # Optional NVIDIA GPU reservation override for Ollama
├── .env.example          # Environment configuration template (safe placeholders)
├── .gitignore
└── README.md
```

## Setup & Configuration

1. **Create your local environment file** (from inside `campus-placement/`):
   ```powershell
   Copy-Item .env.example .env
   ```
   Update `.env` with a strong `POSTGRES_PASSWORD`.
   - `AUTH_COOKIE_SECURE=true` is the production default. For local HTTP-only development without TLS (`http://127.0.0.1:5173`), `compose.dev.yaml` defaults `AUTH_COOKIE_SECURE=false`; if running production Compose locally over plain HTTP, set `AUTH_COOKIE_SECURE=false` in `.env` so browsers send session cookies over loopback HTTP.
   - `APP_BIND_ADDRESS` defaults to `127.0.0.1` on `APP_PORT=5173`. Set `0.0.0.0` only behind an institutional firewall/TLS reverse proxy.

2. **Start the production stack** (pulls/initializes PostgreSQL, runs Alembic migrations, pulls `qwen2.5:7b` via `ollama-init`, and starts backend, worker, and Nginx):
   ```powershell
   docker compose up --build -d
   docker compose ps
   ```
   Optional NVIDIA GPU acceleration for Ollama:
   ```powershell
   docker compose -f compose.yaml -f compose.gpu.yaml up --build -d
   ```

3. **Create or recover an Administrator account**:
   Provision the initial administrator (only succeeds before an active administrator exists; prompts interactively for password):
   ```powershell
   docker compose exec -it backend python -m app.auth_cli create-admin --email admin@example.edu
   ```
   List existing administrator accounts or securely reset a forgotten administrator password via interactive prompt (revokes active sessions for that administrator and logs an audit entry without touching datasets, other users, or models):
   ```powershell
   docker compose exec backend python -m app.auth_cli list-admins
   docker compose exec -it backend python -m app.auth_cli reset-password --identifier admin@example.edu
   ```

4. **Verify service health**:
   - `GET http://127.0.0.1:5173/api/health` -> `{"status":"ok"}`
   - `GET http://127.0.0.1:5173/api/ready` -> `{"status":"ready","database":"connected"}`
   - Open `http://127.0.0.1:5173` in a browser and sign in as an official user.

## Common Docker & Test Commands

```powershell
# Start / rebuild production stack
docker compose up --build -d

# Start / rebuild development stack (Vite HMR + FastAPI --reload)
docker compose -f compose.dev.yaml up --build -d

# Validate Compose configuration
docker compose config -q
docker compose -f compose.yaml -f compose.dev.yaml config -q

# Check Alembic migration status
docker compose exec backend alembic current

# Inspect logs
docker compose logs -f backend agent-worker

# Run the complete backend unit test suite (isolated fixtures)
docker compose run --rm --no-deps -v "${PWD}/backend/app:/app/app:ro" -v "${PWD}/backend/tests:/tmp/tests:ro" backend python -m unittest discover -s /tmp/tests -v

# Stop containers while preserving persistent volumes
docker compose down
```

To build only the frontend bundle locally for development checks:
```powershell
Set-Location frontend
npm ci
npm run build
```

## Release and deployment

This repository can be published publicly. The running application requires official accounts and should remain on an institution-controlled network. Keep `.env`, institutional datasets, generated models, backups, and private audit reports outside Git. GitHub Actions validates both Compose configurations, builds both runtime images, and runs the backend suite.

For a demo, upload the [synthetic placement dataset](examples/synthetic-placement.csv). It contains six fictional records with explicit salary units and a declared grading scale. It exercises upload, validation, and the dashboard. The sample is below the minimum size for model training.

Report security issues privately as described in [SECURITY.md](SECURITY.md).

For a release, select a unique `PLACEMENT_RELEASE` tag in the host's private `.env`. Set a strong database password, leave secure cookies enabled, and run the app behind an institution-managed HTTPS reverse proxy. Keep the app bound to loopback when the proxy is on the same host. Back up PostgreSQL and the named upload and model volumes before updating an existing deployment.

```powershell
docker compose config -q
docker compose build backend frontend
docker compose up -d --wait postgres ollama
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps backend python -c "from app.model_service import PlacementModelService; result = PlacementModelService().train_models(); print(result['status'])"
docker compose up -d --no-build --wait backend agent-worker frontend
docker compose ps
```

Run the database migration and training steps during a maintenance window. Wait for active import jobs to finish before stopping the old worker. On a new installation, training can return `insufficient_training_data` until eligible uploads arrive. The current feature policy excludes numeric skill tokens and older artifacts are retained for history. Training creates current-policy artifacts from eligible records. Verify that the API, worker and migration job use the same backend image tag. Check readiness through the HTTPS endpoint and verify sign-in and an authorized upload with a disposable dataset before exposing the service.

Placement and salary estimates are experimental. Evaluate model quality against the stored baselines and independently validate with representative institutional cohorts before using predictions for consequential decisions. Missing factual grading scales and salary units remain subject to official confirmation.
