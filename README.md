# harness-model (`aiflow`) — Fail-Closed Governance Engine for AI Code Collaboration

Prompts ask AI agents to follow engineering discipline; `aiflow` enforces it with an append-only 14-state ledger, deterministic policy routing, staged independent review, single-use OS-inode targeted mutation proofs, and a local/CI parity merge gate.

## Verified Engineering Footprint

`v1.0.0` · Policy `2.6.0` · `62` modules · `35,726` non-blank lines in `src/aiflow` · `0` code TODOs · `375+` merged PRs

| Verification | Passed | Skipped | Failed | Combined | Branch | Diff |
|---|---:|---:|---:|---:|---:|---:|
| [Linux V1 · TASK-0258](.ai/tasks/TASK-0258/evidence.json) (`v1.0.0` freeze) | 1,480 | 39 | 0 | 93% | 87.16% | 100% (2/2) |
| [Linux V1 · TASK-0257](.ai/tasks/TASK-0257/evidence.json) (backup deny) | 1,480 | 39 | 0 | 93% | 87.16% | 100% (3/3) |
| [Win64 V1 · TASK-0255](.ai/tasks/TASK-0255/evidence.json) | 1,501 | 13 | 0 | 93% | >=85% (pass) | 93% |
| [Win64 V2 · TASK-0245](.ai/tasks/TASK-0245/evidence.json) (historical) | 1,450 | 12 | 0 | 93% | 88.43% | 96% (199/206) |

[TASK-0258](.ai/tasks/TASK-0258/review-package.md) (`PR #377` / `#378`) upgraded the governed source baseline to `v1.0.0` (`5 - Production/Stable`) while keeping `POLICY_VERSION = 2.6.0`, `BUNDLE_VERSION = 1.0`, and `.ai/bootstrap-mode.yaml` (`active`) unchanged. It passed isolated non-root Linux CPython 3.11 V1 (`10/10`, `1,480` passed, `39` skipped, `93%` core combined, `87.16%` `5120/5874` branch, `100%` `2/2` diff), remote `ubuntu-latest` [`ai-quality-gate`](https://github.com/MaginaLW/harness-model/actions/runs/53166865650), and post-closeout `evaluate_readiness.py` **`7/7 PASS` (`READY_TO_FREEZE_V1_0_0`)**. [TASK-0257](.ai/tasks/TASK-0257/review-package.md) (`PR #374` / `#375`, [`ai-quality-gate`](https://github.com/MaginaLW/harness-model/actions/runs/53157486033)) added `".codex/.aiflow-backups" = "deny"` across all 3 projected Codex permission profiles (verified via isolated Windows MXC 3-profile read/overwrite/create deny checks and non-root Linux V1 `100%` `3/3` diff), followed by safe-surface `PR #376` ([`ai-quality-gate`](https://github.com/MaginaLW/harness-model/actions/runs/53159984326)) updating quickstart docs and runtime MXC regression tests (`4` passed, `0` skipped).

[TASK-0255](.ai/tasks/TASK-0255/review-package.md) (`PR #370` / `#371`, follow-up `PR #372`) unified `remove_owned_tree` across `process_runner`, `mutation_runner`, and 9 test infrastructure files. [TASK-0254](.ai/tasks/TASK-0254/review-package.md) enforced the [85% branch threshold per source domain](docs/operations/quickstart.md#阶段二基线重放); [TASK-0253](.ai/tasks/TASK-0253/review-package.md) reduced Git calls per `advise` query from 13 to 11; [TASK-0245](.ai/tasks/TASK-0245/review-package.md) killed all five safeguard mutants.

<details>
<summary>Verification records and CI checks</summary>

[`TASK-0258` V1 evidence](.ai/tasks/TASK-0258/evidence.json) · [`TASK-0257` V1 evidence](.ai/tasks/TASK-0257/evidence.json) · [`TASK-0255` V1 evidence](.ai/tasks/TASK-0255/evidence.json) · [`TASK-0254` V1 evidence](.ai/tasks/TASK-0254/evidence.json) · [`TASK-0253` V1 evidence](.ai/tasks/TASK-0253/evidence.json) · [`TASK-0252` V1 evidence](.ai/tasks/TASK-0252/evidence.json) · [`TASK-0249` V1 evidence](.ai/tasks/TASK-0249/evidence.json) · [`TASK-0247` V1 evidence](.ai/tasks/TASK-0247/evidence.json) · [`TASK-0241` V1 evidence](.ai/tasks/TASK-0241/evidence.json) · [`TASK-0237` V1 evidence](.ai/tasks/TASK-0237/evidence.json) · [`TASK-0235` V1 evidence](.ai/tasks/TASK-0235/evidence.json) · [`TASK-0232` V1 evidence](.ai/tasks/TASK-0232/evidence.json) · [`TASK-0230` V1 evidence](.ai/tasks/TASK-0230/evidence.json) · [`TASK-0228` V1 evidence](.ai/tasks/TASK-0228/evidence.json) · [`TASK-0227` V1 evidence](.ai/tasks/TASK-0227/evidence.json) · [`TASK-0226` V1 evidence](.ai/tasks/TASK-0226/evidence.json) · [`TASK-0224` V1 evidence](.ai/tasks/TASK-0224/evidence.json) · [`TASK-0223` V1 evidence](.ai/tasks/TASK-0223/evidence.json) · [`TASK-0221` V1 evidence](.ai/tasks/TASK-0221/evidence.json) · [`TASK-0218` V1 evidence](.ai/tasks/TASK-0218/evidence.json) · [`TASK-0216` V1 evidence](.ai/tasks/TASK-0216/evidence.json) · [`TASK-0215` V1 evidence](.ai/tasks/TASK-0215/evidence.json) · [`TASK-0213` V1 evidence](.ai/tasks/TASK-0213/evidence.json) · [`TASK-0209` V2 evidence](.ai/tasks/TASK-0209/evidence.json) · [CI quality gate](.github/workflows/ai-quality-gate.yml) · [executable hygiene suite](tests/integration/test_doc_hygiene.py).

</details>

## Why `aiflow` Exists

| Failure Mode in AI-Assisted Repos | Fail-Closed Mechanism in `aiflow` | Authoritative Source |
|---|---|---|
| Prompt-only rules silently drift across long sessions and retries | Deterministic routing (`AUTO` / `ASK` / `REVIEW` / `BLOCK`) + append-only 14-state event-sourced ledger | [routing.yaml](.ai/policy/routing.yaml) · [state.py](src/aiflow/state.py) |
| Passing unit tests still miss subtle policy, scope, or spec regressions | Staged independent review (`design` + `implementation`), commit-bound freshness checks, and a 20-code merge gate with local/CI parity | [review_service.py](src/aiflow/review_service.py) · [gate.py](src/aiflow/gate.py) |
| Agents can weaken verification tests alongside governed code edits | V2 single-use OS-inode-tracked action receipts + 5 targeted safeguard mutants verifying the guardrails themselves | [mutation_evidence.py](src/aiflow/mutation_evidence.py) · [manifest](.ai/mutations/phase-02-critical-manifest.json) |

## Governance Architecture

```mermaid
flowchart LR
    Intake["1. Task and Risk Facts (start / facts)"] --> Route{"2. Policy Router (routing.yaml)"}
    Route -- "Low risk, clear scope" --> Auto["AUTO (V0: 5 checks)"]
    Route -- "Multiple directions" --> Ask["ASK (V1: 10 checks, explicit option)"]
    Route -- "Governed / high-impact default" --> Rev["REVIEW (V1: 10 / V2: 14 checks, frozen spec + design review)"]
    Route -- "Irreversible without backup" --> Blk["BLOCKED (zero-mutation halt)"]

    Auto --> Impl["3. Scoped Implementation (begin -> commit -> sync)"]
    Ask --> Impl
    Rev --> Impl

    Impl --> Verify["4. Controlled Verification (V0 / V1 cov>=85%/90% / V2 5/5 mutants)"]
    Verify -- "REVIEW path" --> FinalRev["5. Independent Code Review + Version-Bound Approval"]
    Verify -- "AUTO / ASK" --> Gate
    FinalRev --> Gate{"6. Shared Merge Gate (20 fail-closed codes, Local == CI)"}
    Gate -- "PASS (exit 0)" --> Merge["External PR Merge + Post-Merge Closeout"]
    Gate -- "REJECT (exit 2)" --> Fix["In-Scope Fix -> Re-sync -> Re-verify -> Re-review"]
    Fix --> Verify
```

## 60-Second Live Proof (Offline Sandbox, Zero Host Writes)

Run the self-contained proof suite inside an ephemeral temporary Git sandbox (`0` host repo files modified) and open the zero-dependency HTML Control Plane:

```bash
# 1) Execute Acts 1-3 offline: BLOCK zero-mutation + TASK-0212 review catch + V2 5/5 mutants
python examples/showcase/run_demo.py

# 2) Build the single-file interactive Readiness & Audit Control Plane (HTML + 25-line digest)
python examples/showcase/build_dashboard.py --open

# 3) Query the machine-readable v1.0 Freeze Readiness Scorecard (7 binary gates)
python examples/showcase/evaluate_readiness.py --format json
```

Authentic output shape (`--fast` runs in `< 4s` cross-platform; full live mode executes all 5 safeguard detectors on Windows Python 3.11 / pytest 9.1.1):

```text
aiflow live proof · v1.0.0 · Policy 2.6.0 · offline sandbox (0 host files touched)
====================================================================================
[ACT 1/3] Fail-Closed BLOCK & Zero-Mutation Proof (PILOT-BLOCK contract)
  Policy rule hit  : HARD-BLOCK-IRREVERSIBLE-NO-BACKUP -> state=BLOCKED
  aiflow begin/gate: begin DENIED (exit 1) · gate REJECT (exit 2, GATE_STATE_INVALID)
  Target SHA-256   : before == after [0 bytes mutated] -> resolve -> AUTO / V0  [PASS]
[ACT 2/3] Independent Review Catch & Freshness Gate (TASK-0212 RF-001..006 replay)
  R1 verification  : automated checks passed, yet REV-0002 -> REQUEST_CHANGES (2 high)
  aiflow approve   : DENIED (open high findings) · unverified fix -> GATE_EVIDENCE_STALE
  R2 verify+approve: REV-0003 APPROVE -> aiflow gate PASS (0 reason codes)      [PASS]
[ACT 3/3] Single-Use Inode Receipt & 5/5 Safeguard Mutants (TASK-0209 V2 contract)
  Single-use token : consumed once (OS inode receipt) -> 2nd reuse DENIED (ACTION_APPROVAL_USED)
  Mutants killed   : MUT-V2-001..005 (incl. MUT-V2-002 validate_verifier_actor) 5/5 KILLED
  aiflow gate (V2) : PASS (5/5 killed, main_tree_unchanged=true)                [PASS]
```

## Real Self-Hosted Proof: What `aiflow` Caught on Itself

### 1. `TASK-0212` — Catching 6 Governance Regressions After 10/10 V1 Tests Passed
- **Context**: Compressing `AGENTS.md` by 67% (`12.8 KB -> 4.3 KB`). All **10/10 V1 automated checks passed** on commit `5133f0b9`.
- **Caught before merge**: Independent cross-family reviewer `claude-sonnet-5-5-reviewer` issued `REV-0002 REQUEST_CHANGES` with **6 concrete findings (`RF-001`..`RF-006`: 2 high, 3 medium, 1 low)** — exposing dropped standing-authorization limiters, a removed agent self-expansion ban, and missing non-bypass rules.
- **Resolution**: Merge remained blocked until all 6 findings were fixed in `490cdc53`, re-verified (`10/10` V1), approved via `REV-0003 APPROVE`, and merged at `87befafb`.
- **Receipts**: [`REV-0002` (6 findings)](.ai/tasks/TASK-0212/reviews/REV-0002-r0001.json) · [`REV-0003` (`APPROVE`)](.ai/tasks/TASK-0212/reviews/REV-0003-r0001.json) · [`events.jsonl`](.ai/tasks/TASK-0212/events.jsonl).

### 2. `TASK-0209` — `-80.54%` Self-Hosted Refactor Under V2 + `5/5` Safeguard Mutants Killed in `10.44s`
- **Context**: Slimming the repository from `2,994` files / `460,446` lines down to `468` files / `85,054` non-blank SLOC while adding fail-closed task-deletion routing in `tools/ci/resolve_task.py`.
- **Enforced by `aiflow`**: `REVIEW / V2` with distinct verifier actor, **single-use OS-inode-tracked action receipts**, and **`5/5` critical safeguard mutants killed in `10.44s`** (`MUT-V2-001` `_validate_cross_file`, `MUT-V2-002` `validate_verifier_actor`, `MUT-V2-003` `_v2_evidence_current`, `MUT-V2-004` `_v2_gate_facts`, `MUT-V2-005` `validate_v2_snapshot`, `main_tree_unchanged: true`), plus Linux CI catching a real inode-reuse test bug before Round-2 merge (`e7e524bd`).
- **Receipts**: [`evidence.json`](.ai/tasks/TASK-0209/evidence.json) · [mutation receipt](.ai/tasks/TASK-0209/logs/MUTRUN-20261205T041917Z-81f209623cd7bda8/targeted-mutation/evidence.json) · [action-use receipt](.ai/tasks/TASK-0209/action-use-ae4d3ac10ee317dee6ef0f3fb32aa25ab571910726506e923806ad71c4cf4b3e.md) · [manifest](.ai/mutations/phase-02-critical-manifest.json) · [`events.jsonl`](.ai/tasks/TASK-0209/events.jsonl).

### 3. `PILOT-BLOCK` — Cryptographic Zero-Mutation Halt
- Triggering an irreversible action without verified backup halted `begin`, `verify`, and `gate` immediately; directory SHA-256 before and after matched verbatim (`2bb167e09f0a07ad1ab32eb659c07cfe0c6179329b88df1ba8299c2bc3fbfca5`) until recovered via confirmed dry-run inventory ([`PILOT-BLOCK` result](docs/pilots/results/PILOT-BLOCK/result.md)).

## 3-Command Cross-Repo Install, Upgrade & Clean Uninstall

Attach `aiflow` to any external Python repository without copying this repo's identity or task history, and remove it cleanly when no longer needed:

```bash
# 1. Preview non-destructively (writes nothing)
python -m aiflow init install --target /path/to/your-python-repo --with-agents --with-ci --dry-run

# 2. Install .ai/ policy, managed AGENTS.md governance block, and portable GitHub Actions CI
python -m aiflow init install --target /path/to/your-python-repo --with-agents --with-ci

# 3. Upgrade cleanly on new releases, or uninstall without leaving debris
python -m aiflow init upgrade   --target /path/to/your-python-repo
python -m aiflow init uninstall --target /path/to/your-python-repo --keep-history
```

Reference portable CI workflow: [external-python-ci.yml](examples/adoption/external-python-ci.yml).

### Codex Permissions Preview, Conflict Check, Repo-Local Activate & Rollback

Project AI Flow Policy into Codex permission profiles and Starlark `execpolicy` rules, audit TOML configs, or opt into **repo-local** `.codex/` activation. Activation and rollback default to previews. Neither changes host configuration. See the [quickstart](docs/operations/quickstart.md#选择权限档与退出) for profile limits, `--user-config` diagnostics and isolated runtime tests.

```bash
# 1. Inspect deterministic policy projection as JSON (writes nothing)
python -m aiflow codex render --dry-run --format json

# 2. Export preview artifacts atomically to an explicit directory (never auto-activates)
python -m aiflow codex render --output-dir <DIR> --profile aiflow-workspace

# 3. Check an existing Codex config TOML for conflicting agent/permission entries
python -m aiflow codex check --config <PATH-TO-CONFIG.TOML>

# 4. Preview TOML-safe repo-local activation diff (dry-run by default; pass --apply to write)
python -m aiflow codex activate --format json

# 5. Preview restoration of the initial snapshot across profile switches
python -m aiflow codex rollback --format json
```

## v1.0 Scope Firewall: Shipped vs. Explicitly Deferred

`aiflow` draws an explicit boundary between its shipped v1.0 product and intentionally deferred research tracks so completed capabilities remain verifiable without scope creep:

| v1.0 Shipped & Verified Scope | Explicitly Deferred (Phase 3/4 & Architectural Boundaries) |
|---|---|
| 14-state event-sourced ledger, 4 deterministic routes (`AUTO`/`ASK`/`REVIEW`/`BLOCK`), dynamic escalation & evidence-backed resolution | **Phase 3 / Phase 4 research**: `V3` verification, confidence auto-scoring, automatic model routing, and human-cost telemetry (`not_started`) |
| V0 (`5` checks), V1 (`10` checks, at least `85%` combined, `85%` branch and `90%` diff coverage per Python source domain), and V2 (`14` checks, independent verifier + `5/5` targeted safeguard mutants) | **External Node Stage B** & **Dedicated Private Replay GitHub App (`TASK-0188`)**: explicitly paused / `HOLD` |
| Staged structured reviews (`design` + `implementation`), version-bound approvals, and 20-code local/CI parity Gate | **OS-level sandboxing & authenticated external `push`/`merge` enforcement**: documented runtime gap (`pre_command.py` logs and denies only; `actor` is a task-local audit label; only `targeted_mutation_v2` is single-use code-enforced) |
| Turnkey Python cross-repo `init install / upgrade / uninstall`, `aiflow codex render\|check\|activate\|rollback` (offline preview `prepared_only_not_activated`, TOML conflict checker, controlled repo-local `.codex/` activation with verified rollback, and `.codex/.aiflow-backups` deny across all 3 profiles), portable `aiflow.coverage_check` / `aiflow.closeout_check`, showcase demo & HTML Control Plane | **Codex W2.1+ dynamic single-file/TTL/revoke authorization** ([plan](docs/superpowers/plans/codex-custom-permissions.md)), **deterministic-first P2 follow-ups**, and **removing Maintenance Mode (`.ai/bootstrap-mode.yaml`)**: explicitly deferred to post-v1.0 / project-owner-only decisions |

## Navigation & Governance

- **Start Here**: [Quickstart](docs/operations/quickstart.md) · [Recovery Manual](docs/operations/recovery.md) · [CLI Entry (`cli.py`)](src/aiflow/cli.py)
- **Showcase & Readiness**: [60s Live Proof (`run_demo.py`)](examples/showcase/run_demo.py) · [HTML Control Plane (`build_dashboard.py`)](examples/showcase/build_dashboard.py) · [v1.0 Readiness Scorecard (`evaluate_readiness.py`)](examples/showcase/evaluate_readiness.py)
- **Governance & Acceptance**: [Governance (`AGENTS.md`)](AGENTS.md) · [Policy](.ai/policy/) · [Templates](.ai/templates/) · [Phase 1 Matrix](docs/implementation/phase-01-acceptance-matrix.md) · [Phase 2 Report](docs/implementation/phase-02-acceptance-report.md)
- **History & Legal**: [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
