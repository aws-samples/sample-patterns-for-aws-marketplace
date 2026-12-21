# Seed and traffic plan

Several screens in beats 5 and 6 read history, not the live run: the per-day
cost per resolved task from the task records, AWS Cost Explorer by service for
the `Workload` tag (Cost Explorer refreshes about once a day), AgentCore
Evaluations scores by day, and the CloudWatch dashboard. Real traffic on
earlier days creates that history. Each seeding day runs in the cloud: a
one-time EventBridge Scheduler run invokes the seeder Lambda, which sends the
day's tasks to the Runtime (`seedSchedule`), so no laptop has to stay on.

## What the history has to show

| Screen | What it needs | Created by |
|---|---|---|
| Cost per resolved task falling by harness version (beat 5 table, beat 6 mix, dashboard) | Task records with `harness_version` and `resolved` | v1, then v2, then v3 days |
| Cost Explorer by service for the `Workload` tag | Tagged Bedrock spend (application inference profiles carry the tag), on days after the tag was activated | every seeded day |
| Quality flat while cost falls (beat 6) | AgentCore Evaluations online scores by day | every seeded day (sampling 100%) |
| A cost spike the guards would catch | One tenant's surge on one day | the surge days, `juniper-retail` |

## The traffic

`python -m module13 traffic plan --day N` prints a day; the plan is a pure
function of the day number, so a rerun sends exactly the same tasks with the
same task IDs (the S3 record is overwritten, so reruns are idempotent).

| Day | Harness | Tasks | Notes |
|---|---|---|---|
| 1, 7, 16 | v1-baseline | 60 | 5 tenants, two tiers; 40% billing disputes, 45% how-to, 15% account questions |
| 2, 8, 17 | v1-baseline | 60 | same mix |
| 3, 9, 18 | v2-cached | 60 | same mix |
| 4, 10, 19 | v2-cached | 80 | juniper-retail sends 30 instead of 10: almost all billing disputes, a third of them on a charge that is still settling (they end in an escalation, not resolved) |
| 5, 6, 11 to 15, 20 to 22 | v3-routed | 60 | after `route approve` for triage and how-to; `seedConcurrencyRouted=1` keeps Baseten's Model API under its unverified limit (15 requests a minute) so the traffic is not served by the fallback |

Days 7 to 15 and 16 to 22 repeat the arc, so a later session or a recording has a
fresh, complete history in the 7 days before it. Use new day numbers for each repeat: task and
session IDs come from the day number, so reusing one would reuse its IDs.

Estimated model spend, from the per-task averages measured live: about $2.70
a day on v1, $1.00 on v2, $1.50 on the surge day and $0.50 to $0.60 on v3 plus
a few cents of Baseten. AgentCore Runtime and Gateway charges are a few cents a
day at this volume. Scale with `--scale` (for example `--scale 3` for a busier
chart).

Each day's tasks must run **on that UTC day**: the bill attributes cost to the
day the tokens were used, and the task records are filed by date.

## Timeline (generic)

| When | Task | Command or action |
|---|---|---|
| T minus 10 days | Baseten account and credits; Modal workspace with a payment method (GPU use requires one); an isolated demo account that is its own payer | Vendors' sign-up pages |
| T minus 10 | Deploy phase 1 and 2; `python -m module13 logging enable --yes` and `athena install`; `governance enable --yes`; activate the `Workload`, `AgentRole` and `TenantTier` cost allocation tags | README "Deploy (live)" |
| T minus 9 | First live checks (run guide) and the router evaluations | `route evaluate --use-case triage` and `--use-case howto` with `--yes` |
| T minus 9 | Fine-tune and import the triage model | `tuned data --yes`, `tuned train --yes`, `tuned import --set-config --yes`, `pulumi up`, then `route evaluate --use-case triage --candidate tuned --yes` |
| T minus 9 | Schedule the seeding days | `pulumi config set seedSchedule '{"7": "<date>T15:00:00", ...}'`, `pulumi up` |
| T minus 7 to T minus 6 | v1 days | scheduled |
| T minus 5 to T minus 4 | v2 days (the second is the surge) | scheduled |
| T minus 4, after the last v2 day | Approve the routes | `route approve --use-case triage --stack ...`, then `--use-case howto` |
| T minus 3 to T minus 1 | v3 days | scheduled |
| T minus 1 | Release gate runs for every harness; dry-run the demo once | run guide |
| Day of | `demo reset` (removes the routing rules so beat 4 can approve live), warm the caches | run guide "Day of" |

Check that a scheduled day ran with the seeder's log group
(`/aws/lambda/<prefix>-seeder`) or `python -m module13 traffic run --day N
--stack ... --yes` to run it by hand on the same UTC day.

## If a day is missed

Run the missed day the next day with `--harness` set to the missed day's
harness, then run the planned day as well. The chart then shows two days on
the same harness instead of a gap.

## Optional: a FinOps platform (Finout)

The stack still deploys `finout/feed.py`, which writes the per-task telemetry
(`resolved_tasks`, `tasks`, `model_cost_share`) and Baseten's Model API cost as
CSVs under `finout/` in the data bucket for a FinOps platform to join with the
CUR. Its daily schedule is off; set `enableFinoutFeed=true` (and
`finoutPrincipalArn`, `finoutExternalId` for the read-only role,
`createCurExport=true` for a CUR 2.0 export) to turn it on. Rows whose metric
would be zero are left out, and stand-in (`mock`) tasks are never exported.
