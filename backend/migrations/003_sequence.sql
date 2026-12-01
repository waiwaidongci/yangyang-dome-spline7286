-- 连排求角：节目单、幕级定角账、获批曲线快照。
CREATE TABLE sequences (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    active_curve_run_id uuid NOT NULL REFERENCES runs(id),
    start_angle double precision NOT NULL CHECK (start_angle BETWEEN 0 AND 88),
    -- 最近一次连排规划的幕级结果（domain.sequencing.plan_sequence 的输出）。
    plan jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(plan) = 'array'),
    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE sequence_acts (
    sequence_id uuid NOT NULL REFERENCES sequences(id) ON DELETE CASCADE,
    sequence integer NOT NULL CHECK (sequence >= 0),
    target_cd_m2 double precision NOT NULL CHECK (target_cd_m2 BETWEEN 0 AND 120),
    step_limit_deg double precision NOT NULL CHECK (step_limit_deg > 0 AND step_limit_deg <= 360),
    -- 定角账：未定角时三列皆空；定角后角度与曲线成对入账，不可改写。
    fixed_angle double precision,
    fixed_curve_run_id uuid REFERENCES runs(id),
    fixed_at timestamptz,
    -- 领角时控制台面对的曲线，以及领角请求的幂等键（乱序补回/重试据此去重）。
    received_curve_run_id uuid REFERENCES runs(id),
    request_key text,
    -- 控制台实际领角时刻（断网离线期间排队，补回时保留原时间）。
    claimed_at timestamptz,
    PRIMARY KEY (sequence_id, sequence),
    CHECK ((fixed_angle IS NULL) = (fixed_curve_run_id IS NULL)),
    CHECK ((fixed_angle IS NULL) = (fixed_at IS NULL))
);
CREATE TABLE sequence_curves (
    -- 节目单引用过的每条获批曲线都留一份系数快照，断网/换曲线后仍可回读复算。
    sequence_id uuid NOT NULL REFERENCES sequences(id) ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES runs(id),
    degree integer NOT NULL CHECK (degree BETWEEN 1 AND 5),
    knots jsonb NOT NULL CHECK (jsonb_typeof(knots) = 'array'),
    coefficients jsonb NOT NULL CHECK (jsonb_typeof(coefficients) = 'array'),
    domain_left double precision NOT NULL,
    domain_right double precision NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sequence_id, run_id)
);
CREATE INDEX sequences_recent ON sequences (created_at DESC, id DESC);
-- 同一节目单内领角键唯一（仅约束已定角的幕），数据库层兜底重试去重。
CREATE UNIQUE INDEX sequence_acts_request_key
    ON sequence_acts (sequence_id, request_key)
    WHERE request_key IS NOT NULL;
