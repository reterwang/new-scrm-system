// 工作台由链接里的 workspace 参数确定；账号、会话和配置都从后端读取。
const params = new URLSearchParams(location.search);
const requestedSlug = params.get("workspace") || "";
// 通知链接首次打开时定位指定会话；刷新页面则回到未选择会话的状态。
const pageReloaded = performance.getEntriesByType("navigation")[0]?.type === "reload";
let requestedConversation = pageReloaded ? "" : (params.get("conversation") || "");
// 新的通知卡片链接还带上 account（这个会话属于哪个账号），可以精确定位
let requestedAccount = requestedConversation && params.get("account") ? Number(params.get("account")) : null;
// 链接里的会话在几个账号下都有、需要客服选择时，记下这些候选；选定之前不打开别的会话，也不记已读
let accountChoices = null;
// 客服取消了上面的选择（或者链接指向的会话在指定的账号下找不到）：保持不选中会话的状态，
// 之后的定时刷新不再弹出选择，直到客服自己点击账号或会话
let choiceDismissed = false;
let workspace = null;
let accounts = [];
let conversationsByAccount = {};
let config = {};
// 账号操作完成后，操作前发出的刷新结果不能再覆盖当前数据。
let workspaceRevision = 0;
let workspaceRequest = 0;
let listActionPending = false;
let listMenuAccountId = null;
let privateExportAccountId = null;
let privateExportController = null;

const $ = (id) => document.getElementById(id);
// 图标地址带上打开页面时的时间标记，每次打开都重新获取图标文件，不沿用浏览器缓存
const ICONS_URL = `./icons.svg?v=${Date.now().toString(36)}`;
const icon = (name) => `<svg aria-hidden="true"><use href="${ICONS_URL}#i-${name}"></use></svg>`;
const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const currentTime = () => new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date());
const TONES = ["avatar--b", "avatar--c", "avatar--d", "avatar--e"];

// 每次打开或刷新都默认显示全部会话，等待客服手动选择。
// 会话列表一次显示的条数；滚到底部时每次再增加这么多条。
const LIST_PAGE = 60;
const state = { accountId: null, conversationId: null, filter: "all", typeFilter: "", search: "", files: [], mentions: [], suggestionId: "",
  listCount: LIST_PAGE };
let conversationListMarkup = "";

function setTypeFilter(type) {
  state.typeFilter = type;
}
// 会话类型筛选：左侧的三个图标，全部对话、群聊、私聊。始终选中其中一项。
// 选中的那项高亮；列表里只显示群聊或私聊，选「全部对话」时显示混合列表
const TYPE_FILTERS = [
  { button: "allFilterButton", type: "", label: "全部对话" },
  { button: "groupFilterButton", type: "group", label: "群聊" },
  { button: "privateFilterButton", type: "private", label: "私聊" },
];
// 会话的消息：conversationId -> { messages, version }。
// 会话可能有上千个，消息不随会话列表一起下载，打开某个会话时才读取；
// 会话的消息有变化（messageVersion 变化）时重新读取
const messageCache = new Map();
// 正在读取消息的会话，避免同一个会话重复请求
const messageLoading = new Set();
// 发送成功时若旧读取尚未返回，等它结束后再读取一次，旧结果不覆盖新消息。
const messageReloading = new Set();

async function loadMessages(conversation, force = false) {
  if (!conversation) return;
  if (messageLoading.has(conversation.id)) {
    if (force) messageReloading.add(conversation.id);
    return;
  }
  messageLoading.add(conversation.id);
  const version = conversation.messageVersion;
  let loaded = false;
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(conversation.id)}/messages`);
    if (messageReloading.has(conversation.id)) return;
    messageCache.set(conversation.id, { messages: data.messages, version });
    loaded = true;
    // 定时刷新可能已经换了一批新的会话对象，这里按 ID 找到当前最新的那个，把消息接到它上面
    const latest = allConversations().find((item) => item.id === conversation.id) || conversation;
    latest.messages = data.messages;
    if (state.conversationId === conversation.id && document.visibilityState === "visible") renderMessages();
  } catch (error) {
    if (!messageReloading.has(conversation.id) && state.conversationId === conversation.id && document.visibilityState === "visible") {
      $("messageScroller").innerHTML = `<div class="chat-empty"><strong>无法加载消息</strong><span>${escapeHtml(error.message)}</span></div>`;
      rendered = { conversation: null, key: "" };
    }
  } finally {
    messageLoading.delete(conversation.id);
    const reload = messageReloading.delete(conversation.id);
    const latest = allConversations().find((item) => item.id === conversation.id);
    // 请求期间又来了新版本时，在释放读取标记后补读；失败则等下一轮刷新，不连续重试。
    if (latest && (reload || (loaded && state.conversationId === latest.id && latest.messageVersion !== version))) {
      loadMessages(latest);
    }
  }
}

// 群成员：conversationId -> 成员列表；只在打开群聊时加载一次
const groupMembers = {};
let mentionSearch = "";
const drafts = new Map();
// 正在编辑的 AI 建议：会话 ID -> { text, recordId }。定时刷新会换一批新的会话对象，编辑状态单独记在这里
const suggestionEdits = new Map();
const suggestionKey = (conversationId, recordId) => JSON.stringify([conversationId, recordId]);
// shown 在请求中或成功后不重复上报；失败时删除标记，之后真实显示时再试。
const shownSuggestions = new Set();
const showingSuggestions = new Set();
// 按具体记录收起，避免刷新带回旧建议或发送完成时收起后来生成的新建议。
const hiddenSuggestions = new Set();
const renderedCount = {};
// 消息区里现在画的是哪个会话的什么内容。内容没变时不重画，正在向上翻看的阅读位置就不会跳动
let rendered = { conversation: null, key: "" };
let toastTimer;
const currentAccount = () => accounts.find((account) => account.id === state.accountId);
const currentConversations = () => conversationsByAccount[state.accountId] || [];
// 只显示客服手动选择或通知链接指定的会话，不自动打开列表第一项。
// 切换账号或筛选后选中的会话不再可见时清空选择，避免误记已读。
const listedConversations = () => currentConversations().filter((item) => !state.typeFilter || item.conversationType === state.typeFilter);
const currentConversation = () => currentConversations().find((item) => item.id === state.conversationId) || null;
// 所有账号的全部会话，用来按会话 ID 找会话
const allConversations = () => Object.values(conversationsByAccount).flat();
// 隐藏只影响未读提示和筛选，保留消息、实际已读状态和待回复状态。
const conversationUnread = (conversation) => conversation.conversationType === "group"
  && accounts.find((account) => account.id === conversation.accountId)?.hideGroupUnread
  ? 0 : (conversation.rawUnread ?? conversation.unread);

// 工作台的条件请求只保存服务端原始数据，页面使用独立的会话对象。
const workspaceResponses = new Map();
async function api(path, conditional = false) {
  const cached = conditional ? workspaceResponses.get(path) : null;
  const response = await fetch(path, conditional ? {
    cache: "no-store", headers: cached?.etag ? { "If-None-Match": cached.etag } : {},
  } : undefined);
  if (response.status === 304 && cached) return cached.data;
  if (!response.ok) {
    let message = `加载失败（${response.status}）`;
    try { message = (await response.json()).detail || message; } catch {}
    throw new Error(message);
  }
  const data = await response.json();
  if (conditional) workspaceResponses.set(path, { etag: response.headers.get("ETag"), data });
  return data;
}

// 从后端加载工作台信息、账号和会话；保留用户当前所在的账号和会话
async function loadWorkspace() {
  if (!requestedSlug) throw new Error("缺少工作台参数，请从管理中台打开工作台链接");
  const revision = workspaceRevision;
  const request = ++workspaceRequest;
  const result = await Promise.all([
    api(`/api/workspace/${encodeURIComponent(requestedSlug)}`, true),
    api(`/api/workspace/${encodeURIComponent(requestedSlug)}/conversations`, true),
  ]).catch((error) => {
    if (revision !== workspaceRevision || request !== workspaceRequest) return null;
    throw error;
  });
  if (!result || revision !== workspaceRevision || request !== workspaceRequest) return false;
  const [info, data] = result;
  workspace = info;
  config = info.config || {};
  accounts = info.accounts.map((account) => ({ ...account, tone: TONES[account.id % TONES.length] }));
  conversationsByAccount = Object.fromEntries(accounts.map((account) => [account.id, []]));
  for (const item of data.conversations) {
    const conversation = { ...item, suggestion: { ...item.suggestion }, tone: TONES[item.id.length % TONES.length] };
    const loaded = messageCache.get(conversation.id);
    if (loaded) conversation.messages = loaded.messages;
    if (conversationsByAccount[conversation.accountId]) {
      conversationsByAccount[conversation.accountId].push(conversation);
    }
  }
  // 链接里指定了会话时（例如从飞书通知卡片点进来），只在打开页面时定位一次，之后的定时刷新不再跳转
  if (requestedConversation) locateRequested(allConversations());
  if (!accounts.some((account) => account.id === state.accountId)) state.accountId = accounts[0]?.id || null;
  // 链接里的会话在几个账号下都有、等客服选择，或者客服已经取消了选择：不选中任何会话，
  // 也就不会打开别的账号的会话、把没看过的会话记成已读
  if (accountChoices || choiceDismissed) { state.accountId = null; state.conversationId = null; return true; }
  // 定时刷新只保留已有选择；会话消失或被筛掉时清空，不自动打开另一条。
  if (state.conversationId && !listedConversations().some((item) => item.id === state.conversationId)) {
    saveDraft();
    state.conversationId = null;
    restoreDraft();
  }
  return true;
}

// 按链接里带的会话定位。只在打开页面时调用一次。
// 链接带账号：只在这个账号下找，找不到也不去别的账号找。
// 链接只有会话时，按会话标识的样子分两种：
// - conv_ 开头的是本系统内部的会话标识，各个账号下不会重复，直接定位；
// - R: 群、S: 私聊是企微的真实会话 ID，同一个真实会话可能在几个账号下都有记录。
//   只按真实会话 ID 找候选：只有一个时直接定位；有几个时让客服选择，不猜第一个；没有时不定位。
//   从旧库升级来的会话，内部标识恰好也是真实 ID 的样子，所以不能先按内部标识精确匹配，
//   否则这些共享的会话永远进不了选择。
function locateRequested(conversations) {
  const requested = requestedConversation;
  requestedConversation = "";
  if (!requested) return;
  const matchesType = (target) => !state.typeFilter || target.conversationType === state.typeFilter;
  const focus = (target) => {
    if (!matchesType(target)) setTypeFilter("");
    state.accountId = target.accountId; state.conversationId = target.id;
  };
  if (requestedAccount !== null) {
    const accountId = requestedAccount;
    requestedAccount = null;
    const pool = conversations.filter((item) => item.accountId === accountId);
    const target = pool.find((item) => item.id === requested)
      || (requested.startsWith("conv_") ? null : pool.find((item) => item.wecomConversationId === requested));
    if (target) focus(target);
    else choiceDismissed = true;
    return;
  }
  if (requested.startsWith("conv_")) {
    const exact = conversations.find((item) => item.id === requested);
    if (exact) focus(exact);
    return;
  }
  const candidates = conversations.filter((item) => item.wecomConversationId === requested);
  if (candidates.length === 1) { focus(candidates[0]); return; }
  if (candidates.length > 1) accountChoices = candidates;
}

// 选择账号的对话框：列出这个会话所在的几个账号。选定后才定位到那个账号的这个会话，并按正常逻辑记已读。
// 取消（点「取消」或按 Esc 都一样）：保持没有选中会话的状态，不打开任何猜测的会话，之后的定时刷新也不再弹出。
// 客服自己点击账号或会话时，这个状态随之解除
function showAccountPicker() {
  const choices = accountChoices;
  if (!choices || $("accountPicker").open) return;
  const first = choices[0];
  $("accountPickerNote").textContent = `${first.conversationType === "group" ? "这个群聊" : "这段私聊"}在下面几个账号里都有记录，要打开哪个账号的？`;
  $("accountPickerList").innerHTML = choices.map((item) => {
    const account = accounts.find((entry) => entry.id === item.accountId);
    return `<button type="button" class="account-picker-item" data-pick-account="${item.accountId}">
      <span class="avatar ${account ? account.tone : ""}">${escapeHtml(account ? account.mark : "账")}</span>
      <span>${escapeHtml(account ? account.name : `账号 ${item.accountId}`)}${account?.offline ? '<small> · 未登录</small>' : ""}</span>
    </button>`;
  }).join("");
  $("accountPicker").showModal();
}

function openChosenConversation(target) {
  if (state.typeFilter && target.conversationType !== state.typeFilter) setTypeFilter("");
  saveDraft();
  resetList();
  state.accountId = target.accountId; state.conversationId = target.id;
  restoreDraft();
  rerender();
}

$("accountPickerList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-pick-account]");
  if (!button) return;
  const accountId = Number(button.dataset.pickAccount);
  const target = accountChoices.find((item) => item.accountId === accountId);
  accountChoices = null;
  $("accountPicker").close();
  if (target) openChosenConversation(target);
});
// 取消按钮和按 Esc 关闭对话框走同一个处理
$("accountPickerCancel").addEventListener("click", () => $("accountPicker").close());
$("accountPicker").addEventListener("close", () => {
  // 选定了账号时对话框也会关闭，这时上面已经处理过，accountChoices 已清空
  if (!accountChoices) return;
  accountChoices = null;
  choiceDismissed = true;
  rerender();
});
// 客服自己点了账号或会话：解除「等待选择 / 已取消」的状态
function clearPendingChoice() {
  if (accountChoices) { accountChoices = null; if ($("accountPicker").open) $("accountPicker").close(); }
  choiceDismissed = false;
}

// 定时刷新后重新显示页面，不改变客服当前所在的账号和会话
function rerender() {
  renderListMenu();
  const account = currentAccount();
  const conversation = currentConversation();
  const canReply = !!account && !!conversation && !account.offline;
  $("activeAccountName").textContent = account ? `${account.name}${account.offline ? " · 未登录" : ""}` : "无账号";
  $("replyText").disabled = !canReply;
  document.querySelector(".send-btn").disabled = !canReply || sending.has(state.conversationId);
  ["attachButton", "emojiButton", "quickReplyButton"].forEach((id) => { $(id).disabled = !canReply; });
  $("detailsToggle").disabled = !conversation;
  $("replyText").placeholder = !conversation ? "请先从左侧选择会话" : (account?.offline ? "该账号未登录，暂不能回复" : "输入消息，Enter 发送（需确认）");
  renderRail();
  renderMessages();
  // 列表在这里统一重画：右侧没有会话可显示时（例如这个账号下没有当前筛选类型的会话），列表也要换成这个账号的
  renderList();
  markDisplayedRead();
  // 快捷输入属于账号；第一次打开页面时在这里加载，之后切换账号时再加载
  loadQuickInputs();
  renderTitle();
}

// 标签页上显示的名称：当前账号 + 工作台名称。有未读消息时在前面加上数量，提醒客服去看
function renderTitle() {
  const account = currentAccount();
  // 统计所有账号的未读：停在某个账号上时，别的账号来了消息也要能从标签页上看到
  const unread = allConversations().reduce((sum, conversation) => sum + conversationUnread(conversation), 0);
  const name = [account?.name, workspace?.name].filter(Boolean).join(" · ") || "客服工作台";
  titleText = name;
  titleUnread = unread;
  document.title = unread ? `${titleBlinkOn ? "❗" : "　"}(${unread}) ${name}` : name;
}

// 有未读、并且页面在后台时，让标签页名里的感叹号一闪一闪，提醒客服去看。
// 标签页名只能是文字，所以闪烁是用定时器在「❗」和空白之间来回切换实现的
let titleText = "";
let titleUnread = 0;
let titleBlinkOn = true;
setInterval(() => {
  if (!titleUnread || document.visibilityState === "visible") return;
  titleBlinkOn = !titleBlinkOn;
  document.title = `${titleBlinkOn ? "❗" : "　"}(${titleUnread}) ${titleText}`;
}, 800);
document.addEventListener("visibilitychange", () => {
  // 回到页面或离开页面时，立即按当前状态显示一次，不用等下一次切换
  titleBlinkOn = true;
  renderTitle();
});

// 当前显示的会话客服已经看到了：本地先清掉未读，再记到后端，刷新页面后仍然是已读
function markDisplayedRead() {
  // 页面在后台时客服并没有看到消息，不能记为已读，未读提醒保留到回到页面为止
  if (document.visibilityState !== "visible") return;
  const conversation = currentConversation();
  if (!(conversation?.rawUnread ?? conversation?.unread)) return;
  conversation.rawUnread = 0;
  conversation.unread = 0;
  renderRail();
  renderList();
  post(`/api/conversations/${encodeURIComponent(conversation.id)}/read`, {}).catch(() => {});
}

// 发送请求到后端；失败时抛出后端给出的原因
async function post(path, body, method = "POST") {
  const response = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    let message = `发送失败（${response.status}）`;
    try { message = (await response.json()).detail || message; } catch {}
    throw new Error(message);
  }
  return response.status === 204 ? null : response.json();
}

function showToast(message, duration = 2000) {
  $("toast").textContent = message;
  $("toast").classList.add("is-visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").classList.remove("is-visible"), duration);
}

// 左侧的三个会话类型图标：全部对话、群聊、私聊，始终只有选中的那个高亮。
// 图标右上角显示当前账号这种类型会话的未读数（全部对话是群聊加私聊的合计），停在「只看群聊」时也能看到私聊来了新消息
function renderTypeFilter() {
  const conversations = currentConversations();
  for (const item of TYPE_FILTERS) {
    const button = $(item.button);
    const on = state.typeFilter === item.type;
    button.classList.toggle("is-active", on);
    button.setAttribute("aria-pressed", String(on));
    button.title = item.type ? (on ? `${item.label}（再点一次显示全部对话）` : `只看${item.label}`) : "显示全部对话（群聊和私聊）";
    const unread = conversations.reduce((sum, conversation) => !item.type || conversation.conversationType === item.type ? sum + conversationUnread(conversation) : sum, 0);
    const badge = button.querySelector("[data-type-badge]");
    badge.hidden = !unread;
    badge.textContent = unread > 99 ? "99+" : String(unread);
    if (unread) button.title += `（${unread} 条未读）`;
  }
}

function renderRail() {
  syncPrivateExportControls();
  $("accountRail").innerHTML = accounts.map((account) => {
    const unread = conversationsByAccount[account.id].reduce((sum, item) => sum + conversationUnread(item), 0);
    return `<button class="rail-account" type="button" data-account="${account.id}" aria-current="${account.id === state.accountId}" aria-label="${escapeHtml(account.name)}" title="${escapeHtml(account.name)}${account.offline ? "（未登录）" : ""}">
      <span class="avatar ${account.tone}">${escapeHtml(account.avatarAlias || account.mark)}</span>${unread ? `<span class="rail-badge">${unread}</span>` : ""}
    </button>`;
  }).join("");
  renderTypeFilter();
}

// 点击左侧的会话类型图标：全部对话、群聊、私聊三项互斥，始终选中一项。
// 再点一次已选中的群聊或私聊，回到全部对话；「全部对话」本身没有取消状态
for (const item of TYPE_FILTERS) {
  $(item.button).addEventListener("click", () => {
    setTypeFilter(state.typeFilter === item.type ? "" : item.type);
    resetList();
    // 保留仍在列表中的会话，被筛掉时清空选择，不自动打开其他会话。
    if (!listedConversations().some((item) => item.id === state.conversationId)) {
      saveDraft();
      state.conversationId = null;
      restoreDraft();
    }
    renderTypeFilter();
    rerender();
  });
}

// 找到刷新前实际位于视口顶部的会话，列表行按位置排列。
function firstVisibleConversation(box, top) {
  let first = 0;
  let end = box.children.length;
  while (first < end) {
    const middle = Math.floor((first + end) / 2);
    if (box.children[middle].getBoundingClientRect().bottom <= top) first = middle + 1;
    else end = middle;
  }
  return box.children[first];
}

function renderList() {
  const box = $("conversationList");
  const conversations = currentConversations();
  // 「未读」的数字只统计当前选中的会话类型：只看群聊时是群聊的数量，只看私聊时是私聊的数量
  const ofSelectedType = (item) => !state.typeFilter || item.conversationType === state.typeFilter;
  const visible = conversations.filter((item) => {
    const matchSearch = !state.search || `${item.name} ${item.preview}`.toLowerCase().includes(state.search.toLowerCase());
    const matchFilter = state.filter === "all" || (state.filter === "unread" && conversationUnread(item) > 0);
    // 会话类型：选中了群聊或私聊时，只留下这种会话；都没有选中时不过滤
    const matchType = ofSelectedType(item);
    return matchSearch && matchFilter && matchType;
  });
  $("unreadCount").textContent = String(conversations.filter((item) => conversationUnread(item) > 0 && ofSelectedType(item)).length);
  const scrollTop = box.scrollTop;
  const viewportTop = box.getBoundingClientRect().top + box.clientTop;
  const anchor = scrollTop > 0 ? firstVisibleConversation(box, viewportTop) : null;
  const anchorId = anchor?.dataset.conversation;
  const anchorIndex = anchorId ? visible.findIndex((item) => item.id === anchorId) : -1;
  if (!state.search && anchorIndex >= state.listCount) {
    state.listCount = Math.min(visible.length, anchorIndex + LIST_PAGE);
  }
  // 按页从第一项往后扩展。已显示的前面几页仍可向上滚回去。
  const shown = state.search ? [...visible] : visible.slice(0, state.listCount);
  if (state.conversationId && !shown.some((item) => item.id === state.conversationId)) {
    const current = visible.find((item) => item.id === state.conversationId);
    if (current) shown.unshift(current);
  }
  const markup = visible.length ? shown.map((item) => `<button class="conversation ${item.id === state.conversationId ? "is-active" : ""}" type="button" role="listitem" data-conversation="${item.id}">
      <span class="avatar ${item.tone}">${escapeHtml(item.mark)}${item.conversationType === "group" ? `<i class="avatar-tag" title="群聊">${icon("users")}</i>` : ""}</span>
      <span class="conversation-main">
        <span class="conversation-line"><span class="conversation-name">${escapeHtml(item.name)}</span><time>${escapeHtml(item.time)}</time></span>
        <span class="conversation-preview">${escapeHtml(item.preview)}</span>
      </span>
      ${conversationUnread(item) ? `<span class="unread">${conversationUnread(item)}</span>` : ""}
    </button>`).join("")
    + (!state.search && state.listCount < visible.length ? '<div class="list-more">向下滚动显示更多会话</div>' : "")
    : `<div class="list-empty">${state.typeFilter ? `没有${TYPE_FILTERS.find((item) => item.type === state.typeFilter)?.label || ""}会话` : "没有匹配的会话"}</div>`;
  if (markup === conversationListMarkup) return;
  const anchorTop = anchorId ? anchor.getBoundingClientRect().top : 0;
  box.innerHTML = markup;
  conversationListMarkup = markup;
  const row = anchorIndex >= 0 ? box.querySelector(`[data-conversation="${CSS.escape(anchorId)}"]`) : null;
  box.scrollTop = row ? box.scrollTop + row.getBoundingClientRect().top - anchorTop : scrollTop;
}

// 接近底部且还有下一页时，继续追加会话。
$("conversationList").addEventListener("scroll", (event) => {
  const box = event.currentTarget;
  if (!box.lastElementChild?.classList.contains("list-more")) return;
  if (box.scrollTop + box.clientHeight < box.scrollHeight - 200) return;
  state.listCount += LIST_PAGE;
  renderList();
}, { passive: true });
function reportSuggestionAction(conversationId, recordId, action) {
  if (!recordId) return;
  const key = suggestionKey(conversationId, recordId);
  if (action === "shown") {
    if (shownSuggestions.has(key) || showingSuggestions.has(key)) return;
    showingSuggestions.add(key);
  }
  post("/api/suggestion/action", { conversationId, recordId, action })
    .then(() => { if (action === "shown") shownSuggestions.add(key); })
    .catch(() => {})
    .finally(() => { if (action === "shown") showingSuggestions.delete(key); });
}

function reportDisplayedSuggestion(conversationId, recordId) {
  const key = suggestionKey(conversationId, recordId);
  if (!recordId || document.visibilityState !== "visible" || shownSuggestions.has(key) || showingSuggestions.has(key)) return;
  // 等本轮渲染结束，再确认 ready 建议确实仍在前台显示；后台拉到数据不算显示。
  requestAnimationFrame(() => {
    const box = $("suggestion");
    const current = currentConversation();
    if (document.visibilityState !== "visible" || box.hidden || !box.getClientRects().length
      || current?.id !== conversationId || current.suggestion?.status !== "ready"
      || current.suggestion.recordId !== recordId || box.dataset.conversationId !== conversationId || box.dataset.recordId !== recordId) return;
    reportSuggestionAction(conversationId, recordId, "shown");
  });
}

function hideSuggestion(conversationId, recordId) {
  if (!recordId) return;
  hiddenSuggestions.add(suggestionKey(conversationId, recordId));
  if (suggestionEdits.get(conversationId)?.recordId === recordId) suggestionEdits.delete(conversationId);
  const current = currentConversation();
  if (current?.id === conversationId && current.suggestion?.recordId === recordId) renderSuggestion(current);
}

function renderSuggestion(conversation) {
  const box = $("suggestion");
  const enabled = config.settingAi !== false;
  if (!conversation || !enabled || currentAccount()?.offline) {
    box.hidden = true;
    box.dataset.editing = "";
    return;
  }
  const suggestion = conversation.suggestion || {};
  if ((suggestion.status !== "pending" && suggestion.status !== "ready")
    || hiddenSuggestions.has(suggestionKey(conversation.id, suggestion.recordId))) {
    box.hidden = true;
    box.dataset.editing = "";
    return;
  }
  box.hidden = false;
  box.dataset.conversationId = conversation.id;
  box.dataset.recordId = suggestion.recordId || "";
  box.dataset.messageId = suggestion.messageId || "";
  if (suggestion.status === "pending") {
    box.dataset.editing = "";
    box.innerHTML = `<div class="suggestion-head"><span class="suggestion-title">${icon("bolt")}AI 正在思考</span></div>`;
    return;
  }
  reportDisplayedSuggestion(conversation.id, suggestion.recordId);
  // 客服正在编辑建议时保持编辑框，不被定时刷新打断。
  // 对应的 AI 建议已经换成了新的一条时，旧建议不再有用，放弃编辑
  const editing = suggestionEdits.get(conversation.id);
  if (editing && (editing.recordId !== (suggestion.recordId || "")
    || editing.messageId !== (suggestion.messageId || ""))) suggestionEdits.delete(conversation.id);
  if (suggestionEdits.has(conversation.id)) {
    // 还在编辑同一条建议时不重建编辑框：重建会丢掉输入焦点、光标和选中的文字，打字就被打断了
    const editor = box.querySelector("textarea.suggestion-editor");
    const key = suggestionKey(conversation.id, suggestion.recordId || suggestion.messageId);
    if (editor && box.dataset.editing === key) return;
    box.dataset.editing = key;
    box.innerHTML = `<textarea class="suggestion-editor" aria-label="编辑 AI 建议">${escapeHtml(suggestionEdits.get(conversation.id).text)}</textarea>
      <div class="suggestion-actions" style="margin-top:6px"><button class="btn btn-primary btn-sm" type="button" data-act="save">保存并填入</button><button class="btn btn-sm" type="button" data-act="cancel">取消</button></div>`;
    return;
  }
  box.dataset.editing = "";
  const text = suggestion.text || "";
  const images = suggestion.images || [];
  const needsHuman = ["transfer", "reject"].includes(suggestion.action);
  const title = needsHuman ? (suggestion.action === "transfer" ? "AI 建议转人工" : "AI 无法回答")
    : suggestion.action === "clarify" ? "AI 建议追问" : "AI 建议";
  const actions = needsHuman
    ? `<button class="text-btn" type="button" data-act="dismiss" aria-label="忽略" title="忽略">${icon("close")}</button>`
    : `<button class="text-btn" type="button" data-act="edit">${icon("edit")}编辑</button>
       <button class="text-btn" type="button" data-act="use">填入</button>
       <button class="text-btn" type="button" data-act="dismiss" aria-label="忽略建议" title="忽略">${icon("close")}</button>`;
  box.innerHTML = `
    <div class="suggestion-head">
      <span class="suggestion-title">${icon(needsHuman ? "info" : "bolt")}${title}</span>
      <span class="suggestion-actions">${actions}</span>
    </div>
    ${text ? `<p class="suggestion-text">${escapeHtml(text)}</p>` : ""}
    ${images.length ? `<div class="msg-images suggestion-images">${images.map((url) => `<button type="button" data-preview="${escapeHtml(url)}" aria-label="预览图片"><img src="${escapeHtml(url)}" alt="AI 建议的图片"></button>`).join("")}</div>` : ""}`;
}

function renderMessages() {
  const conversation = currentConversation();
  const account = currentAccount();
  if (conversation && account) {
    // 这个会话的消息还没有加载过，或者之后来了新消息：去读取，读完再显示
    const cached = messageCache.get(conversation.id);
    // 会话来了新消息，或者有图片下载完成：消息的版本号变了，重新读取
    if (cached?.version !== conversation.messageVersion) {
      conversation.messages = cached?.messages || [];
      if (!messageLoading.has(conversation.id)) loadMessages(conversation);
      // 还一条消息都没有时先显示正在加载；已有旧消息时继续显示旧的，读完后再更新
      if (!cached) {
        $("messageScroller").innerHTML = '<div class="chat-empty"><span>正在加载消息…</span></div>';
        rendered = { conversation: null, key: "" };
        $("suggestion").hidden = true;
        return;
      }
    }
  }
  if (!conversation || !account) {
    $("contactName").textContent = "";
    $("accountTag").textContent = "";
    $("conversationState").textContent = "";
    $("contextBody").replaceChildren();
    $("contextPanel").hidden = true;
    $("detailsToggle").setAttribute("aria-expanded", "false");
    $("mentionButton").hidden = true;
    closeMentionMenu();
    // 链接里的会话在几个账号下都有：正在等客服选择账号，或者客服已经取消了选择
    if (accountChoices || choiceDismissed) {
      $("messageScroller").innerHTML = `<div class="chat-empty"><strong>${accountChoices ? "请选择账号" : "未打开会话"}</strong><span>${accountChoices ? "这个会话在几个账号里都有记录，请先选择要打开哪个账号" : "可以从左侧选择账号和会话"}</span></div>`;
      rendered = { conversation: null, key: "" };
      $("suggestion").hidden = true;
      return;
    }
    const typeLabel = TYPE_FILTERS.find((item) => item.type && item.type === state.typeFilter)?.label || "";
    const empty = account
      ? (listedConversations().length
        ? { title: "未打开会话", hint: "" }
        : { title: `这个账号还没有${typeLabel}会话`, hint: typeLabel ? "点左侧的「全部对话」图标可以显示全部会话" : "收到消息后会显示在左侧列表中" })
      : { title: workspace ? "此工作台还没有账号" : "工作台不存在", hint: "请在管理中台为它分配企微账号" };
    $("messageScroller").innerHTML = `<div class="chat-empty"><strong>${empty.title}</strong>${empty.hint ? `<span>${empty.hint}</span>` : ""}</div>`;
    rendered = { conversation: null, key: "" };
    $("suggestion").hidden = true;
    return;
  }
  $("contactName").textContent = conversation.name;
  $("accountTag").textContent = account.name;
  $("conversationState").innerHTML = conversation.pending ? '<i class="dot dot-amber"></i>待回复' : '<i class="dot dot-green"></i>已回复';
  // 每条消息是谁发的：我方发出的显示账号名称；对方发来的，群聊里显示这条消息的发送者，私聊里显示对方
  const senderOf = (message) => message.from === "out" ? account.name
    : (conversation.conversationType === "group" ? (message.senderName || conversation.name) : conversation.name);
  const html = conversation.messages.map((message) => {
    if (message.from === "system") {
      return `<div class="msg-system" data-message-id="${escapeHtml(message.id || "")}">
        <span>${escapeHtml(message.text || message.rawText || "")}</span>
        ${message.time ? `<time>${escapeHtml(message.time)}</time>` : ""}
      </div>`;
    }
    // 群聊里对方发来的消息，头像显示发送者名称的第一个字，和上方的名称对应；私聊里显示对方的
    const mark = conversation.conversationType === "group" && message.from === "in" && message.senderName
      ? message.senderName.trim().slice(0, 1) : conversation.mark;
    return `
    <div class="msg ${message.from === "out" ? "msg--out" : ""}" data-message-id="${escapeHtml(message.id || "")}">
      ${message.from === "in" ? `<span class="avatar avatar--sm ${conversation.tone}">${escapeHtml(mark)}</span>` : ""}
      <div class="msg-body">
        <span class="msg-meta">${escapeHtml(senderOf(message))} · ${escapeHtml(message.time)}</span>
        ${message.text ? `<div class="bubble">${formatMentions(message.text, message.mentions)}</div>` : ""}
        ${message.images?.length ? `<div class="msg-images">${message.images.map((url) => `<button type="button" data-preview="${escapeHtml(url)}" aria-label="预览图片"><img src="${escapeHtml(url)}" alt="图片"></button>`).join("")}</div>` : ""}
        ${message.audioUrl ? `<audio class="msg-audio" controls preload="metadata" src="${escapeHtml(message.audioUrl)}"></audio>` : ""}
        ${message.videoUrl ? `<video class="msg-video" controls preload="metadata" src="${escapeHtml(message.videoUrl)}"></video>` : ""}
        ${!message.text && !message.images?.length && !message.audioUrl && !message.videoUrl ? `<div class="bubble">${escapeHtml(message.kind === "image" ? "[图片加载失败]" : (message.rawText || `[${message.kind || "消息"}]`))}</div>` : ""}
        ${message.from === "out" ? `<span class="msg-status">${icon("check")}已发送</span>` : ""}
      </div>
    </div>`;
  }).join("");
  const scroller = $("messageScroller");
  // 内容和上次画的一样时不重画：重画会让正在向上翻看的阅读位置跳动
  const key = `${conversation.id}|${account.name}|${html}`;
  if (rendered.key === key) {
    renderSuggestion(conversation);
    renderContext(conversation, account);
    return;
  }
  // 第一次打开这个会话时显示最新的消息；之后停在底部附近才跟着新消息滚到底部，正在向上翻看时不打扰
  const firstOpen = rendered.conversation !== conversation.id;
  const grew = conversation.messages.length !== renderedCount[conversation.id];
  renderedCount[conversation.id] = conversation.messages.length;
  // 最后一条消息的底边离消息区的底边有多远。最后一条在屏幕下方时这个距离是负的，不算停在底部
  const box = scroller.getBoundingClientRect();
  const last = scroller.lastElementChild?.getBoundingClientRect();
  const nearBottom = !last || (last.bottom - box.bottom < 120 && last.bottom >= box.bottom - 120);
  // 同会话里其他消息变化时保留正在播放的音频/视频节点，避免刷新打断播放
  const keepPlaying = !firstOpen ? new Map(
    [...scroller.querySelectorAll("[data-message-id]")]
      .map((element) => [element.dataset.messageId, element])
      .filter(([, element]) => element.querySelector("audio, video"))
  ) : new Map();
  scroller.innerHTML = html;
  for (const element of scroller.querySelectorAll("[data-message-id]")) {
    const previous = keepPlaying.get(element.dataset.messageId);
    const media = previous?.querySelector("audio, video");
    if (media && !media.paused && element.querySelector(media.tagName.toLowerCase())) {
      const replacement = element.querySelector(media.tagName.toLowerCase());
      replacement.replaceWith(media);
    }
  }
  rendered = { conversation: conversation.id, key };
  syncMentionButton(conversation);
  loadGroupMembers(conversation);
  if (firstOpen || (grew && nearBottom)) scroller.scrollTop = scroller.scrollHeight;
  renderSuggestion(conversation);
  renderContext(conversation, account);
}

function formatMentions(text, mentions) {
  // 微灵发来的正文里，被 @ 的位置是“@成员ID”；换成“@名称”显示
  let html = escapeHtml(text);
  for (const mention of mentions || []) {
    html = html.split(`@${mention.userId}`).join(`<span class="mention-text">@${escapeHtml(mention.name)}</span>`);
  }
  return html;
}

function syncMentionButton(conversation) {
  const isGroup = conversation?.conversationType === "group";
  $("mentionButton").hidden = !isGroup;
  if (!isGroup) closeMentionMenu();
  else if (!$("mentionMenu").hidden) renderMentionMenu();
}

function renderMentionMenu() {
  const members = groupMembers[state.conversationId] || [];
  const query = mentionSearch.trim().toLowerCase();
  const visible = members.filter((member) => !query || member.name.toLowerCase().includes(query));
  const selected = new Set(state.mentions.map((item) => item.userId));
  $("mentionList").innerHTML = visible.length ? visible.map((member) => `
    <button type="button" data-mention="${escapeHtml(member.userId)}" class="${selected.has(member.userId) ? "is-selected" : ""}">
      <span class="avatar avatar--xs ${TONES[member.userId.length % TONES.length]}">${escapeHtml(member.name.slice(0, 1))}</span>
      <span>${escapeHtml(member.name)}</span>
      <svg class="mention-check" aria-hidden="true"><use href="${ICONS_URL}#i-check"></use></svg>
    </button>`).join("") : `<div class="mention-empty">${members.length ? "没有匹配的成员" : "正在加载群成员…"}</div>`;
}

function renderMentionStrip() {
  const strip = $("mentionStrip");
  strip.hidden = state.mentions.length === 0;
  strip.innerHTML = state.mentions.map((member, index) => `<span class="mention-chip">@${escapeHtml(member.name)}<button type="button" data-remove-mention="${index}" aria-label="取消提醒${escapeHtml(member.name)}" title="取消">${icon("close")}</button></span>`).join("");
}

function closeMentionMenu() {
  $("mentionMenu").hidden = true;
  $("mentionButton").setAttribute("aria-expanded", "false");
}

// 打开群聊时加载一次成员列表
async function loadGroupMembers(conversation) {
  if (!conversation || conversation.conversationType !== "group" || groupMembers[conversation.id]) return;
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(conversation.id)}/members`);
    groupMembers[conversation.id] = data.items;
  } catch (error) {
    showToast(error.message || "获取群成员失败");
    return;
  }
  if (state.conversationId === conversation.id) renderMentionMenu();
}

function openMentionMenu() {
  const open = $("mentionMenu").hidden;
  $("mentionMenu").hidden = !open;
  $("mentionButton").setAttribute("aria-expanded", String(open));
  if (open) { mentionSearch = ""; $("mentionSearch").value = ""; renderMentionMenu(); $("mentionSearch").focus(); }
  else $("mentionSearch").value = "";
}

function toggleMention(userId) {
  const members = groupMembers[state.conversationId] || [];
  const index = state.mentions.findIndex((item) => item.userId === userId);
  if (index >= 0) state.mentions.splice(index, 1);
  else {
    const member = members.find((item) => item.userId === userId);
    if (member) state.mentions.push(member);
  }
  renderMentionMenu();
  renderMentionStrip();
  saveDraft();
}

function renderContext(conversation, account) {
  const ids = [conversation.peerId].filter(Boolean);
  const idLabel = conversation.conversationType === "group" ? "群 ID" : "对方 ID";
  const idContent = ids.length
    ? ids.map((id) => `<span class="kv-id"><span class="kv-id-text">${escapeHtml(id)}</span><button class="icon-btn icon-btn--xs" type="button" data-copy-id="${escapeHtml(id)}" aria-label="复制 ID" title="复制">${icon("copy")}</button></span>`).join("")
    : `<span class="kv-id-empty">${conversation.conversationType === "group" ? "无法解析" : "无法确认"}</span>`;
  $("contextBody").innerHTML = `
    <div class="context-hero"><span class="avatar ${conversation.tone}">${escapeHtml(conversation.mark)}</span><div><h3>${escapeHtml(conversation.name)}</h3><p>${conversation.conversationType === "group" ? "企微群聊" : "企微客户"}</p></div></div>
    <section class="context-section"><h3>基本信息</h3>
      <div class="kv kv--id"><span>${idLabel}</span><span class="kv-id-list">${idContent}</span></div>
      <div class="kv"><span>来源账号</span><span>${escapeHtml(account.name)}</span></div>
      <div class="kv"><span>最近联系</span><span>${escapeHtml(conversation.time)}</span></div>
      <div class="kv"><span>会话状态</span><span>${conversation.pending ? "待回复" : "已回复"}</span></div>
    </section>
    <section class="context-section"><h3>备注</h3><div class="kv"><span>暂无备注</span></div></section>`;
}

function saveDraft() {
  const text = $("replyText").value;
  // 正文和附件都清空后解除来源；手动改写、轮询和新建议不改变现有来源。
  if (!text.trim() && !state.files.length) state.suggestionId = "";
  if (state.conversationId) drafts.set(state.conversationId, { text, files: [...state.files], mentions: [...state.mentions], suggestionId: state.suggestionId });
}
function resizeReplyText() {
  const input = $("replyText");
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
}
function restoreDraft() {
  const draft = drafts.get(state.conversationId);
  $("replyText").value = draft?.text || "";
  resizeReplyText();
  state.files = [...(draft?.files || [])];
  state.mentions = [...(draft?.mentions || [])];
  state.suggestionId = draft?.suggestionId || "";
  renderFiles();
  renderMentionStrip();
}
function renderFiles() {
  const strip = $("attachmentStrip");
  strip.hidden = state.files.length === 0;
  strip.innerHTML = state.files.map((file, index) => `<span class="attachment-chip"><img src="${escapeHtml(file.url)}" alt="待发送的图片"><button class="chip-remove" type="button" data-remove="${index}" aria-label="移除图片" title="移除">${icon("close")}</button></span>`).join("");
}

// 选择的图片先上传到服务器，发送时服务器把它交给微灵
async function addImages(files) {
  const images = Array.from(files).filter((file) => file.type.startsWith("image/"));
  for (const file of images) {
    const localUrl = URL.createObjectURL(file);
    const item = { url: localUrl, file: "" };
    state.files.push(item);
    renderFiles();
    try {
      const response = await fetch("/api/upload", { method: "POST", body: file });
      if (!response.ok) {
        let message = "图片上传失败";
        try { message = (await response.json()).detail || message; } catch {}
        throw new Error(message);
      }
      const data = await response.json();
      item.file = data.file;
      item.url = data.url;
    } catch (error) {
      state.files.splice(state.files.indexOf(item), 1);
      showToast(error.message || "图片上传失败");
    }
    renderFiles();
    saveDraft();
  }
}

function openAccount(accountId) {
  clearPendingChoice();
  saveDraft();
  resetList();
  state.accountId = accountId;
  // 切换账号只更新列表，等待客服手动打开会话。
  state.conversationId = null;
  restoreDraft();
  rerender();
}

$("accountRail").addEventListener("click", (event) => {
  const button = event.target.closest("[data-account]");
  // data- 属性取出来是文字，账号 ID 是数字，比较前先转成数字
  if (button && Number(button.dataset.account) !== state.accountId) openAccount(Number(button.dataset.account));
});
function syncPrivateExportControls() {
  const pending = !!privateExportController;
  $("exportPrivateButton").disabled = pending || !currentAccount();
  $("privateExportDialog").setAttribute("aria-busy", String(pending));
  $("privateExportDialog").querySelectorAll("[data-private-export]").forEach((button) => { button.disabled = pending; });
  $("privateExportProgress").hidden = !pending;
}

function showPrivateExportDialog() {
  if (privateExportController || $("privateExportDialog").open) return;
  const account = currentAccount();
  if (!account) { showToast("请先选择一个账号"); return; }
  privateExportAccountId = account.id;
  $("privateExportNote").textContent = `当前账号：「${account.name}」。导出不受会话筛选、搜索和分页影响。`;
  $("privateExportError").hidden = true;
  $("privateExportDialog").showModal();
  $("exportPrivateButton").setAttribute("aria-expanded", "true");
}

async function exportPrivateData(kind) {
  if (privateExportController) return;
  const account = currentAccount();
  if (!account || account.id !== privateExportAccountId) {
    $("privateExportError").textContent = "当前账号已变更，请取消后重新打开导出选择。";
    $("privateExportError").hidden = false;
    return;
  }
  // 选定导出选项时固定账号和文件名，后续刷新或切换账号不改变这次下载。
  const { id, name } = account;
  const contacts = kind === "contacts";
  const aiUsage = kind === "ai-usage";
  const resource = aiUsage ? "ai-reply-usage" : (contacts ? "private-contacts" : "private-messages");
  const label = aiUsage ? "AI建议回复使用记录" : (contacts ? "私聊与群聊 ID" : "全部私聊记录");
  const controller = new AbortController();
  privateExportController = controller;
  $("privateExportError").hidden = true;
  $("privateExportProgress").textContent = `正在导出「${name}」的${label}…`;
  syncPrivateExportControls();
  $("privateExportCancel").focus();
  let notice = "";
  let toastDuration = 2000;
  try {
    const response = await fetch(`/api/accounts/${encodeURIComponent(id)}/${resource}/export?workspaceSlug=${encodeURIComponent(requestedSlug)}`, { signal: controller.signal });
    if (!response.ok) {
      let message = `导出失败（${response.status}）`;
      try { message = (await response.json()).detail || message; } catch {}
      throw new Error(message);
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = aiUsage ? `${name}-AI建议回复使用记录.xlsx` : (contacts ? `${name}-会话ID.xlsx` : `${name}-私聊记录.csv`);
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notice = `已导出「${name}」的${label}`;
    const unresolvedCount = Number(response.headers.get("X-Unresolved-Count"));
    if (contacts && unresolvedCount > 0) {
      notice += `；${unresolvedCount} 个会话的 ID 无法确认，已留空`;
      toastDuration = 5000;
    }
  } catch (error) {
    if (!controller.signal.aborted) {
      $("privateExportError").textContent = error instanceof TypeError ? "下载失败，请检查网络连接后重试" : (error.message || "导出失败，请重试");
      $("privateExportError").hidden = false;
    }
  } finally {
    privateExportController = null;
    syncPrivateExportControls();
  }
  if (notice) {
    $("privateExportDialog").close();
    showToast(notice, toastDuration);
  } else if ($("privateExportDialog").open) {
    $("privateExportDialog").querySelector(`[data-private-export="${kind}"]`).focus();
  } else if (!$("exportPrivateButton").disabled && document.activeElement === document.body) {
    $("exportPrivateButton").focus();
  }
}

$("exportPrivateButton").addEventListener("click", showPrivateExportDialog);
$("privateExportDialog").addEventListener("click", (event) => {
  const button = event.target.closest("[data-private-export]");
  if (button) exportPrivateData(button.dataset.privateExport);
});
$("privateExportCancel").addEventListener("click", () => {
  privateExportController?.abort();
  $("privateExportDialog").close();
});
$("privateExportDialog").addEventListener("cancel", () => privateExportController?.abort());
$("privateExportDialog").addEventListener("close", () => {
  privateExportController?.abort();
  privateExportAccountId = null;
  $("exportPrivateButton").setAttribute("aria-expanded", "false");
  if (!$("exportPrivateButton").disabled) $("exportPrivateButton").focus();
});

$("conversationList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-conversation]");
  if (!button) return;
  clearPendingChoice();
  saveDraft();
  state.conversationId = button.dataset.conversation;
  restoreDraft();
  rerender();
});

document.querySelectorAll(".filter-pill").forEach((button) => button.addEventListener("click", () => {
  state.filter = button.dataset.filter;
  document.querySelectorAll(".filter-pill").forEach((item) => {
    const active = item === button;
    item.classList.toggle("is-active", active);
    item.setAttribute("aria-selected", String(active));
  });
  resetList();
  renderList();
}));
// 换了一组要显示的会话：从列表顶部重新开始显示
function resetList() { state.listCount = LIST_PAGE; $("conversationList").scrollTop = 0; }
$("conversationSearch").addEventListener("input", (event) => { state.search = event.target.value.trim(); resetList(); renderList(); });

// AI 建议：填入、编辑、忽略
$("suggestion").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-act]");
  if (!button) return;
  const conversation = currentConversation();
  if (!conversation) return;
  const suggestion = conversation.suggestion;
  const box = $("suggestion");
  // 后台刷新后页面可能还显示着上一条建议，不能把旧按钮的操作套在新建议上。
  if (suggestion?.status !== "ready" || box.dataset.conversationId !== conversation.id
    || box.dataset.recordId !== (suggestion.recordId || "")
    || box.dataset.messageId !== (suggestion.messageId || "")) { renderSuggestion(conversation); return; }
  const recordId = suggestion.recordId || "";
  const act = button.dataset.act;
  if (act === "dismiss") {
    if (recordId) hideSuggestion(conversation.id, recordId);
    else { suggestion.status = "dismissed"; renderSuggestion(conversation); }
    post("/api/suggestion/dismiss", { conversationId: conversation.id, recordId }).catch(() => {});
  }
  if (act === "use") {
    $("replyText").value = suggestion.text || "";
    state.suggestionId = recordId;
    resizeReplyText();
    addSuggestionImages(suggestion);
    saveDraft();
    reportSuggestionAction(conversation.id, recordId, "fill");
    $("replyText").focus();
  }
  if (act === "edit") {
    // 编辑框里的文字单独记下来，定时刷新重画编辑框时用它
    suggestionEdits.set(conversation.id, { text: suggestion.text || "", recordId, messageId: suggestion.messageId || "" });
    renderSuggestion(conversation);
    box.querySelector("textarea").focus();
  }
  if (act === "save") {
    const text = box.querySelector("textarea").value.trim();
    suggestionEdits.delete(conversation.id);
    $("replyText").value = text;
    state.suggestionId = recordId;
    resizeReplyText();
    addSuggestionImages(suggestion);
    saveDraft();
    reportSuggestionAction(conversation.id, recordId, "edit");
    renderSuggestion(conversation);
  }
  if (act === "cancel") { suggestionEdits.delete(conversation.id); renderSuggestion(conversation); }
});
// AI 建议的图片已经保存在服务器上，填入时和快捷输入的图片一样放进待发送区，发送时逐张发出
// 按服务器文件名去重：同一条建议填入两次、或填入后编辑再「保存并填入」时，不再重复加入（后端会逐张发送）
function addSuggestionImages(suggestion) {
  const images = suggestion.images || [];
  for (const url of images) {
    const name = url.split("/").pop();
    // 待发送区里手动选的图片等附件按各自的服务器文件名保留，不会被当成重复
    if (state.files.some((file) => file.file === name)) continue;
    state.files.push({ url, file: name });
  }
  if (images.length) renderFiles();
}

// 编辑 AI 建议时，每改一个字都记下来
$("suggestion").addEventListener("input", (event) => {
  if (!event.target.matches("textarea.suggestion-editor")) return;
  const conversationId = $("suggestion").dataset.conversationId;
  const recordId = $("suggestion").dataset.recordId;
  const messageId = $("suggestion").dataset.messageId;
  if (conversationId) suggestionEdits.set(conversationId, { text: event.target.value, recordId, messageId });
});

// 回复与附件
// @ 群成员
$("mentionButton").addEventListener("click", openMentionMenu);
$("mentionList").addEventListener("click", (event) => {
  const button = event.target.closest("[data-mention]");
  if (button) toggleMention(button.dataset.mention);
});
$("mentionSearch").addEventListener("input", (event) => { mentionSearch = event.target.value; renderMentionMenu(); });
$("mentionStrip").addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove-mention]");
  if (!button) return;
  state.mentions.splice(Number(button.dataset.removeMention), 1);
  renderMentionMenu();
  renderMentionStrip();
  saveDraft();
});
$("attachButton").addEventListener("click", () => $("attachmentInput").click());
$("attachmentInput").addEventListener("change", (event) => { addImages(event.target.files || []); event.target.value = ""; });
$("replyText").addEventListener("paste", (event) => {
  const files = Array.from(event.clipboardData?.files || []);
  if (files.some((file) => file.type.startsWith("image/"))) { event.preventDefault(); addImages(files); }
});
$("replyText").addEventListener("input", (event) => {
  resizeReplyText();
  saveDraft();
  // 在群聊里输入 @ 时直接弹出成员列表；这个 @ 只是触发操作，不留在正文里
  if (event.data === "@" && !$("mentionButton").hidden) {
    const input = $("replyText");
    const position = input.selectionStart;
    input.value = input.value.slice(0, position - 1) + input.value.slice(position);
    input.setSelectionRange(position - 1, position - 1);
    saveDraft();
    openMentionMenu();
  }
});
$("attachmentStrip").addEventListener("click", (event) => {
  const remove = event.target.closest("[data-remove]");
  if (!remove) return;
  const [file] = state.files.splice(Number(remove.dataset.remove), 1);
  if (file?.url.startsWith("blob:")) URL.revokeObjectURL(file.url);
  renderFiles();
  saveDraft();
});
$("emojiButton").addEventListener("click", () => { $("replyText").setRangeText("😊", $("replyText").selectionStart, $("replyText").selectionEnd, "end"); resizeReplyText(); $("replyText").focus(); });

// 快捷输入：当前账号能看到的全部快捷输入（所属分组的在前，账号自己的在后）
let quickInputs = [];
// 已经为哪个账号加载过，避免定时刷新时重复请求
let quickInputsAccountId = null;
async function loadQuickInputs() {
  const account = currentAccount();
  if (!account) { quickInputs = []; quickInputsAccountId = null; renderQuickInputs(); return; }
  // 切换到别的账号时才重新加载；同一个账号沿用已经加载的内容
  if (quickInputsAccountId === account.id) return;
  quickInputsAccountId = account.id;
  try {
    quickInputs = (await api(`/api/accounts/${account.id}/quick-inputs`)).items;
  } catch {
    quickInputs = [];
  }
  renderQuickInputs();
}

function renderQuickInputs() {
  $("quickReplyMenu").innerHTML = quickInputs.length ? quickInputs.map((item) => `
    <button type="button" class="quick-option" data-quick="${item.id}" title="${escapeHtml(item.content || "发送图片")}">
      <span class="quick-option-text">${escapeHtml(item.content) || (item.imageUrls.length ? `[${item.imageUrls.length} 张图片]` : "")}</span>
      ${item.imageUrls.length ? `<span class="quick-option-images">${item.imageUrls.map((url) => `<img src="${escapeHtml(url)}" alt="">`).join("")}</span>` : ""}
    </button>`).join("") : `<div class="quick-option-empty">这个账号还没有快捷输入</div>`;
}

// 点一条快捷输入：文字追加到输入框，图片加到待发送区，由客服确认后再发送
function useQuickInput(item) {
  const text = item.content.trim();
  if (text) {
    const input = $("replyText");
    // 输入框里已经有内容时换行追加，不覆盖正在写的内容
    input.value = input.value.trim() ? `${input.value.replace(/\s+$/, "")}\n${text}` : text;
    resizeReplyText();
  }
  for (const [index, name] of item.images.entries()) {
    // 和手动选择的图片一样放进待发送区，发送时逐张发出
    state.files.push({ url: item.imageUrls[index], file: name });
  }
  renderFiles();
  saveDraft();
  $("quickReplyMenu").hidden = true;
  $("quickReplyButton").setAttribute("aria-expanded", "false");
  $("replyText").focus();
}

$("quickReplyButton").addEventListener("click", () => {
  $("quickReplyMenu").hidden = !$("quickReplyMenu").hidden;
  $("quickReplyButton").setAttribute("aria-expanded", String(!$("quickReplyMenu").hidden));
});
$("quickReplyMenu").addEventListener("click", (event) => {
  const option = event.target.closest("[data-quick]");
  if (!option) return;
  const item = quickInputs.find((entry) => String(entry.id) === option.dataset.quick);
  if (item) useQuickInput(item);
});
// 点击到工具栏以外的地方时，收起快捷输入菜单和 @ 成员菜单。
// 工具栏的容器是 .cluster；点在它里面（包括按钮和菜单自身）不算外部点击
document.addEventListener("click", (event) => {
  if (!event.target.closest(".cluster")) { $("quickReplyMenu").hidden = true; closeMentionMenu(); }
});

// 合并发送交给后台执行；失败后由客服手动重试，相同内容继续使用原 operationId。
const sending = new Set();
const replyOperations = new Map();
function newReplyOperationId() {
  // 内网 HTTP 页面也能使用 getRandomValues，不依赖仅限安全上下文的 randomUUID。
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
function updateAfterSend(conversation, result) {
  // 发送前已经发出的工作台请求不能把发送后的状态覆盖回去。
  workspaceRevision += 1;
  const latest = allConversations().find((item) => item.id === conversation.id);
  if (!latest) return;
  if (result.conversation?.messageVersion >= latest.messageVersion) Object.assign(latest, result.conversation);
  if (state.conversationId === latest.id && document.visibilityState === "visible") {
    loadMessages(latest, true);
    rerender();
  } else {
    messageCache.delete(latest.id);
    if (messageLoading.has(latest.id)) messageReloading.add(latest.id);
    renderTitle();
  }
}
$("replyForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const conversation = currentConversation();
  const text = $("replyText").value.trim();
  if (!conversation || sending.has(conversation.id)) return;
  const files = state.files.filter((file) => file.file);
  if (!text && !files.length && !state.mentions.length) return;
  saveDraft();
  // 固定这次发送的内容和草稿来源，之后切会话、继续输入和新建议都不改变本次请求。
  const suggestionId = state.suggestionId;
  const sentSuggestionId = conversation.suggestion?.recordId || "";
  const sentMentions = [...state.mentions];
  const sentFiles = [...files];
  const fileNames = sentFiles.map((file) => file.file);
  const atUserIds = sentMentions.map((item) => item.userId);
  const signature = JSON.stringify([text, fileNames, atUserIds, suggestionId]);
  let operation = replyOperations.get(conversation.id);
  if (!operation || operation.signature !== signature) {
    operation = { signature, operationId: newReplyOperationId() };
    replyOperations.set(conversation.id, operation);
  }
  sending.add(conversation.id);
  document.querySelector(".send-btn").disabled = true;
  try {
    const result = await post("/api/send/reply", { conversationId: conversation.id, content: text, files: fileNames, atUserIds, suggestionId, operationId: operation.operationId });
    replyOperations.delete(conversation.id);
    // 只清这次发起发送的会话（A）的草稿。发送期间可能已经切到了别的会话（B），
    // 那时输入框、图片和 @ 显示的是 B 的内容，不能动；A 仍在当前时才更新输入区
    if (state.conversationId === conversation.id) {
      // 同样的文字如果已改为填入另一条建议，也属于新草稿，保留它和对应来源。
      if ($("replyText").value.trim() === text && state.suggestionId === suggestionId) {
        $("replyText").value = "";
        resizeReplyText();
      }
      state.mentions = state.mentions.filter((item) => !sentMentions.includes(item));
      state.files = state.files.filter((item) => !sentFiles.includes(item));
      renderMentionStrip();
      renderFiles();
      // 发送期间继续写的内容、新选的图片和 @ 留在 A 的草稿里；清空后才解除来源。
      saveDraft();
    } else {
      // 已切到 B 时，A 发送期间新增的内容保存在草稿里，同样只移除这次已发送的部分
      const draft = drafts.get(conversation.id);
      if (draft) {
        if (draft.text.trim() === text && draft.suggestionId === suggestionId) draft.text = "";
        draft.files = draft.files.filter((item) => !sentFiles.includes(item));
        draft.mentions = draft.mentions.filter((item) => !sentMentions.includes(item));
        if (!draft.text.trim() && !draft.files.length) draft.suggestionId = "";
        if (!draft.text && !draft.files.length && !draft.mentions.length) drafts.delete(conversation.id);
      }
    }
    // 状态由后台统一更新；本地只收起发送开始时的那条建议，不影响后来生成的新建议。
    hideSuggestion(conversation.id, sentSuggestionId);
    updateAfterSend(conversation, result);
  } catch (error) {
    showToast(error instanceof TypeError ? "发送失败，请检查网络连接后重试" : (error.message || "发送失败"));
  } finally {
    sending.delete(conversation.id);
    document.querySelector(".send-btn").disabled = !currentConversation() || !!currentAccount()?.offline || sending.has(state.conversationId);
  }
});

// 客户信息与图片预览
const setContextOpen = (open) => { $("contextPanel").hidden = !open; $("detailsToggle").setAttribute("aria-expanded", String(open)); };
// 复制对方 ID。浏览器不允许自动复制时，弹出让使用者手动复制的输入框
$("contextBody").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy-id]");
  if (!button) return;
  const text = button.dataset.copyId;
  if (!text) return;
  try { await navigator.clipboard.writeText(text); showToast("ID 已复制"); }
  catch { window.prompt("复制 ID", text); }
});
$("detailsToggle").addEventListener("click", () => setContextOpen($("contextPanel").hidden));
$("closeContext").addEventListener("click", () => setContextOpen(false));
$("messageScroller").addEventListener("click", (event) => {
  const image = event.target.closest("[data-preview]");
  if (!image) return;
  $("previewImage").src = image.dataset.preview;
  $("imagePreview").showModal();
});
$("closeImagePreview").addEventListener("click", () => $("imagePreview").close());

// 左侧的「配置快捷输入」：管理当前账号自己的快捷输入。改动立即保存，菜单随之更新
const QUICK_IMAGE_LIMIT = 5;
let quickPanelItems = [];
let quickPanelUploading = 0;

async function loadQuickPanel() {
  const account = currentAccount();
  quickPanelItems = account ? (await api(`/api/quick-inputs/account/${account.id}`)).items : [];
}

function renderQuickPanel() {
  const list = $("quickPanelList");
  list.innerHTML = quickPanelItems.length ? quickPanelItems.map((item) => `
    <div class="quick-input-row" data-panel-id="${item.id}">
      <div style="flex:1;min-width:0">
        <textarea rows="2" maxlength="2000" data-panel-text placeholder="要发送的文字，可以只发图片">${escapeHtml(item.content)}</textarea>
        <div class="quick-input-images">
          ${item.images.map((name, index) => `<span class="attachment-chip"><img src="/media/${escapeHtml(name)}" alt="图片 ${index + 1}">
            <button class="chip-remove" type="button" data-panel-remove-image="${index}" aria-label="移除这张图片" title="移除">${icon("close")}</button></span>`).join("")}
          ${item.images.length < QUICK_IMAGE_LIMIT ? `<button class="attachment-add" type="button" data-panel-add-image aria-label="添加图片" title="添加图片，最多 ${QUICK_IMAGE_LIMIT} 张">${icon("image")}</button>` : ""}
        </div>
      </div>
      <div class="quick-input-side">
        <button class="icon-btn" type="button" data-panel-delete title="删除" aria-label="删除">${icon("close")}</button>
      </div>
    </div>`).join("") : `<div class="quick-input-empty">这个账号还没有自己的快捷输入。点「添加一条」。</div>`;
  const account = currentAccount();
  $("quickPanelNote").textContent = account ? `只对「${account.name}」生效。分组共用的快捷输入会一起显示在菜单里，排在前面。` : "";
}

async function saveQuickPanelItem(id) {
  const item = quickPanelItems.find((entry) => entry.id === id);
  if (!item) return;
  if (!item.content.trim() && !item.images.length) { showToast("请填写文字或选择图片"); return; }
  try {
    Object.assign(item, await post(`/api/quick-inputs/${id}`, { content: item.content, images: item.images }, "PUT"));
  } catch (error) { showToast(error.message || "保存失败"); }
  renderQuickPanel();
  // 菜单里的内容跟着更新
  quickInputsAccountId = null;
  await loadQuickInputs();
}

$("quickInputButton").addEventListener("click", async () => {
  if (!currentAccount()) { showToast("请先选择一个账号"); return; }
  renderQuickPanel();
  $("quickPanel").showModal();
  try { await loadQuickPanel(); } catch (error) { showToast(error.message || "无法加载快捷输入"); }
  renderQuickPanel();
});
$("closeQuickPanel").addEventListener("click", () => $("quickPanel").close());
// 图片还在上传时关闭面板，会使这条快捷输入缺少图片
$("quickPanel").addEventListener("cancel", (event) => { if (quickPanelUploading) event.preventDefault(); });

$("addQuickPanelItem").addEventListener("click", async () => {
  const account = currentAccount();
  if (!account) return;
  try {
    const item = await post(`/api/quick-inputs/account/${account.id}`, { content: "新快捷输入", images: [] });
    quickPanelItems.push(item);
    renderQuickPanel();
    const textarea = $("quickPanelList").querySelector(`[data-panel-id="${item.id}"] textarea`);
    textarea.focus();
    textarea.select();
  } catch (error) { showToast(error.message || "添加失败"); }
});

$("quickPanelList").addEventListener("input", (event) => {
  const row = event.target.closest("[data-panel-id]");
  const item = quickPanelItems.find((entry) => entry.id === Number(row.dataset.panelId));
  if (event.target.matches("[data-panel-text]")) item.content = event.target.value;
});
// 文字改完后离开输入框时保存
$("quickPanelList").addEventListener("focusout", (event) => {
  if (!event.target.matches("[data-panel-text]")) return;
  saveQuickPanelItem(Number(event.target.closest("[data-panel-id]").dataset.panelId));
});

$("quickPanelList").addEventListener("click", (event) => {
  const row = event.target.closest("[data-panel-id]");
  if (!row) return;
  const id = Number(row.dataset.panelId);
  const item = quickPanelItems.find((entry) => entry.id === id);
  if (event.target.closest("[data-panel-add-image]")) {
    if (item.images.length >= QUICK_IMAGE_LIMIT) { showToast(`一条快捷输入最多带 ${QUICK_IMAGE_LIMIT} 张图片`); return; }
    // 选图后逐张上传，再保存这条快捷输入
    const input = $("quickPanelFileInput");
    input.onchange = async () => {
      const files = Array.from(input.files || []).slice(0, QUICK_IMAGE_LIMIT - item.images.length);
      input.value = "";
      quickPanelUploading += files.length;
      for (const file of files) {
        try {
          const response = await fetch("/api/upload", { method: "POST", body: file });
          if (!response.ok) throw new Error("图片上传失败");
          item.images.push((await response.json()).file);
        } catch (error) { showToast(error.message || "图片上传失败"); }
        quickPanelUploading -= 1;
      }
      await saveQuickPanelItem(id);
    };
    input.click();
    return;
  }
  const removeImage = event.target.closest("[data-panel-remove-image]");
  if (removeImage) {
    item.images.splice(Number(removeImage.dataset.panelRemoveImage), 1);
    saveQuickPanelItem(id);
    return;
  }
  if (event.target.closest("[data-panel-delete]")) {
    post(`/api/quick-inputs/${id}`, {}, "DELETE").catch((error) => showToast(error.message || "删除失败"));
    quickPanelItems = quickPanelItems.filter((entry) => entry.id !== id);
    renderQuickPanel();
    quickInputsAccountId = null;
    loadQuickInputs();
  }
});
function closeListMenu(restoreFocus = false) {
  $("listMoreMenu").hidden = true;
  $("listMore").setAttribute("aria-expanded", "false");
  listMenuAccountId = null;
  if (restoreFocus && !$("listMore").disabled) $("listMore").focus();
}

function renderListMenu() {
  const account = currentAccount();
  if (!$("listMoreMenu").hidden && listMenuAccountId !== account?.id) closeListMenu();
  $("listMore").disabled = !account;
  $("listMoreMenu").setAttribute("aria-busy", String(listActionPending));
  for (const button of $("listMoreMenu").querySelectorAll("[data-list-action]")) {
    button.setAttribute("aria-disabled", String(!account || listActionPending));
  }
  const hidden = !!account?.hideGroupUnread;
  const toggle = $("toggleGroupUnread");
  toggle.setAttribute("aria-checked", String(!hidden));
  toggle.querySelector("span:last-child").classList.toggle("is-on", !hidden);
}

function openListMenu(last = false) {
  renderListMenu();
  if (!currentAccount()) return;
  listMenuAccountId = state.accountId;
  $("listMoreMenu").hidden = false;
  $("listMore").setAttribute("aria-expanded", "true");
  const items = $("listMoreMenu").querySelectorAll("[data-list-action]");
  items[last ? items.length - 1 : 0].focus();
}

async function runListAction() {
  const account = currentAccount();
  if (!account || listActionPending) return;
  // 固定点击时的账号和目标值，等待期间切换账号不会操作到另一个账号。
  const hidden = !account.hideGroupUnread;
  listActionPending = true;
  closeListMenu(true);
  renderListMenu();
  let saved = false;
  let notice;
  try {
    await post(`/api/accounts/${encodeURIComponent(account.id)}/group-unread`,
      { workspaceSlug: requestedSlug, hidden }, "PUT");
    saved = true;
    const latest = accounts.find((item) => item.id === account.id);
    if (latest) latest.hideGroupUnread = hidden;
    notice = `「${account.name}」已${hidden ? "隐藏" : "显示"}群聊未读`;
  } catch (error) {
    notice = `操作失败，${error.message || "请稍后重试"}`;
  } finally {
    // 包括初始化、定时刷新及发送后的刷新，所有在途旧结果都在提交前检查此版本。
    workspaceRevision += 1;
    try {
      renderListMenu();
      renderRail();
      renderList();
      renderTitle();
      // 失败时也重新读取，处理请求已到达服务端但响应中断的情况。
      await refresh();
    } catch (error) {
      notice = `${saved ? `${notice}，但刷新失败` : `${notice}，刷新也失败`}，${error.message || "请稍后重试"}`;
    } finally {
      listActionPending = false;
      renderListMenu();
    }
    showToast(notice);
  }
}

$("listMore").addEventListener("click", () => {
  if ($("listMoreMenu").hidden) openListMenu();
  else closeListMenu(true);
});
$("listMore").addEventListener("keydown", (event) => {
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  event.preventDefault();
  openListMenu(event.key === "ArrowUp");
});
$("listMoreMenu").addEventListener("click", (event) => {
  const button = event.target.closest("[data-list-action]");
  if (button && button.getAttribute("aria-disabled") !== "true") runListAction();
});
$("listMoreMenu").addEventListener("keydown", (event) => {
  if (event.key === "Tab") { closeListMenu(true); return; }
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const items = [...$("listMoreMenu").querySelectorAll("[data-list-action]")];
  const current = items.indexOf(document.activeElement);
  let next = current + (event.key === "ArrowUp" ? -1 : 1);
  if (event.key === "Home") next = 0;
  if (event.key === "End") next = items.length - 1;
  items[(next + items.length) % items.length].focus();
});
for (const type of ["click", "focusin"]) {
  document.addEventListener(type, (event) => {
    if (!$("listActions").contains(event.target)) closeListMenu();
  });
}


document.addEventListener("keydown", (event) => {
  if (document.querySelector("dialog[open]")) return;
  if (event.key === "Escape" && !$("listMoreMenu").hidden) {
    event.preventDefault();
    closeListMenu(true);
    return;
  }
  const typing = ["INPUT", "TEXTAREA"].includes(document.activeElement.tagName);
  if (event.key === "/" && !typing) { event.preventDefault(); $("conversationSearch").focus(); }
  if (event.key === "Escape") setContextOpen(false);
});
// 回车发送前先弹窗确认：先确认，再真正提交发送；取消或按 Esc 保留输入框里的内容
function showSendConfirm() {
  const text = $("replyText").value.trim();
  const files = state.files.filter((file) => file.file);
  const mentions = state.mentions;
  if (!text && !files.length && !mentions.length) return;
  const meta = [
    files.length ? `附带 ${files.length} 张图片` : "",
    mentions.length ? `提醒 ${mentions.map((item) => `@${item.name}`).join("、")}` : "",
  ].filter(Boolean).join("；");
  $("sendConfirmPreview").innerHTML = `
    ${text ? `<div class="send-confirm-text">${escapeHtml(text)}</div>` : ""}
    ${meta ? `<div class="send-confirm-meta">${escapeHtml(meta)}</div>` : ""}`;
  $("sendConfirmNote").textContent = "请确认要发送给当前会话的内容：";
  $("sendConfirm").showModal();
  $("sendConfirmOk").focus();
}
$("replyText").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  if (event.repeat) return;
  const conversation = currentConversation();
  if (!conversation || sending.has(conversation.id) || currentAccount()?.offline || $("replyText").disabled) return;
  showSendConfirm();
});
$("sendConfirmCancel").addEventListener("click", () => $("sendConfirm").close());
// 确认框里再按一次回车直接发送；输入法正在组字时不提交
$("sendConfirm").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  // 焦点在「取消」上时交给按钮本身处理，避免想取消却把消息发出去
  if (event.target.closest("#sendConfirmCancel")) return;
  event.preventDefault();
  if (event.repeat) return;
  $("sendConfirmForm").requestSubmit($("sendConfirmOk"));
});
$("sendConfirmForm").addEventListener("submit", (event) => {
  event.preventDefault();
  $("sendConfirm").close();
  $("replyForm").requestSubmit();
});
$("sendConfirm").addEventListener("close", () => {
  if (!$("replyText").disabled) $("replyText").focus();
});

// 先加载一次，之后定时刷新，让新消息自动出现；刷新时保留输入框里的草稿。
// 页面在后台时只更新数据：不重画页面，也不把当前会话记为已读，只更新标签页上的未读提醒。
// 是否在后台以请求返回时的实际状态为准：请求发出后才切到后台的，返回后也只更新标题，不把没看到的消息记为已读
async function refresh() {
  if (!await loadWorkspace()) return;
  $("workspaceName").textContent = workspace.name;
  if (document.visibilityState === "visible") renderListMenu();
  if (accounts.length) {
    if (document.visibilityState !== "visible") { renderTitle(); return; }
    // 链接里的会话在几个账号下都有、客服还没有选择：不选中任何会话，由客服在对话框里选
    if (accountChoices) {
      renderRail();
      renderMessages();
      renderList();
      renderTitle();
      showAccountPicker();
      return;
    }
    // 客服取消了选择：保持没有选中会话的状态，不再弹出对话框
    if (choiceDismissed) {
      renderRail();
      renderMessages();
      renderList();
      renderTitle();
      return;
    }
    rerender();
  } else {
    // 最后一个账号被移走：清掉账号栏、会话列表、快捷输入和标题上原账号的信息，标签页名回到工作台名，未读提醒停止
    $("activeAccountName").textContent = "无账号";
    $("replyText").disabled = true;
    document.querySelector(".send-btn").disabled = true;
    renderRail();
    renderMessages();
    renderList();
    loadQuickInputs();
    renderTitle();
  }
}
// 每隔几秒刷新一次。页面在后台时继续拉取数据，只更新标签页上的未读提醒；
// 回到前台时马上刷新一次并重新显示页面
const REFRESH_MS = 5000;
let refreshing = false;
// 请求还没返回时页面回到了前台：记下来，请求结束后再补一次刷新（见 runRefresh）
let refreshWhenIdle = false;
function runRefresh() {
  refreshing = true;
  refresh().catch(() => {}).finally(() => {
    refreshing = false;
    if (!refreshWhenIdle) return;
    refreshWhenIdle = false;
    if (document.visibilityState === "visible") runRefresh();
  });
}
setInterval(() => {
  if (refreshing) return;
  runRefresh();
}, REFRESH_MS);
// 从别的标签页切回来时立即刷新，不用等下一个周期。
// 后台发出的请求还没返回时回到前台：这次先不另发请求，等它返回后由 runRefresh 补一次，
// 否则页面会停在切走之前的显示，直到下一个周期
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (refreshing) { refreshWhenIdle = true; return; }
  runRefresh();
});

refresh().catch((error) => {
  $("workspaceName").textContent = "无法加载工作台";
  $("activeAccountName").textContent = error.message;
  $("replyText").disabled = true;
  document.querySelector(".send-btn").disabled = true;
  $("messageScroller").innerHTML = `<div class="chat-empty"><strong>无法加载工作台</strong><span>${escapeHtml(error.message)}</span></div>`;
  rendered = { conversation: null, key: "" };
});
// 服务重启后，页面上运行的脚本可能已经过期。定时检查一次，发现服务重启过就重新加载页面。
// 正在输入、编辑、使用对话框或下载时不 reload，避免打断操作
async function watchServerRestart() {
  const opened = performance.timeOrigin;
  const busy = () => $("replyText").value.trim() || state.files.length || state.mentions.length || suggestionEdits.size
    || privateExportController || document.querySelector("dialog[open]");
  setInterval(async () => {
    if (document.visibilityState !== "visible" || busy()) return;
    let startedAt;
    try { const response = await fetch("/health"); if (!response.ok) return; startedAt = (await response.json()).startedAt; } catch { return; }
    // 健康检查等待期间也可能开始输入或打开对话框，返回后再次核对。
    if (document.visibilityState === "visible" && !busy() && startedAt * 1000 > opened) location.reload();
  }, 30000);
}
watchServerRestart();
