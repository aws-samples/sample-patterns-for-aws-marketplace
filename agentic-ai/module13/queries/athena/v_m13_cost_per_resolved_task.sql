-- Cost per resolved task by harness version, priced from Bedrock model invocation logs.
-- Module 13 sends requestMetadata use_case = m13-<harness> and correlation_id = <task_id>.
-- Calls through an application inference profile log the profile ARN as modelId; {{profile_map}} maps each of
-- the stack's profile ARNs to the model it copies, and {{rates}} carries config/prices.json (USD per 1M tokens).
-- `python -m module13 athena install` renders both. Cache writes are priced at the five-minute rate (the log
-- does not carry the TTL). Baseten calls never reach bedrock-runtime, so they are not here; their cost is in
-- the Finout custom cost source.
CREATE OR REPLACE VIEW "{{database}}"."v_m13_cost_per_resolved_task" AS
WITH profiles (model_id, price_key) AS (VALUES {{profile_map}}),
rates (price_key, input_per_m, output_per_m, cache_read_per_m, cache_write_per_m) AS (VALUES {{rates}}),
calls AS (
  SELECT element_at(l.requestmetadata, 'correlation_id') AS task_id,
         element_at(l.requestmetadata, 'use_case') AS use_case,
         CAST(from_iso8601_timestamp(l."timestamp") AT TIME ZONE 'UTC' AS timestamp) AS request_time,
         COALESCE(p.price_key, l.modelid) AS price_key,
         COALESCE(l.input.inputtokencount, 0) AS input_tokens,
         COALESCE(l.output.outputtokencount, 0) AS output_tokens,
         COALESCE(l.input.cachereadinputtokencount, 0) AS cache_read_tokens,
         COALESCE(l.input.cachewriteinputtokencount, 0) AS cache_write_tokens
  FROM "{{database}}"."invocation_logs" l
  LEFT JOIN profiles p ON p.model_id = l.modelid
  WHERE l.requestid IS NOT NULL AND element_at(l.requestmetadata, 'use_case') LIKE 'm13-%'),
priced AS (
  SELECT c.*, (c.input_tokens * r.input_per_m + c.output_tokens * r.output_per_m
               + c.cache_read_tokens * r.cache_read_per_m + c.cache_write_tokens * r.cache_write_per_m) / 1e6 AS cost_usd
  FROM calls c LEFT JOIN rates r ON r.price_key = c.price_key),
task_cost AS (
  SELECT task_id, use_case, count(*) AS bedrock_calls,
         sum(input_tokens) AS input_tokens, sum(cache_read_tokens) AS cache_read_tokens,
         sum(cache_write_tokens) AS cache_write_tokens, sum(output_tokens) AS output_tokens,
         sum(cost_usd) AS bedrock_cost_usd, count_if(cost_usd IS NULL) AS unpriced_calls, min(request_time) AS first_call
  FROM priced GROUP BY 1, 2)
SELECT date_trunc('day', c.first_call) AS day,
       t.harness_version,
       c.use_case,
       t.tenant_tier,
       count(*) AS tasks,
       count_if(t.resolved) AS resolved_tasks,
       sum(c.unpriced_calls) AS unpriced_calls,
       sum(c.bedrock_cost_usd) AS bedrock_cost_usd,
       sum(c.bedrock_cost_usd) / NULLIF(count_if(t.resolved), 0) AS bedrock_cost_per_resolved_task,
       CAST(sum(c.cache_read_tokens) AS DOUBLE)
         / NULLIF(CAST(sum(c.input_tokens + c.cache_read_tokens + c.cache_write_tokens) AS DOUBLE), 0) AS cache_hit_ratio
FROM task_cost c
JOIN "{{database}}"."m13_task_records" t ON t.task_id = c.task_id AND t.mode = 'live'
GROUP BY 1, 2, 3, 4
