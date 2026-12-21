# Module 13 deck

A customer-safe deck for the module, made in Amazon Quick from the prompt below. Attach the three
diagram PNGs from `../diagrams/` first.

| File | What it is |
|---|---|
| `module13-optimization-and-scaling.pptx` | The deck, with speaker notes |
| `module13-optimization-and-scaling.pdf` | PDF export (GitLab previews it) |

## Prompt

Attach: `module13/docs/diagrams/module13-request-path.png`, `module13/docs/diagrams/module13-finetune-path.png`,
`module13/docs/diagrams/module13-cost-governance.png`, `module13/README.md`, `module13/docs/PRESENTER_GUIDE.md`.

```text
Use the AWS presentation skill (on-brand AWS template). Make an 11-slide 16:9 deck titled "Optimization and Scaling: cost per resolved task for AI agents", with speaker notes of 60 to 90 seconds on every slide. Export the .pptx as module13-optimization-and-scaling.pptx and a PDF as module13-optimization-and-scaling.pdf.

Audience: AWS customers' builders and their AWS account teams (solutions architects, ML platform leads, FinOps leads). Goal: they adopt the pattern (measure cost per resolved task, then optimize in gated steps) and deploy the sample in a non-production account.

Rules: customer-safe (no customer or person names, account IDs, ARNs, internal hostnames). Public list prices and the sample's own measured costs are fine and are the point. Use only the facts in this prompt and the attachments; do not invent figures. Be accurate about the partners: everything Baseten and Modal do in this sample also has an AWS path, and the deck must say so (see slide 7).

Slide 1. Title: "Optimization and Scaling: cost per resolved task for AI agents". Subtitle: "Amazon Bedrock AgentCore, with Baseten and Modal from AWS Marketplace".

Slide 2. The problem. Agent bills grow faster than usage. One customer question becomes a loop of model calls, and every call resends everything before it. Per-request metrics look fine while the cost of getting a task done doubles. Partner models add cost that never shows next to the AWS bill.

Slide 3. The unit: cost per resolved task. Resolved is checked by code against what the tools did (one refund, of the duplicate, for the exact amount), never by a model. Failed tasks stay in the numerator. One CloudWatch embedded-metrics record per task: tokens by kind, turns, seconds, cost, resolved.

Slide 4. The arc (a table, measured live on Claude Sonnet 5.5 through AgentCore Runtime):
- v1 baseline: $0.066 per task, cache hit 0% (a clock in the system prompt breaks every cache entry).
- v2 caching: $0.016, cache hit 89% (stable prefix, checkpoints after tools, system prompt and history; for Sonnet 5.5 a cache read costs 5% of the input price).
- v3 routing: $0.014 on the billing task (triage on Baseten's decision model, how-to answers on Baseten's gpt-oss through an AgentCore Gateway rule with Claude Haiku behind it, the investigation on Bedrock global cross-Region inference, about 9% cheaper per token); a how-to task costs about 4% of v2.
- v3-tuned: triage on a model fine-tuned for the job and owned by the customer, 285 ms median against 755 ms.
- Across the seeded traffic mix, cost per resolved task fell at each release while AgentCore Evaluations scores stayed in the same band.

Slide 5. Architecture: one support task. Use the request-path diagram. Key points: the agent calls a model alias; one native gateway rule decides who serves it, with fallback on 429, 5XX or a slow first byte; the rule applies on the next request with no redeploy.

Slide 6. Routing is earned. The gate: replay 40 golden tickets on the incumbent and each candidate through the same gateway; admit only if the 95% lower bound of the pass-rate difference is at least -5 points and the cost is at most half. Measured on 40 golden triage tickets: Claude Sonnet 5.5 $1.13 per 1,000 calls; gpt-oss-120b on Baseten and Claude Haiku 5.5 on Bedrock both 40/40 at about $0.06; Baseten's decision model (a purpose-built classifier on its System One API) 40/40 at about $0.01 with a 131 ms median. All admitted. Triage is a classification, so v3 sends it to the decision model, with a gateway rule (Baseten gpt-oss in front, Claude Haiku behind) as its fallback; how-to answers, which need generated text, use that rule directly.

Slide 7. Where the partners fit (be candid). Title: "Choice under one gate". Points: The AWS value is the mechanism: one evaluation gate, one gateway rule with fallback, one set of guards, applied to any provider. Bedrock can serve every step here (Claude Haiku passes the same gate; Bedrock also offers open-weight models such as gpt-oss; Bedrock Custom Model Import serves the tuned model). Baseten wins triage outright with a decision model, a purpose-built classifier Bedrock does not offer (about a sixth of Claude Haiku's price, about 130 ms), and adds a second, independent provider for generated answers, plus dedicated deployments for models and runtimes Bedrock does not host. Modal adds GPU training billed by the second with no cluster to run, reachable to your S3 by OIDC with no stored keys. Customers can procure both through AWS Marketplace (listings "Baseten" by Baseten and "Modal" by Modal). The gate decides, and re-decides when prices or models change.

Slide 8. Own the model when you need to. Use the fine-tune diagram. Claude Haiku wrote 1,088 synthetic tickets, split 980 for training and 108 held out for validation; Modal LoRA-tuned Qwen3-4B-Instruct on the 980 on one L4: about 12 minutes, about $0.19 of GPU. Golden set 97.5% (base) to 100% (tuned). Bedrock Custom Model Import serves it (1 Custom Model Unit, $0.0785 a minute while active, scales to zero). Price, candidly: cheaper per triage than Sonnet above about 2 requests a second and than the per-token generalists above about 40, but never cheaper than the decision model at what one copy serves (break-even about 130 a second, one copy measured 80). Present fine-tuning as owning the model (control, portability, weights in your account), not as the cheapest option.

Slide 9. Govern cost as the system grows. Use the cost-and-governance diagram. Before the release: a CloudWatch Omni experiment runs six fixed tasks on each candidate harness, scored by code (the launch harness and a bad release fail; v2, v3 and v3-tuned pass). During: TaskBudget, set from history (p99 x 1.5), stops a bad release at turn 3; without it, that release resolves at 5x the cost and nothing alerts. After: Cost Explorer by cost allocation tag (application inference profiles carry the tags), AI cost budgets for the account and for one agent's IAM role, a workload budget and Cost Anomaly Detection. AgentCore agent cost visibility matched the per-task records to the cent.

Slide 10. Get started. Prerequisites: an isolated non-production AWS account (Bedrock invocation logging is account-wide), us-east-1, Python 3.13, Pulumi, AWS CLI v2; optional Baseten and Modal accounts. Repository: https://github.com/aws-samples/sample-patterns-for-aws-marketplace (folder agentic-ai/module13). Commands: "python demos/module13_demo.py" (runs offline, no account); "pulumi up", then "python -m module13 image build --set-config --yes", then "pulumi up" again; "python demos/module13_demo.py --stack <stack>" to run live. Teardown: "python -m module13 teardown --stack <stack> --yes".

Slide 11. Call to action: "Measure cost per resolved task first. Then cut it in gated steps: caching, then the right model for each step, from Bedrock or AWS Marketplace. Deploy the sample in a non-production account and run one real task through it."

Feature names (use exactly): "AgentCore Gateway rules with model fallback"; "AI cost budgets" (part of AI cost governance in AWS Billing and Cost Management; blocking Bedrock spend needs an account-level budget in an AWS Organizations management account); "CloudWatch Omni agent experiments"; "AgentCore agent cost visibility (preview)". Mark agent cost visibility as preview wherever it appears.

Speaker notes: presenter voice ("we"), one clear point per slide; on slide 7 say plainly that the partners are optional and why a customer would still choose them.
```

Save to: `module13/docs/deck/module13-optimization-and-scaling.pptx` and `module13/docs/deck/module13-optimization-and-scaling.pdf`.
