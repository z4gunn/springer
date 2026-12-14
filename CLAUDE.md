# Springer - Agent Rules

This file is the operative ruleset for AI agents working in this repository. It loads every session and OVERRIDES default behavior. The project overview, motivation, methodology, and the agent and skill catalog written for people are in README.md.

## Overview

Springer is an AI software development team built as a library of Claude Code skills and agents. Each agent models a traditional dev-team role (product manager, architect, developer, QA, DevOps) or a vertical specialty that spans those roles. The team executes the full lifecycle on a greenfield SaaS or mobile application, from idea to production, and the human enters only at deliberate checkpoints.

This repository holds the build: 27 agents and 202 skills, almost all mapped from Phase 1 specs that live in a private vault (see Spec Source below). When adding or changing an artifact that has a spec, map from the spec rather than inventing. spgr-render-doc, spgr-render-design-mockups, spgr-render-design-comps, spgr-run-harness, spgr-check-quality-floor, spgr-check-seo-baseline, spgr-write-page-copy, spgr-ingest-document, and spgr-check-buildability are net-new capabilities with no Phase 1 spec, authored directly to these build standards.

## Core Design Principles

These constraints shape every agent and are non-negotiable.

1. Architecture first. No development begins until the human approves the architecture. The Architecture agent proposes at least two distinct options with full tradeoffs and does not select. Once approved, the gate-list decisions (data model and tenancy boundary, auth model, billing, vendor or sub-processor, anything irreversible) are immutable, and a developer agent that cannot satisfy a requirement within them escalates rather than deviating. Every other architecture clause is amended by the implementing agent as a decision-log line with the PR number, never a versioned ADR or a gate.
2. Minimal human-in-the-loop. The only required gates are architecture approval, design-direction selection, PR merge, a vertical security or compliance flag, and a scope change. Work between these gates flows agent to agent. Every run declares an autonomy level (`supervised`, `standard`, `autopilot`) that fixes how many sittings these decisions take: under `standard` the PRD, the intake questions, the architecture option, and the design direction are one direction review, and a reversible decision inside the profile is taken by default, logged, and reviewed in a batch at the next gate rather than escalated. An open gate holds only the work that depends on it. Every question or next step for the human is asked through the interactive question tool (`AskUserQuestion`) with the recommended option first, never left as prose at the end of a turn, so a turn never ends idle with an open question in the chat body. The PR-merge gate fires per batch or per page, not per story, and under `autopilot` on any profile a PR that `pr-risk.py` scores low or medium merges on reviewer approval, verified receipts, and green CI, while a high-risk PR (auth, the data model, billing, a vendor, infra and CI, an open Critical or High finding) gates only the work that depends on it. The harness daemon keeps a run going across usage-limit resets and without the TUI open. The levels and the decision classes live in `.claude/references/pdca-harness.md`.
3. Structured artifact contracts. Every handoff is a typed artifact with enumerated required fields, per-section rationale, explicit confidence signals (confirmed, proposed, needs-human-input), and a versioned schema. The receiving agent validates the artifact before acting on it.
4. Escalation is not failure. An agent that refuses to proceed on incomplete or contradictory input, and returns a precise list of what is missing, is doing its job. Agents do not fill gaps with assumptions. A default taken on a reversible decision is not a gap filled silently: it is named in the defaults ledger and reviewed at the next gate.
5. Vertical agents are consulted by diff and budgeted. Cross-cutting concerns (auth, security, compliance, observability, performance, accessibility) are not bound to a single phase. A vertical is dispatched when a diff touches its paths, at most two per pull request, its sign-off gates the architecture artifacts it owns, and on a pull request it blocks only on a Critical finding in its own domain.
6. Design agents receive maximum creative latitude. They receive the problem and the personas, not wireframes, and produce multiple distinct directions. The human selects one direction, and the agent executes it with precision.
7. Process scales to the product. Every run declares a profile (`brochure`, `small`, `saas`, `mobile`, `api`) that fixes the phase set, the story and criteria caps, the architecture depth, and the PR unit, and a lane (`build` or `polish`) that fixes the ceremony a change takes. The table and the policies that follow from it (mechanical Check, fold-in and docs rendering policy, the review bound, the main-session budget) live in `.claude/references/pdca-harness.md`. A brochure run that executes the SaaS lifecycle is a defect in the harness, not diligence.
8. The product is the proof. A user-visible story is done when the product check, the real product on real inputs, shows what the human asked for. The harness is measured by product checks passed per hundred dispatches, and a rule is added to the reference only by displacing one, because every run so far answered its pain with process. A reference implementation, when one exists, is the spec and parity with it is the definition of done.

## Repository Layout

```
springer/
  README.md              project overview for people (overview, motivation, methodology, agent and skill catalog)
  CLAUDE.md              this file, the operative ruleset for AI, loaded every session
  harness/               the springer-harness Python package: daemon, API, TUI, providers
  runtime/               the source of the runtime an instance receives
    skills/<name>/SKILL.md   built skills
    agents/<name>.md         built agents
    references/<name>.md     shared cross-skill references (e.g. diagram-standards), cited by repo-relative path
    hooks/                   harness hooks (e.g. the agent event logger that feeds the run dashboard)
    schemas/                 artifact JSON Schemas, built first (see Build Order)
  schemas                symlink to runtime/schemas
  .claude/
    skills, agents, references, hooks   symlinks into runtime/, so this repo loads its own runtime
    workflows/               one-time build scripts that read the Phase 1 specs (see Spec Source below)
    settings.json            repo-level Claude Code settings, registers the hooks
  .claude-plugin/        the plugin and marketplace manifests, so Springer installs with /plugin
  plugin/skills/         the plugin's only skill, spgr-install-runtime, which creates, adopts, or updates an instance from the plugin's copy
  templates/             golden starters, build from these and not from a blank file
    SKILL.template.md
    agent.template.md
    project-CLAUDE.md    the tailored CLAUDE.md a project instance receives
    project-settings.json the instance settings: harness permission allowlist plus the event hooks
  scripts/               repo tooling (new-project.sh instantiates a project instance, update-project.py brings one up to a newer runtime or adopts an existing repository, validate-repo.py enforces the hard rules below, eval-skills.py runs the behavioral evals)
  evals/                 behavioral eval scenarios, one JSON per behavior an agent must show in a real transcript
  tests/                 unittest suite for the harness scripts, the hooks, the validator, and the eval checker, run by CI
  .github/workflows/     CI: the repo validator, the schema self-check, and the test suite on every push and PR
  runs/                  the run store where a project's artifacts accumulate (gitignored)
  brand/                 brand assets (avatars, favicon, social preview)
```

Edit the runtime under `runtime/`. A path written inside a runtime file, such as `.claude/skills/<name>/SKILL.md` or `schemas/validate.py`, is the path it takes in an instance and stays that way. The symlinks make those paths resolve in this repository too, and `scripts/new-project.sh` and `scripts/update-project.py` copy from `runtime/` to the instance paths, so an instance never sees `runtime/`, `harness/`, or a symlink.

A repo-level README.md is intentional. The no-README rule in Universal Rules below applies inside a skill or agent directory, not at the repository root.

When Springer runs as a project instance, a copy instantiated for one application through `scripts/new-project.sh`, the repository root is that application. The file-writing tooling writes application source into the project tree and refuses to write outside the repository root, while typed artifacts accumulate in `runs/<run-id>/`. The instance receives the runtime (`.claude/skills`, `.claude/agents`, `.claude/references`, `.claude/hooks`, `schemas`) and a tailored `CLAUDE.md` from `templates/project-CLAUDE.md`, not this build ruleset. The instance records that runtime in `.claude/springer-manifest.json`, and `scripts/update-project.py` brings it up to a newer Springer, replacing what the instance never edited and keeping what it did.

Spec source (read-only, private): Phase 1 specs live in a private vault as `skills/spgr-skill-*.md` and `agents/spgr-agent-*.md`, each with a "Phase 2 Build Notes" section that is the build brief for that artifact. The specs are build provenance, are not required to run Springer, and are never edited from this repository. Build scripts read them through the `SPGR_SPEC_DIR` and `SPGR_BUILD_STANDARDS` environment variables, which have no default pointing at any private location.

External skill dependencies (optional, not vendored): `spgr-render-diagram-excalidraw` builds on the third-party `excalidraw-diagram` skill by Cole Medin (https://github.com/coleam00/excalidraw-diagram-skill), expected at `~/.claude/skills/excalidraw-diagram/`, and does not run without it. `spgr-generate-design-directions` and `spgr-create-design-system` can draw candidate styles, palettes, and font pairings from `ui-ux-pro-max-skill` (https://github.com/nextlevelbuilder/ui-ux-pro-max-skill), expected at `~/.claude/skills/ui-ux-pro-max/` (verify the installed directory name), translating every selected value into named design tokens so no raw hex or font name reaches an artifact, and both run fully without it. Two more are optional tools rather than skills: the Playwright CLI (`npm install -g @playwright/cli`, on PATH) gives `spgr-render-design-comps`, the frontend developer, and the code reviewer headless screenshots, and the impeccable engine (`npx impeccable install --providers=claude --scope=global`, whose launcher sits at `~/.claude/skills/impeccable/scripts/impeccable` and not on PATH) gives them the deterministic slop detector. The capture script, `preflight.py`, and the instance hook `.claude/hooks/design-detect.py` share one lookup order for the launcher: `IMPECCABLE_BIN`, PATH, the project-local skill install, the global skill install, `~/.impeccable/bin`. Springer registers the design hook in `templates/project-settings.json`, so an instance never runs its own impeccable install. Two document converters are optional tools in the same class: markitdown (`pip install 'markitdown[all]'`) is the default engine spgr-ingest-document runs on a supplied PDF or Office file, and docling (`pip install docling`) is the escalation engine for a PDF whose tables, columns, or scanned pages markitdown mangles, and without either the skill writes nothing and escalates the document to the human. Two more are optional discovery sources: last30days (https://github.com/mvanhorn/last30days-skill), expected at `~/.claude/skills/last30days/scripts/last30days.py`, gives spgr-mine-ugc-forums a keyless Reddit path while Reddit's web frontend still serves it, and the Apify CLI with `APIFY_TOKEN` set gives spgr-mine-ugc-forums, spgr-mine-social-media, and spgr-mine-review-platforms a paid path to Reddit after March 2027, X, G2, Capterra, and Trustpilot, and without either the mining skills fall back to web search and record the degradation in the decision log. For a full post-launch SEO audit a human may run claude-seo (https://github.com/AgriciDaniel/claude-seo) against the deployed site, which Springer does not install, because spgr-check-seo-baseline covers the structural rules on every built page with no dependency. Every skill that cites these tools runs without them. Every other Springer skill and agent works with none of these installed.

## Build Standards

Build from the templates in `templates/`. A hard rule is a shape constraint that a validator can enforce. A guidance rule requires judgment.

### Authoring Voice

All authored prose (skill descriptions, agent system prompts, references, commit messages) follows the Springer technical writing voice. No em-dashes anywhere, use a regular hyphen, a comma, a period, or restructure the sentence. No semicolons, no body-text bold, no italics, no emojis, no marketing adjectives (e.g. robust, powerful, seamless), and no filler verbs (e.g. leverage, utilize, facilitate). A user-level hook blocks any em-dash written into a documentation file.

### Universal Rules

These rules apply to both skills and agents.

Hard:
1. One artifact has one responsibility. An artifact that does two jobs must be split.
2. The name is lowercase-kebab, globally unique, matches the file or directory, and keeps the spec's `spgr-` prefix (e.g. spec `write-prd` becomes skill `spgr-write-prd`).
3. No auxiliary files. A skill or agent must not contain a README, a CHANGELOG, or an install or process document. Ship only what the agent needs to do the job.
4. Detail lives in `references/` for skills, or in the prompt body for agents, and must not be duplicated across both. Agent workflow steps invoke skills by name and do not restate the procedure detail the skill body carries.

Guidance:
5. Assume the reader is a capable model. Add only the Springer-specific contract, schema, or procedure that the reader cannot infer. Cut anything that earns its tokens on general knowledge.
6. Map from the spec's "Phase 2 Build Notes" rather than restating the whole spec. The Overview maps to the description and the body introduction. The input and output contract maps to the body Inputs and Outputs. The methodology rules map to the body procedure. The escalation triggers map to the escalation instructions.

### Skill Rules

Hard:
- Frontmatter is `name` and `description`, then `disable-model-invocation: true` on every skill the main session does not invoke itself. Nothing else. Agents read their skills by path, so a hidden skill still runs, and its description stops loading into every session.
- The catalog, the skills without that flag, stays within the count and character budget in `scripts/validate-repo.py`. A new catalog skill fits under it or displaces one.
- Every skill is named by an agent, a shared reference, the project CLAUDE.md template, or a skill those name. A skill nothing names is unreachable and fails validation.
- The description carries all triggering information, both what the skill does and when to use it. There is no "when to use" section in the body, because the body is not loaded until the skill triggers.
- The description targets 300 characters with a hard cap of 350. A catalog description loads into every session, and every description is what a person reads in the skill menu, so it states what the skill produces and when to invoke it. The output contract, per-field detail, and verdict conditions live in the body.
- The body is written in the imperative (e.g. "Produce the artifact", not "This skill will produce the artifact") and must be under 500 lines. Content that approaches that limit moves to `references/`.
- References are one level deep from SKILL.md. A reference file longer than 100 lines opens with a table of contents.
- A `scripts/` file is added only when the same code would be rewritten on each run, or when determinism matters. Test every script by running it. An `assets/` file is added only for files used in the output (e.g. schema files, templates, boilerplate).

Guidance:
- A skill has no model of its own and runs at the tier of whatever invokes it. A skill whose procedure is mechanical (transcription, file moves, deterministic checks) says so in its body so a dispatcher knows it needs no reasoning budget. The assignment of units to model tiers lives in the dispatch-tier table in `.claude/references/pdca-harness.md`, not in skill frontmatter.

### Agent Rules

Hard:
- Required frontmatter is `name` and `description`. The `tools` field must be declared and scoped to least privilege. Omitting it inherits every tool.
- The description is framed for when to delegate, not for what the agent is. The word "proactively" is added only when the agent can opt to invoke itself.
- The body is the system prompt and replaces the default. It must contain the workflow steps, the constraints, the escalation triggers, and the output format.
- The body states, directly after the intro, that a skill name resolves to `.claude/skills/<name>/SKILL.md` and is read before the step it governs, because subagents carry no skill catalog.

Guidance:
- Tools follow the role. A review or audit agent is read-only (`Read, Grep, Glob`), with `Bash` added only to run a linter or scanner. A developer agent uses `Read, Edit, Write, Bash, Grep, Glob`.
- Every agent declares `model`. Omitting it inherits the session model, which is the most expensive tier and has driven session-limit exhaustion on ordinary PDCA loops. Use `haiku` for a low-cost read-only research agent, `sonnet` for an auditor vertical whose per-cycle work is checklist verification against a confirmed spec and for the spec-constrained implementation and coordination roles (the developer agents, QA, DevOps, the orchestrator), and `opus` for an architecture or judgment-heavy role. The Architect, the Code Reviewer (the last automated gate before merge), and the architecture-gate verticals (Auth, Security, Compliance) stay on `opus` because their findings block a checkpoint. The one exception is the harness's own review of a pull request: the first review of an L0 or L1 PR runs on `sonnet`, and a re-review, a PR at L2 or above, and a review whose session failed run on `opus`.
- A subagent cannot spawn a subagent. The Orchestrator is the main agent that delegates, and the sub-roles return summaries. Cross-agent handoffs are encoded as artifact contracts, not as nested agent calls.

### Per-Artifact Checklist

Run this checklist on every artifact before it is committed. The shape rules in it (frontmatter keys, the description cap, the catalog budget, skill reachability, the body cap, reference depth and contents, agent model and tools, the em-dash ban, no home-directory path in a tracked file) are enforced by `python3 scripts/validate-repo.py`, which CI runs with `runtime/schemas/validate.py --self-check` and `python3 -m unittest discover -s tests -t tests` on every push. A harness script or hook change ships with a test in `tests/`.
- [ ] Started from a template, not a blank file
- [ ] Name matches the file or directory, lowercase-kebab, `spgr-` prefix, globally unique
- [ ] Skill frontmatter is `name` and `description`, plus `disable-model-invocation: true` unless the main session invokes it. Agent declares `tools` at least privilege and `model`
- [ ] Description states what the artifact does and when to use it, within the length cap. Agent description is framed for delegation
- [ ] Body is imperative and single-responsibility. Skill body is under 500 lines
- [ ] Detail is in `references/`, with no duplication, references one level deep
- [ ] An agent names the skill in the workflow step it governs, so the skill is reachable
- [ ] No README, CHANGELOG, or process files
- [ ] The spec's contracts, methodology rules, and escalation triggers are all mapped
- [ ] No em-dashes, semicolons, body-text bold, italics, or banned filler words
- [ ] Scripts, if any, are tested by running them
- [ ] A change to a procedure an `evals/` scenario measures is run with `python3 scripts/eval-skills.py run <scenario> --runs 3` before it merges, and a new rule a model must follow comes with a scenario that shows it does

### Generated Code Standards

The rules above govern the artifacts in this repository. This subsection governs the code those artifacts generate for a downstream project.

Hard:
- Generated UI meets the design-quality bar in `.claude/references/design-quality.md`, the single source for the choice test, the calibration list of generated-design clusters, the craft floor, the motion standards, and the interface rules. A UI-touching PR that lands in a calibration cluster on an axis the brief left free, misses the craft floor, or trips the detector carries a P1 finding on the review's `design` axis and does not merge until it is fixed.
- Any JavaScript-runtime stack a project selects MUST be TypeScript. Plain JavaScript is not permitted for new source. All generated TypeScript follows `.claude/references/typescript-standards.md`, the single source of truth for the tooling baseline (gts), compiler strictness, lint rules, and format rules. An agent that cannot satisfy a requirement in TypeScript within the approved architecture escalates rather than falling back to plain JavaScript. Other languages (e.g. Python, Go, Swift, Kotlin) keep their stack-default tooling and are unaffected by this rule.

## Build Order

Each item is a prerequisite for the next.

1. Artifact schemas (`runtime/schemas/`), the typed output for every handoff. Everything else validates against them.
2. Orchestrator agent, which routes artifacts, tracks WIP, and manages the escalation queue.
3. PM and Architecture agents. Validate the full architecture checkpoint flow (PM to Architecture to human approval) before any developer agents.
4. Architecture-gate verticals: Auth, Security, and Compliance, wired as consultants and gates before the architecture checkpoint is operational.
5. QA agent, before any developer agents, because test-first is non-negotiable.
6. Developer agents, backend first, then frontend and mobile. Validate the QA to developer to reviewer to PR flow.
7. DevOps agent, once the developer flow works.
8. Design agent, which can run in parallel with the developer agents after architecture approval.
9. Second-wave universal verticals: Performance and Resilience first, then Analytics and Accessibility, then Feature Flag and API Design.
10. Project-specific verticals: Billing and Multi-tenancy for SaaS, App Store for mobile, and i18n when global reach is a stated goal.

## Git Conventions

- Commit directly to `main`. Push after a unit of work is complete. A branch and PR are opt-in. This governs maintaining the Springer repository itself. Applications Springer builds follow the trunk-based pull-request workflow in `.claude/references/git-workflow.md`, where `main` is protected and every change lands through a reviewed PR.
- Use conventional commit messages, scoped by what changed (e.g. `feat(agent): build spgr-agent-architect`, `chore(schemas): add prd schema`).
- Never commit secrets or `.env`.
- This repository is public. Never write a home-directory path, a personal email, or the name of a private project instance into a tracked file, a commit message, or a pull request. Write `~/` or a placeholder path, and say "the reference run" or "a live project instance". `validate-repo.py` fails a tracked file that carries a home-directory path.
- The full project roadmap and the methodology research that motivates it live in a private vault and are not required to work in this repository.
