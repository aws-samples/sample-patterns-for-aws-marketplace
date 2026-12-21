# Module 13 architecture diagrams (draw.io)

Polished versions of the three views in [../architecture.md](../architecture.md), drawn in draw.io
with the official AWS icons. They are made in Amazon Quick from the prompt below; update the prompt
when the architecture changes and run it again.

| File | What it shows |
|---|---|
| `module13-request-path.drawio`, `.png`, `.svg` | One support task: Runtime, Gateway rules, Bedrock, Baseten, the imported model, fallbacks |
| `module13-finetune-path.drawio`, `.png`, `.svg` | Synthetic data, Modal training by OIDC, the models bucket, Bedrock Custom Model Import, the gate |
| `module13-cost-governance.drawio`, `.png`, `.svg` | The per-task record, invocation logs and Athena, cost visibility, Evaluations, the Omni gate, Cost Explorer, budgets |

## Prompt

Attach: `module13/docs/architecture.md` and `module13/README.md`.

```text
Use the AWS architecture diagram skill (draw.io, official AWS Architecture Icons, layered layout with numbered flows).

Make three diagrams for "Module 13: Optimization and Scaling", an AWS sample in which one AI support agent gets cheaper per resolved task at every release while quality holds. Everything runs in ONE AWS account in us-east-1. Two AWS Marketplace partners (Baseten, Modal) sit OUTSIDE the AWS Cloud boundary.

For each diagram: canvas 16:9 at 1920x1080; export PNG at 2x scale, SVG, and the .drawio saved UNCOMPRESSED (plain XML, so it diffs in git). Use an "AWS Cloud" group containing a "Region us-east-1" group; partners in a separate group titled "AWS Marketplace partners (outside the AWS account)". Numbered flows are solid arrows with a numbered circle at the start; failure and fallback paths are dashed and unnumbered. Every component shows its service icon, a bold label and a one-line caption with the setting that matters. No account IDs, ARNs, hostnames, people's names or prices. Items marked (CLI) are created by the sample's command-line tool, not by Pulumi: show them with a small "CLI" badge.

READABILITY (these diagrams are shown full-slide and must read from the back of a room): at most 9 component boxes per diagram; every box at least 300x130 px on the 1920x1080 canvas; service label at least 20 px bold, caption at least 15 px and at most 8 words; numbered circles at least 34 px; arrow labels at least 14 px and at most 6 words. Leave the full step text to a single "Flow" legend strip along the bottom (at most one line per step). No more than 2 callouts. Merge minor components into a neighbour's caption rather than adding a box.

DIAGRAM 1: module13-request-path (title "One support task, end to end")
Components:
- Presenter (outside the cloud, left, generic user icon): "Demo driver", caption "the presenter's terminal".
- Inside the Region, one box with both the EventBridge Scheduler and AWS Lambda icons: "Seeder", caption "scheduled seeding days". Show the seeder ONCE only.
- Amazon Bedrock AgentCore Runtime: "m13_demo_support", caption "Strands support agent; harness v1 / v2 / v3 / v3-tuned; TaskBudget hook".
- Amazon Bedrock AgentCore Gateway: "m13-demo-inference", caption "model aliases m13-triage-small, m13-howto-small; native routing rules (CLI)".
- Amazon Bedrock: "Claude Sonnet 5.5, Claude Haiku 5.5", caption "via tagged inference profiles; prompt caching".
- Bedrock Custom Model Import (CLI): "m13-demo-triage-qwen3-4b-v1", caption "fine-tuned triage model; 1 Custom Model Unit; scales to zero".
- One box with the Amazon S3 and Amazon CloudWatch icons: "Per-task records", caption "task record, EMF metrics, ADOT spans".
- Partner (outside): "Baseten Model APIs", caption "decision model (System One) and gpt-oss-120b, per token".
Numbered flows (blue):
1. Demo driver -> Runtime: InvokeAgentRuntime, one task. (Seeder -> Runtime is the same call: draw it as a dashed, unnumbered arrow labelled "scheduled days".)
2. Runtime -> Baseten: triage on the decision model, called directly (v3).
3. Runtime -> Gateway -> Baseten: how-to answers; the rule routes the alias to gpt-oss-120b.
4. Runtime -> Bedrock: investigation on Claude Sonnet 5.5 (global profile in v3).
5. Runtime -> Custom Model Import: triage with InvokeModel (v3-tuned).
6. Runtime -> Per-task records: task record, EMF metrics, spans.
Dashed, unnumbered: Gateway -> Bedrock "fallback: Claude Haiku on 429, 5XX, slow first byte"; Runtime -> Gateway "triage fallback"; Custom Model Import -> Gateway "falls back to the v3 route".
Callouts (2): "Routing is earned: each step goes to what passed the golden-set gate at the best price; rule changes apply on the next request with no redeploy." and "Triage on a purpose-built classifier; answers on two providers, Baseten in front, Claude Haiku behind."

DIAGRAM 2: module13-finetune-path (title "A triage model trained for one job")
Components:
- Amazon Bedrock: "Claude Haiku 5.5", caption "writes 1,088 synthetic tickets, labels chosen first (CLI: tuned data)".
- Amazon S3: "Models bucket", caption "private, TLS-only; finetune/data/v1/ and models/triage-qwen3-4b/v1/".
- IAM role: "m13-demo-modal-trainer", caption "OIDC web identity; trusts one Modal workspace app; read finetune/, write models/".
- Partner (outside): "Modal", caption "app m13-demo-triage-finetune; LoRA on one L4 GPU, billed by the second; scores base and tuned, merges".
- Bedrock model import job (CLI): "tuned import", caption "copies weights to v1-bedrock/ with context capped".
- Bedrock Custom Model Import: "m13-demo-triage-qwen3-4b-v1", caption "import role limited to this account; per active minute".
- Evaluation gate (CLI): "route evaluate --candidate tuned", caption "40 golden tickets, same rule as every candidate".
- Amazon Bedrock AgentCore Runtime: "harness v3-tuned", caption "may invoke this one model".
- Partner (outside, faded/dashed border): "Baseten dedicated deployment (optional)", caption "vLLM on one L4, weights by Baseten's own OIDC role".
Numbered flows (green):
1. Bedrock (Haiku) -> Models bucket: train, validation and golden sets.
2. Modal -> IAM role: OIDC token exchange, no stored keys.
3. Modal <-> Models bucket: read the data, write merged weights and m13_report.json.
4. Models bucket -> import job: copy to v1-bedrock/.
5. Import job -> Custom Model Import: imported model (1 CMU).
6. Custom Model Import -> Evaluation gate: 40/40, admitted.
7. Evaluation gate -> Runtime: tunedModelArn set, harness v3-tuned uses it.
Dashed, unnumbered: Models bucket -> Baseten dedicated deployment "read-only OIDC role on models/".
Callouts (2): "Only synthetic tickets leave the account; Modal holds no AWS credentials." and "Own the model when you need to: control and portability, under your IAM and budgets; billed per active minute, so not the cheapest triage."

DIAGRAM 3: module13-cost-governance (title "The unit, the bill and the guards")
Components:
- Amazon Bedrock AgentCore Runtime: caption "TaskBudget hook stops a task before a call that would exceed its turn, token or time budget".
- Amazon CloudWatch: "Agentic/UnitEconomics", caption "metrics by harness, tier, task class; dashboard m13-demo-unit-economics".
- Amazon S3: "Data bucket", caption "tasks/ and invocation-logs/".
- Amazon Athena (with the Glue icon small): "Invocation-log view", caption "cost per resolved task, second source".
- One box with the AgentCore Observability and Evaluations icons: "Traces, cost and quality", caption "agent cost visibility (preview); online evaluations".
- Amazon CloudWatch (experiments): "m13-release-gate (CLI)", caption "six fixed tasks per candidate, scored by code; Passed or Failed".
- AWS Cost Explorer and AWS Data Exports (CUR 2.0): caption "spend by cost allocation tag from the inference profiles".
- AWS Budgets: "AI cost budgets (CLI): account daily, agent IAM role daily" and "workload monthly".
- AWS Cost Anomaly Detection with Amazon SNS: "Anomaly alerts", caption "monitor on tag Workload, to SNS".
Numbered flows (orange):
1. Runtime -> CloudWatch: one EMF record per task.
2. Runtime -> S3: task record.
3. Runtime -> S3: Bedrock invocation logs with task ID and harness in requestMetadata (CLI: logging enable).
4. S3 -> Glue/Athena: cost per resolved task from the logs.
5. Runtime -> Traces, cost and quality: spans, cost estimate, scores.
6. Omni experiment -> Runtime: run the candidate harness before release.
7. Runtime -> Cost Explorer: tagged Bedrock spend.
8. Cost Explorer -> Budgets and Anomaly alerts: alerts.
Dashed, unnumbered: Runtime -> CloudWatch "TaskBudgetExceeded: task stopped and handed to a person".
Callouts (2): "Before the release: the gate. During: TaskBudget. After: budgets and anomaly alerts." and "Partner spend (Baseten tokens, Modal GPU-seconds) is billed outside AWS."
```

Save to: `module13/docs/diagrams/` with the file names in the table above.
