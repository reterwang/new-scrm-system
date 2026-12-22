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
    http_port INTEGER,
    logged_in INTEGER NOT NULL DEFAULT 1,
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
