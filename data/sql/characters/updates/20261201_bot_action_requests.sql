-- Requested bot actions (LLMChatter.Actions.Enable).
--
-- The bridge writes one row per admitted whisper that it classified as an
-- action request. Only typed fields are stored: the worldserver chooses
-- spells, items, targets and trade steps itself and records the outcome.
-- UNIQUE(event_id) makes a re-processed whisper event a no-op.
--
-- Additive and idempotent. Rollback: drop the table; older binaries never
-- read it.

CREATE TABLE IF NOT EXISTS `llm_chatter_bot_actions` (
    `id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
    `event_id` INT UNSIGNED NOT NULL,
    `requester_guid` INT UNSIGNED NOT NULL,
    `bot_guid` INT UNSIGNED NOT NULL,
    `audience` VARBINARY(512) NOT NULL,
    `intent` ENUM('heal_requester','provide_supplies') NOT NULL,
    `supplies` ENUM('none','food','water','both') NOT NULL DEFAULT 'none',
    `status` ENUM('pending','running','completed','failed','expired') NOT NULL DEFAULT 'pending',
    `outcome` VARCHAR(48) DEFAULT NULL,
    `created_at` DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    `expires_at` DATETIME(6) NOT NULL,
    `finished_at` DATETIME(6) DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `idx_action_event` (`event_id`),
    KEY `idx_action_pending` (`status`, `expires_at`)
) ENGINE=InnoDB;
