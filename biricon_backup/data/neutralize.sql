-- A neutralised copy must never write into the repository of the original
-- and must never act with the identity of the original towards the cloud.
UPDATE biricon_backup_plan SET active = false;
UPDATE biricon_backup_cloud_account SET state = 'neu', instance_uid = NULL, key_id = NULL;
UPDATE biricon_backup_destination SET secret_enc = NULL;
INSERT INTO ir_config_parameter (key, value)
VALUES ('biricon_backup.neutralisiert', '1')
ON CONFLICT (key) DO UPDATE SET value = '1';
-- Enterprise: a neutralised copy must not report to the vendor with the
-- subscription code of the original (the standard neutralisation switches
-- the update notification cron off but keeps the code). The expiration date
-- is left alone.
DELETE FROM ir_config_parameter WHERE key = 'database.enterprise_code';
