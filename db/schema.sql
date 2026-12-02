CREATE TABLE agents (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text NOT NULL,
    system_prompt text NOT NULL,
    voice         text NOT NULL,           -- Cartesia voice id
    model         text NOT NULL,           -- Groq model id
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE calls (
    id                 uuid PRIMARY KEY,
    agent_id           uuid NOT NULL REFERENCES agents(id),
    room_name          text NOT NULL UNIQUE,
    customer_identity  text NOT NULL,
    status             text NOT NULL DEFAULT 'created'
                       CHECK (status IN ('created', 'active', 'ended', 'failed')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    -- LiveKit's joined_at_ms for the customer. This is t=0 for the 30-second rule.
    customer_joined_at timestamptz,
    ended_at           timestamptz,
    end_reason         text
);
CREATE INDEX calls_status_idx ON calls (status, created_at DESC);

-- One row per committed conversation item. Agent rows hold only text that was played.
CREATE TABLE transcript_segments (
    call_id     uuid NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    id          text NOT NULL,             -- LiveKit chat item id: makes re-sends harmless
    speaker     text NOT NULL CHECK (speaker IN ('agent', 'user')),
    text        text NOT NULL,
    started_at  timestamptz NOT NULL,      -- when audio started, not when text was generated
    ended_at    timestamptz NOT NULL,
    interrupted boolean NOT NULL DEFAULT false,
    PRIMARY KEY (call_id, id),
    CHECK (ended_at >= started_at)
);

-- Absolute wall-clock marks for one turn. Durations are derived when read.
CREATE TABLE turn_latencies (
    call_id            uuid NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    turn_id            text NOT NULL,
    user_stopped_at    timestamptz,
    stt_final_at       timestamptz,
    llm_started_at     timestamptz,
    llm_first_token_at timestamptz,
    tts_first_audio_at timestamptz,
    audio_published_at timestamptz,
    PRIMARY KEY (call_id, turn_id)
);

-- The queue. call_id as primary key means one job per call, however often it is enqueued.
CREATE TABLE compliance_jobs (
    call_id      uuid PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
    status       text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts     int NOT NULL DEFAULT 0,
    max_attempts int NOT NULL DEFAULT 4,
    run_after    timestamptz NOT NULL DEFAULT now(),
    lease_token  uuid,                     -- changes on every claim: a stale worker cannot write
    locked_until timestamptz,
    last_error   text,
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX compliance_jobs_ready_idx ON compliance_jobs (run_after)
    WHERE status IN ('pending', 'processing');

-- One row per rule per call: a retry updates its row and cannot add a second one.
CREATE TABLE compliance_results (
    call_id        uuid NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    rule           text NOT NULL CHECK (rule IN ('recording_disclosure', 'no_refund_promise')),
    passed         boolean NOT NULL,
    offending_line text,
    details        jsonb NOT NULL DEFAULT '{}',
    checked_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (call_id, rule)
);
