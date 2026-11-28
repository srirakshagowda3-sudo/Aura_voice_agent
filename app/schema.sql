CREATE TABLE IF NOT EXISTS businesses (
    id                   TEXT PRIMARY KEY,
    slug                 TEXT NOT NULL UNIQUE,
    name                 TEXT NOT NULL,
    timezone             TEXT NOT NULL,
    address              TEXT,
    slot_minutes         INTEGER NOT NULL DEFAULT 30,
    cancel_window_hours  INTEGER NOT NULL DEFAULT 2,
    greeting             TEXT,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff (
    id           TEXT PRIMARY KEY,
    business_id  TEXT NOT NULL REFERENCES businesses(id),
    name         TEXT NOT NULL,
    description  TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    UNIQUE (business_id, name),
    UNIQUE (id, business_id)
);

CREATE TABLE IF NOT EXISTS staff_hours (
    id           TEXT PRIMARY KEY,
    business_id  TEXT NOT NULL,
    staff_id     TEXT NOT NULL,
    weekday      INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    start_time   TEXT NOT NULL,
    end_time     TEXT NOT NULL,
    UNIQUE (staff_id, weekday),
    FOREIGN KEY (staff_id, business_id) REFERENCES staff(id, business_id)
);

CREATE TABLE IF NOT EXISTS services (
    id           TEXT PRIMARY KEY,
    business_id  TEXT NOT NULL,
    staff_id     TEXT NOT NULL,
    name         TEXT NOT NULL,
    price_text   TEXT NOT NULL,
    price_note   TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    UNIQUE (business_id, name),
    UNIQUE (id, business_id),
    FOREIGN KEY (staff_id, business_id) REFERENCES staff(id, business_id)
);

CREATE TABLE IF NOT EXISTS facts (
    id           TEXT PRIMARY KEY,
    business_id  TEXT NOT NULL REFERENCES businesses(id),
    kind         TEXT NOT NULL CHECK (kind IN ('faq', 'not_offered', 'no_info')),
    topic        TEXT NOT NULL,
    answer       TEXT
);

CREATE TABLE IF NOT EXISTS bookings (
    id              TEXT PRIMARY KEY,
    business_id     TEXT NOT NULL,
    staff_id        TEXT NOT NULL,
    service_id      TEXT NOT NULL,
    slot_start      TEXT NOT NULL,
    customer_name   TEXT NOT NULL,
    customer_phone  TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'confirmed'
                    CHECK (status IN ('confirmed', 'cancelled', 'done')),
    call_id         TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (staff_id, business_id)   REFERENCES staff(id, business_id),
    FOREIGN KEY (service_id, business_id) REFERENCES services(id, business_id)
);

-- The double-booking guarantee: one live booking per stylist per slot.
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_slot
    ON bookings (business_id, staff_id, slot_start)
    WHERE status <> 'cancelled';

CREATE INDEX IF NOT EXISTS ix_bookings_phone
    ON bookings (business_id, customer_phone);

CREATE TABLE IF NOT EXISTS calls (
    id           TEXT PRIMARY KEY,
    business_id  TEXT NOT NULL REFERENCES businesses(id),
    started_at   TEXT NOT NULL,
    ended_at     TEXT
);

CREATE TABLE IF NOT EXISTS call_events (
    id        TEXT PRIMARY KEY,
    call_id   TEXT NOT NULL REFERENCES calls(id),
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,
    payload   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_call_events_call ON call_events (call_id, ts);