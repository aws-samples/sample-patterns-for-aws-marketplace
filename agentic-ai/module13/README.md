# Module 13: Optimization and Scaling

One support task gets cheaper at every step while it stays resolved. The cost
is measured per resolved task, on Amazon Bedrock AgentCore Runtime, with two
AWS Marketplace partners:

- **Baseten** serves the two cheaper lanes the evaluation gate admits: triage on
  a Baseten decision model (a purpose-built classifier on its System One API,
  which Bedrock does not offer, about a sixth of Claude Haiku's price), and
  how-to answers on gpt-oss-120b through a native AgentCore Gateway rule with
  Claude Haiku on Bedrock as the fallback.
- **Modal** fine-tunes a small open-weight triage model (Qwen3-4B-Instruct-2507,
  Apache 2.0) on synthetic support tickets, outside the AWS account. Amazon
  Bedrock Custom Model Import serves it, and the same evaluation gate admits it:
  an optimization for steady, high volume.

The govern step is AWS-native: Cost Explorer by cost allocation tag, AI cost
budgets, AWS Budgets, Cost Anomaly Detection, a CloudWatch Omni release gate and
the TaskBudget circuit breaker. A Finout feed (`finout/feed.py`) is kept, off by
default, for teams that join partner and AWS spend in a FinOps platform.

The agent is a Strands support investigator for a fictional SaaS product,
Lumen Cloud, following the guide's eight-turn billing investigation: a
customer reports a double charge, and the agent looks up the account, compares
the invoice with the processor's charges, reads the processor history, checks
the refund policy and refunds the duplicate. Every customer, charge and log
line is deterministic demo data.

| Step | Harness | What changes | Measured on the demo task (live, us-east-1, Claude Sonnet 5.5) |
|---|---|---|---|
| Measure | `v1-baseline` | nothing yet: one EMF record per task | $0.066 per resolved task, cache hit 0% (writes every call) |
| Fewer tokens, caching | `v2-cached` | stable prefix, checkpoints after tools (1h), system (1h) and history (5m), shaped tool results, realistic `maxTokens` | $0.016 warm (cache hit 89%), $0.029 cold (74%) |
| Route | `v3-routed` | triage on Baseten's decision model (called directly, falling back to the gateway triage alias); how-to answers on Baseten's gpt-oss through a gateway rule with Claude Haiku on Bedrock as the fallback | $0.014 on the demo task (investigation on the `global.` profile); triage per 1,000 calls: Sonnet $1.13, gpt-oss or Haiku about $0.06, decision model $0.01 (40/40, 131 ms median); a how-to task costs about 4% of v2 |
| Own the model | `v3-tuned` | triage on the Modal-trained model, served by Bedrock Custom Model Import (1 Custom Model Unit, billed per active minute) | 40/40 on the golden set, 285 ms median against Sonnet's 755 ms; cheaper per triage than the per-token generalists above about 40 a second; the decision model stays cheaper below about 130 a second, beyond what one copy serves (80) |
| Govern | `v2-regressed` | a tool regression (full ledger on every call, no result ceiling); TaskBudget stops it | $0.081 per resolved task without a budget (85,000 input tokens); stopped at turn 3 with one |

The first four rows come from live runs on 2026-12-07 through the deployed
AgentCore Runtime in the demo account (five turns, about 20,500 input tokens of
all kinds), the same runs the demo video and deck show; the v2-regressed figures
come from two earlier live runs without a budget. In an earlier check
(2026-11-25) the Athena view over invocation logs priced the same tasks within
$0.0001 of the per-task records, and on 2026-12-07 AgentCore agent cost
visibility matched them to the cent. The
[presenter guide](docs/PRESENTER_GUIDE.md) has the step-by-step talk track and reset steps, and the
[demo run guide](docs/DEMO_RUN_GUIDE.md) the operator checks.

## AWS-native first, partners where they add something

The optimization story runs on AWS capabilities: AgentCore Runtime, AgentCore Gateway inference targets
and native routing rules, AgentCore Observability (ADOT, GenAI spans in the Runtime's log group, Transaction
Search), AgentCore Evaluations (an online evaluation on every harness version with built-in evaluators),
Bedrock prompt caching and application inference profiles, invocation logs, CloudWatch EMF metrics, the
CUR, Cost Explorer, AWS Budgets and Cost Anomaly Detection. The two partners sit on top: Baseten as a
second inference target behind the same gateway rule mechanism, and Modal as the place a small model is
trained for one job, with the result served back on Bedrock.

AWS capabilities the demo puts on screen:

- **Bedrock global cross-Region inference** for the v3 investigation: Sonnet 5.5 lists at $2.00 and $10 per
  million tokens on the `global.` profile against $2.20 and $11 on `us.`, with the same cache hit ratio
  (measured live, six warm runs each). Use it where the workload has no data residency requirement.
- **AgentCore agent cost visibility (preview)**: AgentCore's own per-span cost estimate. Calls go through application
  inference profiles (for tag-based cost allocation), whose ARN the estimate cannot price, so
  `runtime/telemetry.py` records the model ID the profile copies on each model-call span. Measured: the
  estimate matches the task records to the cent for v1, v2 and v3.
- **AI cost budgets** (AWS Billing and Cost Management): daily budgets for the account and for the agent's
  IAM role (`python -m module13 governance enable`). They alert at 50, 80 and 100 percent; blocking Bedrock
  at 100 percent needs an AWS Organizations management account.
- **AWS Budgets and Cost Anomaly Detection** on the `Workload` tag, and **IAM principal cost allocation**
  (`iamPrincipal/*` tags) for per-agent cost in Cost Explorer and the CUR.
- **CloudWatch Omni experiments** as a release gate (`python -m module13 gate`): six fixed tasks on the
  candidate harness, scored by code (cost within budget, resolved), Omni's verdict against the last passing
  run. The bad release fails before it ships; TaskBudget stops it at runtime if it slips through.

Baseten is not the only cheap option, and the demo does not pretend it is: Claude Haiku 5.5 on Bedrock lists
at about the same price per token as `gpt-oss-120b` on Baseten, and the routing evaluation tests both. What
the gate adds is that the cheap, high-volume steps can be sourced from more than one provider under one
quality bar. When both pass, the approval puts Baseten in front and Haiku behind it as the fallback, in one
native gateway rule, so those steps get two independent providers.

## Owning the model: a triage model trained for one job

`module13/finetune/` trains and serves a triage model of its own:

1. `python -m module13 tuned data --stack <stack> --yes` writes 1,088 synthetic tickets with Claude Haiku on Bedrock (labels chosen
   before generation), split into train and validation, plus the 40-ticket golden set that is never trained on.
2. `python -m module13 tuned train --stack <stack> --yes` (`modal run module13/finetune/train_modal.py` with the stack's role and bucket) runs a
   LoRA fine-tune on one L4 GPU on Modal, scores the base and tuned models, merges the adapter and writes the
   weights and `m13_report.json` to the stack's private models bucket. Modal reaches the bucket with its OIDC
   identity (an IAM role that trusts only this workspace's app; no stored keys). Measured: 12 minutes of
   training, $0.19 of GPU time, golden set 97.5% (base) to 100% (tuned).
3. `python -m module13 tuned import --stack <stack> --set-config --yes`, then `pulumi up`, imports the weights
   with Bedrock Custom Model Import and gives the Runtime permission to call that one model. Harness `v3-tuned`
   sends triage there and falls back to the v3 gateway route if the model is unavailable.
4. `python -m module13 route evaluate --use-case triage --candidate tuned` runs the same gate.

The imported model bills per active minute ($0.0785 per Custom Model Unit, in 5-minute windows, scaling to
zero after 5 idle minutes), not per token. `python -m module13 tuned breakeven` prints the steady volume
above which it is cheaper per triage: about 2 a second against Sonnet and about 40 a second against Haiku or
`gpt-oss-120b` on Baseten. Against Baseten's decision model, the classifier v3 uses for triage, one copy never
wins on price (break-even about 130 a second; one copy measured 80), so the tuned model's case is ownership:
control, portability and weights in your own account. The task record prices a tuned call at a stated reference volume (50 a second,
`config/prices.json`). `module13/finetune/baseten.py` holds the alternative: a Baseten dedicated deployment
(vLLM on one L4, weights mirrored from the same bucket by Baseten's OIDC identity, scale to zero).

## What is here

```
module13/
├── support/            # the agent: harness loading, tools, triage, TaskBudget, unit metrics, stand-in models
├── runtime/            # AgentCore Runtime entrypoint (HTTP :8080) and Dockerfile
├── routing/            # evaluation (non-inferiority + cost ratio) and native gateway rules with a dry-run diff
├── finetune/           # synthetic data, the Modal training job, Bedrock Custom Model Import, Baseten config
├── finout/feed.py      # optional Lambda (schedule off by default): Finout telemetry and Baseten custom-cost CSVs
├── traffic/            # the deterministic six-day seeding plan and the Runtime load sender
├── infrastructure/     # Pulumi program (two phases) and IAM documents
├── config/             # harness versions, prices, tenants, TaskBudget limits
├── prompts/            # investigator, triage and answerer prompts, and the v2-regressed rule 7
├── fixtures/           # tickets, help center, triage and how-to golden sets
├── queries/athena/     # invocation-log and task-record tables, cost per resolved task
├── docs/               # presenter guide, run guide, fallback guide, seed plan, architecture.md, diagrams/, deck/
└── cli.py              # python -m module13 ...
demos/module13_demo.py  # the presenter driver
tests/test_module13_*   # offline tests (no account, no keys)
```

## Quick start (offline)

Every section runs without an AWS account or partner keys, against
deterministic stand-ins for Bedrock, the Gateway and Baseten. The stand-in
Bedrock client answers the exact request Strands builds and models Bedrock's
prompt cache (exact prefix match, checkpoints, TTLs, the 512-token minimum),
so the v1 and v2 cache behavior shows offline too.

```bash
cd agentic-ai
python3.13 -m venv .venvs/module13
source .venvs/module13/bin/activate
python -m pip install -r module13/requirements.txt -r module13/requirements-pulumi.txt

python demos/module13_demo.py                  # all six sections
python demos/module13_demo.py --section 3      # one section
python -m pytest tests/test_module13_*.py -q   # offline tests
python -m module13 task run --mock --harness v1-baseline --summary
```

## How the pieces fit

```mermaid
flowchart LR
  M["1 Measure<br/>one record per task<br/>(v1)"] --> C["2 Cache<br/>Bedrock prompt caching<br/>(v2)"]
  C --> E["3 Evaluate<br/>golden set gate<br/>Baseten, Haiku, tuned model"]
  E --> RT["4 Route<br/>AgentCore Gateway rule<br/>with fallback (v3)"]
  RT --> T["5 Tune for volume<br/>Modal fine-tune,<br/>Bedrock Custom Model Import"]
  T --> GV["6 Govern<br/>Omni release gate, TaskBudget,<br/>AI budgets, Cost Explorer"]
  GV -.->|"next release"| E
```

The three detailed views (request path, fine-tune path, cost and governance) are in
[docs/architecture.md](docs/architecture.md).

- **Per-task record.** `support/unit_metrics.py` writes one EMF document per
  task (guide Listing 1): tokens by kind, turns, seconds, cost, resolved, cache
  hit ratio and budget trips, with dimensions `HarnessVersion`, `TenantTier`
  and `TaskClass`; the tenant and task IDs are properties. The Runtime writes
  it with `PutLogEvents` and the `x-amzn-logs-format: json/emf` header so
  metric extraction does not depend on how the Runtime ships stdout.
- **Definition of resolved** (`support/outcome.py`): the right action and a
  well-formed reply, checked against the tools' side-effect ledger. A refund of
  the wrong charge, an escalation or a budget stop is not resolved, and its
  cost stays in the numerator.
- **Caching.** `CacheConfig(strategy="anthropic", tools_ttl="1h",
  system_prompt_ttl="1h", ttl="5m")`. `strategy="auto"` would send no cache
  points at all, because the model ID is an application inference profile ARN
  and Strands cannot tell it is Claude.
- **Invocation logs.** Every Converse call carries `requestMetadata`
  (`use_case=m13-<harness>`, `correlation_id=<task_id>`, `run_id`, tenant,
  tier, role). `python -m module13 logging enable` sends the logs (metadata
  and token counts only, no prompt text) to the data bucket, and
  `queries/athena/` prices them per resolved task from `config/prices.json`, a
  second source for the same cost as the per-task records.
- **Routing.** `routing/evaluate.py` replays a golden set on the incumbent
  (Sonnet 5.5) and each candidate through the same gateway with the same
  Messages body, and admits a candidate only when the lower end of the 95%
  paired-bootstrap interval of the pass-rate difference is at least -5 points
  and its cost is at most half the incumbent's. `routing/rules.py` turns an
  approval into one native gateway rule (`matchModels` on the alias, route to
  `baseten/<model>`, fallback to Bedrock), shows the diff with `--dry-run`,
  and never touches rules it does not own (each owned rule carries an
  `m13:v1:` description prefix).
- **Circuit breaker.** `support/hooks.py` `TaskBudget` (guide Listing 6) stops
  a task before a model call that would exceed its turn, token or time budget,
  returns an honest partial reply and records `TaskBudgetExceeded`.

### A note on the circuit breaker demo
Claude Sonnet 5.5 and Claude Haiku 5.5 did not loop in any of eight live runs
of a pending-charge scenario, seven of them with a prompt that says keep
checking and never escalate: each polled the processor two or three times and
escalated. So section 5 shows the kind of regression that
does reach a well-behaved model, on the real model: `v2-regressed` makes
`get_payment_records` also return the account's full ledger (about 11,000
tokens) and drops the result ceiling. Measured live, the demo task then still
resolves but reads about 85,000 input tokens and costs $0.081 instead of
$0.017. With the billing-dispute budget set from history (p99 x 1.5 of 84
resolved live tasks, rounded up to 40,000 input tokens), TaskBudget stops it at
turn 3 every time. The budget does not save much on one task; its value is
that a 5x regression fails loudly (`TaskBudgetExceeded`) instead of quietly.
Offline, the stand-in model shows the same stop.

## Deploy (live)

Prerequisites: Python 3.13, the Pulumi CLI, AWS CLI v2, and an **isolated
demo account** (Bedrock invocation logging is one account-wide setting per
Region). Use `us-east-1`. Make the demo account its own payer, so Cost Explorer and the budgets show only
the demo (and so a FinOps platform's CUR view, if you connect one, stays limited to it).

```bash
export AWS_PROFILE=<demo-account-profile> AWS_REGION=us-east-1
aws sts get-caller-identity                     # confirm the account first

pulumi login --local                            # or an S3 backend (or set PULUMI_BACKEND_URL)
export PULUMI_CONFIG_PASSPHRASE_FILE=/tmp/module13-pulumi-passphrase   # create it with umask 077
pulumi -C module13/infrastructure/pulumi stack init module13-demo
pulumi -C module13/infrastructure/pulumi config set aws:region us-east-1 --stack module13-demo

# Baseten API key (stored write-only in the AgentCore token vault and in Secrets Manager for billing)
read -rs 'BASETEN_API_KEY?Baseten API key: '; print
pulumi -C module13/infrastructure/pulumi config set --secret basetenApiKey "$BASETEN_API_KEY" --stack module13-demo
unset BASETEN_API_KEY

# Phase 1: bucket, profiles, gateway and targets, image build project, dashboard
pulumi -C module13/infrastructure/pulumi up --stack module13-demo

# Phase 2: build the Runtime image in CodeBuild, record its digest, create the Runtime
python -m module13 image build --stack module13-demo --set-config --yes
pulumi -C module13/infrastructure/pulumi up --stack module13-demo

# Smoke test one task through the Runtime
python -m module13 task run --target runtime --stack module13-demo --harness v2-cached --summary
```

Optional stack settings:

| Config key | Default | What it does |
|---|---|---|
| `basetenModels` | `openai/gpt-oss-120b` | Model slugs the Baseten target serves; the first is the routing candidate |
| `basetenEndpoint`, `basetenProviderPath` | `https://inference.baseten.co`, none | Point the target at a dedicated deployment instead of Model APIs |
| `modalWorkspaceId` | unset | Create the models bucket and the Modal trainer role (OIDC, this workspace's fine-tune app only) |
| `basetenOidcSubject` | unset | Create the Baseten weights role (OIDC, read-only on `models/`) for a dedicated deployment |
| `enableBedrockImport` | `false` | Create the Bedrock Custom Model Import role (this account's import jobs only, reads `models/*-bedrock/`) |
| `tunedModelArn` | unset | Set by `tuned import --set-config`: the Runtime may call this imported model (harness `v3-tuned`) |
| `enableFinoutFeed` | `false` | Turn on the daily Finout feed schedule (the function is always deployed) |
| `basetenDedicated` | `false` | Also export dedicated-deployment costs in the Finout feed |
| `triageTransport` | `gateway` | `direct` calls Baseten without the gateway (the fallback path) |
| `finoutPrincipalArn`, `finoutExternalId` (secret) | unset | Create the read-only role Finout assumes; scoped to `finout/` in the data bucket |
| `createCurExport` | `false` | Create a CUR 2.0 export (hourly, Parquet, resource IDs, split cost allocation) |
| `enableCostGuards`, `alertEmail`, `monthlyBudgetUsd`, `anomalyAlertUsd` | `false` | AWS Budgets and a tag-scoped Cost Anomaly Detection monitor (guide Listing 5) |
| `enableGatewayLogs` | `true` | Gateway application logs (rule, target, fallback hop) to CloudWatch Logs |
| `enableOnlineEvals`, `evalSamplingPercent` | `true`, `100` | AgentCore Evaluations online config on the Runtime's traces (GoalSuccessRate, Correctness, Helpfulness, InstructionFollowing, ToolSelectionAccuracy) |
| `seedSchedule` | `{}` | One-time EventBridge Scheduler runs of the seeder Lambda, for example `{"1": "2026-12-03T15:00:00"}` (UTC) |
| `seedConcurrencyRouted` | unset (4) | Parallel tasks on v3 seeding days only; `1` keeps under Baseten's unverified limit (15 requests a minute) so v3 traffic is not served by the fallback |

AgentCore Observability needs CloudWatch Transaction Search, an account setting, turned on once
(the AgentCore devguide, "Enabling CloudWatch Transaction Search"):

```bash
python -m module13 observability enable          # prints the plan
python -m module13 observability enable --yes
```

Then, once, point Bedrock model invocation logging (also one setting per account and Region) at the
stack's data bucket. It saves the current setting first; `logging disable` and `teardown` restore it:

```bash
python -m module13 logging enable --stack module13-demo          # prints the plan
python -m module13 logging enable --stack module13-demo --yes
python -m module13 athena install --stack module13-demo
```

The seeding plan and the day-of steps are in
[docs/SEED_AND_TRAFFIC_PLAN.md](docs/SEED_AND_TRAFFIC_PLAN.md).

## Operator commands

```bash
python -m module13 route evaluate --use-case triage --candidate baseten --candidate haiku --candidate decision --stack module13-demo   # prints the estimate
python -m module13 route evaluate --use-case triage --candidate baseten --candidate haiku --candidate decision --sleep 4.5 --stack module13-demo --yes
python -m module13 route approve  --use-case triage --stack module13-demo --dry-run   # the rule diff
python -m module13 route approve  --use-case triage --stack module13-demo
python -m module13 route plan     --stack module13-demo
python -m module13 traffic plan   --day 4
python -m module13 traffic run    --day 1 --stack module13-demo --yes
python -m module13 feed run       --date 2026-11-24 --stack module13-demo
python -m module13 athena install --stack module13-demo      # after logging enable
python -m module13 athena query   --stack module13-demo      # cost per resolved task from invocation logs
python -m module13 budgets suggest --stack module13-demo
python -m module13 governance enable --stack module13-demo --yes      # AI cost budgets (account and agent role)
python -m module13 gate --stack module13-demo --harness v3-routed --yes   # Omni experiment release gate; exit 0 only on Passed
python -m module13 tuned status    --stack module13-demo            # imported model, price, Modal training report
python -m module13 tuned import    --stack module13-demo --set-config --yes
python -m module13 tuned warm      --stack module13-demo --yes      # before a demo: skip the cold start (up to about 2 minutes)
python -m module13 tuned breakeven --stack module13-demo
python -m module13 route evaluate --use-case triage --candidate tuned --stack module13-demo --yes
python -m module13 demo reset     --stack module13-demo --yes       # remove routing rules and approvals
```

## Teardown

```bash
python -m module13 teardown --stack module13-demo --dry-run          # the plan
python -m module13 teardown --stack module13-demo --yes              # rules, then pulumi destroy
python -m module13 teardown --stack module13-demo --yes --purge-data # also empties and deletes the data bucket
```

Gateway rules are written with boto3 (no provider supports `matchModels` or
fallback yet), so teardown deletes them before `pulumi destroy`. Transaction Search stays on: switch it
back with `aws xray update-trace-segment-destination --destination XRay` if the account is kept. Teardown
restores the invocation logging setting that `logging enable` saved, and deletes the imported triage model.
Outside AWS, revoke the Baseten key, delete the Modal app and volume, and delete any Finout sources.

## Security notes

- The Gateway uses AWS_IAM inbound auth; its resource policy admits the
  Runtime role and principals of the same account.
- The Baseten key is write-only in Pulumi state (`api_key_wo`), stored in the
  AgentCore token vault for the gateway and in Secrets Manager for the billing
  export. The Runtime reads it from Secrets Manager (read access to that one
  secret) only to call Baseten's decision model, which is not a gateway route.
- The data bucket blocks public access, denies non-TLS requests and is
  versioned. The optional Finout role is read-only and limited to `finout/`.
- The models bucket is private and TLS-only. Modal and Baseten reach it only
  through OIDC web identity roles that trust one workspace app (Modal) or one
  team (Baseten), so no partner holds an AWS key. Only synthetic tickets go to
  Modal. The import role trusts Bedrock only for this account's import jobs.
- The Runtime container listens on `0.0.0.0:8080` only inside the AgentCore
  microVM (the Runtime contract); run locally it binds `127.0.0.1`.

## Related

- Guide: Module 13, Optimization and Scaling (Listings 1, 2, 4, 5 and 6 are
  implemented here).
- Builds on Module 12's patterns: Strands hooks for enforcement, the harness
  as the unit of release, AgentCore Runtime on Pulumi, sanitized telemetry.
- AgentCore Gateway native routing rules and inference targets, AgentCore
  Evaluations and AgentCore Observability (AWS documentation).
