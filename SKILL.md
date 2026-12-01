---
name: clusterflow
description: "Install and initialize ClusterFlow, use the group's Cluster/node1–6 profile, inspect CPU/GPU resources, bind projects, and submit/query/download checked Slurm runs. Use for cluster case workflows, guarded cancellation and application-owned continuation."
---

# ClusterFlow

Keep the user's natural workflow: interpret requests such as “modify this case and submit it” as local preparation followed by validation and a traceable cluster run. Do not ask users to repeat an already configured project mapping.

## Group cluster context

This repository includes the opt-in `group-cluster` site. For requests about our/group Cluster, node1–6 or its GPU environment, read [the group cluster operating profile](references/group-cluster.md) before rediscovering infrastructure or asking for shared facts. `python scripts/clusterflow.py site show group-cluster` reads its structured profile offline. Hardware, software, node5 GPU scheduling, joblist conventions and unresolved memory limits were observed on 2026-11-05; these are not live capacity. Keep other clusters generic.

Use existing personal connection/project profiles first. For a new member, `init --site group-cluster --user THEIR_USER` pre-fills shared host/alias only; human-operated local trust/password prompts remain. Never copy another member's account, credentials or private project paths. Refresh states, allocations, memory, GPU activity and the selected environment before deciding what can run. GPU scheduling is ready; a CUDA-enabled FEniCSx/PETSc environment is not yet verified. Site knowledge does not authorize administration.

## Job names and application output IDs

- Give each new scientific case a readable `prepare --label`, including the model, study/case, mesh and time step when relevant, for example `MODEL_G1_240x160_dt0p01`. Use `p` as a decimal separator in labels rather than ambiguous strings such as `dt001`.
- Use the readable label as the entire Slurm job name. ClusterFlow stores the immutable execution ID in internal records and the Slurm comment. Without an explicit label, the tool derives one from the project and input filename.
- Application run/output IDs belong to the scientific program. Follow its existing naming rules: if its default is the first Slurm job number, preserve that default. Do not insert a custom application `run_id` merely to make a descriptive label; use the ClusterFlow label instead. Explicit user-requested IDs and compatible restarts remain supported. ClusterFlow never rewrites the input's run ID.
- Before submitting, verify the application has an explicit, readable output directory. Keep ClusterFlow execution directories under a hidden record root. Downloads for newly prepared jobs use a dated label and the numeric Slurm job ID.
- Existing jobs keep their recorded names, IDs and output paths. A tool update must preserve their query/reconcile/release/cancel identity checks. Do not rename live scheduler jobs or move live result directories just to apply the new convention.
- Distinguish the readable label, scheduler job name/number, ClusterFlow execution ID, and application run ID in summaries and dashboards. Record the mapping instead of calling them the same identifier.

## Capability gate

This is a beta implementation; automated tests do not prove the user's live cluster is configured. From this skill's directory, use the chosen Python environment:

```text
python scripts/clusterflow.py status --json
python scripts/clusterflow.py doctor --json
```

Read [commands and setup](references/commands.md) before installing, initializing or executing workflows. It is the canonical syntax and limitation guide. Do not invent flags or treat `remote_verified=false` as a test failure: no live cluster was verified by the release author. Initialization verifies each user's own connection separately. Status and doctor never access secrets or connect.

## Installation and onboarding requests

Follow the prompt in `README.md` and the command guide: inspect the checkout, use a private virtual environment for dependencies and the included full-skill installer at a verified harness-specific target. Do not merely copy `SKILL.md`; required source/support files must be deployed. Report installation, CLI, connection and project binding separately. Let the human enter a password through an interactive local terminal, never this chat or your captured stdin. Missing supported credential storage stops password setup; offer an SSH agent rather than plaintext fallback. Installation permits only setup checks, not submitting/cancelling jobs.

Default first connection uses a short local `y/N` confirmation to save the observed host key. Do not ask the user to obtain or type a full fingerprint or contact an administrator as a prerequisite. Explain that first-use trust is not independent server identity verification. The human must answer directly in their local terminal; never supply that answer through an AI-controlled terminal/PTY, pipe, or captured stdin. If direct human input is unavailable, provide the `init` command for their own terminal. `--fingerprint` remains an optional strict check for a fingerprint independently obtained through a trusted channel; never fill it from the same probe to bypass confirmation. Matching stored keys are reused, and changed keys stop setup and later connections without automatic replacement, including with `--replace`.

## Workflow contract

For implementation or planning, read [the workflow contract](references/workflow.md). Before modifying simulation behavior or reproducing a historical case, also read [compatibility and reproduction](references/compatibility.md).

### Pre-submission version gate

Choose the tested code version intended for this task and verify the complete relevant workflow before submission: solver, configuration/initialization, output sampling, rendering and required dependencies. A local implementation or a matching PDE file does not prove the remote output code is updated. Configure `required_source_files` in remote-code project profiles so selected local hashes are frozen at prepare and verified against the actual remote files both at sync and immediately before submit. A mismatch blocks input upload/submission, including differences in untracked output helpers.

Input-only mode describes what the normal transfer uploads; it is not permission to run known outdated code. If the user authorizes an update, prepare and validate the narrowly scoped deployment separately, account for jobs already using that code, then recheck before submission. Do not upload an entire framework or change a running scientific problem as a side effect. Python processes normally retain imported modules: changing files on disk does not retroactively update already running renderers. Inspect restart/loaded-code implications and obtain the matching task authorization before stopping or replacing active jobs.

- Local source is authoritative for intended edits. Remote conflicts stop synchronization rather than being overwritten. No default remote deletion.
- Bind reviewed `command` and `check_command` arrays with explicit user intent. Configure the application's own output paths outside code and actual environment before claiming the mapping is usable; environment variables exported by ClusterFlow are not automatically honored by every solver.
- For a requested new case: edit local code/input, prepare and check the frozen copy, inspect sync preview, sync, inspect nodes, submit, then record the returned execution/job IDs in the research project's memory. Runtime records are local machine-readable evidence; a different AI still needs the research project's context.
- `--yes` expresses the current task's permission for the specific mutation, not a general approval to operate arbitrary jobs. Querying an old raw job ID uses `query --cluster ... --job ...` without creating a new run.
- Validate the actual code/input snapshot being submitted. Later local changes must not alter an existing run's code.
- Interpret authorization narrowly: querying is not submission, cancellation, deployment or cleanup. Clarify unresolved scientific choices, not previously configured routine paths.
- A submission timeout is ambiguous: reconcile job identity before retrying. Do not automatically cancel/requeue jobs or retry indefinitely.
- Use configured site resources, not hard-coded nodes, accounts, usernames, time limits or DI-specific assumptions.
- Passwords are entered through a local hidden prompt and held by an approved system credential store, never in chat, repository, arguments, configuration examples or logs. Do not fall back to plaintext storage.
- Report observed states and failures. Distinguish queued/running/completed scheduler state from the last valid numerical output row.
- Default downloads are lightweight inputs, CSV and logs. Images, checkpoints and large fields require task-specific intent.

## Development use

Before editing this repository, read `AGENTS.md`. Keep the commands, README and tests consistent. Do not claim untested live behavior as verified, publish, install globally or connect solely because this repository exists. Continuation uses explicit application restart input plus `prepare --resume ... --confirm-resume`; keep logical run ID and distinct execution IDs. Scientific compatibility remains the project's responsibility.

## Input-only remote code mode

Honor project code_mode=remote: prepare/upload only input and use existing remote_source. Require reviewed remote_check_command and application output paths. Never upload/seal solver code in this mode. Normal prepare/sync/submit/query/download commands apply; sync validates input remotely. Record Git evidence without claiming a frozen source; code updates require explicit user intent. See command guide for reproduction and mutable-code limitations. Profiles without code_mode preserve snapshot behavior.
