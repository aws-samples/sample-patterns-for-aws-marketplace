# Module 13 presenter guide: Optimization and Scaling (about 20 minutes)

This is the guide to deliver the demo from: what to have ready, what to run, what to say, what
to point at, and how to reset for the next run. `DEMO_RUN_GUIDE.md` has the operator checks and
`FALLBACK_GUIDE.md` what to do when a beat fails.

**The story in one sentence.** Agent cost has to be measured per resolved task, and then it can
be cut in measured, gated steps (caching, then the right model for each step, from Bedrock or a
partner) while quality holds and guards catch regressions.

**Who adds what.** Say this early and come back to it in every beat. Read "How to talk about the
partners" below before the first rehearsal:

| | What it adds to the customer's agent | Where the demo proves it |
|---|---|---|
| **AgentCore Runtime** | Runs the agent in an isolated session per task, billed for active time, with ADOT traces out of the box | Every live task (beats 2 to 6), the trace in AgentCore Observability |
| **Amazon Bedrock prompt caching** | Re-used prefixes billed at a fraction of the input price (5% for Claude Sonnet 5.5); one-hour checkpoints for tools and the system prompt | Beat 3: same task, about a quarter of the cost |
| **Application inference profiles and cost allocation tags** | Cost per agent role and tenant tier on the bill, without separate accounts | Beat 5: Cost Explorer by tag; the AI budget on the agent's IAM role |
| **Bedrock global cross-Region inference** | The same model about 9% cheaper per token for workloads without a data residency requirement, same cache hit | Beat 4: the v3 investigator calls on `global.` |
| **AgentCore Gateway inference targets and gateway rules (model fallback)** | A model alias the agent calls; a rule decides which provider serves it, with fallback on 429, 5XX or a slow first byte. A rule change applies on the next request, with no redeploy | Beat 4: the rule diff, the approval, the how-to task served by Baseten; the same rule is triage's fallback |
| **AgentCore Observability and agent cost visibility (preview)** | Traces with model and tool spans, and AgentCore's own cost estimate per session | Beat 2 (trace), beat 6 (estimate matches the task records to the cent) |
| **AgentCore Evaluations** | Online quality scores on every session with built-in evaluators | Beat 6: scores by day stay in the same band while cost falls |
| **Bedrock Custom Model Import** | Serve your own fine-tuned weights serverlessly: no instances, scales to zero, under the account's IAM, tags and budgets | Beat 4, second half: the tuned model on v3-tuned |
| **CloudWatch Omni agent experiments** | A release gate: fixed tasks scored by code on every candidate before it ships | Beat 5: the bad release fails, the good ones pass |
| **Cost Explorer, AI cost budgets, AWS Budgets, Cost Anomaly Detection** | The bill by tag and service, daily budgets for the account and for one agent's role, alerts on spikes | Beat 5 |
| **Baseten** (AWS Marketplace) | Two things in this demo. **Decision models**, which Bedrock does not offer: purpose-built classifiers that answer labelled questions with probabilities. Triage on one costs about a sixth of Claude Haiku and answers in about 130 ms. And **open-weight generalists** (gpt-oss) on per-token APIs that the gateway calls with the same Messages request, a second, independent provider for how-to answers. Beyond the demo: dedicated deployments of your own models | Beat 4: the decision model wins the triage gate and serves v3 triage; gpt-oss serves how-to answers through the rule with Haiku behind it |
| **Modal** (AWS Marketplace) | GPU training billed by the second with no cluster to run: the fine-tune is one Python function on one L4, rerun with one command, reaching your S3 by OIDC (no stored keys) | Beat 4, second half: about 12 minutes of training for about $0.19 of GPU |

## How to talk about the partners

**The position.** The AWS value is the mechanism: one evaluation gate, one gateway rule with
fallback, one set of guards, applied to any provider. The gate picks the best tool for each step,
from Bedrock or from AWS Marketplace, and re-decides whenever a price or a model changes. Be candid
that several steps have an AWS option too: Claude Haiku passes the generalist gate at about the same
price as gpt-oss, Bedrock also serves open-weight models, a SageMaker training job could run the same
LoRA, and Bedrock Custom Model Import serves the tuned model. That candour is what makes the one
place a partner clearly wins believable.

**Where each partner wins.**
- **Baseten, triage.** Triage is a classification, and Baseten has models built for it. Its decision
  model scored 40 of 40 at about $0.01 per 1,000 calls, against $0.06 for Claude Haiku or gpt-oss and
  $1.13 for Sonnet, and answered in about 130 ms. Bedrock has no equivalent API. It is also the
  fastest arm (it is called directly; the generalists go through the gateway).
- **Baseten, how-to answers.** Generated text needs a generalist; gpt-oss on Baseten and Claude Haiku
  both pass, so the lane runs on two independent providers in one rule.
- **Modal, owning a model.** When you need the weights yourself (control, portability, data
  residency in your account, or steady high volume), Modal trains one in about 12 minutes on one GPU
  for about $0.19, with no cluster, and Bedrock serves it under your IAM and budgets.

**Lines to use.**
- "The gateway and the gate don't care whose model it is. Each step goes to whatever passes at the
  best price: here, a purpose-built classifier for triage and a generalist for answers."
- "Triage isn't a writing task, it's a sorting task. A model built for sorting does it for a sixth of
  the cheapest general model's price, in about a hundred milliseconds."
- "If the classifier has a bad day, triage falls back to the gateway rule: Baseten's gpt-oss, then
  Claude Haiku on Bedrock."
- "Modal is how we trained a model for one job in about 12 minutes of training on one GPU, on synthetic
  data, without running any GPU infrastructure. Bedrock serves it, under the same IAM, tags and budgets as the rest."

**Questions you will get, and honest answers.**

| Question | Answer |
|---|---|
| "Why not gpt-oss on Bedrock instead of Baseten?" | "For how-to answers you could: the gate would test it the same way, and Haiku already passes. For triage, Baseten's decision model is the reason: Bedrock has no classifier API like it, and it is a sixth of the price of the cheapest generalist." |
| "Is the decision model on the gateway?" | "Not today: it is a different API, so the Runtime calls it directly with the key from Secrets Manager and falls back to the gateway rule. The gate, the per-task record and the budgets treat it like any other model." |
| "Why Modal when SageMaker can train?" | "SageMaker can. Modal's draw is developer speed: a Python function, GPUs by the second, no cluster or capacity to manage, and OIDC into your bucket. Pick the one your team will actually iterate with." |
| "Then why fine-tune at all?" | "For triage, on price, you wouldn't: the classifier is cheaper at any volume one tuned copy can serve. You fine-tune when you need to own the model: control, portability, keeping weights in your account, or a step no hosted model does well. It beats the per-token generalists above about forty requests a second." |
| "How do I buy the partners?" | "Both are in AWS Marketplace, so you can procure them through your AWS account. Your account team can tell you what that means for your agreement." |

**What not to claim.** That a partner is required for any step, or that gpt-oss on Baseten is faster
or cheaper than Claude Haiku (it isn't). That the fine-tuned model is the cheapest triage option (the
decision model is). That partner spend shows on the AWS bill: in this demo both partners bill directly.

---

## 1. Prerequisites (once per environment)

Copy commands one line at a time. Every line below is short enough that a PDF viewer won't
wrap it; a command split across two lines fails with `expected one argument`.

**Every new terminal tab** starts with these three lines (otherwise Python reports
`No module named module13`):

```bash
cd agentic-ai
source .venvs/module13/bin/activate
export AWS_PROFILE=<demo-account-profile> AWS_REGION=us-east-1
```

Already done once for this environment (repeat only after a harness or stack change):

- The stack deployed and live-checked (`README.md` "Deploy (live)", `DEMO_RUN_GUIDE.md` "First
  live checks"), including the Baseten target, `tunedModelArn` set by `tuned import`, AI cost
  budgets (`governance enable`) and Transaction Search.
- Seeded history for the days the session shows (`SEED_AND_TRAFFIC_PLAN.md`): v1, v2 and v3 days.
- Saved routing evaluations, which the demo reads instead of re-running on stage.
- Release gate runs for the four harnesses. Re-run them the day before a real session, not before
  a practice run. Warm the tuned model first (up to about 2 minutes), then one gate per line
  (about 2 minutes each):

  ```bash
  python -m module13 tuned warm --stack module13-demo --yes
  python -m module13 gate --stack module13-demo --harness v2-cached --yes
  python -m module13 gate --stack module13-demo --harness v2-regressed --yes
  python -m module13 gate --stack module13-demo --harness v3-routed --yes
  python -m module13 gate --stack module13-demo --harness v3-tuned --yes
  ```

  `tuned warm` prints `"seconds"` (about 130 from cold, under 1 when warm) and a triage answer
  such as `{"task_class": "billing_dispute", "priority": "high"}`. Each gate ends with `Passed`,
  except v2-regressed, which should end with `Failed`: that failure is what beat 5 shows.

**Laptop:** Python 3.13 venv, AWS credentials for the demo account, and a terminal at least 140
columns wide with a large font.

**Browser:** sign in to the demo account's console (us-east-1) and open these tabs in this order.

| Tab | Link (click it in the PDF) | Set up before the run |
|---|---|---|
| 1. Unit economics dashboard | [Open the dashboard](https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#dashboards/dashboard/m13-demo-unit-economics) | Time range 2 weeks, so the seeded days show |
| 2. AgentCore Observability | [Open AgentCore Observability](https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#/gen-ai-observability/agent-core) | Open agent `m13_demo_support`, then Sessions, then the newest v1 trace (after the first v1 task of the run) |
| 3. Cost Explorer | [Open Cost Explorer](https://us-east-1.console.aws.amazon.com/costmanagement/home?region=us-east-1#/cost-explorer) | Date range last 14 days, granularity Daily, Group by Service, filter Tag `Workload` = `agentic-m13-demo` |

If tab 2 opens on the GenAI Observability overview instead, choose **Bedrock AgentCore** in the
left navigation, then the **Agents** tab. Tab 3's filters don't survive a reload; set them once and
leave the tab open.

## 2. Before each run (T minus 30 minutes)

In a fresh terminal tab, run the three setup lines from section 1, then:

**Step 1.** Reset the routing rules, so beat 4 can approve them live:

```bash
python -m module13 demo reset --stack module13-demo --yes
```

**Step 2.** Warm v2's shared cache prefix with three tasks (about 20 seconds each). Paste the `W=`
and `warm()` lines once (three lines), then each `warm` line:

```bash
W="--target runtime --stack module13-demo --harness v2-cached --summary"
warm() { python -m module13 task run ${=W} --tenant bluefin-logistics \
  --ticket T-BILL-DUP-2 --customer $1; }
warm 1
warm 2
warm 3
```

Then warm v3's prefix too. v3 sends the investigator through the global cross-Region profile,
which keeps its own cache, so a cold v3 task costs about $0.025 instead of about $0.014 and the
close shows v3 above v2. Two tasks are enough:

```bash
V="--target runtime --stack module13-demo --harness v3-routed --summary"
warm3() { python -m module13 task run ${=V} --tenant bluefin-logistics \
  --ticket T-BILL-DUP-2 --customer $1; }
warm3 1
warm3 2
```

Check: the third v2 run and the second v3 run print `cache_hit_ratio` above 0.85. Start beat 3 within 50 minutes of
this (the shared checkpoints live one hour and every hit renews them).

**Step 3.** Connection check (reads the stack outputs and prints beat 1 with `[LIVE]` in its header; no
model calls):

```bash
python demos/module13_demo.py --stack module13-demo --section 1 --no-pause
```

**Step 4.** Clear the screen (`clear`) and start the run. **Run the whole demo in one process** so later
beats reuse the earlier tasks (beat 6 then runs no new tasks and AgentCore's spans have
already arrived):

```bash
python demos/module13_demo.py --stack module13-demo --approve
```

The driver stops at every `Press Enter ...`. The steps below follow those stops.

---

## 3. The run

Each step: what to do, what the screen shows, what to say, and a note on what matters.
Numbers are from the live runs on 2026-12-07; yours will differ in the last digits.

### Beat 1: the hook (1.5 minutes)

**Step 1.1.** Start the driver (command above).
- **Screen:** banner "HOOK: THE INVOICE IS 3 TO 10 TIMES THE DESIGN ESTIMATE", panel "The task we follow".
- **Say (bridge from the series):** "So far in the series we've built the DevOps Companion. For
  cost we use the chapter's own example, a customer-support agent, because its tasks have a right
  answer we can check by code, and that is what lets us measure cost per *resolved* task.
  Everything here applies to the Companion unchanged."
- **Say:** "Our support agent gets one question: I was charged twice. To answer it, it looks up the
  account, compares the invoice with the processor's charges, reads the processor's events and the
  refund policy, then refunds the duplicate. One question becomes a loop of model calls, and every
  call resends everything before it. That is why the invoice surprises teams: they priced a request,
  and they are paying for a task."
- **Presenter note:** The unit is the whole point of the module. Name it now: cost per *resolved*
  task. Everything later is measured in it.
- **Enter.**

### Beat 2: measure the task, not the request (3.5 minutes)

**Step 2.1.** The v1 task runs live (about 30 seconds; the screen shows `LIVE AWS CALL: v1-baseline`).
- **Say while it runs:** "This is AgentCore Runtime: each task gets its own isolated session, and we
  pay for the time it is active. The harness, v1, is our launch version: prompts, tools and model
  settings, versioned together."
- **Screen:** table "One task, one record (EMF, namespace Agentic/UnitEconomics)".
- **Point to:** Outcome `resolved`; Turns 5; the four token rows; Cache hit ratio **0%**; Cost about **$0.066**.
- **Say:** "One record per task, written as CloudWatch embedded metrics: tokens by kind, turns,
  seconds, cost, and whether it was resolved."

**Step 2.2.** Same screen, table "Every model call in the task", then the panel "Definition of resolved".
- **Point to:** the Cache write column (thousands on every investigator call) and Cache read (zero).
- **Say:** "Caching is on, and it never pays off: a clock at the top of the system prompt changes the
  prefix on every call, so every call writes the cache and nothing reads it. Nothing errors. You only
  see it if you measure per call, per task."
- **Say (panel):** "Resolved is checked by code against what the tools actually did: one refund, of
  the duplicate, for the exact amount. Failed tasks stay in the numerator."
- **Presenter note:** This is where trust is won. The definition of resolved is deterministic, not a
  model's opinion, so every later number is honest.

**Step 2.3 (browser, optional, 1 minute).** Switch to AgentCore Observability, open the newest v1 trace.
- **Point to:** the agent span, the loop cycles, a model span's token counts.
- **Say:** "The same task in AgentCore Observability, with no extra code: ADOT ships the spans."
- Then the CloudWatch dashboard: "Cost per resolved task by harness version, from those records."
- **Back to the terminal, Enter.**

### Beat 3: fewer tokens and prompt caching (3 minutes)

**Step 3.1.** Table "What changed between v1 and v2".
- **Point to:** Clock (date in the user message), Tool order (sorted), Cache checkpoints (tools 1h,
  system 1h, history 5m), result ceiling, maxTokens.
- **Say:** "Four settings, no new code: stable prefix first, then cache checkpoints after the tools,
  the system prompt and the history. For Sonnet 5.5, Bedrock bills a cache read at 5% of the input price."
- The driver runs v1 again and then v2 (about a minute; talk through the settings meanwhile).

**Step 3.2.** v2's call table, then "Same task, same answer quality".
- **Point to:** Cache read on every call; in the comparison, Cache hit **89%**, Cost **$0.016**, vs first **25%**.
- **Say:** "Same five turns, same refund, same reply, at a quarter of the cost. That is the cheapest
  optimization there is, and it is pure Bedrock."
- **Presenter note:** If anyone asks "why not just a cheaper model?": this is the step that costs
  nothing in quality. Routing comes next and has to earn its place.
- Optional: `python -m module13 athena query --stack module13-demo` in a second terminal: "the same
  cost from Bedrock's invocation logs, a second source of truth."
- **Enter.**

### Beat 4: route work to the right model (6.5 minutes)

**Step 4.1.** Table "Pre-run evaluation eval-triage-..." and the note under it.
- **Point to:** incumbent Sonnet 40/40 at about $1.13 per 1,000; baseten gpt-oss-120b and haiku 40/40
  at about $0.06; **decision** 40/40 at about **$0.01**, p50 about **130 ms**; all ADMIT.
- **Say:** "Triage is the highest-volume step: one small call per ticket. We replayed forty golden
  tickets on Sonnet and on three cheaper options: gpt-oss on Baseten, Claude Haiku on Bedrock, and
  Baseten's decision model. They all pass. But triage is sorting, not writing, and the decision model
  is built for sorting: it answers 'which queue?' with probabilities, at a sixth of Haiku's price and
  in about a hundred milliseconds. So v3 sends triage there."
- **Presenter note (Baseten's value):** This is the step where a partner does something Bedrock
  doesn't. Say that plainly, then say the gate, not a preference, made the call.

**Step 4.2.** The how-to evaluation, the rule line, and the note about generalists.
- **Point to:** "Rule: admit only when the 95% lower bound of the pass-rate difference is at least -5
  points and cost is at most 0.5x the incumbent's."
- **Say:** "This rule is the gate. Nobody's opinion moves traffic; the evaluation does. How-to answers
  need generated text, so two generalists pass there, gpt-oss on Baseten and Haiku on Bedrock, and they
  share one lane."
- **Enter** (rule diff).

**Step 4.3.** Two panels "Native gateway rule (create)", then **Enter** to approve; "approved; rules written".
- **Point to:** matchModels `m13-howto-small` and `m13-triage-small`, route to `baseten /
  openai/gpt-oss-120b`, fallback `bedrock / claude-haiku-5-5` on 429, 5XX, connection error, first
  byte over 4 s.
- **Say:** "The agent calls an alias. One native AgentCore Gateway rule decides who serves it: Baseten
  in front, Claude Haiku on Bedrock behind it, applied on the next request with no redeploy. The
  triage rule is the safety net under the decision model."
- **Presenter note (AWS value):** Gateway inference targets and rules make provider choice safe:
  fallback, a circuit breaker and one place to change routing.

**Step 4.4.** The driver runs v2, v3, and a how-to question on both (about 90 seconds).
- **Say while it runs:** "v3 also moves the investigation to Bedrock global cross-Region inference:
  the same Sonnet, about 9% cheaper per token, for workloads without a residency requirement."
- **Screen:** v3's call table, the line "Triage served by decision-models/baseten-elephant-9b-latest
  in ... ms", then two comparisons.
- **Point to:** the triage row (cost $0.0000); the investigator rows on `global.anthropic...`; billing
  dispute v3 about **$0.014** vs v2's **$0.016**; how-to v3 about **4%** of v2.
- **Say:** "Triage now costs a hundredth of a cent. On a billing dispute the saving is small, because
  triage is a sliver of an investigation. On a how-to question the whole task moves to the small-model
  lane and costs a few percent of v2. Across the real mix, that is where routing pays."
- If the line says `fell back: decision model: ...`: "and that is the fallback working" (see
  `FALLBACK_GUIDE.md`).
- **Enter** (owning a model).

**Step 4.5.** Panel "Trained on Modal, outside the AWS account" and "The training run's own report".
- **Point to:** 980 synthetic tickets, one L4, 12 minutes, about $0.19; golden set base **97.5%**, tuned **100%**.
- **Say:** "Sometimes you need to own the model: control, portability, weights in your own account, or
  a step no hosted model does well. Here is what that takes. Modal ran the fine-tune: one Python function on one GPU, billed by the second, no cluster. It
  read only synthetic tickets from our bucket and wrote the weights back through an OIDC role, so
  Modal holds no AWS keys."
- **Presenter note (Modal's value):** No GPU capacity planning, no cluster, cents of compute, and a
  one-command rerun (`python -m module13 tuned train`). Say clearly that Modal runs outside the AWS
  account and saw synthetic data only. If asked about SageMaker: it can train this too; Modal's draw
  is iteration speed for the team.

**Step 4.6.** "The same gate, same golden set".
- **Point to:** tuned 40/40, ADMIT, p50 about **285 ms** against Sonnet's about **755 ms**.
- **Say:** "Bedrock Custom Model Import serves those weights: no instances, scales to zero, and it
  sits under the same IAM, tags and budgets as everything else. The same gate admits it, at under a
  third of Sonnet's latency."

**Step 4.7.** "Per-token models vs one tuned copy billed by the minute".
- **Point to:** "Tuned model is cheaper above": about 2 a second against Sonnet, about 40 against the
  generalists, and for the decision model about 130 a second, beyond what one copy serves (80).
- **Say:** "Be honest about price: the imported model bills per active minute, not per token. It beats
  the per-token generalists above about forty triage a second, but the purpose-built classifier is
  cheaper at any volume one copy can handle. So you own a model for control and portability, not to
  beat the classifier on price. Same gate either way."
- **Presenter note:** This is the credibility moment for FinOps people: the demo says where its own
  fine-tuned model loses.
- **Enter** (v3-tuned task).

**Step 4.8.** The demo task on v3-tuned; "Triage served by bedrock-import/m13-triage-qwen3-4b in ... ms".
- **Say:** "Same task, triage on our own model. If it is ever unavailable, v3-tuned falls back to the
  v3 gateway route. Everything else in the task is unchanged."
- If the line says `fell back: tuned model: ...`: "and that is the fallback working" (the model was
  cold; see `FALLBACK_GUIDE.md`).
- **Enter.**

### Beat 5: govern cost as the system grows (4 minutes)

**Step 5.1.** "Cost per resolved task by day, from the task records (seeded traffic)".
- **Point to:** the step down on the v2 days and again on the v3 days.
- **Say:** "Days of real traffic: cost per resolved task by day as the harness changes underneath.
  The surge day is one tenant sending three times its volume of disputes that cannot be resolved yet."

**Step 5.2.** "AWS Cost Explorer, daily cost by service".
- **Say:** "The same spend on the bill, by service. Because every model call goes through application
  inference profiles that carry our tags, the bill can be cut by agent role and tenant tier. The bill
  tells us what we spent; our task records tell us what we got for it."
- **Presenter note:** Optional: switch to the Cost Explorer tab to show the tag filter live.

**Step 5.3.** "AWS-native guards on the same spend".
- **Point to:** the account AI budget, the agent-role AI budget, the workload budget, the anomaly monitor.
- **Say:** "Four guards watch it: an AI cost budget for the account, one for this agent's IAM role
  alone, a workload budget on the tag, and Cost Anomaly Detection. In an Organizations setup the
  account budget can also block new Bedrock spend at 100 percent."
- **Enter** (release gate).

**Step 5.4.** "Experiment m13-release-gate: latest run per harness".
- **Point to:** v2-cached, v3-routed, v3-tuned **Passed**; v1-baseline and v2-regressed **Failed**.
- **Say:** "Budgets catch spend after the fact. This is before: a CloudWatch Omni experiment runs six
  fixed tasks on every candidate harness, scored by code (within its cost budget, and resolved), and
  compares with the last passing run. In a pipeline the step exits non-zero on Failed."
- **Enter** (circuit breaker).

**Step 5.5.** Panel "A bad release, on the real model", the live run (about 40 seconds), then "TaskBudget (guide Listing 6)".
- **Say while it runs:** "Say the bad release ships anyway. One tool now returns the account's whole
  ledger, about eleven thousand tokens, and the same change dropped the result ceiling, so every later
  call re-reads it."
- **Point to:** Outcome `budget_exceeded`, Tripped on `max_input_tokens`, turns and tokens against limits.
- **Say:** "Without a budget this task still resolves, at five times the cost, and nothing alerts. With
  a budget set from our own history, it stops at turn three, hands off to a person, and the dashboard
  counts it. A quiet regression becomes a loud one."
- **Enter.**

### Beat 6: close (1.5 minutes)

**Step 6.1.** "The demo task, resolved at every step" and "AgentCore agent cost visibility" (preview).
- **Point to:** vs first 100% / 25% / 22%; Difference about 0.0% on every row.
- **Say:** "The same task at every step, all resolved, v3 at about a fifth of v1. And AgentCore agent
  cost visibility, in preview, matches our records to the cent, so you can start with the native view."

**Step 6.2.** "Cost per resolved task across the mix" and "AgentCore Evaluations: mean score by day".
- **Say:** "Across the whole mix of traffic, cost per resolved task fell at each release, and the
  online evaluation scores stayed in the same band. We bought the savings without buying worse answers."
- **Close:** "Measure cost per resolved task, cut it in gated steps, and let AWS-native guards watch
  it. Bedrock and AgentCore do the heavy lifting, and the gate picks the best tool for each step, from
  Bedrock or from AWS Marketplace: here a Baseten classifier for triage, generalists for answers, and
  a Modal-trained model when you need your own. Deploy the sample in a non-production
  account and try it on one real task."

---

## 4. Reset between runs

| What | Why | Command |
|---|---|---|
| Routing rules and approvals | Beat 4 approves live; with rules already there the diff shows 0 changes | `python -m module13 demo reset --stack module13-demo --yes` |
| v2 cache warm | Beat 3 needs the shared prefix (one hour) | the three warm-up tasks in section 2 |
| Tuned model warm | Scales to zero after 5 idle minutes; a cold start takes up to about 2 minutes | automatic at the start of beat 4; by hand `python -m module13 tuned warm --stack module13-demo --yes` |
| Release gate table | Shows the latest run per harness; demo runs do not change it | nothing (re-run the four gates only after a harness change) |
| Demo task records | Live runs are tagged `run_id=demo`; the history tables read only seeded runs | nothing |
| Evaluations by day | Beat 6 shows complete UTC days only, so today's demo runs (including the bad release) never appear | nothing |

**After the last run of the day:** if seeding days on v3 are still scheduled, put the routes back
(`demo reset` prints a reminder):

```bash
python -m module13 route approve --use-case triage --stack module13-demo
python -m module13 route approve --use-case howto  --stack module13-demo
```

Nothing else keeps running: the Runtime bills active sessions only, the imported model scales to
zero (storage $1.95 a month), Baseten's Model API bills per token, and Modal runs only when training.

## 5. If something goes wrong

`FALLBACK_GUIDE.md` has the full table. The three most likely:

- **A Runtime call hangs or fails:** re-run that section (`--section N`); if it fails again, run it
  offline (no `--stack`) and say so: the header reads `OFFLINE`.
- **v2 cache hit low in beat 3:** the prefix expired; run section 3 again (the first v2 call rewrites it).
- **v3-tuned falls back:** the model was cold; that is the fallback story. Warm it and re-run
  `--section 4 --part tuned-volume`.

Every section and part can be run on its own: `--section 1` to `6`, and `--part route | v3 | tuned |
tuned-train | tuned-volume` (section 4) or `bill | gate | breaker` (section 5). `--pace N` runs without
prompts (holds each screen N seconds), for an unattended rehearsal.
