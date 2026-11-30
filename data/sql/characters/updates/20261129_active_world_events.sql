-- World events running right now, mirrored from the worldserver's in-memory
-- active game event list (a snapshot at startup, then the GameEventScript
-- start/stop hooks). The bridge reads it to answer "is the faire up?" and to
-- let idle chatter mention a running event; names come from acore_world.game_event.
CREATE TABLE IF NOT EXISTS `llm_chatter_active_events` (
    `event_id` SMALLINT UNSIGNED NOT NULL,
    `started_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`event_id`)
) ENGINE=InnoDB;
