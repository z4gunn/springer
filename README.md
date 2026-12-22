<div align="center">

<img src="brand/springer-icon.png" alt="Springer" width="150">

# Springer

An architecture-first AI software development team, from idea to production.

[![Built with Claude Code](https://img.shields.io/badge/built%20with-Claude%20Code-C26A3C?style=flat-square)](https://claude.com/claude-code) ![Agents](https://img.shields.io/badge/agents-27-7A715F?style=flat-square) ![Skills](https://img.shields.io/badge/skills-202-7A715F?style=flat-square) ![Build](https://img.shields.io/badge/build-complete-C26A3C?style=flat-square) [![License: MIT](https://img.shields.io/badge/license-MIT-7A715F?style=flat-square)](LICENSE)

</div>

---

Springer is an AI software development team, built as a library of Claude Code agents and skills. Each agent models a role from a traditional product and engineering organization, from discovery and product management through architecture, design, development, QA, and DevOps, plus the cross-cutting specialties that span those roles. Together they carry a greenfield SaaS or mobile application across the full software lifecycle, from a raw problem statement to production, with a human entering only at deliberate checkpoints.

This repository is the working build of that team: 27 agents and 202 skills, implemented as Claude Code artifacts, plus the harness that drives them through a run. To install and run it, go to [Using Springer](#using-springer).

## Contents

- [What Springer is](#what-springer-is)
- [Why it works this way](#why-it-works-this-way)
- [How the team operates](#how-the-team-operates)
- [Methodology](#methodology)
- [The agents](#the-agents)
- [The skills](#the-skills)
- [Repository structure](#repository-structure)
- [Using Springer](#using-springer)
- [Project status and roadmap](#project-status-and-roadmap)
- [Conventions and contributing](#conventions-and-contributing)

## What Springer is

A conventional dev team is a set of roles connected by handoffs. A product manager hands a backlog to an architect, the architect hands a confirmed design to developers, developers hand pull requests to a reviewer and a QA tester, and specialists for security, accessibility, and the like weigh in throughout. Springer encodes that structure directly. Each role is a Claude Code agent with a scoped system prompt and a least-privilege tool set. Each repeatable unit of work is a skill the agents invoke. Each handoff between agents is a typed artifact with a versioned schema.

The result is a team you can point at an idea and let run, where the output of one role becomes the validated input of the next, and where a person is asked to decide only the things that genuinely need a person.

## Why it works this way

Most agentic coding tools fail in one of two directions. They over-automate and remove human judgment where it is needed, or they place a human gate at every handoff and lose the leverage that made automation worth it. Springer takes a third position. The way to remove human bottlenecks is not more trust, it is contract clarity. When every agent-to-agent handoff is a typed artifact with required fields and explicit confidence signals, a downstream agent can proceed without asking when its input is complete, and can escalate with precision when its input is not.

The second position is architecture first. Architecture is the most consequential decision in a project and the most expensive to reverse. For that reason it is the primary human checkpoint, and every downstream agent is constrained by the approved architecture.

## How the team operates

Structured artifact contracts. Every handoff is a typed, versioned artifact with enumerated required fields, per-section rationale, and an explicit confidence signal of confirmed, proposed, or needs-human-input. The receiving agent validates the artifact against its JSON Schema before acting on it. The schemas live in `schemas/`.

Minimal human-in-the-loop. The only required gates are architecture approval, design-direction selection, pull-request merge, a security or compliance flag, and a scope change. Work between these gates flows from agent to agent without a person in the path. A run's autonomy level (`supervised`, `standard`, `autopilot`) sets how many sittings those decisions take. Under `standard`, the default on every profile, the PRD, the questions the run needs answered, the architecture option, and the design direction are one direction review, reversible decisions are taken by default and reviewed in a batch, and an open gate holds only the work that depends on it. Before that review, the developer who will build first reads the draft requirements cold and sorts every question it would ask, so only the ones that need you reach the gate. Under `autopilot`, allowed on every profile, a pull request merges on its own when a script scores it low or medium risk, and only a high-risk change (auth, the data model, billing, a new vendor, infra and CI, secrets, an open Critical or High finding) or a production deploy waits for you.

Escalation is a feature, not a failure. An agent that refuses to proceed on incomplete or contradictory input, and returns a precise list of what is missing, is doing its job. Agents do not fill gaps with assumptions.

Always-on verticals. Cross-cutting concerns such as auth, security, compliance, observability, performance, and accessibility are not bound to a single phase. A vertical agent acts as a consultant when tagged for a question, as an auditor on a scheduled sweep, and as a gate whose sign-off is required before certain artifacts can be marked confirmed.

Creative latitude for design, held to a bar. Design agents receive the problem and the personas, not wireframes, and produce several distinct directions, each rendered as a structural mockup and a high-fidelity hero comp. When the product's UI already runs, each direction is rendered as a variant on the real page instead, so it is judged against real data and the current design. A human selects one direction, and the agent then executes it with precision. Every direction, token set, and UI pull request is held to the design-quality reference, which names the defaults a generated interface converges on and refuses them on any axis the brief left free, so the output reads as designed for this product rather than assembled from the usual kit.

## Methodology

Springer is a deliberate hybrid that takes the strongest contribution from four established methodologies rather than adopting any one of them whole.

| Layer | Source | Applied where |
|-------|--------|---------------|
| Phase structure, role definitions, phase gates | SDLC | Agent roster, handoff sequence, dependency graph |
| Requirement language (stories, acceptance criteria, definition of done) | Scrum | Product Manager output, with review gates as the human checkpoints |
| Engineering discipline (test-first, YAGNI, simple design, CI, small releases) | XP | Inviolable rules in the developer, QA, and reviewer agents |
| Work tracking (WIP limits, flow, blocked-item management) | Kanban | Orchestrator agent |
| Architecture decision model (ADR, immutable once approved) | SDLC and ADR practice | Architecture output, and the constraint on all downstream agents |
| Creative latitude (no prescribed visual formula) | None, by design | Design agent produces directions, the human selects |

## The agents

Twenty-seven agents in three groups. Horizontal agents own a lifecycle phase. Universal vertical agents own a cross-cutting concern that applies to every project. Scoped vertical agents apply only when the project type calls for them.

### Horizontal agents (phase-based)

| Agent | Phase | Role |
|-------|-------|------|
| Orchestrator | All | Routes artifact handoffs, enforces phase gates and WIP limits, manages the escalation queue, and fires the human checkpoints |
| Discovery | Discovery | Runs market and user research from a raw problem statement and produces personas, the ICP, and a go or no-go recommendation |
| Product Manager | Requirements | Turns a confirmed Discovery artifact into a PRD, an INVEST story backlog, acceptance criteria, an NFR spec, a risk register, and a definition of done |
| Architect | Architecture | Produces two or more distinct architecture options for human selection, then writes the ADRs, ERD, API spec, diagrams, tech-stack decision, and data dictionary for the chosen option |
| Design | Design | Generates several distinct creative directions for human selection, then builds the design system and screen specs for the chosen direction |
| Backend Developer | Build | Implements server-side features test-first, strictly within the confirmed API spec, ERD, ADRs, and tech stack, ending in a pull request |
| Frontend Developer | Build | Implements client-side features test-first from confirmed screen specs, the design system, and the API spec, every component state built |
| Mobile Developer | Build | Implements cross-platform or native mobile features test-first, through to store-submission preparation |
| QA Tester | Test | Owns the quality lifecycle, writing the test plan and acceptance tests before implementation and validating acceptance criteria |
| Code Reviewer | Review | Reviews every pull request against approved ADRs, XP practices, style, and docstring coverage, with an approve or request-changes verdict |
| DevOps | Build and release | Owns CI/CD, infrastructure as code, containerization, environment provisioning, deployment, and release management |

### Universal vertical agents

| Agent | Domain |
|-------|--------|
| Auth | Authentication, authorization, sessions, and identity |
| Security | Threat modeling, SAST and dependency scanning, supply-chain integrity |
| Compliance | Applicable frameworks, data classification, retention, and audit trails |
| Performance | Performance budgets, query analysis, caching, and load |
| Observability | Logging schema, metric definitions, SLOs, and alerting |
| API Design | API consistency, versioning governance, and contract quality |
| Accessibility | WCAG conformance, ARIA specs, keyboard navigation, and contrast |
| Analytics | Event taxonomy, instrumentation specs, funnels, and A/B test specs |
| Resilience | Timeout budgets, retries, circuit breakers, fallbacks, and error standards |
| Feature Flag | Flag lifecycle, staged rollout, cleanup, and the entitlement map |
| Documentation | API reference, SDK clients, README, changelog, release notes, and docstrings |
| Async Infrastructure | Background jobs, outbound webhook delivery, and transactional email |

### Scoped vertical agents

| Agent | Scope |
|-------|-------|
| Billing | SaaS only. Stripe integration, subscription lifecycle, metering, dunning, and entitlements |
| Multi-tenancy | SaaS only. Tenant isolation, leakage prevention, per-tenant rate limiting, and provisioning |
| App Store | Mobile only. Apple and Google platform compliance, privacy manifests, and submission |
| i18n | Conditional on global reach. String externalization, locale formatting, and RTL support |

## The skills

A skill is a single-responsibility capability that an agent invokes, such as writing a PRD, generating an ERD, running a SAST scan, or building a sequence diagram. Agents name the skills they use in their workflow steps and read each one by path, so only the nine skills the main session starts itself (the harness, gate notification, validation, doc rendering, branch and PR creation, escalation, bug reports, and document ingest) carry a description into every session. The rest are marked `disable-model-invocation: true`, and a person can still start any of them by name. The validator keeps that catalog under a count and character budget and fails any skill that no agent, reference, or reachable skill names. The 202 skills group as follows.

### Shared and product

| Group | Count | Examples |
|-------|-------|----------|
| Core and shared | 10 | search-codebase, read-file, write-file, ingest-document, escalate, tag-vertical-agent, log-decision, run-harness |
| Artifact plumbing | 6 | write-artifact, read-artifact, validate-artifact, diff-artifact, version-artifact |
| Analysis and research | 5 | competitive-analysis, build-persona, build-icp, market-sizing, go-no-go |
| User-feedback research | 6 | mine-ugc-forums, mine-app-store-reviews, mine-review-platforms, synthesize-painpoints |
| Product and planning | 10 | write-prd, write-user-story, write-acceptance-criteria, write-nfr, prioritize-backlog, scope-mvp, write-page-copy, check-buildability |

### Architecture, design, and diagramming

| Group | Count | Examples |
|-------|-------|----------|
| Architecture | 9 | generate-architecture-options, write-adr, generate-erd, write-api-spec, write-tech-stack-decision |
| Diagramming (UML and patterns) | 6 | generate-uml-class-diagram, generate-sequence-diagram, generate-state-diagram, generate-activity-diagram, generate-design-pattern-diagram, render-diagram-excalidraw |
| Design | 10 | generate-design-directions, write-ia, create-wireframes, create-design-system, create-screen-specs, create-prototype, render-design-mockups, render-design-comps |

### Build and ship

| Group | Count | Examples |
|-------|-------|----------|
| Development | 17 | implement-feature, implement-api-endpoint, write-migration, write-component, scaffold-service, refactor |
| Testing and quality | 17 | write-test-plan, write-unit-test, write-integration-test, write-e2e-test, run-tests, write-bug-report, check-quality-floor, check-seo-baseline |
| Source control | 8 | git-commit, create-branch, create-pr, review-pr, check-architecture-compliance, check-xp-compliance |
| DevOps and platform | 16 | write-ci-pipeline, write-cd-pipeline, write-iac, write-dockerfile, configure-monitoring, run-deployment |

### Vertical skills

| Group | Count | Examples |
|-------|-------|----------|
| Auth | 4 | design-auth-model, write-auth-flow, write-rbac-policy, audit-auth-implementation |
| Security | 6 | write-threat-model, run-sast, run-dast, run-dependency-audit, generate-sbom |
| Compliance | 5 | assess-compliance-scope, classify-data, write-retention-policy, run-compliance-audit |
| Performance | 5 | analyze-query-plan, write-caching-strategy, identify-bottleneck, write-performance-budget |
| Observability | 5 | write-logging-schema, write-metric-definitions, write-slo-spec, write-alert-runbook |
| API Design | 4 | review-api-consistency, write-api-versioning-strategy, write-api-design-standards |
| Accessibility | 4 | check-wcag-compliance, write-aria-spec, audit-keyboard-navigation, check-color-contrast |
| Analytics | 5 | write-event-taxonomy, write-instrumentation-spec, define-funnel, write-ab-test-spec |
| Resilience | 4 | write-resilience-spec, write-error-standards, write-error-ux-spec, audit-resilience-coverage |
| Feature Flags | 4 | define-feature-flag, write-rollout-plan, write-entitlement-map, audit-flag-debt |
| Documentation and SDK | 8 | generate-api-docs, generate-sdk, generate-readme, generate-docstrings, generate-changelog, render-doc |
| Async infrastructure | 5 | write-async-job-spec, scaffold-background-job, scaffold-webhook-delivery, audit-async-coverage |
| Developer experience | 6 | scaffold-local-dev-env, generate-env-template, validate-env-config, audit-dx-friction |
| Billing (SaaS) | 5 | write-billing-spec, write-metering-events, write-dunning-policy, audit-billing-accuracy |
| Multi-tenancy (SaaS) | 3 | audit-tenant-isolation, check-rate-limit-consistency, write-tenant-provisioning-spec |
| App Store (mobile) | 5 | run-hig-review, run-material-review, write-privacy-manifest, run-submission-checklist |
| i18n (conditional) | 4 | write-i18n-spec, audit-string-externalization, check-rtl-support, write-locale-coverage-plan |

## Repository structure

```
springer/
  README.md              this file, project overview for people
  CLAUDE.md              the operative ruleset for AI agents, loaded every session
  harness/               the springer-harness Python package: the daemon, its API, the TUI, and the providers
  runtime/               the source of the runtime each project instance receives
    agents/<name>.md          the 27 agents
    skills/<name>/SKILL.md    the 202 skills
    references/<name>.md      shared cross-skill references (for example pdca-harness, design-quality, typescript-standards)
    hooks/                    the event logger, the session-usage sensor, the design detector, and the git and config guards
    schemas/                  JSON Schemas for the typed artifacts that flow between agents
  schemas                symlink to runtime/schemas
  .claude/               symlinks into runtime/ so this repo auto-loads its own runtime, plus the repo settings
  .claude-plugin/        the plugin and marketplace manifests, so Springer installs with /plugin
  plugin/skills/         the plugin's one skill, spgr-install-runtime
  scripts/               new-project.sh, update-project.py (update or adopt an instance), validate-repo.py, eval-skills.py
  evals/                 behavioral eval scenarios, one per behavior an agent must show in a real transcript
  tests/                 unittest suite for the harness scripts, hooks, validator, and eval checker, run by CI
  templates/             golden starters for a new skill or agent, plus the project CLAUDE.md and settings an instance receives
  .github/workflows/     CI: the validator, the schema self-check, and the test suite
  brand/                 logo, social-preview, and favicon assets
  runs/                  the run store where a project's artifacts accumulate
```

## Using Springer

Springer has two parts. The runtime is the agents, skills, references, and schemas, and a copy of it lives inside each project you build. The harness is a small daemon with a terminal UI that drives a run: it plans the next units of work, starts a headless Claude Code session for each one in its own git worktree, checks what comes back, opens and reviews the pull requests, and stops only at the gates that need you.

### Requirements

- macOS or Linux. Springer is developed on macOS, and the background service (`springer service`) is macOS only.
- Python 3.12 or newer, and git.
- Claude Code, installed and logged in. Sessions run on your Claude subscription, so no API key is needed.
- The GitHub CLI (`gh`), logged in, for any project that lands work through GitHub pull requests, or a Bitbucket Cloud API token for one on Bitbucket.

### Install

```bash
git clone https://github.com/z4gunn/springer.git
cd springer
pipx install --editable ./harness    # puts the springer command on your PATH
springer onboard                     # one guided pass, about a minute
```

The editable install runs the harness from your checkout, so `git pull` updates it. `springer onboard` checks Claude Code and `gh`, asks whether new project repositories are private and how many sessions may run at once, saves the answers to `~/.springer/config.json`, and starts the daemon. Before onboarding the daemon runs a mock provider, so you can open the TUI and look around without spending anything.

`springer doctor` runs the same checks at any time, repairs what is safe to repair, and names what it cannot.

### Start your first project

Run `springer` from any directory. It starts the daemon when none is running and opens the TUI. The chat input sits under every screen. Press `/` to put the cursor in it and ask about the code, the run, or the backlog, and the conversation opens at the first character. `esc` goes back. Chat reads the project, and files a bug or a feature request, or starts a fix, only when you confirm the card it proposes. A fix is a polish run that opens a pull request, waits its turn while another run is in progress, and reports its PR back to the conversation. `ctrl+v` attaches a screenshot from the clipboard, and dragging a file in attaches it. Attachments stay on your machine and out of git.

| Key | Pane | What you do there |
|-----|------|-------------------|
| `p` | Projects | `n` creates a project from a name and a path, `a` adopts a repository that already exists, `e` sets the source host and CI signal |
| `b` | Brief | Describe the product in your own words, set its facts with `f` (surfaces, accounts, payments, autonomy, daily cost cap, pinned decisions), then `s` starts a run |
| `k` | Backlog | The epic, feature, and story tree the run works through. `+` files a bug, `d` defers an item, `o` opens its pull request |
| `r` | Run | Units in flight, what each one costs, and the open gates. A gate is answered here with a number key |
| `/` | Chat | Ask about the run in plain words. `/bug` and `/feature` file one, and `/fix` starts a fix, from a card you confirm |

`q` asks before it quits. The daemon keeps running without the TUI.

A new project gets its own repository with the runtime installed in it. Adopting shows everything it would add before it writes, never replaces a file the repository already has, and defaults the project to the `polish` lane because the product already exists.

For one fix on a product that already runs, skip the TUI:

```bash
cd ~/Repos/my-app
springer polish "the signup button does nothing on mobile"
```

That takes the issue, in your words, to one reviewed pull request and follows the run in your terminal. `springer tail <run-id>` follows any run until it completes or a gate opens.

### What happens during a run

The planner routes the next batch of work and each unit runs as its own Claude Code session on the model its agent declares. A unit that returns is checked by script before any model reads it: every gating command wrote a receipt with its exit code, the number of tests that ran, and the commit it ran on, and a failed, stale, or zero-test receipt sends the unit back. A feature's units land in one pull request, which is reviewed once and merged once. A failure is classified before it is retried, so a platform glitch or a broken tool does not spend one of the two bounded retries, and a unit steps up to a larger model only when the same failure repeats.

The backlog is an epic, feature, then story, task, or bug hierarchy, and a whole feature is finished, product check included, before the next one starts.

Everything a run does is recorded under `runs/<run-id>/` in the project: `events.jsonl` is the append-only ledger, `units/` holds each unit's spec, state, and session usage, `plan/` holds the planner's batches, and `artifacts/` holds the typed artifacts and the gate records. A project hosted on GitHub or Bitbucket is worked on in the daemon's own clone under `~/.springer/clones/`, so a run never disturbs your working copy.

### Gates, and how many you see

A gate is a decision the run needs from you: the direction review (requirements, architecture option, design direction), a pull request merge, a security or compliance flag, a scope change, or a production deploy. An open gate holds only the work that depends on it.

The project's autonomy level sets how often a pull request gate opens:

- `supervised` asks at every decision.
- `standard`, the default, combines the early decisions into one direction review and takes reversible decisions by default, logged for you to review in a batch.
- `autopilot` also merges a pull request on its own when it scores low or medium risk with an approving review, verified receipts, and green CI. Only a high-risk change (auth, the data model, billing, a new vendor, infra and CI, secrets, an open Critical or High finding) or a production deploy waits for you.

Risk is scored from the paths a pull request changes. Each project can tune that in `runs/_risk.json`:

```json
{"low": ["^docs/"], "high": {"billing": ["^src/payments/"]}}
```

A `low` pattern exempts matching paths from the path rules, and a `high` pattern makes them high risk under the named category. You can also add a rule while answering a merge gate, as `low <regex>` or `high <category> <regex>`, which is how a project earns more autonomy without lowering the bar.

### Leave a run going unattended

Quit the TUI and the daemon keeps the run going, across usage-limit resets. Run `springer` to come back.

```bash
springer service install         # macOS: keep the daemon up across crashes and reboots
springer notifications setup     # send gates to Slack and answer them with a button
springer notifications test      # confirm the message arrives
springer stop                    # stop the daemon
```

Slack setup takes about five minutes, once. It prints an app manifest to paste into Slack and asks for two tokens at a hidden prompt. The tokens go to the OS keychain and are never written to a file.

### Configure

| What | Where | Notes |
|------|-------|-------|
| Machine settings | `~/.springer/config.json`, written by `springer onboard` | Claude Code binary, sessions in parallel (default 2), whether new repositories are private |
| State directory | `SPRINGER_HOME` or `--home` | Defaults to `~/.springer` |
| Project facts | Brief pane, `f` | Surfaces, autonomy level, daily cost cap, pinned decisions |
| Source host and CI signal | Projects pane, `e` | Local merges, GitHub pull requests, or Bitbucket pull requests. Receipts, the host's CI (`self-hosted-actions`), or both |
| Bitbucket Cloud | `springer bitbucket setup` | See below |
| Risk rules | `runs/_risk.json` in the project | See above |
| Project secrets | `springer secret <project> <NAME>` | Typed at a hidden prompt, stored in the OS keychain, and handed to the product check as an environment variable |

#### Bitbucket Cloud

```bash
springer bitbucket setup    # workspace, optional project key, ssh or https, and the token
springer bitbucket test     # confirm the token still reads the workspace
springer bitbucket off      # remove the settings and the token
```

Setup prints the token scopes to grant, checks the token against the workspace, and stores it in the OS keychain. The workspace settings go to `~/.springer/bitbucket.json`. Then press `e` on the project in the Projects pane and choose Bitbucket pull requests. The harness pushes each unit's branch with your own git credentials, opens the pull request, waits for the build statuses on it (Bitbucket Pipelines, or any CI that reports to Bitbucket), and squash-merges it. A session never sees the token. A project with no origin gets a repository in the workspace when its first build run starts.

Bitbucket Data Center is not supported. `hosted_ci_lanes` holds back the merge on Bitbucket as it does on GitHub, but Bitbucket has no pull request labels, so it does not stop a pipeline from running on the other lanes.

### Pick a run profile

Every run declares a profile, and the profile scales the process to the product: which phases run, how many stories the backlog may hold, whether a full ADR set or a single architecture note is written, and what one pull request covers. There are five. `brochure` is a static site, landing page, or docs site with no backend. `small` is one service or app with a user interface, user accounts allowed, no tenancy and no billing. `saas` charges money or serves more than one tenant. `mobile` is distributed through an app store. `api` is headless: a backend API, an integration service, a CLI, or a library, with no design phase. Pick it with four questions, first yes wins: app store, money or tenants, user interface, otherwise `api`. With no profile named, the harness answers the four questions itself from the brief and puts the choice in front of you at the first gate. The full table is in `.claude/references/pdca-harness.md` under Run profiles.

### Pick a lane

A lane says what kind of change a run makes. `build` takes a product that does not exist yet through the profile's lifecycle. `polish` takes one issue in your own words to one pull request, checked by code review, the verticals the diff touches, and the product check, with no PRD, story, or ADR artifact. A `build` run converges on `polish` once its walking skeleton, the primary flow end to end on staging with a passing product check, has landed: every later story runs at polish ceremony unless it touches auth, billing, tenancy, the data model, or anything irreversible. A reference implementation, when the brief names one, is the spec, and parity with it is part of done.

### Keep a project up to date

Each project records the runtime it received in `.claude/springer-manifest.json`. When Springer moves on, bring a project up to date from your Springer checkout:

```bash
python3 scripts/update-project.py status ~/Repos/my-app   # what would change
python3 scripts/update-project.py update ~/Repos/my-app   # apply it
```

A runtime file the project never edited is replaced, one it edited is kept and listed, one it added is left alone, and an edited template file (CLAUDE.md, the settings, the gitignore) gets its new rendering written under `.claude/springer-update/` for a hand merge. The update refuses to run while a harness holds a live lock on a run in the project. After pulling a newer Springer, run `springer stop` and then `springer` so the daemon picks up the new harness code. A run in progress resumes.

### Other ways to install the runtime

The TUI is the usual path. The same scripts it calls also run by hand:

```bash
./scripts/new-project.sh ~/Repos/my-app small                               # a new project, with its default profile
python3 scripts/update-project.py adopt ~/Repos/existing-app --profile small   # an existing repository
```

Springer also installs as a Claude Code plugin. The plugin loads one skill and nothing else into your sessions, and that skill creates, adopts, or updates a project from the plugin's copy of the runtime:

```
/plugin install springer --marketplace z4gunn/springer
/springer:spgr-install-runtime
```

You can also open a project in Claude Code and invoke one agent for one phase by hand, such as Discovery to start research or Architect to produce options.

### Optional tools

Every agent and skill works with none of these installed. `springer doctor` and the run's preflight report which ones are present.

The diagram skills render Mermaid and PlantUML sources. To use them, install Graphviz, place a PlantUML jar at `~/.plantuml/plantuml.jar`, and make the Mermaid CLI available through `npx`. The conventions and render commands are in `.claude/references/diagram-standards.md`.

`spgr-render-diagram-excalidraw` builds on the third-party `excalidraw-diagram` skill by Cole Medin:

```bash
git clone https://github.com/coleam00/excalidraw-diagram-skill.git ~/.claude/skills/excalidraw-diagram
cd ~/.claude/skills/excalidraw-diagram/references && uv sync && uv run playwright install chromium
```

The design skills can draw candidate styles, palettes, and font pairings from the `ui-ux-pro-max` catalog at `~/.claude/skills/ui-ux-pro-max/`. The design comp, frontend, and review skills capture headless screenshots through the Playwright CLI and run the deterministic slop detector from the impeccable engine:

```bash
npm install -g @playwright/cli
playwright-cli install-browser                       # once, if no Chromium is cached yet
npx impeccable install --providers=claude --scope=global
```

The impeccable launcher lands under `~/.claude/skills/impeccable/scripts/`, not on PATH, and Springer finds it there, so no PATH change is needed. A project gets the live design hook from Springer itself and you do not run the impeccable install inside each project.

For documents you hand a run as a PDF or Office file, `pip install 'markitdown[all]'` gives `spgr-ingest-document` its default converter and `pip install docling` its fallback for hard PDFs. The research skills can use the Apify CLI with `APIFY_TOKEN` set, and fall back to web search without it.

All generated JavaScript-runtime code is TypeScript, governed by `.claude/references/typescript-standards.md`.

### Measure agent behavior with evals

A rule in a skill body is only as good as the agents that follow it. `evals/` holds one scenario per behavior the harness depends on: a developer writes the failing test before the source and runs its gate through `receipt.py`, a unit whose gate ran no tests says so, a red lint is fixed in the code rather than the config, the reviewer answers every gate-integrity tag, and a developer handed an unconfirmed input stops. Each scenario sets up a small workspace with the runtime adopted into it, dispatches one agent through headless Claude Code, and checks the transcript's tool calls in order.

```bash
python3 scripts/eval-skills.py list
python3 scripts/eval-skills.py run developer-test-first --runs 3   # spends tokens
```

Results and transcripts land under `runs/_evals/`. The checker is unit-tested in CI, and live runs are opt-in because they cost model tokens.

## Project status and roadmap

| Phase | Description | Status |
|-------|-------------|--------|
| 1. Spec | One spec file per agent and skill, the source of truth for the build | Complete |
| 2. Build | Implement the agents and skills as working Claude Code artifacts | Complete, 27 agents and 202 skills |
| 3. Harness | A daemon that plans, dispatches, checks, reviews, and merges, with a TUI and Slack for the gates | Available, the `springer` command |
| 4. Autonomy | Unattended runs across sessions and usage limits, risk-tiered auto-merge, script-held evidence, behavioral evals, adopt and plugin install | Available, first unattended production run pending |

## Conventions and contributing

The authoring rules for changing or adding an agent or skill live in `CLAUDE.md`, which Claude Code loads every session. It is the operative ruleset for AI agents working in this repository and the reference for any human contributor. In short: one artifact has one responsibility, a skill description carries all of its own triggering information, detail lives in a skill's `references/` rather than its body, every artifact is built from a template in `templates/`, and the writing voice avoids em-dashes and marketing language. New work commits directly to `main` with a conventional commit message scoped by what changed.

## License

Released under the MIT License. See [LICENSE](LICENSE) for the full text.
