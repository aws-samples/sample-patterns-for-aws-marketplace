# Module 13 architecture

Three views of what the Pulumi program (`infrastructure/pulumi/__main__.py`) and the operator CLI
(`python -m module13 ...`) build in one isolated demo account in us-east-1. Names are the stack's
resource names with the `m13-demo` prefix. Items marked *(CLI)* are created by a command, not by
Pulumi, because no provider supports them yet (gateway routing rules, model import, AI cost budgets,
the Omni experiment) or because they are account settings (invocation logging, Transaction Search).

## 1. The request path: one support task

```mermaid
flowchart LR
  D["Demo driver or seeder Lambda<br/>(EventBridge Scheduler)"]
  subgraph ACCT["AWS account, us-east-1"]
    R["AgentCore Runtime<br/>m13_demo_support<br/>Strands agent, harness v1 / v2 / v3 / v3-tuned<br/>TaskBudget hook"]
    G["AgentCore Gateway<br/>m13-demo-inference<br/>aliases m13-triage-small, m13-howto-small"]
    RULES["Gateway routing rules (CLI)<br/>route approve"]
    BT["Gateway target bedrock<br/>/v1/messages"]
    P["Application inference profiles<br/>investigator and triage per tier<br/>us. and global. Claude Sonnet 5.5"]
    B["Amazon Bedrock<br/>Claude Sonnet 5.5, Claude Haiku 5.5<br/>prompt caching"]
    CMI["Bedrock Custom Model Import (CLI)<br/>m13-demo-triage-qwen3-4b-v1<br/>1 CMU, scales to zero"]
    TV["AgentCore token vault<br/>Baseten API key"]
    S3["Data bucket<br/>tasks/"]
    CW["CloudWatch Logs<br/>unit-economics (EMF)<br/>Runtime spans (ADOT)"]
  end
  BS["Baseten Model APIs<br/>openai/gpt-oss-120b"]
  BD["Baseten decision model<br/>System One API<br/>baseten-elephant-9b"]
  SM["Secrets Manager<br/>Baseten API key"]
  D -->|"1 InvokeAgentRuntime"| R
  R -->|"2a triage v1, v2"| P
  R -->|"2b triage, v3 (direct)"| BD
  R -->|"2d how-to, v3"| G
  R -.->|"key"| SM
  BD -.->|"fallback: triage alias"| G
  R -->|"2c triage, v3-tuned (InvokeModel)"| CMI
  G --- RULES
  G -->|"3 rule: route to baseten"| BS
  G -.->|"3f fallback on 429, 5XX, first byte over 4 s"| BT
  BT -.-> B
  G -.->|"API key"| TV
  R -->|"4 investigation (Converse)"| P
  P --> B
  R -->|"5 task record"| S3
  R -->|"6 EMF record, spans"| CW
  CMI -.->|"fallback: v3 gateway route"| G
```

1. The demo driver (on stage) or the seeder Lambda (scheduled seeding days) invokes the Runtime once
   per task with the harness name, tenant and ticket.
2. Triage, by harness: v1 and v2 call Claude Sonnet 5.5 through the triage application inference
   profile; v3 calls Baseten's decision model directly (System One API, not a gateway route; key from
   Secrets Manager) and falls back to the gateway alias `m13-triage-small`; how-to answers call the
   alias `m13-howto-small`; v3-tuned calls the imported model with InvokeModel and falls back to the
   gateway alias.
3. A native gateway rule written by `route approve` sends the alias to Baseten's `openai/gpt-oss-120b`,
   with Claude Haiku 5.5 on the Bedrock target as the fallback. The gateway reads Baseten's key from the
   AgentCore token vault; the Runtime never sees it.
4. The investigator calls Claude Sonnet 5.5 with Converse through the investigator profile for the
   tenant's tier (`us.` for v1 and v2, `global.` for v3), with cache checkpoints after the tools, the
   system prompt and the history.
5. Every task writes one record to the data bucket (`tasks/`).
6. Every task writes one EMF record (namespace `Agentic/UnitEconomics`), and ADOT sends the agent,
   model and tool spans to the Runtime's log group for AgentCore Observability and Evaluations.

## 2. The fine-tune path: a triage model trained for one job

```mermaid
flowchart LR
  subgraph ACCT["AWS account, us-east-1"]
    H["Claude Haiku 5.5 on Bedrock<br/>tuned data (CLI)<br/>1,088 synthetic tickets"]
    MB["Models bucket<br/>finetune/data/v1/<br/>models/triage-qwen3-4b/v1/"]
    TR["IAM role m13-demo-modal-trainer<br/>OIDC: one Modal workspace app<br/>read finetune/, write models/"]
    IR["IAM role m13-demo-bedrock-import<br/>this account's import jobs<br/>read models/*-bedrock/"]
    IJ["Bedrock model import job (CLI)<br/>tuned import"]
    CMI["Imported model<br/>m13-demo-triage-qwen3-4b-v1"]
    GATE["Routing evaluation (CLI)<br/>route evaluate --candidate tuned<br/>40 golden tickets"]
    R["AgentCore Runtime<br/>harness v3-tuned<br/>tunedModelArn"]
  end
  M["Modal (outside AWS)<br/>app m13-demo-triage-finetune<br/>LoRA on one L4, merge, score"]
  BD["Baseten dedicated deployment<br/>(optional, vLLM on L4)"]
  H -->|"1 write train, validation, golden"| MB
  M -->|"2 assume with OIDC token"| TR
  TR -->|"3 read data, write merged weights<br/>and m13_report.json"| MB
  MB -->|"4 copy to v1-bedrock/, context capped"| IJ
  IJ --- IR
  IJ -->|"5 import"| CMI
  CMI -->|"6 score on the gate"| GATE
  GATE -->|"7 admitted: set tunedModelArn, pulumi up"| R
  MB -.->|"OIDC weights role, read models/"| BD
```

1. `python -m module13 tuned data` asks Claude Haiku on Bedrock for synthetic tickets whose labels are
   chosen before the text is written, drops duplicates and anything in the golden set, and uploads
   train, validation and golden JSONL.
2. `python -m module13 tuned train` runs the Modal app. Modal exchanges its OIDC token for the trainer
   role, which trusts only this workspace's fine-tune app; no AWS key is stored at Modal.
3. The job reads the data, LoRA-tunes Qwen3-4B-Instruct-2507 on one L4, scores the base and tuned models
   on the golden and validation sets, merges the adapter and writes the weights and a report.
4. `python -m module13 tuned import` copies the weights server-side to `v1-bedrock/` with the context
   length capped (it sizes the model at 1 Custom Model Unit).
5. A Bedrock model import job, using a role Bedrock can assume only for this account's import jobs,
   creates the imported model.
6. The same routing evaluation that admitted Baseten scores the tuned model on the 40 golden tickets.
7. Once admitted, `--set-config` and `pulumi up` give the Runtime permission to invoke that one model,
   and harness v3-tuned uses it.

The dashed path is the alternative host: a Baseten dedicated deployment mirrors the same weights with
its own OIDC role (read-only on `models/`). It needs Baseten to enable custom deployments for the org.

## 3. Cost and governance: the unit, the bill and the guards

```mermaid
flowchart LR
  subgraph ACCT["AWS account, us-east-1"]
    R["AgentCore Runtime<br/>TaskBudget hook<br/>(turns, input tokens, seconds)"]
    EMF["CloudWatch metrics<br/>Agentic/UnitEconomics<br/>dashboard m13-demo-unit-economics"]
    S3["Data bucket<br/>tasks/, invocation-logs/"]
    ATH["Glue m13_demo_analytics<br/>Athena m13-demo-analytics<br/>cost per resolved task view"]
    SP["Runtime spans with aws.cost.*<br/>AgentCore agent cost visibility (preview)"]
    EV["AgentCore Evaluations<br/>online config m13_demo_quality"]
    OMNI["CloudWatch Omni experiment (CLI)<br/>m13-release-gate<br/>6 fixed tasks per harness"]
    CE["Cost Explorer and CUR 2.0<br/>tags from application inference profiles"]
    AIB["AI cost budgets (CLI)<br/>account daily, agent IAM role daily"]
    BUD["AWS Budgets workload monthly<br/>Cost Anomaly Detection on tag Workload"]
    SNS["SNS topic finops"]
  end
  R -->|"1 one EMF record per task"| EMF
  R -->|"2 task record"| S3
  R -->|"3 invocation logs, requestMetadata (CLI: logging enable)"| S3
  S3 -->|"4 priced from prices.json"| ATH
  R -->|"5 spans"| SP
  SP --> EV
  OMNI -->|"6 run candidate harness, score by code"| R
  R -->|"7 tagged Bedrock spend"| CE
  CE --> AIB
  CE --> BUD
  BUD -->|"8 alerts"| SNS
  R -.->|"TaskBudgetExceeded: stop, hand to a person"| EMF
```

1. Each task's record (tokens by kind, turns, seconds, cost, resolved) becomes CloudWatch metrics by
   harness version, tenant tier and task class, and the dashboard divides cost by resolved tasks.
2. The same record lands in the data bucket for history and budgets (`budgets suggest`).
3. `logging enable` points the account's Bedrock invocation logging at the bucket (saving the previous
   setting); each call carries the task ID and harness in `requestMetadata`.
4. The Athena view prices the invocation logs per resolved task, a second source for the same cost.
5. ADOT spans carry AgentCore's own cost estimate (the Runtime records the model ID each profile copies,
   so the estimate can price it) and feed the online evaluation.
6. Before a release, the gate runs six fixed tasks on the candidate harness and reports results to the
   Omni experiment, which returns Passed or Failed against the last passing run.
7. Every Bedrock call goes through an application inference profile that carries the stack's tags, so
   Cost Explorer and the CUR split spend by agent role and tenant tier.
8. AI cost budgets (account and agent role), the workload budget and Cost Anomaly Detection alert on that
   spend.

Partner spend is billed outside AWS: Baseten's Model API by token (its billing API, read by the optional
Finout feed) and Modal by GPU-second for training runs.
