# AGENTS.md

Web dashboard (FastAPI + Jinja2 + htmx/SSE) for a fleet of
simple-coding-agent containers on one Docker host: live monitoring plus
optional Control actions on live instances (read-only with `--control off`).
Loopback-only by default; in optional LAN mode every request needs a
Sign-in session with an Operator account.
Start with `README.md`.

## Where things are decided

- **Vocabulary**: `CONTEXT.md` (Poll outcome, Reach, Status headline,
  Attention rank, Attempt log, Evidence file). Use these terms in code,
  tests and commits; contract terms live in the agent repo's glossary it
  links to.
- **Decisions**: `docs/adr/`. Read the relevant ADR before changing Docker
  access, log reading or charts; record a new decision as the next ADR.
- **Specs**: `docs/spec/`.
- **UI look**: `DESIGN.md`. Read it before touching `style.css` or a
  template's markup.
- **Handoffs**: `.agent/handoff/<issue>.md` holds the note from an
  interrupted attempt on that issue; read it first when resuming one.

## Invariants

- `gateway.py` is the only module that builds Docker argv; every argv it
  can produce is pinned by a test.
- Templates consume framework-free view models only.
- Test fixtures are synthetic and never copied into the repo: they load
  from the pinned agent-operator-contract package data at test time
  (ADR 0014, ADR 0019).
- Web tests assert HTML fragments through `TestClient`; there are no
  browser end-to-end tests.
- There is one data path (the contract path, ADR 0019): the contract
  label is the only way in, and role-label-only containers render as a
  single unsupported row with no polling and no actions. The views (rail,
  matrix, cockpit modules, Activity panes) keep the operator-visible
  layout pinned by ADR 0017; direct contract-view tests pin them.
  Changing a view element is a `DESIGN.md` change.

## Done

`uv run ruff check` and `uv run pytest` both pass (the CI gate).
