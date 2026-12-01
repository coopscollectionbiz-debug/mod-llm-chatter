-- Requested bot actions (LLMChatter.Actions.Enable).
--
-- The bridge writes one row per admitted whisper, party line or /say line
-- that it classified as an action request. Only typed fields are stored:
-- the worldserver chooses spells, items, targets and trade steps itself
-- and records the outcome. UNIQUE(event_id) makes a re-processed event a
-- no-op. llm_chatter_events.event_type gains 'bot_action_say'.
--
-- Additive and idempotent. Rollback: drop the table. The enum value may
-- stay; older binaries never produce it.

CREATE TABLE IF NOT EXISTS `llm_chatter_bot_actions` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `event_id` INT UNSIGNED NOT NULL,
    `requester_guid` INT UNSIGNED NOT NULL,
    `bot_guid` INT UNSIGNED NOT NULL,
    `audience` VARBINARY(512) NOT NULL,
    `channel` ENUM('whisper','party','say') NOT NULL DEFAULT 'whisper',
    `intent` ENUM('heal_requester','provide_supplies','provide_healthstone','open_portal','buff_requester') NOT NULL,
    `supplies` ENUM('none','food','water','both') NOT NULL DEFAULT 'none',
    `destination` VARCHAR(24) NOT NULL DEFAULT '',
    `buff` VARCHAR(24) NOT NULL DEFAULT '',
    `status` ENUM('pending','running','completed','failed','expired') NOT NULL DEFAULT 'pending',
    `outcome` VARCHAR(48) DEFAULT NULL,
    `created_at` DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    `expires_at` DATETIME(6) NOT NULL,
    `finished_at` DATETIME(6) DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `idx_action_event` (`event_id`),
    KEY `idx_action_pending` (`status`, `expires_at`)
) ENGINE=InnoDB;

-- Tables created by the first (whisper-only) version of this file.
SET @has_channel = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'llm_chatter_bot_actions'
    AND COLUMN_NAME = 'channel'
);
SET @sql = IF(
  @has_channel = 0,
  "ALTER TABLE `llm_chatter_bot_actions` ADD COLUMN `channel` ENUM('whisper','party','say') NOT NULL DEFAULT 'whisper' AFTER `audience`, ALGORITHM=INSTANT",
  'SELECT 1'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- Tables created by earlier drafts: widen intent, add destination and buff.
SET @has_destination = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'llm_chatter_bot_actions'
    AND COLUMN_NAME = 'destination'
);
SET @sql = IF(
  @has_destination = 0,
  "ALTER TABLE `llm_chatter_bot_actions` ADD COLUMN `destination` VARCHAR(24) NOT NULL DEFAULT '' AFTER `supplies`, ALGORITHM=INSTANT",
  'SELECT 1'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @intents = (
  SELECT COLUMN_TYPE FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'llm_chatter_bot_actions'
    AND COLUMN_NAME = 'intent'
);
SET @sql = IF(
  @intents LIKE '%''buff_requester''%',
  'SELECT 1',
  "ALTER TABLE `llm_chatter_bot_actions` MODIFY COLUMN `intent` ENUM('heal_requester','provide_supplies','provide_healthstone','open_portal','buff_requester') NOT NULL, ALGORITHM=INSTANT"
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SET @has_buff = (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'llm_chatter_bot_actions'
    AND COLUMN_NAME = 'buff'
);
SET @sql = IF(
  @has_buff = 0,
  "ALTER TABLE `llm_chatter_bot_actions` ADD COLUMN `buff` VARCHAR(24) NOT NULL DEFAULT '' AFTER `destination`, ALGORITHM=INSTANT",
  'SELECT 1'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- Append 'bot_action_say' to whatever event_type list this database has.
-- Appending an ENUM member (list stays under 256 values) is metadata-only;
-- ALGORITHM=INSTANT makes it fail loudly instead of ever rebuilding
-- llm_chatter_events during worldserver startup.
SET @event_types = (
  SELECT COLUMN_TYPE FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE()
    AND TABLE_NAME = 'llm_chatter_events'
    AND COLUMN_NAME = 'event_type'
);
SET @sql = IF(
  @event_types LIKE '%''bot_action_say''%',
  'SELECT 1',
  CONCAT('ALTER TABLE `llm_chatter_events` MODIFY COLUMN `event_type` ',
         REPLACE(@event_types, ')', ',''bot_action_say'')'), ' NOT NULL, ALGORITHM=INSTANT')
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
