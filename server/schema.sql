PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 接入电脑：按来源 IP 识别
CREATE TABLE IF NOT EXISTS nodes (
    ip TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);

-- 企微账号：由回调自动登记，再通过微灵账号查询补充名称和稳定 ID
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_ip TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    user_id TEXT,
    username TEXT,
    corp_name TEXT,
    -- 仅用于工作台账号头像，不替换企微名称
    avatar_alias TEXT,
    http_port INTEGER,
    logged_in INTEGER NOT NULL DEFAULT 1,
    -- 保留旧版人工标记字段以兼容历史数据，不再参与登录状态判断
    login_status_override INTEGER,
    login_status_marked_at INTEGER,
    -- 本系统最后一次收到真实聊天回调的时间，不使用微灵登录查询时间
    last_message_received_at INTEGER,
    hide_group_unread INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (node_ip, client_id),
    FOREIGN KEY (node_ip) REFERENCES nodes (ip)
);

-- 工作台：一个工作台对应一个客服入口链接
CREATE TABLE IF NOT EXISTS workspaces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    -- 这个分组的设置（JSON）
    settings TEXT,
    created_at INTEGER NOT NULL
);

-- 账号归属：一个账号只能属于一个工作台
CREATE TABLE IF NOT EXISTS workspace_accounts (
    account_id INTEGER PRIMARY KEY,
    workspace_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (account_id) REFERENCES accounts (id),
    FOREIGN KEY (workspace_id) REFERENCES workspaces (id)
);

-- 资产：所有分组共用的外部服务。密钥不在这里，保存在加密文件里，用 secret 键名关联
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    -- 地址、模型名等非密钥信息（JSON）
    config TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    UNIQUE (kind, name)
);

-- 设置模板：一份分组设置的命名快照
CREATE TABLE IF NOT EXISTS setting_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    settings TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

-- 会话：沿用旧库核心字段名，便于以后同步旧数据
-- conversation_id 是本系统内部的会话标识（旧的沿用企微会话 ID，新建的用 conv_ 开头），消息、批次等表都用它关联会话；
-- wecom_conversation_id 是企微里的真实会话 ID（R: 群、S: 私聊），发给微灵时用它。
-- 同一个真实会话可以出现在多个账号下（两个客服都在同一个群里），所以真实 ID 按「账号 + 真实会话 ID」区分
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    -- 企微的真实会话 ID
    wecom_conversation_id TEXT NOT NULL DEFAULT '',
    account_id TEXT,
    client_id INTEGER,
    conversation_type TEXT NOT NULL DEFAULT 'private',
    display_name TEXT,
    last_message TEXT,
    last_message_at INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    -- AI 建议：状态 pending / ready / failed / dismissed，对应的是最近一条客户消息
    suggestion_status TEXT,
    suggestion TEXT,
    suggestion_action TEXT,
    suggestion_images TEXT,
    suggestion_message_id TEXT,
    -- 客服最近一次查看会话或回复对方的时间（秒），之后客户发来的消息算未读
    last_read_at INTEGER,
    -- 消息每变化一次（新消息、图片下载完成）加一，工作台据此重新读取消息
    message_version INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
-- 同一个账号下，一个真实会话只对应一行
CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_account_wecom
    ON conversations (account_id, wecom_conversation_id);
-- 消息表用 (conversation_id, account_id) 关联会话，SQLite 要求被关联的列上有唯一索引。
-- conversation_id 本身是主键，这一条不改变数据含义
CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_id_account
    ON conversations (conversation_id, account_id);
CREATE INDEX IF NOT EXISTS idx_conversations_account
    ON conversations (account_id, last_message_at);

-- 工作台缓存修订号与业务改动同事务提交；无变化的后台写入不推进修订号。
-- 不关联外键，保留删除会话的修订号，避免同 ID 重建时命中旧缓存。
-- 触发器在 Database.initialize 补齐旧库字段后安装。
CREATE TABLE IF NOT EXISTS workbench_conversation_revisions (
    conversation_id TEXT PRIMARY KEY,
    view_revision INTEGER NOT NULL DEFAULT 0,
    message_revision INTEGER NOT NULL DEFAULT 0
);

-- 消息：按「账号 + message_id」去重，raw_json 保留原始报文。
-- 两个账号在同一个群里会收到同一条消息（message_id 相同），它们各存一份；
-- 一个账号里的同一条消息（例如工作台发出后微灵又回调一次）只存一份
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT,
    conversation_id TEXT NOT NULL,
    account_id TEXT,
    client_id INTEGER,
    conversation_type TEXT NOT NULL DEFAULT 'private',
    sender_id TEXT,
    sender_name TEXT,
    receiver_id TEXT,
    content TEXT,
    content_type INTEGER,
    message_type TEXT,
    event_type INTEGER,
    direction TEXT NOT NULL DEFAULT 'in',
    send_time INTEGER,
    received_at INTEGER NOT NULL,
    raw_json TEXT NOT NULL,
    -- 客户发来的图片下载后存成的文件名，放在 data/media 目录
    image_file TEXT,
    -- 客户发来的语音下载后存成的文件名，放在 data/media 目录
    audio_file TEXT,
    -- 客户发来的视频下载后存成的文件名，放在 data/media 目录
    video_file TEXT,
    -- 群聊消息里 @ 的成员 ID 列表（JSON 数组）
    mentions TEXT,
    created_at INTEGER NOT NULL,
    -- 一条消息只能属于它所属账号下的那个会话，不能挂到别的账号的同名会话上
    FOREIGN KEY (conversation_id, account_id) REFERENCES conversations (conversation_id, account_id),
    -- 同一个账号下同一条消息只存一份
    UNIQUE (account_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_time
    ON messages (conversation_id, received_at);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_status
    ON messages (conversation_id, direction, received_at DESC);
-- 图片下载完成时按「账号 + message_id」找到那条消息，把文件名写回去
CREATE INDEX IF NOT EXISTS idx_messages_account_message
    ON messages (account_id, message_id);
-- 列表缓存冷加载按账号读取；增量更新按账号和一批变化会话定位消息元数据。
CREATE INDEX IF NOT EXISTS idx_messages_account_conversation_id
    ON messages (account_id, conversation_id, id);
-- 补查群名时判断显示名是否误用了发送者 ID，不扫描整个群的历史。
CREATE INDEX IF NOT EXISTS idx_messages_conversation_sender
    ON messages (conversation_id, sender_id);

-- 群成员：第一次查询后缓存，用于 @ 时选择成员和显示消息里 @ 了谁
CREATE TABLE IF NOT EXISTS group_members (
    conversation_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (conversation_id, user_id)
);

-- 白名单：所有分组共用的群 ID 名单。每份白名单记录从哪张飞书表的哪一列读取，以及最近一次读到的结果
CREATE TABLE IF NOT EXISTS whitelist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    -- 读取这份名单用的飞书机器人资产 ID
    asset_id INTEGER NOT NULL,
    -- 飞书多维表的地址，需要带上 table 参数
    table_url TEXT NOT NULL,
    -- 这张表选用的飞书表资产 ID。为 0 表示是迁移前的旧数据，只记了地址
    table_asset_id INTEGER NOT NULL DEFAULT 0,
    -- 表里存放群 ID 的列名
    column_name TEXT NOT NULL,
    -- 最近一次读到的群 ID（JSON 数组），已经去重
    group_ids TEXT NOT NULL DEFAULT '[]',
    -- 最近一次成功读取的时间；error 是最近一次失败的原因
    synced_at INTEGER,
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

-- 快捷输入：客服常用的一句话，可以带图片。属于一个分组（所有者类型 workspace）或一个账号（account）
CREATE TABLE IF NOT EXISTS quick_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- workspace 或 account
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    -- 要发送的文字
    content TEXT NOT NULL DEFAULT '',
    -- 图片文件名列表（JSON 数组），放在 data/media 目录，最多 5 张
    images TEXT NOT NULL DEFAULT '[]',
    -- 同一个所有者下的显示顺序
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_quick_inputs_owner
    ON quick_inputs (owner_type, owner_id, sort_order);

-- SKU 补全的批次：一个会话在安静期内收到的消息算一批，补全、写求购表、发通知都按批进行
CREATE TABLE IF NOT EXISTS sku_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- 会话和它所属的账号
    conversation_id TEXT NOT NULL,
    account_id INTEGER NOT NULL,
    -- 这一批包含的客户消息 ID（JSON 数组），决定同步标识；一批只处理一次
    message_ids TEXT NOT NULL,
    -- 这一批的客户消息（JSON 数组），发通知时用
    messages TEXT NOT NULL,
    -- 安静期结束的时间（秒），到了这个时间才处理
    ready_at INTEGER NOT NULL,
    -- waiting：等待处理；processing：处理中；done：已完成；failed：失败，稍后重试
    status TEXT NOT NULL DEFAULT 'waiting',
    -- 每次领取的标识，模型等待期间切换版本后据此拒绝迟到结果
    claim_token TEXT NOT NULL DEFAULT '',
    -- 补全结果（JSON），有没有商品、每个商品补全后的内容
    result TEXT,
    -- 已经写入求购表的记录数，以及最近一次失败的原因
    written INTEGER NOT NULL DEFAULT 0,
    notified INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    -- 下次处理的时间（秒）；失败后隔一段时间再试
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sku_batches_status
    ON sku_batches (status, next_attempt_at);

-- 读表发消息：每条表记录的发送进度，防止重复发送，失败后接着发没发完的部分
CREATE TABLE IF NOT EXISTS table_send_progress (
    -- 表的种类、文档、数据表和记录 ID 拼成的标识，一条记录对应一行
    record_key TEXT PRIMARY KEY,
    -- pending：等待发送；sending：发送中；sent：已发送；failed：失败，稍后重试；
    -- error_reported：原因已写进表里，等人处理，清空错误信息后重新发送；
    -- needs_review：发出一部分后出错，清空错误信息后接着发没发完的部分；
    -- target_changed：发出一部分后发送目标改了，不再发送
    status TEXT NOT NULL DEFAULT 'pending',
    -- 文字是否已发出（1 或 0），以及已经发出的图片的 file_token（JSON 数组）
    text_sent INTEGER NOT NULL DEFAULT 0,
    sent_images TEXT NOT NULL DEFAULT '[]',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    -- 实际发送完成的时刻（秒）
    sent_at INTEGER,
    -- 由哪个账号发到了哪个会话
    account_id INTEGER,
    conversation_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

-- 消息群提醒的批次：一个会话在安静期内收到的客户消息算一批，一批发一张提醒卡片
CREATE TABLE IF NOT EXISTS notify_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- 会话和它所属的账号
    conversation_id TEXT NOT NULL,
    account_id INTEGER NOT NULL,
    -- 这一批包含的客户消息 ID（JSON 数组）
    message_ids TEXT NOT NULL,
    -- 这批提醒登记时要发到哪里：使用的机器人资产 ID 和通知群 ID。等待期间换了目标，这批提醒不再发送
    asset_id INTEGER NOT NULL DEFAULT 0,
    chat_id TEXT NOT NULL DEFAULT '',
    -- waiting：等待发送；sending：发送中；done：已发送或不再需要发送；failed：失败，稍后重试
    status TEXT NOT NULL DEFAULT 'waiting',
    -- 最早可以发送的时间（秒）：安静期结束，或提醒延迟到期
    ready_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    -- 下次尝试的时间（秒）和最近一次失败的原因
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notify_batches_status
    ON notify_batches (status, ready_at);

-- 进群指引的发送记录：每次咨询（以那条欢迎语为准）发过一次就不再发
CREATE TABLE IF NOT EXISTS join_guide_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    -- 触发这次发送的那条欢迎语在 messages 表里的行号
    welcome_message_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    -- 已确认发出的图片张数，pending 从这里续发，sending 恢复后保留待核对状态
    sent_count INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'legacy',
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (conversation_id, welcome_message_id)
);

-- 回调消息和功能登记任务一起提交；历史导入不创建这些任务。
CREATE TABLE IF NOT EXISTS message_dispatch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_row_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    feature TEXT NOT NULL,
    message_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (message_row_id, feature)
);
CREATE INDEX IF NOT EXISTS idx_message_dispatch_pending
    ON message_dispatch (status, next_attempt_at, message_row_id);

-- 通用设置：与分组无关的全局配置，例如 AI Runtime 的地址
CREATE TABLE IF NOT EXISTS general_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- 账号状态提醒：观察基线和待发提醒独立保存，页面未打开时仍检测状态变化。
CREATE TABLE IF NOT EXISTS account_status_state (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    changed_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS account_status_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    changed_at INTEGER NOT NULL,
    bot_asset_id INTEGER NOT NULL,
    chat_id TEXT NOT NULL,
    mention_id TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    message_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_account_status_alerts_pending
    ON account_status_alerts(status, next_attempt_at, id);

-- 新好友流程：通知、客户回复与每一步外发分别保存，重启后按进度恢复。
CREATE TABLE IF NOT EXISTS new_friend_sessions (
    session_key TEXT PRIMARY KEY,
    workspace_id INTEGER NOT NULL,
    conversation_id TEXT NOT NULL,
    wecom_conversation_id TEXT NOT NULL,
    account_id INTEGER NOT NULL,
    self_user_id TEXT NOT NULL,
    peer_id TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'initial',
    revision INTEGER NOT NULL DEFAULT 0,
    plan_revision INTEGER,
    state_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    ready_at REAL NOT NULL,
    due_at REAL,
    owner TEXT,
    lease_until REAL,
    model_attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_new_friend_ready ON new_friend_sessions(status,ready_at,due_at);
CREATE INDEX IF NOT EXISTS idx_new_friend_workspace ON new_friend_sessions(workspace_id,created_at);
CREATE TABLE IF NOT EXISTS new_friend_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    UNIQUE(session_key,message_id),
    FOREIGN KEY(session_key) REFERENCES new_friend_sessions(session_key)
);
CREATE TABLE IF NOT EXISTS new_friend_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    request_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    sent_at REAL,
    error TEXT,
    FOREIGN KEY(session_key) REFERENCES new_friend_sessions(session_key)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_send ON new_friend_sends(session_key,status,id);

-- 客户表的建联和建群回填分别排队，写入结果不确定时先回查。
CREATE TABLE IF NOT EXISTS new_friend_table_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL, source_created_at REAL NOT NULL,
    workspace_id INTEGER NOT NULL, account_id INTEGER NOT NULL, peer_id TEXT NOT NULL,
    event_seq INTEGER NOT NULL, stage TEXT NOT NULL,
    binding_json TEXT NOT NULL, fields_json TEXT NOT NULL, target_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', record_id TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0,
    claim_token TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(session_key, source_created_at, event_seq)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_table_due
    ON new_friend_table_outbox(status, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS idx_new_friend_table_customer
    ON new_friend_table_outbox(target_key, peer_id, id);

-- 新好友每轮正常结束登记一次结果卡，通知重试与对话、建群流程分开。
CREATE TABLE IF NOT EXISTS new_friend_result_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    source_created_at REAL NOT NULL,
    workspace_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    bot_asset_id INTEGER NOT NULL DEFAULT 0,
    bot_app_id TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    card_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    first_attempt_at REAL,
    error TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_key, source_created_at)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_result_ready
    ON new_friend_result_notifications(status, next_attempt_at, id);

-- AI 建议使用记录：仅新登记的私聊消息，快照和发送结果独立于当前建议 UI。
CREATE TABLE IF NOT EXISTS ai_reply_records (
    record_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    cid TEXT NOT NULL,
    source_message_id TEXT NOT NULL,
    row_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    registered_at INTEGER NOT NULL,
    customer_id TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '[]',
    original_text TEXT NOT NULL DEFAULT '',
    original_images TEXT NOT NULL DEFAULT '[]',
    original_mentions TEXT NOT NULL DEFAULT '[]',
    original_complete INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'generating',
    actual_text TEXT NOT NULL DEFAULT '',
    actual_images TEXT NOT NULL DEFAULT '[]',
    trace_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL DEFAULT '',
    runtime_url TEXT NOT NULL DEFAULT '',
    runtime_scope TEXT NOT NULL DEFAULT '{}',
    request_captured INTEGER NOT NULL DEFAULT 0,
    generated_at INTEGER,
    shown_at INTEGER,
    filled_at INTEGER,
    edited_at INTEGER,
    superseded INTEGER NOT NULL DEFAULT 0,
    feedback_sequence INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    adopted_operation_id TEXT NOT NULL DEFAULT '',
    UNIQUE(cid, source_message_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_records_account_time
    ON ai_reply_records(account_id, created_at, row_id);
CREATE INDEX IF NOT EXISTS idx_ai_reply_records_conversation
    ON ai_reply_records(cid, row_id);

-- 工作台发送操作先登记后外发；new/sending/sent/failed/partial/unknown。
CREATE TABLE IF NOT EXISTS ai_reply_operations (
    operation_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    cid TEXT NOT NULL,
    record_id TEXT NOT NULL DEFAULT '',
    target_record_id TEXT NOT NULL DEFAULT '',
    inbound_row_id INTEGER NOT NULL DEFAULT 0,
    after_row_id INTEGER NOT NULL DEFAULT 0,
    -- 日报以发送时的分组和建议可用性为准，迟到生成不回填统计资格。
    workspace_id INTEGER NOT NULL DEFAULT 0,
    ai_available_at_send INTEGER NOT NULL DEFAULT 0,
    ai_record_id TEXT NOT NULL DEFAULT '',
    adoption_status TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '[]',
    mentions TEXT NOT NULL DEFAULT '[]',
    sent_text INTEGER NOT NULL DEFAULT 0,
    sent_files TEXT NOT NULL DEFAULT '[]',
    message_ids TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'new',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_operations_conversation
    ON ai_reply_operations(cid, created_at);

-- 本地消息行号保持回显关联；每条已发消息只属于一次操作，不靠相似内容推断采用。
CREATE TABLE IF NOT EXISTS ai_reply_outbound (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cid TEXT NOT NULL,
    record_id TEXT NOT NULL DEFAULT '',
    operation_id TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL,
    message_row_id INTEGER,
    local_message_id TEXT NOT NULL DEFAULT '',
    echo_message_id TEXT NOT NULL DEFAULT '',
    inbound_row_id INTEGER NOT NULL DEFAULT 0,
    after_row_id INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    image_file TEXT NOT NULL DEFAULT '',
    message_type TEXT NOT NULL DEFAULT 'text',
    mentions TEXT NOT NULL DEFAULT '[]',
    send_time INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(cid, message_id),
    UNIQUE(cid, message_row_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_outbound_operation
    ON ai_reply_outbound(operation_id, id);
CREATE INDEX IF NOT EXISTS idx_ai_reply_outbound_scope
    ON ai_reply_outbound(cid, inbound_row_id, after_row_id);

-- Payload 和目标地址在入队时冻结；同一记录严格按 sequence 发送，重试复用 feedback_id。
CREATE TABLE IF NOT EXISTS ai_reply_feedback_outbox (
    feedback_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES ai_reply_records(record_id),
    sequence INTEGER NOT NULL,
    event_key TEXT NOT NULL,
    runtime_url TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    sent_at INTEGER,
    UNIQUE(record_id, sequence),
    UNIQUE(record_id, event_key)
);
CREATE INDEX IF NOT EXISTS idx_ai_reply_feedback_ready
    ON ai_reply_feedback_outbox(state, next_attempt_at, created_at);

-- 定时日报按账号每天一份；手动推送按独立请求登记，不占用定时日报。
CREATE TABLE IF NOT EXISTS ai_usage_report_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    workspace_name TEXT NOT NULL,
    account_id INTEGER NOT NULL DEFAULT 0,
    account_name TEXT NOT NULL DEFAULT '',
    report_kind TEXT NOT NULL DEFAULT 'daily',
    range_start REAL NOT NULL DEFAULT 0,
    range_end REAL NOT NULL DEFAULT 0,
    report_date TEXT NOT NULL,
    report_time TEXT NOT NULL DEFAULT '09:00',
    bot_asset_id INTEGER NOT NULL DEFAULT 0,
    bot_app_id TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    chat_name TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL,
    card_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    first_attempt_at REAL,
    error TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_usage_report_daily
    ON ai_usage_report_outbox(workspace_id,account_id,report_date) WHERE report_kind='daily';
CREATE INDEX IF NOT EXISTS idx_ai_usage_report_ready
    ON ai_usage_report_outbox(status,next_attempt_at,id);
-- 保存未来的定时推送时点，启用后不立即补发已经过点的日报。
CREATE TABLE IF NOT EXISTS ai_usage_report_schedule (
    workspace_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    config_key TEXT NOT NULL,
    scheduled_since REAL NOT NULL,
    next_due_at REAL NOT NULL,
    PRIMARY KEY(workspace_id,account_id)
);
