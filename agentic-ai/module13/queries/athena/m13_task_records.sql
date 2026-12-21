-- External table over the task records the Runtime writes to s3://<data bucket>/tasks/dt=YYYY-MM-DD/<task_id>.json.
-- Created in the stack's Glue database by `python -m module13 athena install`, next to invocation_logs.
CREATE EXTERNAL TABLE IF NOT EXISTS `{{database}}`.`m13_task_records` (
  `task_id` string,
  `run_id` string,
  `tenant_id` string,
  `tenant_tier` string,
  `harness` string,
  `harness_version` string,
  `ticket_id` string,
  `task_class` string,
  `resolved` boolean,
  `outcome` string,
  `turns` int,
  `task_seconds` double,
  `mode` string,
  `started_at` string
)
PARTITIONED BY (`dt` string)
ROW FORMAT SERDE 'org.openx.data.jsonserde.JsonSerDe'
WITH SERDEPROPERTIES ('ignore.malformed.json' = 'true')
LOCATION 's3://{{data_bucket}}/tasks/'
TBLPROPERTIES (
  'projection.enabled' = 'true',
  'projection.dt.type' = 'date',
  'projection.dt.format' = 'yyyy-MM-dd',
  'projection.dt.range' = 'NOW-30DAYS,NOW',
  'storage.location.template' = 's3://{{data_bucket}}/tasks/dt=${dt}/'
)
