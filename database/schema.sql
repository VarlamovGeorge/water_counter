-- Cumulative readings in litres. TYPE 1 = cold water, TYPE 2 = hot water.
-- Node-RED writes local time as YYYY-MM-DDTHH:MM:SS.sssZ (legacy format).
CREATE TABLE IF NOT EXISTS WATER (
    ID INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
    DATE DATETIME,
    TYPE INTEGER,
    VALUE INTEGER
);

CREATE INDEX IF NOT EXISTS WATER_TYPE_DATE_ID ON WATER (TYPE, DATE, ID);

CREATE TABLE IF NOT EXISTS SUBSCRIBERS (
    ID INTEGER PRIMARY KEY NOT NULL,
    DATE TEXT
);

-- Only the most recently confirmed month is needed for each chat.
CREATE TABLE IF NOT EXISTS REMINDER_CONFIRMATIONS (
    CHAT_ID INTEGER PRIMARY KEY,
    PERIOD TEXT NOT NULL,
    MESSAGE_ID INTEGER  -- NULL for confirmations made before message tracking
);

-- Date of the last successful reminder in Moscow time (YYYY-MM-DD).
CREATE TABLE IF NOT EXISTS REMINDER_DELIVERIES (
    CHAT_ID INTEGER PRIMARY KEY,
    SENT_ON TEXT NOT NULL
);
