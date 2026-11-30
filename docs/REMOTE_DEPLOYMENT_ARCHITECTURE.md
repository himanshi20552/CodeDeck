# Remote Deployment and Release Architecture

## Implemented staging-to-production path

```text
Web app -> FastAPI -> PostgreSQL deployment job <- authenticated polling <- EC2 worker
                                      ^                                  |
                                      | progress/results                 | Docker build,
                                      +----------------------------------+ K3s rollout,
                                                                         smoke verification

Staging verified -> approval request + persisted notification -> manager mobile app
      -> approval decision -> production job -> EC2 worker promotes staged image
```

Staging and production both use the existing `deployments` table and worker claim, progress, heartbeat, and completion APIs. FastAPI handlers validate project, operation, approval, staging verification, image name, and commit metadata; they do not run Docker builds or Kubernetes commands. The worker accepts typed operation payloads only and never accepts arbitrary shell or kubectl input. Worker authentication uses the backend-only bearer token.

Staging jobs persist the source commit and unique image tag after a successful build. A production approval request requires a completed healthy staging deployment and persisted successful smoke result. For normal (non-demo) remote approval, the API validates the staged image and worker configuration before writing the decision, then persists the decision, audit transition, and one production job in a single database transaction. Duplicate production jobs are rejected. The worker revalidates the approval and staging record when claiming the job, then promotes the existing staged image without rebuilding it. Worker progress and terminal results update deployment and release history; success is not reported before the worker confirms rollout and smoke verification.

Demo approvals are explicitly restricted to development configuration and never enqueue production. The production gate uses a configured approval bearer token, but the current API accepts a caller-supplied approver identity header; it records that identity as unverified. Deploy a real identity provider and backend authorization before treating the actor as verified. The token is never sent to either client app.

## Notifications

Notifications are persisted in PostgreSQL and created from backend approval, worker, and deduplicated monitoring-alert events. The web app and mobile app read the same `/api/notifications` list and use `/api/notifications/{id}/read` or `/api/notifications/read-all` for read state. Mobile refreshes approvals and notifications with one serialized 30-second polling loop while active. This provides in-app notification updates; OS push delivery is not configured.

## API additions

- `GET /api/notifications?unread_only=&limit=`
- `POST /api/notifications/{notification_id}/read`
- `POST /api/notifications/read-all`
- Existing manager approval APIs persist approval request, decision, history, and status; production execution remains an authenticated worker job.

## Configuration

- `DEPLOYMENT_TARGET=remote` selects the EC2 worker path (the default); `local` is for explicitly enabled local-kind development.
- `REMOTE_WORKER_URL` and `REMOTE_WORKER_TOKEN` configure authenticated worker polling. Keep the token only in backend/worker environments.
- `RELEASE_APPROVAL_TOKEN` protects manager approval reads and decisions. `RELEASE_APPROVAL_DEMO_MODE` is for explicitly configured local development only.
- `WORKER_ID` identifies the worker heartbeat row. `K3S_INGRESS_DOMAIN` is optional and controls the public staging hostname.
- The mobile app uses `EXPO_PUBLIC_API_BASE_URL` to reach the existing FastAPI backend. It contains a public URL only, never a backend secret.

## Reliability and operational limits

- The worker is a single polling process. PostgreSQL persists jobs and worker claims are row-locked; there is no message broker or automatic retry of interrupted Docker builds. Interrupted work is failed for explicit operator retry.
- Worker progress logs are bounded and persisted. Kubernetes errors are retained as evidence; rule-based failure classification is marked as an explanation, not a replacement for logs.
- A staged image is reusable only while it remains in the EC2 worker's containerd image store. The worker must retain the same host and K3s cluster between stage and production, or the candidate is rejected/fails instead of silently rebuilding.
- Namespace and resource policy checks are documented in [deployment security](DEPLOYMENT_SECURITY.md). Namespace isolation is not a security boundary for hostile build workloads.
- Public DNS is available only when `K3S_INGRESS_DOMAIN` is configured. HTTPS certificates and multi-worker scheduling are not included.

## Verification

Run backend tests from the repository root with `python -m pytest -q backend/tests`. Run the web checks with `npm run build` and `npm run lint` from `frontend`. Run mobile checks with `npm run typecheck` and `npm run test:activity` from `mobile`. Tests mock worker and Kubernetes behavior; they must not target the live cluster.
