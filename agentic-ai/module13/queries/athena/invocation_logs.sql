-- External table over the Bedrock model invocation logs that `python -m module13 logging enable` sends to
-- s3://<data bucket>/<prefix>/AWSLogs/<account>/BedrockModelInvocationLogs/<region>/YYYY/MM/DD/HH/.
-- Only the fields the cost view needs: token counts by kind, the model (or application inference profile ARN)
-- and requestMetadata, where Module 13 puts use_case, correlation_id (the task ID) and run_id.
CREATE EXTERNAL TABLE IF NOT EXISTS `{{database}}`.`invocation_logs` (
  `timestamp` string,
  `requestid` string,
  `operation` string,
  `modelid` string,
  `requestmetadata` map<string,string>,
  `input` struct<inputtokencount:bigint,cachereadinputtokencount:bigint,cachewriteinputtokencount:bigint>,
  `output` struct<outputtokencount:bigint>
)
PARTITIONED BY (`log_region` string, `datehour` string)
ROW FORMAT SERDE 'org.openx.data.jsonserde.JsonSerDe'
WITH SERDEPROPERTIES ('case.insensitive' = 'true', 'ignore.malformed.json' = 'true')
LOCATION 's3://{{data_bucket}}/{{log_prefix}}/AWSLogs/{{account}}/BedrockModelInvocationLogs/'
TBLPROPERTIES (
  'projection.enabled' = 'true',
  'projection.log_region.type' = 'enum',
  'projection.log_region.values' = '{{region}}',
  'projection.datehour.type' = 'date',
  'projection.datehour.format' = 'yyyy/MM/dd/HH',
  'projection.datehour.range' = 'NOW-30DAYS,NOW',
  'projection.datehour.interval' = '1',
  'projection.datehour.interval.unit' = 'HOURS',
  'storage.location.template' = 's3://{{data_bucket}}/{{log_prefix}}/AWSLogs/{{account}}/BedrockModelInvocationLogs/${log_region}/${datehour}/'
)
