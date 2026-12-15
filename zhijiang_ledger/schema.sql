-- ============================================================================
-- 枝江欠账本 (Zhijiang Ledger) - 独立 SQLite Schema (v1)
-- 与《枝江数据库》完全解耦：本库仅保存候选窗口、审核后的欠账条目、
-- 记账/催账证据时间线、还债成果及 Gemini 批次导入审计记录。
-- ============================================================================

-- 1. 从《枝江数据库》只读挖掘出来的候选上下文片段（供导出给 Gemini 网页版）
CREATE TABLE IF NOT EXISTS candidates (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_key       TEXT    NOT NULL UNIQUE,       -- bvid:page:bucket_start（天然幂等去重）
    bvid              TEXT    NOT NULL,
    page              INTEGER NOT NULL DEFAULT 1,
    pub_date          TEXT    NOT NULL,              -- YYYY-MM-DD
    up_name           TEXT    NOT NULL,              -- 所在直播间
    video_title       TEXT    NOT NULL DEFAULT '',
    scene_type        TEXT    NOT NULL DEFAULT 'unknown',
    hit_start_sec     REAL    NOT NULL,              -- 触发句起始秒
    window_start_sec  REAL    NOT NULL,              -- 截取上下文起始秒
    window_end_sec    REAL    NOT NULL,              -- 截取上下文结束秒
    primary_speaker   TEXT    NOT NULL DEFAULT '',   -- 触发句主发言人
    trigger_keywords  TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：命中的关键词
    category_hints    TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：粗筛推测的品类
    priority_score    INTEGER NOT NULL DEFAULT 0,    -- 优先级分（越高越像真记账）
    hit_text          TEXT    NOT NULL DEFAULT '',   -- 核心触发句拼接
    context_json      TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：[{t, speaker, text, is_hit}]
    extract_status    TEXT    NOT NULL DEFAULT 'pending', -- pending | exported | imported | skipped
    batch_name        TEXT    NOT NULL DEFAULT '',   -- 所属导出批次文件名
    llm_raw_json      TEXT    NOT NULL DEFAULT '',   -- Gemini 针对该条返回的原始 JSON
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_candidates_status_prio
    ON candidates (extract_status, priority_score DESC, pub_date DESC);

CREATE INDEX IF NOT EXISTS idx_candidates_bvid
    ON candidates (bvid, page, hit_start_sec);

CREATE INDEX IF NOT EXISTS idx_candidates_batch
    ON candidates (batch_name);


-- 2. 欠账主表（一笔账可对应多次被催/续账，也可对应多个还债成果）
CREATE TABLE IF NOT EXISTS ledger_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    members_json        TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：债务人列表，如 ["乃琳"] 或 ["嘉然","贝拉"]
    members_key         TEXT    NOT NULL DEFAULT '',   -- 排序后拼接键，如 "乃琳" / "嘉然+贝拉"
    category            TEXT    NOT NULL DEFAULT 'other', -- song | dance | game | cos_outfit | stream_plan | gift_benefit | other
    work_title          TEXT    NOT NULL,              -- 欠账事项/歌名/舞名/游戏名/企划名
    norm_title          TEXT    NOT NULL DEFAULT '',   -- 规范化小写去标点键（用于去重归并）
    work_aliases        TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：别名/版本说明
    status              TEXT    NOT NULL DEFAULT 'pending_review', -- pending_review | owed | in_progress | fulfilled | partial | cancelled | rejected
    promise_strength    TEXT    NOT NULL DEFAULT 'casual', -- firm | casual | tease
    first_promised_date TEXT    NOT NULL DEFAULT '',   -- 首次立账日期 YYYY-MM-DD
    last_mentioned_date TEXT    NOT NULL DEFAULT '',   -- 最近一次重提/催账日期 YYYY-MM-DD
    fulfilled_date      TEXT    NOT NULL DEFAULT '',   -- 还债日期（取最早已确认成果日期）
    summary             TEXT    NOT NULL DEFAULT '',   -- 一句话说明立账背景/承诺细节
    note                TEXT    NOT NULL DEFAULT '',   -- 人工补充备注
    tags_json           TEXT    NOT NULL DEFAULT '[]', -- 自定义标签（如 ["粤语版", "生日会", "双人合作"]）
    source_type         TEXT    NOT NULL DEFAULT 'gemini', -- gemini | manual | community
    confidence          REAL    NOT NULL DEFAULT 0.0,  -- LLM 置信度 0.0~1.0
    is_public           INTEGER NOT NULL DEFAULT 1,    -- 1=公开展示（且 status 不在 pending_review/rejected）
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_items_status_date
    ON ledger_items (status, first_promised_date DESC);

CREATE INDEX IF NOT EXISTS idx_items_cat_status
    ON ledger_items (category, status);

CREATE INDEX IF NOT EXISTS idx_items_members_norm
    ON ledger_items (members_key, norm_title);


-- 3. 记账 / 催账 / 进度证据表（1 对多，构成单笔欠账的完整时间线）
CREATE TABLE IF NOT EXISTS ledger_mentions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id           INTEGER NOT NULL REFERENCES ledger_items(id) ON DELETE CASCADE,
    candidate_id      INTEGER REFERENCES candidates(id) ON DELETE SET NULL,
    mention_type      TEXT    NOT NULL DEFAULT 'origin', -- origin（首次记账） | remind（催账/重提） | progress（透露进度）
    bvid              TEXT    NOT NULL DEFAULT '',
    page              INTEGER NOT NULL DEFAULT 1,
    start_sec         REAL    NOT NULL DEFAULT 0.0,
    end_sec           REAL    NOT NULL DEFAULT 0.0,
    pub_date          TEXT    NOT NULL DEFAULT '',
    up_name           TEXT    NOT NULL DEFAULT '',
    speaker_name      TEXT    NOT NULL DEFAULT '',
    video_title       TEXT    NOT NULL DEFAULT '',
    quote             TEXT    NOT NULL DEFAULT '',   -- 主播立账原话
    context_snapshot  TEXT    NOT NULL DEFAULT '[]', -- JSON 数组：前后上下文快照（脱离主库也可独立展示）
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_mentions_item
    ON ledger_mentions (item_id, pub_date ASC, start_sec ASC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_mentions_dedup
    ON ledger_mentions (item_id, bvid, page, CAST(start_sec AS INTEGER));


-- 4. 还债成果表（1 对多：支持挂正式翻唱/翻跳投稿、直播现场空降、高质量切片、动态等）
CREATE TABLE IF NOT EXISTS ledger_fulfillments (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id           INTEGER NOT NULL REFERENCES ledger_items(id) ON DELETE CASCADE,
    fulfill_type      TEXT    NOT NULL DEFAULT 'live_replay', -- official_video | live_replay | clip | post
    bvid              TEXT    NOT NULL DEFAULT '',
    page              INTEGER NOT NULL DEFAULT 1,
    start_sec         REAL    NOT NULL DEFAULT 0.0,
    url               TEXT    NOT NULL DEFAULT '',   -- 可选：非 B 站链接或直达链接
    title             TEXT    NOT NULL DEFAULT '',
    pub_date          TEXT    NOT NULL DEFAULT '',
    note              TEXT    NOT NULL DEFAULT '',   -- 如 "2026生日会完整版" / "直播清唱副歌"
    match_source      TEXT    NOT NULL DEFAULT 'manual', -- manual | auto_corpus | auto_bili_upload | gemini
    match_score       REAL    NOT NULL DEFAULT 1.0,
    verified          INTEGER NOT NULL DEFAULT 1,    -- 1=人工已确认成果，0=自动匹配待确认候选
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_fulfill_item
    ON ledger_fulfillments (item_id, verified DESC, pub_date ASC);


-- 5. 成员常规投稿作品缓存（用于自动比对“是否已发正式翻唱/翻跳/Vlog 成果”）
CREATE TABLE IF NOT EXISTS member_works (
    bvid              TEXT    PRIMARY KEY,
    uid               INTEGER NOT NULL DEFAULT 0,
    member_name       TEXT    NOT NULL DEFAULT '',
    title             TEXT    NOT NULL DEFAULT '',
    description       TEXT    NOT NULL DEFAULT '',
    pub_date          TEXT    NOT NULL DEFAULT '',
    duration_sec      INTEGER NOT NULL DEFAULT 0,
    is_replay         INTEGER NOT NULL DEFAULT 0,
    fetched_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);


-- 6. Gemini 批次导入审计日志
CREATE TABLE IF NOT EXISTS import_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name       TEXT    NOT NULL DEFAULT '',
    total_records     INTEGER NOT NULL DEFAULT 0,
    valid_promises    INTEGER NOT NULL DEFAULT 0,
    created_items     INTEGER NOT NULL DEFAULT 0,
    merged_items      INTEGER NOT NULL DEFAULT 0,
    rejected_count    INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);


-- 7. 已扫描的《枝江数据库》场次记录（按 bvid+page 精准追踪，覆盖同日多场次与补录老场次）
CREATE TABLE IF NOT EXISTS scanned_videos (
    bvid              TEXT    NOT NULL,
    page              INTEGER NOT NULL DEFAULT 1,
    pub_date          TEXT    NOT NULL DEFAULT '',
    scanned_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (bvid, page)
);


-- 8. 人工已删除/忽略的还债线索黑名单（防止后续自动匹配反复把误报线索重新挂回来）
CREATE TABLE IF NOT EXISTS dismissed_fulfillments (
    item_id           INTEGER NOT NULL REFERENCES ledger_items(id) ON DELETE CASCADE,
    bvid              TEXT    NOT NULL,
    page              INTEGER NOT NULL DEFAULT 1,
    start_bucket      INTEGER NOT NULL DEFAULT 0,   -- CAST(start_sec / 10 AS INTEGER)
    dismissed_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (item_id, bvid, page, start_bucket)
);
