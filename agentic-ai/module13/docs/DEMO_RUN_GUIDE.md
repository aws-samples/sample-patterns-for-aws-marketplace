# Module 13 demo run guide (about 20 minutes)

The talk track, presenter notes and reset steps are in [PRESENTER_GUIDE.md](PRESENTER_GUIDE.md). This guide is the
operational run: what to start, which command each beat runs, what the screen
shows, and what to check.

## Setup

```bash
cd agentic-ai
source .venvs/module13/bin/activate
export AWS_PROFILE=<demo-account-profile> AWS_REGION=us-east-1
python -m module13 route plan --stack module13-demo     # expect: 0 owned rules after demo reset
```

Windows to have open: the terminal (font size large enough for 140 columns),
the CloudWatch dashboard `m13-demo-unit-economics`, the AgentCore console
(Observability for `m13_demo_support`, and Evaluations for `m13_demo_quality`), Cost Explorer
(filtered to the `Workload` tag, grouped by service, daily), and the Athena console on the stack's
`m13-demo-analytics` workgroup.

## First live checks (once, after the first deploy)

Run these before the seeding starts. Each is cheap and each settles one
question the build could not settle without keys.

| Check | Command | Pass when |
|---|---|---|
| Runtime answers | `python -m module13 task run --target runtime --stack module13-demo --harness v2-cached --summary` | `outcome: resolved`, `cache_hit_ratio` above 0.6 on a second run |
| EMF extraction | CloudWatch Metrics, namespace `Agentic/UnitEconomics` | metrics appear within about 2 minutes |
| Baseten through the gateway | `python -m module13 route evaluate --use-case triage --candidate baseten --n 3 --stack module13-demo --yes` | the `baseten` arm has 0 errors and `served_models` names the Baseten slug |
| Rule with a slash in the model | `route approve --use-case triage --stack ...`, then a v3 task | the v3 task's triage call shows `provider: baseten` |
| Fallback | `aws bedrock-agentcore-control get-gateway-rule ...`, and the gateway log group | a request with Baseten unreachable lands on `bedrock` with `servedViaFallbackHop` |
| Invocation logs carry the task | `python -m module13 athena install --stack module13-demo`, then `athena query` (about 2 minutes after a task, for S3 delivery) | one row per harness and tier, `unpriced_calls` 0, cost within a cent of the EMF record |
| Tuned model | `python -m module13 tuned status --stack module13-demo`, then `tuned warm --yes` | `customModelUnitsPerModelCopy` 1; the warm call answers `billing_dispute` |
| Tuned model through the gate | `python -m module13 route evaluate --use-case triage --candidate tuned --stack module13-demo --yes` | `tuned` 40/40, `admit: true`; saved under `triage:tuned`, so the Baseten evaluation `route approve` reads is untouched |
| v3-tuned on the Runtime | `python -m module13 task run --target runtime --stack module13-demo --harness v3-tuned` | the triage call shows `provider: bedrock-import` and no fallback |

## Day of

```bash
python -m module13 demo reset --stack module13-demo --yes      # no routing rules, no approvals
# Warm the shared prefix (tools + system, one-hour TTL) and the Runtime
for i in 1 2 3; do python -m module13 task run --target runtime --stack module13-demo --harness v2-cached --tenant bluefin-logistics --ticket T-BILL-DUP-2 --customer $i --summary; done
python demos/module13_demo.py --stack module13-demo --section 1 --no-pause   # connection check
```

Run the release gate for v2-cached, v2-regressed, v3-routed and v3-tuned the day before (`python -m module13 gate --stack module13-demo --harness <name> --yes`, about 2 minutes each; warm the tuned model first with `tuned warm --yes`).
The driver starts a warm-up call to the tuned model at the top of beat 4, so its cold start (up to about 2 minutes) is over by the second half of the beat. If it is not, v3-tuned falls back to the v3 route and the screen says so.

Run the warm-up within 50 minutes of beat 3; the shared checkpoints live for
one hour and every hit resets the clock.

## The beats

| # | Minutes | Command | What the audience sees | Check |
|---|---|---|---|---|
| 1 | 1.5 | `python demos/module13_demo.py --stack module13-demo --section 1` | The task in one paragraph; the guide's $0.38 illustration | Slides carry the hook |
| 2 | 4 | `--section 2` | One v1 task: the per-task record (tokens by kind, turns, cost, resolved), every model call, the definition of resolved. Switch to AgentCore Observability: the same task as a trace (agent, loop cycles, model and tool spans with token counts). Then the CloudWatch dashboard: cost per resolved task by harness version | Outcome `resolved`, cache hit 0%, cost about $0.06 |
| 3 | 4 | `--section 3` | The v1 to v2 settings table, the v2 task's calls (cache reads on every call), and the side-by-side: same outcome, about a quarter of the cost. Optional: `python -m module13 athena query --stack module13-demo` (the same cost from invocation logs) | v2 cache hit above 0.85 (warm), cost about $0.016 |
| 4 | 6.5 | `--section 4 --approve` | The pre-run evaluations for Baseten's decision model, Baseten's gpt-oss and Claude Haiku (pass rates with intervals, cost per 1,000 requests, latency, admit), the native rule diff (Baseten in front, Haiku as the fallback), the approval writing the rules, then v3: triage served by Baseten's decision model, the investigation on Bedrock global cross-Region inference, and a how-to question served entirely by Baseten. Then owning the model: the Modal training report (base 97.5% to tuned 100% on the golden set), the same gate admitting the tuned model (40/40, about 285 ms median), the break-even table (cheaper than the per-token small models above about 40 triage a second), and the demo task on v3-tuned | Two rules created; triage `provider: baseten`; v3 demo task about $0.014 against v2's $0.017; how-to under $0.001; v3-tuned triage on `m13-triage-qwen3-4b` with no fallback |
| 5 | 4 | `--section 5` | Cost per resolved task by day from the task records, then AWS Cost Explorer by service for the `Workload` tag, then the AWS-native guards read live: AI cost budgets for the account and for the agent's IAM role, the workload budget and Cost Anomaly Detection. Then the CloudWatch Omni release gate: the latest experiment run per harness (v1 and the bad release Failed, v2, v3 and v3-tuned Passed). Then the bad release on the real model stopped at runtime by TaskBudget | Gate table shows v2-regressed `Failed`; budget trips on `max_input_tokens` at turn 3 |
| 6 | 1 | `--section 6` | The demo task at v1, v2 and v3; AgentCore agent cost visibility's own per-session estimate next to the task records; cost per resolved task across the seeded mix; AgentCore Evaluations scores by day, flat across the harness versions | All three resolved; estimate within a cent of the records |

Without `--approve`, section 4 stops after the dry run; approve from another
terminal with `python -m module13 route approve --use-case triage --stack
module13-demo` (and `--use-case howto`), then press Enter. Changes take effect
for the next request (rule updates took under a second in our tests).

## After the demo

```bash
python -m module13 demo reset --stack module13-demo --yes   # if you want to run it again
```

Leaving the stack idle costs little (no provisioned capacity; the Runtime
bills only active sessions). The gateway rules and Baseten's Model API keep no
running cost. The imported triage model scales to zero 5 minutes after its last
call and then costs only storage ($1.95 a month); `python -m module13 tuned
delete --stack module13-demo --yes` removes it (re-import takes about 15 minutes). Tear down with `python -m module13 teardown --stack
module13-demo --yes`; it also restores the invocation logging setting.
