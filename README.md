# MediSlot

Doctor appointment platform on AWS. Doctors publish weekly availability and patients find doctors and book slots.
Built with API Gateway, Lambda (Python 3.12), RDS MySQL, DynamoDB, S3, SSM Parameter Store, EventBridge
Scheduler and an EC2-hosted Flask web app. Everything is deployed with CloudFormation change sets from GitHub
Actions.

**Status: Milestones 1–6 complete.** Authentication, the doctor domain (profiles, consultation types,
availability, blackouts, slot generation, schedule), the patient domain (profiles, doctor search, public doctor
profile, slot browser), the booking engine (optimistic seat claims, idempotent booking, cancellation by tier, the
refund ledger, doctor slot cancel with the slot-cancel workflow), and now the rest of the design:

- **Reschedule saga** (`lambda/reschedule_starter`, Step Functions `medislot-<env>-reschedule`): claim a seat in the
  target slot, move the appointment, release the original seat, publish. A failed move or release is compensated so
  the patient always holds exactly one appointment with exactly one seat.
- **Waitlist and hold offers** (`lambda/waitlist`, `lambda/waitlist_processor`, `lambda/offer_expiry`): a freed seat
  (`SlotSeatFreed`) is held under the same optimistic version check as booking and offered to the first patient in
  line for the hold time; an expired offer passes the seat on.
- **Notifications** (`lambda/notification`, `lambda/reminder`): every event on the bus goes to one Lambda that
  publishes to the patient and doctor SNS topics and emails them through SES once each (one dispatch-log table
  tracks status, `attemptCount` and `retryCount` per channel); reminders go out 24 h and 2 h before.
- **No-show** (`lambda/no_show`): a CONFIRMED appointment 30 minutes after its slot end becomes NO_SHOW.
- Offer expiry, reminders and no-show run from one-time EventBridge Scheduler schedules made at run time, with a
  recurring sweeper behind each; every run is safe to repeat.
- The patient web app has reschedule and waitlist pages and a "Join waitlist" button on full slots.

Rules (hold minutes, reschedule limits, reminder hours, no-show grace, waitlist cap) are stack parameters and reach
the functions as `CONFIG_*` variables.

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | The doctor and patient architecture diagrams, box by box, with the code and stack for each |
| [docs/data-model.md](docs/data-model.md) | RDS and DynamoDB schemas, constraints, every index with its query and `EXPLAIN` plan |
| [docs/api.md](docs/api.md) | Every endpoint: role, milestone, request, response, errors |
| [docs/design/auth.md](docs/design/auth.md) | JWT, refresh rotation, logout denylist, the authorizer and its cache TTL |
| [docs/design/timezone.md](docs/design/timezone.md) | Local availability, UTC slots, worked DST example |
| [docs/design/concurrency.md](docs/design/concurrency.md) | Booking under contention, idempotency, waitlist exclusivity |
| [docs/design/reschedule-saga.md](docs/design/reschedule-saga.md) | Reschedule steps and compensation |
| [docs/design/events.md](docs/design/events.md) | Event catalogue, notifications, scheduled jobs |
| [docs/cicd.md](docs/cicd.md) | Pipelines, required checks, secrets strategy |
| [docs/runbook.md](docs/runbook.md) | What the pipeline needs, the first run from the earlier setup, operations, recovery, teardown |
| [dashboard/README.md](dashboard/README.md) | The web app |

## Repository layout

```
.github/workflows/   deploy.yaml: the one workflow (checks on pull requests; checks + deploy on main)
dashboard/           Flask web app: doctor portal and patient portal (EC2)
database/migrations/ Versioned SQL migrations (applied by the db-migrate Lambda)
database/schema.sql  The resulting schema, for reference
docs/                Architecture, data model, API, design notes, CI/CD, runbook
infrastructure/      CloudFormation: network, data, iam, config, auth, app, jobs, monitoring, dashboard, api
lambda/<function>/   One folder per Lambda (handler + requirements.txt)
lambda/shared/       medislot_common: config, DB, HTTP, validation, tokens, slots, logging
scripts/             Build, deploy (change sets), secrets seeding, branch protection, CI helpers
tests/unit/          pytest: real MySQL, moto for AWS
tests/integration/   pytest against a deployed environment
```

## Working on it

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt checkov==3.2.459

# a local MySQL 8.4 for the unit tests (any of these works)
docker run -d --name medislot-mysql -p 3306:3306 -e MYSQL_ROOT_PASSWORD=root \
  -e MYSQL_USER=medislot -e MYSQL_PASSWORD=medislot-test-pw mysql:8.4
docker exec medislot-mysql mysql -uroot -proot -e "GRANT ALL ON *.* TO 'medislot'@'%'"

bash scripts/ci/lint.sh            # ruff, yamllint, cfn-lint
bash scripts/ci/iac_scan.sh        # checkov
python -m pytest                   # unit tests
MEDISLOT_ENV=dev python -m pytest tests/integration -m integration   # needs AWS credentials for the account
```

Unit tests read `MEDISLOT_TEST_DB_HOST`, `_PORT`, `_USER` and `_PASSWORD` (defaults: 127.0.0.1, 3306, medislot,
medislot-test-pw). They create and drop their own databases.

## How changes reach AWS

1. Branch from `main`: `feature/…`, `fix/…`, `infra/…` or `docs/…`.
2. Open a pull request using the template. The workflow runs Lint, Security scans and Unit tests; all three are
   required, and one approving review is required.
3. Merge. The same workflow packages the code, deploys every stack through change sets (one job per stack), runs
   the migrations, then the integration and smoke tests against the deployed API.

The only settings it needs are the `AWS_ROLE_ARN` secret and the `AWS_REGION` variable (and optionally
`ALARM_EMAIL`); everything else it creates itself. See [docs/runbook.md](docs/runbook.md).
