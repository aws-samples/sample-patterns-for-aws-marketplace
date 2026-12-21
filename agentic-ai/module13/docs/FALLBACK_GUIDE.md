# Module 13 fallback guide

Every live beat has a fallback that keeps the story intact. The offline driver
(`python demos/module13_demo.py --section N`, no `--stack`) is the universal
one: it runs the same code against deterministic stand-ins and says
`OFFLINE` in every header, so the audience is never misled.

| Symptom | Likely cause | Fallback, in order |
|---|---|---|
| `Module 13 demo stopped: ...` on a Runtime call, or a hang over 60 s | Runtime cold start, credentials expired, Bedrock throttling | 1. Rerun the section (sessions are per task). 2. Refresh credentials. 3. Run the same section offline and say so. 4. Play the recorded clip of that beat |
| v2 cache hit ratio low (under 0.6) in beat 3 | The one-hour shared prefix expired (no warm-up within the hour) | Rerun section 3: the first v2 call re-writes the prefix and the next task reads it. Explain that this is the five-minute versus one-hour trade-off from the guide |
| v1 shows cache reads | Something warmed an identical v1 prefix (should not happen: v1's tool order changes per task) | Point at the cache-write column: v1 still pays the write premium on every call |
| Beat 4: the `baseten` arm shows errors, or v3 triage fails with HTTP 4xx | Baseten key, quota (Basic tier: 15 requests per minute), or the gateway target path | 1. The rule's fallback to Bedrock serves the request (show `served_model` and the gateway log's `servedViaFallbackHop`): that is the resilience story. 2. Set `triageTransport=direct` and `pulumi up` (the Runtime calls Baseten directly). 3. Run section 4 offline |
| Beat 4: Baseten slow on the first call | Model API capacity or a dedicated deployment scaled to zero | The rule falls back to Bedrock after 4 s to the first byte. For a dedicated deployment, set a minimum of one replica on demo day |
| Beat 4: `no saved triage evaluation` | The pre-run evaluation is missing (for example after a store reset) | `python -m module13 route evaluate --use-case triage --candidate baseten --candidate haiku --stack ... --yes` takes about a minute and a few cents; or show the offline evaluation |
| Beat 4: approve fails with a validation error | Rule API change, or an alias with an unexpected rule | `python -m module13 route plan --stack ...` shows owned and foreign rules; `route reset` and retry. Fallback: the dry-run diff on screen is the point; run v3 offline |
| Beat 4: v3 triage shows `fell back: decision model: ...` | Baseten System One unreachable, rate-limited (unverified accounts: 15 requests a minute) or the key rotated | The fallback is the point: triage went to the gateway alias (Baseten gpt-oss, then Claude Haiku) and the task still resolves. Check the key in Secrets Manager (`<prefix>/baseten`) and Baseten status |
| Beat 4: v3-tuned triage shows `fell back: tuned model: ...` | The imported model was still cold (first call after 5 idle minutes can take up to about 2 minutes), or it was deleted | The fallback is the point: the task still resolves on the v3 route. Run `python -m module13 tuned warm --stack module13-demo --yes` and rerun the last part of section 4. If `tuned status` shows no model, re-import (about 15 minutes) or run section 4 offline |
| Beat 4: `The same gate` table missing | No saved tuned evaluation (`triage:tuned`) | `python -m module13 route evaluate --use-case triage --candidate tuned --stack ... --yes` (about 2 minutes; warm first) |
| Beat 5: Cost Explorer shows no tagged cost | Cost allocation tags count only from the day after activation, and Cost Explorer refreshes about once a day | The panel falls back to the whole (isolated) account and says so. The task-record table above it is live; the Athena view (`python -m module13 athena query`) prices the invocation logs |
| Beat 5: no anomaly to show | Cost Anomaly Detection needs about 10 days of history for a new monitor, and the demo spend is small | Show the monitor and its $2 alert threshold (the panel lists it), and the per-day table where the v3 step is visible. Say what it would catch: a release that multiplies cost per resolved task, as v2-regressed does |
| Beat 5: the budget does not trip | `config/budgets.json` in the deployed image is not the tightened one (billing_dispute `max_input_tokens` 40,000), or the Runtime image predates `v2-regressed` r2 | `python -m module13 task run --target runtime --stack module13-demo --harness v2-regressed --ticket T-BILL-DUP --summary` must show `budget_exceeded`; if not, rebuild the image. Offline it always trips |
| Beat 5: an AI cost budget shows no spend | Spend by IAM principal and by cost allocation tag reaches AWS Budgets up to 24 hours after activation; the account budget updates within minutes | Say so (the panel prints it). The account budget row is the live one. Activate tags at T minus 3 days so the history is there |
| Beat 5: release gate table empty or missing a harness | The experiment has no run under the current rule for that harness | `python -m module13 gate --stack module13-demo --harness v2-cached --yes` (about 2 minutes, $0.10), then `--harness v2-regressed` and `--harness v3-routed`. Run them at T minus 1, not on stage |
| Beat 5: a good release fails the gate | One case escalated (the frontier model escalates about one account question in ten) | The rule allows one unresolved case; rerun the gate once. A second failure is a real finding: open the run in Omni and the case's trace |
| Beat 6: AgentCore estimate shows `pending` | Spans not yet in the Runtime log group | Wait 30 seconds and rerun section 6, or open the trace in AgentCore Observability, which shows the same estimate per span |
| Bedrock throttling on stage | Shared account quota, or a burst of seeding traffic | Do not run `traffic run` on demo day. Use the recorded clip for the beat |
| The whole account is unavailable | Credentials, network | Run the full driver offline: `python demos/module13_demo.py` |

## Recording the clips

Record each live beat once on T minus 1 with the same commands as the run
guide. Keep the recordings out of the repository
(`module13/.local/` is git-ignored).
