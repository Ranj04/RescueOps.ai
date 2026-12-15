# RescueOps HQ

**An agent harness you can watch, test, and text.**

A model is only the brain. RescueOps HQ builds the operating system around it:
memory, scoped context, policy-enforced safety controls, human approval, tool access,
observability, chaos testing, and measured evaluation.

Incident response is the proving ground. An Incident Commander dispatches five
specialists through:

```text
Triage → Diagnosis → Remediation → Verification → Postmortem
```

The Commander can make useful routing decisions, but only among legal moves defined in
`policy.json`. Code—not a prompt—enforces the safety envelope. Illegal decisions are
overruled and recorded.

> [ARCHITECTURE.md](ARCHITECTURE.md) is the project contract. If this README and the
> architecture disagree, the architecture wins.

## Why this project exists

Most agent demos show a model calling a tool. RescueOps HQ makes the surrounding harness
visible and testable:

- **Policy-bound autonomy:** the Commander chooses only from legal state transitions.
- **Progressive control:** safe actions execute automatically; risky actions require a
  human.
- **Append-only evidence:** every agent, model, tool, human, and chaos action emits an
  event.
- **Graceful failure:** operators can kill telemetry or the primary model and watch the
  system degrade or fail over.
- **Measured quality:** labeled scenarios score severity, diagnosis, remediation, and
  time-to-diagnosis.
- **Domain portability:** incident knowledge lives in data packs rather than orchestration
  code.

## System design

```text
                         RescueOps HQ

  React dashboard / Ops Floor / approval panel / chaos / eval
                              │
                       polls real events
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 EdgeOne Makers runtime                   │
  │                                                          │
  │  Incident Commander ── policy.json legal-move boundary   │
  │          │                                               │
  │          └─ Triage → Diagnosis → Remediation             │
  │                                  │                       │
  │                         risky action?                     │
  │                         yes ──► human gate                │
  │                                  │                       │
  │                         Verification → Postmortem         │
  │                                                          │
  │  Every model call ──► Makers model gateway               │
  │  Paused state     ──► Makers session store               │
  │  Events/evals     ──► Makers KV/Blob                     │
  │  Agent/tool work  ──► Makers tracing                     │
  └──────────────────────────────────────────────────────────┘
```

The dashboard, audit view, eval harness, and animated Ops Floor are consumers of the same
event stream. UI state must never be invented independently from pipeline activity.

## Safety model

The default policy gives the Commander four decision points:

1. After triage: fast-path a SEV-3 incident or dispatch deep diagnosis.
2. After diagnosis: dispatch remediation or escalate low-confidence findings.
3. After risky remediation: request approval; code makes this transition mandatory.
4. After failed verification: retry once or escalate, subject to the configured cap.

`run_until_approval()` and `resume_after_approval()` keep human wait time outside an HTTP
request. A paused incident can therefore survive a serverless boundary and resume after a
web or SMS decision.

The incident agent resumes only from an approval event that `/api/approval` (web panel or
SMS webhook) recorded in the incident's event stream; a decision sent in the resume
request body is ignored.

There is no login on the public endpoints. The `/api` POST routes and the `incident`,
`eval` and `chat` agents instead enforce per-client and per-container rate limits, a
64 KiB body cap and input validation. Limits are held in memory per warm container, so
they are approximate across instances.

## Event stream

Every meaningful action follows one envelope:

```json
{
  "seq": 41,
  "ts": "2026-07-03T21:04:11Z",
  "incident_id": "INC-3",
  "actor": "commander",
  "type": "commander_decision",
  "payload": {
    "summary": "Diagnosis confidence is high; dispatching remediation."
  },
  "trace_id": null
}
```

Events are ordered per incident. `payload.summary` is always a human-readable sentence
because it also becomes the Ops Floor speech bubble.

## Domain packs

Domain knowledge is data, not orchestration code:

```text
packs/
├── it-ops/
│   ├── scenarios.json   # five labeled incidents and ground truth
│   ├── rubric.md        # severity definitions injected into triage
│   └── floor.json       # Ops Floor layout
└── sec-ops/
    ├── scenarios.json
    ├── rubric.md
    ├── playbook.json
    ├── tools.py         # CVE lookup tool used by Diagnosis
    └── floor.json
```

Supply-chain response is a planned pack; it is not in the tree.

Agents receive only observable incident data. `ground_truth` is reserved for the eval
harness and is never included in an agent prompt.

## EdgeOne Makers usage

| Makers capability | RescueOps responsibility |
|---|---|
| Agent runtime | Host the Commander and specialist crew |
| Model gateway | Route every LLM call, with primary/fallback handling |
| Session store | Persist paused approval state |
| KV / Blob | Store append-only events, incidents, and eval results |
| Sandboxed tools | Execute remediation actions with bounded access |
| Built-in tracing | Link agent/model/tool events to platform traces |
| Cloud functions | Expose incidents, events, approvals, chaos, eval, and SMS |
| Static hosting | Serve the React dashboard and Ops Floor |

No platform capability is claimed in the demo until it has observable production
evidence.

## Current build status

This repository is being migrated from an earlier RescueOps prototype. The target
architecture above is not yet fully shipped.

| Area | Status |
|---|---|
| Track A repository audit | Complete |
| IT-ops scenarios and rubric extracted into a pack | Complete |
| Central `llm_client.py` boundary | Complete |
| Makers primary/fallback adapter and fallback event | Verified live: 5/5 it-ops scenarios end-to-end on the gateway, clean structured outputs, model gate confirmed (deepseek-v4-flash / minimax-m2.7) |
| Commander factory and `policy.json` state-machine core | Live-wired into `pipeline.py`; Commander consulted at every `commander_decides` point, illegal moves overruled, retries capped |
| Event envelope, validation, and gapless local sequencing | Implemented and emitted end-to-end by `pipeline.py`; `agents/incident` publishes events to the Makers store and `/api/events` reads them back |
| Makers session/KV persistence | Implemented: paused runs are snapshotted in the agent `context.store`; events, incidents, chaos flags and eval results go through `cloud-functions/_storage.py` |
| Production dashboard integration | Implemented: `web/` runs incidents through `agents/incident`, polls `/api/events`, and resumes only after `/api/approval` records a decision |
| SMS, Ops Floor, sec-ops pack | Implemented in code (SMS and sec-ops have tests): outbound SMS (`notify.py`), Twilio inbound approvals (`/api/sms/inbound`), `web/OpsFloor.jsx`, and `packs/sec-ops/` |

The prior-prototype files (TrueFoundry `config.py`, the Streamlit app, the old FastAPI
`api/` surface, the standalone `frontend/`, and the nested CrewAI scaffold) have been
removed. The tree now holds only the target Makers architecture: the Track A model/agent
layer, the Track B `cloud-functions/` and `web/` surface, and the shared contract docs.

## Repository map

| Path | Purpose |
|---|---|
| `ARCHITECTURE.md` | Single source of truth and cross-track contract |
| `CLAUDE.md` | Implementation principles, gates, and hard rules |
| `TRACK-A.md` | Agents and model-layer execution plan |
| `TRACK-B.md` | Makers platform and frontend execution plan |
| `DEMO-SCRIPT.md` | Three-minute demo beats and fallback plan |
| `agents.py` | Current five specialist Agent factories |
| `pipeline.py` | Progressive-autonomy pipeline (state machine + Commander) |
| `state_machine.py` | Policy-parameterized incident state machine |
| `policy.json` / `policy.py` | Commander legal-move policy and its boot-time validator |
| `llm_client.py` | Single Makers gateway model boundary |
| `events.py` | Track A event production helper |
| `schemas.py` | Structured Pydantic artifacts |
| `incidents.py` | Pack loader (scenarios + rubric) |
| `incident_chat.py` | Read-only Q&A over an incident's event log |
| `notify.py` | Outbound on-call SMS (Twilio) |
| `main.py` | Local incident-runner CLI (Track A verification) |
| `packs/it-ops/`, `packs/sec-ops/` | Domain packs: scenarios, rubric, Ops Floor layout (sec-ops adds a playbook and CVE tool) |
| `agents/` | Makers agents: `incident` (pipeline runner with pause/resume), `eval`, `chat`, `ping` (store probe) |
| `cloud-functions/` | Makers `/api` cloud function: packs, incidents, events, approval, chaos, eval, SMS webhook |
| `web/` + `index.html` | React interface served by root Vite (Track B) |
| `chaos.py` / `evaluation.py` | Chaos degradation applied by the pipeline; eval scoring used by `agents/eval` |
| `scripts/seed_incidents.py` | Seeds pack incident summaries into `/api/incidents` |
| `tests/` | Policy, pipeline, model-failover, agent-handler, SMS, sec-ops and chat tests |

## Local setup

Requirements:

- Python 3.12 (the tested version; call `python3.12` explicitly if your default `python3` is newer)
- Node.js 20.19+ or 22.12+ (Vite 8)
- EdgeOne Makers model-gateway credentials

Create the environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-local.txt

cp .env.template .env
```

Configure `.env` with values from the Makers console:

```env
LLM_BASE_URL=<OpenAI-compatible gateway URL>
MAKERS_MODELS_KEY=<secret>
LLM_PRIMARY_MODEL=@makers/deepseek-v4-flash
LLM_FALLBACK_MODEL=<bound fallback model ID>
```

Never commit `.env` or paste the key into an issue, log, or chat.

Run an incident end-to-end locally through the pipeline (Track A):

```bash
python main.py --incident INC-001-checkout-db-pool
```

Run the full local stack (frontend + cloud functions + agents) with one command:

```bash
npm install
npm run dev
```

That runs `edgeone makers dev` (requires the [EdgeOne CLI](https://www.npmjs.com/package/edgeone)
and `edgeone login`). Open http://localhost:5173 — `/api` is served by the local
`cloud-functions/` handler, not the deployed project.

UI-only (Vite, proxying `/api` to the deployed project) is `npm run dev:ui`.

The production backend is the Makers cloud function in `cloud-functions/` (store-backed
`/api` routes) plus the Makers agents in `agents/` that run the pipeline. `requirements.txt`
is the lean deploy manifest; `requirements-local.txt` adds the pinned local stack
(crewai, litellm, pytest).

Run tests:

```bash
python -m pytest -q
```

## Two-track development

Work is deliberately split across disjoint ownership:

- **Track A — agents and model layer:** specialists, Commander, state machine, model
  client, schemas, pack content, and event production.
- **Track B — platform and surface:** Makers deployment, cloud functions, storage,
  chaos/evaluation wiring, frontend, event consumption, SMS, and Ops Floor.

Both tracks work phase-by-phase. Each phase ends with automated verification and,
where specified, a human gate. Core integration happens only after the real event
producer and production event consumer are independently green.

## Demo thesis

Everyone can deploy an agent. RescueOps HQ demonstrates whether that agent can be
trusted:

1. Open a real incident.
2. Watch the Commander dispatch specialists under a visible policy.
3. Kill a telemetry source or primary model.
4. Inspect the resulting fallback and degradation events.
5. Pause on a risky fix and approve it from the web or phone.
6. Show measured results against labeled ground truth.
7. Follow an event into its Makers trace.

The harness—not the chat box—is the product.
