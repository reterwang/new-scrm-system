// 设置页：资产和分组设置。
// 资产是所有分组共用的外部服务；分组设置决定这个分组开启哪些功能、选用哪些资产。
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  // 图标地址带上打开页面时的时间标记，每次打开都重新获取图标文件，不沿用浏览器缓存
const ICONS_URL = `./icons.svg?v=${Date.now().toString(36)}`;
const icon = (name) => `<svg aria-hidden="true"><use href="${ICONS_URL}#i-${name}"></use></svg>`;
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);

  const KIND = {
    ai: { label: "AI 服务", short: "AI", fields: [["baseUrl", "服务地址", "https://..."]], secret: "api_key", secretLabel: "API Key" },
    feishu: { label: "应用机器人", short: "飞", fields: [["appId", "应用 ID", "cli_..."]], secret: "app_secret", secretLabel: "应用密钥" },
    // 飞书表只保存一张多维表的地址，没有密钥。用哪个机器人读写由各功能自己选择
    table: { label: "飞书表", short: "表", fields: [["url", "表地址", "https://xxx.feishu.cn/base/xxxx?table=tblxxxx"]] },
  };

  let assets = [];
  let workspaces = [];
  let currentWorkspaceId = null;
  // 当前页面上的分组设置，点保存才生效；手动推送只使用已保存的通知目标
  let draft = null;
  let savedSettings = null;
  const aiUsageReportPushStates = {};
  let activeSettingsPanel = "whitelist";
  let activeNewFriendTab = "config";
  let workspaceSettingsRequest = 0;
  let draftRevision = 0;
  let settingsSaving = false;
  let settingsError = null;
  let editingAssetId = null;
  let toastTimer;
  const accountName = (account) => account.username || account.corpName || `账号 ${account.id}`;

  function toast(message) {
    $("toast").textContent = message;
    $("toast").classList.add("is-visible");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => $("toast").classList.remove("is-visible"), 2000);
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    if (!response.ok) {
      let message = `请求失败（${response.status}）`;
      try { message = (await response.json()).detail || message; } catch {}
      throw new Error(typeof message === "string" ? message : "提交的内容有误，请检查后重试");
    }
    return response.json();
  }

  async function run(task, message) {
    try { await task(); if (message) toast(message); }
    catch (error) { toast(error.message || "操作失败"); }
  }

  // ---------- 资产 ----------
  async function loadAssets() {
    assets = (await api("/api/assets")).items;
    renderAssets();
    if (draft && $("page-group-settings").hidden === false) {
      const suggested = draft.settingNewFriend && suggestNewFriendAssets();
      refreshSettingsAssetControls();
      if (suggested) markDirty();
    }
  }

  function assetCard(asset) {
      const kind = KIND[asset.kind] || { label: asset.kind, short: "?", fields: [] };
      const detail = kind.fields.map(([key, label]) => asset.config[key] ? `<div title="${escapeHtml(asset.config[key])}">${escapeHtml(label)}：${escapeHtml(asset.config[key])}</div>` : "").join("");
      // 飞书表没有密钥，不显示密钥徽章
      const badge = kind.secret
        ? `<span class="asset-badge ${asset.secret ? "" : "is-missing"}">${asset.secret ? `${icon("check")}${KIND[asset.kind].secretLabel}<span class="secret-dots" data-secret="${escapeHtml(asset.secret)}" hidden>${escapeHtml(asset.secret)}</span><span class="secret-dots" data-secret-dots>●●●●●●●●</span><button class="icon-btn icon-btn--xs" type="button" data-reveal-secret title="显示密钥" aria-label="显示密钥">${icon("eye")}</button>` : "密钥未配置"}</span>`
        : "";
      return `<article class="asset-card">
        <span class="asset-icon">${escapeHtml(kind.short)}</span>
        <div class="asset-main">
          <strong>${escapeHtml(asset.name)}<span class="asset-kind">${escapeHtml(kind.label)}</span></strong>
          <div class="asset-meta">${detail || "<div>尚未填写</div>"}</div>
          ${badge}
        </div>
        <div class="asset-actions">
          <button class="icon-btn" type="button" data-edit-asset="${asset.id}" title="编辑" aria-label="编辑${escapeHtml(asset.name)}">${icon("edit")}</button>
          <button class="icon-btn" type="button" data-delete-asset="${asset.id}" title="删除" aria-label="删除${escapeHtml(asset.name)}">${icon("close")}</button>
        </div>
      </article>`;
  }

  function renderAssets() {
    for (const kind of Object.keys(KIND)) {
      const items = assets.filter((asset) => asset.kind === kind);
      $(`assetList-${kind}`).innerHTML = items.map(assetCard).join("")
        || `<div class="cell-empty">还没有${KIND[kind].label}。点击右上角「添加资产」。</div>`;
    }
  }

  function renderAssetFields(kind, config = {}, secret = "") {
    const info = KIND[kind];
    // 飞书表没有密钥，只填表地址
    $("assetFields").innerHTML = info.fields.map(([key, label, placeholder]) => `
      <label class="field" for="assetField_${key}">${label}</label>
      <input class="input" id="assetField_${key}" data-asset-field="${key}" value="${escapeHtml(config[key] || "")}" placeholder="${placeholder}">`).join("")
      + (info.secret ? `
      <label class="field" for="assetSecret">${info.secretLabel}</label>
      <div class="secret-input">
        <input class="input" id="assetSecret" type="password" autocomplete="off" value="${escapeHtml(secret)}" placeholder="请输入${info.secretLabel}">
        <button class="icon-btn" type="button" id="toggleSecret" title="显示或隐藏" aria-label="显示或隐藏密钥">${icon("eye")}</button>
      </div>` : "");
  }

  function openAssetDialog(asset) {
    editingAssetId = asset ? asset.id : null;
    $("assetDialogTitle").textContent = asset ? "编辑资产" : "添加资产";
    $("assetKind").value = asset ? asset.kind : "ai";
    $("assetKind").disabled = !!asset;
    $("assetName").value = asset ? asset.name : "";
    renderAssetFields($("assetKind").value, asset?.config, asset?.secret);
    $("assetDialog").showModal();
    if (!asset) $("assetName").focus();
  }

  $("assetKind").addEventListener("change", () => renderAssetFields($("assetKind").value));

  // 密钥默认显示为圆点，点击眼睛后显示明文
  const toggleSecret = (input, button) => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    button.setAttribute("title", show ? "隐藏密钥" : "显示密钥");
  };
  $("assetForm").addEventListener("click", (event) => {
    if (event.target.closest("#toggleSecret")) toggleSecret($("assetSecret"), $("toggleSecret"));
  });
  for (const list of [$("assetList-ai"), $("assetList-feishu"), $("assetList-table")]) list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-reveal-secret]");
    if (!button) return;
    const card = button.closest(".asset-badge");
    const dots = card.querySelector("[data-secret-dots]");
    const plain = card.querySelector("[data-secret]");
    dots.hidden = !dots.hidden;
    plain.hidden = !plain.hidden;
    button.title = plain.hidden ? "显示密钥" : "隐藏密钥";
  });
  $("addAssetButton").addEventListener("click", () => openAssetDialog(null));
  for (const list of [$("assetList-ai"), $("assetList-feishu"), $("assetList-table")]) list.addEventListener("click", (event) => {
    const edit = event.target.closest("[data-edit-asset]");
    if (edit) { openAssetDialog(assets.find((a) => a.id === Number(edit.dataset.editAsset))); return; }
    const remove = event.target.closest("[data-delete-asset]");
    if (remove) {
      const asset = assets.find((a) => a.id === Number(remove.dataset.deleteAsset));
      if (confirm(`确定删除资产「${asset.name}」吗？正在使用它的分组需要重新选择。`)) {
        run(() => api(`/api/assets/${asset.id}`, { method: "DELETE" }).then(loadAssets), "资产已删除");
      }
    }
  });
  $("assetForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const kind = $("assetKind").value;
    const config = {};
    document.querySelectorAll("[data-asset-field]").forEach((input) => { config[input.dataset.assetField] = input.value.trim(); });
    // 飞书表没有密钥输入框
    const secret = ($("assetSecret")?.value || "").trim();
    const body = editingAssetId ? { config, ...(secret ? { secret } : {}) } : { kind, name: $("assetName").value.trim(), config, secret };
    const name = editingAssetId ? $("assetName").value.trim() : body.name;
    if (editingAssetId) body.name = name;
    if (!name) { toast("请填写资产名称"); return; }
    // 资产保存后要能直接使用，所以地址、应用 ID 和密钥也必须填写（飞书表没有密钥，只填表地址）
    const missing = document.querySelector("[data-asset-field]");
    if (missing && !missing.value.trim()) { missing.focus(); toast(`请填写${KIND[kind].fields[0][1]}`); return; }
    if (KIND[kind].secret && !secret && !editingAssetId) { $("assetSecret").focus(); toast("请填写密钥"); return; }
    run(async () => {
      await api(editingAssetId ? `/api/assets/${editingAssetId}` : "/api/assets", { method: editingAssetId ? "PUT" : "POST", body: JSON.stringify(body) });
      $("assetDialog").close();
      await loadAssets();
    }, "资产已保存");
  });
  ["closeAssetDialog", "cancelAsset"].forEach((id) => $(id).addEventListener("click", () => $("assetDialog").close()));

  loadAssets().catch((error) => toast(error.message || "无法加载资产"));

  // ---------- 分组设置 ----------
  // 功能的作用范围选项，和后端的顺序一致
  const SCOPE_OPTIONS = [["private", "私聊"], ["allGroups", "全部群聊"], ["whitelistGroups", "白名单的群聊"]];

  const FEATURES = [
    { panel: "ai", key: "settingAi", title: "AI 建议回复", desc: "客户发来消息后生成回复建议，由客服决定是否发送。地址在「通用设置」里配置。", scope: "aiScope" },
    { panel: "sku", key: "settingSku", title: "SKU 补全", desc: "客户连续发来的消息先合在一起（等 15 秒没有新消息），识别里面的产品并补全品牌、型号和属性，写入求购表，再往飞书通知群发提醒。不会回复客户，也不改动客户的原话。", assetKey: "skuAsset", kind: "ai", extra: "sku", scope: "skuScope" },
    { panel: "notify", key: "settingNotify", title: "消息群提醒", desc: "客户发来消息后，把消息发到飞书群并 @ 相关同事，提醒他们去工作台查看。不会回复客户。客户连续发来的消息会合成一张卡片（等 15 秒没有新消息）。SKU 补全之后的提醒是另一个功能，在「SKU 补全」里设置。", assetKey: "notifyAsset", kind: "feishu", extra: "notify", scope: "notifyScope" },
    { panel: "new-friend", key: "settingNewFriend", title: "新好友自动建群", desc: "开启并保存后，系统会按既定流程与新好友沟通、按需建群并同步客户表；建群后的入群招呼语可在下方编辑。", assetKey: "newFriendAsset", kind: "ai", extra: "newFriend", wide: true },
    { panel: "table-free", key: "settingTableSendFree", title: "自由市场读表发消息", desc: "每隔 20 秒读取挑货记录表，把日期是今天、还没发送的记录用企微发出去：先发文字，再按顺序发图片，全部发完后把表里的「是否已发送」改成「是」。表里没有发送人，由这个分组里在目标群里的账号发送。", extra: "tableSendFree" },
    { panel: "join-guide", key: "settingJoinGuide", title: "进群指引", desc: "私聊里，我方发过包含「欢迎语关键词」的消息后，客户再说到「进群关键词」，就自动按顺序发两张图片（进群申请指引、资源顾问的企微码），不带文字。每段咨询只发一次。不经过 AI。", extra: "joinGuide" },
    { panel: "table-service", key: "settingTableSendService", title: "客服读表发消息", desc: "每隔 20 秒读取客服发消息表，把日期是今天、到了设定时间、还没发送的记录用企微发出去。表里「发送方ID」填的是哪个账号，就由哪个账号发送。发送失败时把原因写进表里的「错误信息」，清空后会重新发送。", extra: "tableSendService" },
  ];

  const SETTINGS_PANELS = [
    { panel: "whitelist", title: "白名单" }, ...FEATURES,
    { panel: "quick-inputs", title: "快捷输入" },
  ];

  const toggleHtml = (key, title, desc, on, warning = "") => `
    <div class="feature-head">
      <h2 id="heading_${key}">${escapeHtml(title)}</h2>
      <span class="feature-warning" data-group-settings-warning="${key}" ${warning ? "" : "hidden"}>${escapeHtml(warning)}</span>
      <span class="group-settings-feature-state">${on ? "已启用" : "未启用"}</span>
      <button class="toggle ${on ? "is-on" : ""}" id="toggle_${key}" type="button" role="switch" aria-checked="${on}" aria-label="${escapeHtml(title)}" data-toggle="${key}"></button>
    </div>
    <p class="feature-desc">${escapeHtml(desc)}</p>`;

  // 只在被替换区块确实包含焦点时恢复；异步更新其他区块不碰正在输入的控件。
  function replaceSettingsBlock(box, html) {
    if (!box) return;
    const focused = box.contains(document.activeElement) ? document.activeElement : null;
    const identity = focused ? Array.from(focused.attributes).filter((attr) => attr.name === "id" || attr.name.startsWith("data-")).map((attr) => [attr.name, attr.value]) : [];
    const selection = focused && typeof focused.selectionStart === "number" ? [focused.selectionStart, focused.selectionEnd, focused.selectionDirection] : null;
    const scrolls = Array.from(box.querySelectorAll(".member-picker, .table-wrap")).map((node) => [node.scrollTop, node.scrollLeft]);
    const template = document.createElement("template");
    template.innerHTML = html.trim();
    const replacement = template.content.firstElementChild;
    box.replaceWith(replacement);
    replacement.querySelectorAll(".member-picker, .table-wrap").forEach((node, index) => {
      if (scrolls[index]) [node.scrollTop, node.scrollLeft] = scrolls[index];
    });
    if (!focused || !identity.length || replacement.closest("[hidden]")) return;
    const candidates = [replacement, ...replacement.querySelectorAll("input, textarea, select, button, [tabindex]")];
    const next = candidates.find((node) => node.tagName === focused.tagName && identity.every(([name, value]) => node.getAttribute(name) === value));
    if (next && !next.disabled && !next.closest("[hidden]")) {
      next.focus({ preventScroll: true });
      if (selection) next.setSelectionRange(...selection);
    }
  }

  // 功能的作用范围：多选。「全部群聊」和「白名单的群聊」互斥，勾上一个时取消另一个
  function scopeFields(feature) {
    const chosen = draft[feature.scope] || [];
    const needsWhitelist = !draft.whitelistId;
    return `<div class="field-row" data-group-settings-scope="${feature.scope}"><label>作用范围</label><div>
      ${SCOPE_OPTIONS.map(([key, label]) => `<label class="check-row"><input type="checkbox" value="${key}" ${chosen.includes(key) ? "checked" : ""} data-scope-for="${feature.scope}" data-scope-value="${key}">${label}</label>`).join("")}
      <p class="field-hint">至少选择一项。${needsWhitelist && chosen.includes("whitelistGroups") ? "选择了「白名单的群聊」，需要先为这个分组选择一份白名单。" : "「全部群聊」和「白名单的群聊」不能同时选择。"}</p></div></div>`;
  }

  // 选择资产的下拉框；功能打开但没有可选资产时提示先去添加
  function assetSelect(key, kind, value) {
    const options = assets.filter((asset) => asset.kind === kind);
    if (!options.length) {
      return `<div class="field-row" data-group-settings-asset-field="${key}"><label>使用资产</label><div><span class="field-empty">还没有可用的${KIND[kind].label}，请先在「资产」里添加。</span></div></div>`;
    }
    return `<div class="field-row" data-group-settings-asset-field="${key}"><label for="select_${key}">使用资产</label>
      <select class="input" id="select_${key}" data-asset-select="${key}">
        <option value="">请选择</option>
        ${options.map((asset) => `<option value="${asset.id}" ${String(asset.id) === String(value || "") ? "selected" : ""}>${escapeHtml(asset.name)}${asset.secret ? "" : "（密钥未配置）"}</option>`).join("")}
      </select></div>`;
  }

  // 飞书的群和成员列表：按机器人和群缓存，避免重复请求
  const feishuGroups = {};
  const feishuMembers = {};
  // 正在从飞书读取的列表，key 形如 "groups:3" 或 "members:3:oc_x"
  const feishuLoading = {};
  // 成员搜索框里正在输入的关键词，按用途各记一个（notify 是消息群提醒，sku 是 SKU 补全提醒）
  const memberQueries = { notify: "", sku: "" };

  async function loadFeishuGroups(botId) {
    const key = `groups:${botId}`;
    if (feishuGroups[botId] || feishuLoading[key]) return;
    feishuLoading[key] = true;
    try {
      feishuGroups[botId] = (await api(`/api/assets/${botId}/feishu/groups`)).items;
    } catch (error) {
      toast(error.message || "无法读取飞书群列表");
      feishuGroups[botId] = [];
    } finally {
      delete feishuLoading[key];
    }
    for (const purpose of Object.keys(TARGET)) {
      if (draft && Number(draft[TARGET[purpose].asset]) === Number(botId)) refreshNotifyFields(purpose, "groups");
    }
    refreshNewFriendResultFields(botId);
    refreshAiUsageReportFields(botId);
  }

  async function loadFeishuMembers(botId, chatId) {
    const key = `members:${botId}:${chatId}`;
    if (feishuMembers[key] || feishuLoading[key]) return;
    feishuLoading[key] = true;
    try {
      feishuMembers[key] = (await api(`/api/assets/${botId}/feishu/members?chatId=${encodeURIComponent(chatId)}`)).items;
    } catch (error) {
      toast(error.message || "无法读取群成员");
      feishuMembers[key] = [];
    } finally {
      delete feishuLoading[key];
    }
    for (const purpose of Object.keys(TARGET)) {
      const target = TARGET[purpose];
      if (draft && Number(draft[target.asset]) === Number(botId) && draft[target.chat] === chatId) refreshNotifyFields(purpose, "members");
    }
  }

  // 飞书列表返回只更新群/成员相关行，保留模型、延迟等输入节点。
  function refreshNotifyFields(purpose = "notify", part = "all") {
    const box = document.querySelector(`#groupSettings [data-${purpose}-fields]`);
    if (!box || !draft) return;
    if (part === "all") { replaceSettingsBlock(box, targetFields(purpose, draft)); return; }
    const template = document.createElement("template");
    template.innerHTML = targetFields(purpose, draft);
    const fields = part === "groups" ? [`${purpose}-group-field`] : [`${purpose}-members-field`, "notify-owners-field"];
    for (const field of fields) {
      const current = box.querySelector(`[data-${field}]`);
      const next = template.content.querySelector(`[data-${field}]`);
      if (current && next) replaceSettingsBlock(current, next.outerHTML);
    }
  }

  function refreshMemberPicker(purpose) {
    const target = TARGET[purpose];
    const box = document.querySelector(`#groupSettings [data-${purpose}-member-picker]`);
    const members = (draft[target.members] || []).map((item) => item.openId);
    replaceSettingsBlock(box, `<div data-${purpose}-member-picker>${memberPicker(purpose, draft[target.asset], draft[target.chat], members)}</div>`);
  }

  // 「选通知群、@ 成员」这部分，两个功能各有一份设置
  const TARGET = {
    notify: { asset: "notifyAsset", chat: "notifyChat", members: "notifyMembers" },
    sku: { asset: "skuNotifyAsset", chat: "skuNotifyChat", members: "skuNotifyMembers" },
  };
  // 设置里的键名写成标签上的 data- 名称，例如 notifyChat -> data-notify-chat
  const dataName = (name) => "data-" + name.replace(/[A-Z]/g, (char) => "-" + char.toLowerCase());

  const memberKey = (botId, chatId) => `members:${botId}:${chatId}`;

  // 选择飞书成员的复选框列表。selected 是已选的 open_id 数组
  function memberPicker(purpose, botId, chatId, selected) {
    const all = feishuMembers[memberKey(botId, chatId)];
    if (!all) return '<div class="field-hint">正在读取群成员…</div>';
    if (!all.length) return '<div class="field-hint">这个群里还没有成员。</div>';
    const query = memberQueries[purpose].trim().toLowerCase();
    const shown = all.filter((member) => !query || member.name.toLowerCase().includes(query));
    return `
      <input class="input" ${dataName(purpose + "MemberSearch")} placeholder="搜索成员" value="${escapeHtml(memberQueries[purpose])}" style="max-width:240px;margin-bottom:6px">
      <div class="member-picker">
        ${shown.map((member) => `<label class="member-option"><input type="checkbox" value="${escapeHtml(member.openId)}" ${selected.includes(member.openId) ? "checked" : ""} ${dataName(purpose + "PickMember")}="${escapeHtml(member.openId)}">
          <span>${escapeHtml(member.name)}</span></label>`).join("") || '<div class="field-hint">没有匹配的成员。</div>'}
      </div>`;
  }

  // 「通知群」和「@ 的成员」两个设置项。消息群提醒和 SKU 补全提醒各有一份
  function targetFields(purpose, settings) {
    const target = TARGET[purpose];
    const botId = settings[target.asset];
    const chatId = settings[target.chat];
    const groups = feishuGroups[botId];
    // 选过的成员保存为 {openId, name}
    const members = settings[target.members] || [];
    const memberIds = members.map((item) => item.openId);
    const chatMembers = feishuMembers[memberKey(botId, chatId)] || [];
    const chatBox = `<div class="field-row" data-${purpose}-group-field><label>通知群</label><div>
          <select class="input" ${dataName(target.chat)} aria-label="${purpose === "sku" ? "SKU 补全" : "消息群提醒"}通知群" ${botId && !groups ? "disabled" : ""}>
            <option value="">${botId && !groups ? "正在读取飞书群…" : purpose === "sku" ? "不发送" : "请选择通知群"}</option>
            ${chatId && !(groups || []).some((group) => group.chatId === chatId) ? `<option value="${escapeHtml(chatId)}" selected>已选通知群（${escapeHtml(chatId)}）</option>` : ""}
            ${(groups || []).map((group) => `<option value="${escapeHtml(group.chatId)}" ${group.chatId === chatId ? "selected" : ""}>${escapeHtml(group.name)}</option>`).join("")}
          </select>
          <p class="field-hint">列出的是这个机器人所在的飞书群。群不在这个列表里时，先把机器人拉进群。</p></div></div>`;
    const memberBox = `<div class="field-row" data-${purpose}-members-field><label>@ 的成员</label><div>
          ${members.length ? members.map((item, index) => `<span class="mention-chip" style="margin:0 6px 6px 0">@${escapeHtml(item.name)}<button type="button" ${dataName(purpose + "RemoveMember")}="${index}" aria-label="移除${escapeHtml(item.name)}">${icon("close")}</button></span>`).join("") : '<span class="field-hint">还没有选择成员。</span>'}
          <div data-${purpose}-member-picker class="group-settings-member-picker">${chatId ? memberPicker(purpose, botId, chatId, memberIds) : '<span class="field-hint">先选择通知群，再选择成员。</span>'}</div>
        </div></div>`;
    if (purpose === "sku") {
      return `<div ${dataName("skuFields")}>
        <div class="field-row"><label for="skuModel">使用的模型</label><div>
          <input class="input" id="skuModel" value="${escapeHtml(settings.skuModel || "deepseek-v4-flash")}" placeholder="deepseek-v4-flash" style="max-width:280px">
          <p class="field-hint">SKU 补全直接调用上面选的 AI 服务，使用的模型填在这里。</p></div></div>
        <div class="field-row"><label>读写求购表的机器人</label><div>
          ${tableBotSelect(settings)}
          <p class="field-hint">用这个机器人读取和写入求购表。它需要对求购表有读写权限。</p></div></div>
        <div class="field-row"><label>求购表</label><div>
          ${tableSelect("skuTableId", settings)}
          <p class="field-hint">补全后的商品写入这张表。只新增记录，不修改也不删除已有记录。表在「资产」页的「飞书表」里登记。</p></div></div>
        <div class="field-row"><label>发提醒的机器人</label><div>
          ${tableBotSelect(settings, "skuNotifyAsset")}
          <p class="field-hint">用这个机器人往飞书通知群发提醒，例如「客服机器人」。</p></div></div>
        ${chatBox}
        ${settings.skuNotifyChat ? memberBox : ""}
      </div>`;
    }
    const workspace = (window.__workspaces || []).find((item) => item.id === currentWorkspaceId);
    const accounts = (window.__accounts || []).filter((account) => workspace?.accountIds.includes(account.id));
    return `<div ${dataName("notifyFields")}>
        ${chatBox}
        <div class="field-row"><label for="notifyDelay">提醒延迟</label><div>
          <input class="input" id="notifyDelay" type="number" min="0" max="1440" value="${Number(settings.notifyDelayMinutes) || 0}" style="width:120px">
          <span class="field-hint">分钟。0 表示消息处理完立即提醒。</span></div></div>
        <div class="field-row"><label>提醒方式</label><div>
          <label class="check-row"><input type="checkbox" id="notifyAtMembers" ${settings.notifyAtMembers ? "checked" : ""}>@ 固定成员</label>
          <label class="check-row"><input type="checkbox" id="notifyAtOwner" ${settings.notifyAtOwner ? "checked" : ""}>@ 账号所有者</label>
        </div></div>
        ${settings.notifyAtMembers ? memberBox : ""}
        ${settings.notifyAtOwner ? `<div class="field-row" data-notify-owners-field><label>账号对应的人</label><div>
          ${accounts.length ? accounts.map((account) => `<div class="owner-row"><span>${escapeHtml(accountName(account))}</span>
            <select class="input" data-owner-account="${account.id}">
              <option value="">不提醒</option>
              ${settings.notifyOwners?.[account.id] && !chatMembers.some((member) => member.openId === settings.notifyOwners[account.id]) ? `<option value="${escapeHtml(settings.notifyOwners[account.id])}" selected>已选成员（${escapeHtml(settings.notifyOwners[account.id])}）</option>` : ""}
              ${chatMembers.map((member) => `<option value="${escapeHtml(member.openId)}" ${settings.notifyOwners?.[account.id] === member.openId ? "selected" : ""}>${escapeHtml(member.name)}</option>`).join("")}
            </select></div>`).join("") : '<span class="field-hint">这个分组里还没有账号。</span>'}
          <p class="field-hint">每个企微账号对应一位飞书成员。这个账号收到的客户消息提醒时，会 @ 对应的人。${chatId ? "" : " 请先选择通知群，再从群成员里选择对应的人。"}</p>
        </div></div>` : ""}
      </div>`;
  }

  // 读表发消息的配置区：选用的飞书表、读写表的机器人
  function tableSendFields(kind, settings) {
    const isFree = kind === "tableSendFree";
    const tableKey = isFree ? "tableSendFreeTableId" : "tableSendServiceTableId";
    const botKey = isFree ? "tableSendFreeBot" : "tableSendServiceBot";
    const tableHint = isFree
      ? "自由市场的挑货记录表。记录由这个分组里在目标群里的账号发送，不在群里的账号不会发送。"
      : "客服的发消息表。表里的日期和时间按北京时间判断。";
    return `<div data-table-send-fields="${kind}">
        <div class="field-row"><label>飞书表</label><div>
          ${tableSelect(tableKey, settings)}
          <p class="field-hint">${tableHint}</p></div></div>
        <div class="field-row"><label>读写表的机器人</label><div>
          ${tableBotSelect(settings, botKey)}
          <p class="field-hint">用这个机器人读取记录、下载图片，并在发送后把「是否已发送」改掉。它需要对这张表有读写权限。</p></div></div>
      </div>`;
  }

  // 进群指引的配置区：欢迎语关键词、进群关键词、两张图片
  function joinGuideFields(settings) {
    const images = settings.joinGuideImages || [];
    const imageBox = (index) => {
      const name = images[index] || "";
      return `<span class="attachment-chip">${name ? `<img src="/media/${escapeHtml(name)}?v=${Date.now().toString(36)}" alt="图片 ${index + 1}">` : ""}
        <button class="chip-remove" type="button" data-join-guide-remove-image="${index}" aria-label="移除图片 ${index + 1}" title="移除">${icon("close")}</button></span>`;
    };
    return `<div data-join-guide-fields>
        <div class="field-row"><label>欢迎语关键词</label><div>
          <input class="input" id="joinGuideWelcomeKeyword" value="${escapeHtml(settings.joinGuideWelcomeKeyword || "")}" style="max-width:280px">
          <p class="field-hint">我方发出的消息里包含这段文字，就算作一次进群咨询的开始。每次发出去这样的消息，客户都可以再触发一次。</p></div></div>
        <div class="field-row"><label>进群关键词</label><div>
          <textarea class="textarea" id="joinGuideKeywords" rows="${Math.max(3, (settings.joinGuideKeywords || []).length)}" style="max-width:420px">${escapeHtml((settings.joinGuideKeywords || []).join(String.fromCharCode(10)))}</textarea>
          <p class="field-hint">每一行一个。客户的话里包含其中任何一个，就发送下面的图片。</p></div></div>
        <div class="field-row"><label>发送的图片</label><div>
          <div class="quick-input-images">
            ${imageBox(0)}${imageBox(1)}
          </div>
          <p class="field-hint">按顺序发送，先发第一张。点击图片上的 × 移除，然后可以重新上传。</p>
          <button class="btn btn-sm" type="button" data-join-guide-add-image>${icon("image")}上传图片</button></div></div>
      </div>`;
  }

  // 固定成员填写企微 ID 并解析昵称；输入与预览只保存在对应分组、账号的本地 UI 状态中。
  const newFriendMemberStates = {};
  let newFriendRecordState = { workspaceId: null, items: [], total: 0, offset: 0, loading: false, error: "" };
  let newFriendRecordRequest = 0;
  const NEW_FRIEND_RECORD_LIMIT = 20;
  const NEW_FRIEND_GROUP_GREETING_MAX_LENGTH = 4000;

  function newFriendGreetingError(settings) {
    if (!settings.settingNewFriend) return "";
    const greeting = String(settings.newFriendGroupGreeting ?? "");
    // 空白口径与服务端 str.strip() 一致。
    if (!/[^\p{White_Space}\u001c-\u001f]/u.test(greeting)) return "「新好友」需要填写入群招呼语";
    // 按 Unicode 字符计数，与服务端 len 一致，表情不额外占两个字。
    if (Array.from(greeting).length > NEW_FRIEND_GROUP_GREETING_MAX_LENGTH) return `「新好友」入群招呼语最多${NEW_FRIEND_GROUP_GREETING_MAX_LENGTH}字`;
    return "";
  }

  function newFriendResultTargetError(settings) {
    if (!settings.settingNewFriend) return "";
    const botId = Number(settings.newFriendResultBot) || 0;
    const chatId = String(settings.newFriendResultChat || "").trim();
    if (!botId && !chatId) return "";
    if (!assets.some((asset) => asset.kind === "feishu" && Number(asset.id) === botId)) return "「新好友」流程结果提醒需要选择一个应用机器人资产，请重新选择";
    if (!chatId) return "「新好友」流程结果提醒需要选择飞书群";
    return "";
  }

  function aiUsageReportError(settings, requireCurrentAccounts = true) {
    if (!settings.settingAi || !settings.settingAiUsageReport) return null;
    const selected = Array.isArray(settings.aiUsageReportAccounts) ? settings.aiUsageReportAccounts : [];
    const hasAccount = requireCurrentAccounts
      ? currentWorkspaceAccounts().some((account) => selected.includes(Number(account.id)))
      : selected.some((id) => Number.isInteger(id) && id > 0);
    if (!hasAccount) {
      return { message: "「采用率日报」需要至少勾选一个账号参与每日定时推送", selector: "[data-ai-usage-report-account]" };
    }
    if (!/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(String(settings.aiUsageReportTime || "").trim())) {
      return { message: "「采用率日报」发送时间需要使用合法的 HH:mm 格式（北京时间）", selector: "#aiUsageReportTime" };
    }
    const bot = assets.find((asset) => asset.kind === "feishu" && Number(asset.id) === Number(settings.aiUsageReportBot));
    if (!bot || !String(bot.config?.appId || "").trim()) {
      return { message: "「采用率日报」需要选择已填写应用 ID 的应用机器人资产，请重新选择", selector: "[data-ai-usage-report-bot]" };
    }
    if (!/^oc_\S+$/.test(String(settings.aiUsageReportChat || "").trim())) {
      return { message: "「采用率日报」需要从机器人所在的飞书群中选择通知群", selector: "[data-ai-usage-report-chat]" };
    }
    return null;
  }

  function currentWorkspaceAccounts() {
    const workspace = (window.__workspaces || []).find((item) => String(item.id) === String(currentWorkspaceId));
    const ids = new Set((workspace?.accountIds || []).map(String));
    return (window.__accounts || []).filter((account) => ids.has(String(account.id)));
  }

  function pruneDraftAiUsageReportAccounts() {
    if (!draft) return;
    const ids = new Set(currentWorkspaceAccounts().map((account) => Number(account.id)));
    const selected = Array.isArray(draft.aiUsageReportAccounts) ? draft.aiUsageReportAccounts : [];
    draft.aiUsageReportAccounts = [...new Set(selected.filter((id) => Number.isInteger(id) && id > 0 && ids.has(id)))];
  }

  function pruneDraftNewFriendMembers() {
    if (!draft) return;
    const ids = new Set(currentWorkspaceAccounts().map((account) => String(account.id)));
    draft.newFriendMembers = Object.fromEntries(Object.entries(draft.newFriendMembers || {}).filter(([id]) => ids.has(id)));
  }

  // 只按已核对的表 ID 或唯一名称预选资产；没有唯一匹配时由用户选择
  function suggestNewFriendAssets() {
    if (!draft) return false;
    const unique = (items) => items.length === 1 ? items[0].id : 0;
    let changed = false;
    if (!draft.newFriendTableId) {
      const tables = assets.filter((asset) => asset.kind === "table");
      const matching = tables.filter((asset) => {
        try { return new URL(asset.config.url).searchParams.get("table") === "tblA3VYjWdCD6lCH"; }
        catch { return false; }
      });
      const id = matching.length ? unique(matching) : unique(tables.filter((asset) => ["客户表", "新好友客户表"].includes(asset.name.trim())));
      if (id) { draft.newFriendTableId = id; changed = true; }
    }
    if (!draft.newFriendTableBot) {
      const bots = assets.filter((asset) => asset.kind === "feishu");
      const exact = bots.filter((asset) => asset.name.trim() === "林森炫的智能助手");
      const id = exact.length ? unique(exact) : unique(bots.filter((asset) => asset.name.includes("林森炫")));
      if (id) { draft.newFriendTableBot = id; changed = true; }
    }
    return changed;
  }

  function newFriendMemberState(accountId) {
    const key = `${currentWorkspaceId}:${accountId}`;
    return newFriendMemberStates[key] ||= { input: "", member: null, resolvedInput: "", request: 0, loading: false, error: "" };
  }

  function newFriendMemberInputError(account, userId) {
    if (!userId) return "请填写成员的企微ID，解析成功后才能确认添加。";
    if (userId === String(account.userId || "").trim()) return "当前账号本人已在群内，无需添加为固定成员。";
    const selected = draft.newFriendMembers?.[account.id] || [];
    if (selected.some((member) => String(member.userId) === userId)) return "该企微ID已添加为固定成员，请勿重复添加。";
    if (selected.length >= 30) return "每个账号最多添加30位固定成员，请先移除已有成员。";
    return "";
  }

  function newFriendAccountFields(account) {
    const state = newFriendMemberState(account.id);
    const selected = draft.newFriendMembers?.[account.id] || [];
    const member = state.member && state.resolvedInput === state.input && state.member.userId === state.input.trim() ? state.member : null;
    const error = state.error || (member ? newFriendMemberInputError(account, member.userId) : "");
    const hint = error || (state.loading ? "正在解析该企微ID的真实昵称…" : member ? "请核对昵称和ID后确认添加。" : state.input.trim() ? "请先解析当前企微ID的真实昵称，核对后再确认添加。" : "请填写成员的企微ID，解析成功后才能确认添加。");
    return `<div class="new-friend-account" data-new-friend-account="${account.id}">
      <div class="column-row"><strong>${escapeHtml(accountName(account))}</strong><span class="field-hint">已添加 ${selected.length}/30 人</span></div>
      <div class="new-friend-selected">${selected.length ? selected.map((item, index) => `<span class="mention-chip"><span>${escapeHtml(item.name || "未保存昵称")}<span class="new-friend-member-id">${escapeHtml(item.userId)}</span></span><button type="button" data-new-friend-remove-member="${account.id}" data-member-index="${index}" aria-label="移除${escapeHtml(item.name || item.userId)}">${icon("close")}</button></span>`).join("") : '<span class="field-hint">尚未添加固定成员。</span>'}</div>
      <div class="column-row">
        <input class="input" data-new-friend-member-id="${account.id}" value="${escapeHtml(state.input)}" placeholder="填写成员的企微ID" aria-label="${escapeHtml(accountName(account))}的固定成员企微ID" autocomplete="off" spellcheck="false">
        <button class="btn btn-sm" type="button" data-new-friend-resolve-member="${account.id}" ${state.loading ? "disabled" : ""}>${state.loading ? "正在解析…" : "解析昵称"}</button>
      </div>
      <div class="new-friend-member-preview"><div role="status" aria-live="polite">
        ${member ? `<strong>${escapeHtml(member.name)}</strong><span class="new-friend-member-id">${escapeHtml(member.userId)}</span>` : ""}
        <p class="${error ? "field-empty" : "field-hint"}">${escapeHtml(hint)}</p>
      </div><button class="btn btn-sm" type="button" data-new-friend-confirm-member="${account.id}" ${member && !state.loading && !error ? "" : "disabled"}>确认添加</button></div>
    </div>`;
  }

  function refreshNewFriendAccount(accountId) {
    const account = currentWorkspaceAccounts().find((item) => String(item.id) === String(accountId));
    const box = document.querySelector(`#groupSettings [data-new-friend-account="${Number(accountId)}"]`);
    if (account && box) replaceSettingsBlock(box, newFriendAccountFields(account));
  }

  async function resolveNewFriendMember(accountId) {
    const account = currentWorkspaceAccounts().find((item) => String(item.id) === String(accountId));
    if (!draft || !account) return;
    const workspaceId = currentWorkspaceId;
    const key = `${workspaceId}:${accountId}`;
    const state = newFriendMemberState(accountId);
    if (state.loading) return;
    const input = state.input;
    const userId = input.trim();
    const request = ++state.request;
    state.member = null;
    state.resolvedInput = "";
    state.error = newFriendMemberInputError(account, userId);
    if (state.error) { refreshNewFriendAccount(accountId); return; }
    state.loading = true;
    refreshNewFriendAccount(accountId);
    const isCurrentRequest = () => newFriendMemberStates[key] === state && state.request === request && state.input === input;
    const activeAccount = () => currentWorkspaceId === workspaceId && draft && currentWorkspaceAccounts().find((item) => String(item.id) === String(accountId));
    try {
      const data = await api(`/api/workspaces/${workspaceId}/new-friend/accounts/${accountId}/members/resolve?userId=${encodeURIComponent(userId)}`);
      if (!isCurrentRequest()) return;
      const currentAccount = activeAccount();
      if (!currentAccount) return;
      if (data.userId !== userId || typeof data.name !== "string" || !data.name.trim()) throw new Error("未能取得该企微ID的真实昵称，请核对ID后重试。");
      state.error = newFriendMemberInputError(currentAccount, userId);
      if (!state.error) {
        state.member = { userId: data.userId, name: data.name };
        state.resolvedInput = input;
      }
    } catch (error) {
      if (isCurrentRequest() && activeAccount()) state.error = error.message || "昵称解析失败，请核对企微ID后重试。";
    } finally {
      if (isCurrentRequest()) {
        state.loading = false;
        if (activeAccount()) refreshNewFriendAccount(accountId);
      }
    }
  }

  function confirmNewFriendMember(accountId) {
    const account = currentWorkspaceAccounts().find((item) => String(item.id) === String(accountId));
    if (!draft || !account) return;
    const state = newFriendMemberState(accountId);
    const member = state.member;
    state.error = state.loading || !member || state.resolvedInput !== state.input || member.userId !== state.input.trim()
      ? "请先解析当前企微ID的真实昵称，核对后再确认添加。"
      : newFriendMemberInputError(account, member.userId);
    if (state.error) { refreshNewFriendAccount(accountId); return; }
    draft.newFriendMembers = { ...draft.newFriendMembers, [accountId]: [...(draft.newFriendMembers?.[accountId] || []), { userId: member.userId, name: member.name }] };
    state.input = "";
    state.member = null;
    state.resolvedInput = "";
    state.request += 1;
    state.error = "";
    refreshNewFriendAccount(accountId);
    markDirty();
  }

  function newFriendResultFields(settings) {
    const botId = Number(settings.newFriendResultBot) || 0;
    const chatId = settings.newFriendResultChat || "";
    const bots = assets.filter((asset) => asset.kind === "feishu");
    const validBot = bots.some((asset) => Number(asset.id) === botId);
    const groups = validBot ? feishuGroups[botId] : null;
    return `<div data-new-friend-result-fields>
      <p class="group-settings-section-hint">流程结束后提醒拉群成功、需要客服处理或无需继续处理，卡片注明具体原因。机器人和通知群都留空时不外发提醒。</p>
      <div class="field-row"><label>提醒机器人</label><div>
        ${bots.length ? `<select class="input" data-new-friend-result-bot aria-label="流程结果提醒机器人">
          <option value="">不发送提醒</option>
          ${bots.map((asset) => `<option value="${asset.id}" ${Number(asset.id) === botId ? "selected" : ""}>${escapeHtml(asset.name)}${asset.secret ? "" : "（密钥未配置）"}</option>`).join("")}
        </select>` : '<span class="field-empty">还没有可用的应用机器人，请先在「资产」里添加后选择。</span>'}
        ${botId && !validBot ? '<p class="field-empty">原选机器人不可用，请重新选择机器人和飞书群。</p>' : ""}
      </div></div>
      <div class="field-row" data-new-friend-result-chat-field><label>通知群</label><div>
        <select class="input" data-new-friend-result-chat aria-label="流程结果提醒飞书群" ${!validBot || !groups ? "disabled" : ""}>
          <option value="">${!validBot ? "请先选择机器人" : !groups ? "正在读取飞书群…" : "请选择飞书群"}</option>
          ${chatId && validBot && !(groups || []).some((group) => group.chatId === chatId) ? `<option value="${escapeHtml(chatId)}" selected>已保存的群（${escapeHtml(chatId)}）</option>` : ""}
          ${(groups || []).map((group) => `<option value="${escapeHtml(group.chatId)}" ${group.chatId === chatId ? "selected" : ""}>${escapeHtml(group.name)}</option>`).join("")}
        </select>
        <p class="field-hint">三种结果共用所选飞书群。群不在列表里时，先把机器人拉进群。</p>
        ${groups && !groups.length ? '<p class="field-hint">这个机器人暂无可选飞书群，可以先把机器人拉进群；配置提醒时需选齐后保存。</p>' : ""}
      </div></div>
    </div>`;
  }

  function refreshNewFriendResultFields(botId = null) {
    if (!draft || (botId !== null && Number(draft.newFriendResultBot) !== Number(botId))) return;
    const box = document.querySelector("#groupSettings [data-new-friend-result-fields]");
    if (!box) return;
    if (botId === null) { replaceSettingsBlock(box, newFriendResultFields(draft)); return; }
    const template = document.createElement("template");
    template.innerHTML = newFriendResultFields(draft);
    const next = template.content.querySelector("[data-new-friend-result-chat-field]");
    replaceSettingsBlock(box.querySelector("[data-new-friend-result-chat-field]"), next.outerHTML);
  }

  function aiUsageReportFields(settings) {
    const on = !!settings.settingAiUsageReport;
    const botId = Number(settings.aiUsageReportBot) || 0;
    const chatId = settings.aiUsageReportChat || "";
    const bots = assets.filter((asset) => asset.kind === "feishu");
    const validBot = bots.some((asset) => Number(asset.id) === botId && String(asset.config?.appId || "").trim());
    const groups = validBot ? feishuGroups[botId] : null;
    const accounts = currentWorkspaceAccounts();
    const selected = settings.aiUsageReportAccounts || [];
    return `<section class="group-settings-subsection" data-ai-usage-report-fields aria-labelledby="heading_settingAiUsageReport">
      ${toggleHtml("settingAiUsageReport", "采用率日报", "每天汇总前一天工作台已完成的人工回复。发送前已有可用 AI 建议时统计采用情况；本次 AI 处理已登记但建议尚未生成时记为「未生成」。没有实际回复的建议不计入；一次文字和图片合计一次。关闭 AI 建议回复后停止推送。", on)}
      <div class="feature-body">
        <div class="field-row"><label for="aiUsageReportTime">发送时间</label><div>
          <input class="input" id="aiUsageReportTime" type="time" step="60" value="${escapeHtml(settings.aiUsageReportTime ?? "09:00")}" style="max-width:180px">
          <p class="field-hint">北京时间，每天在此时间为每个勾选账号单独发送一张前一天的采用率日报卡片。首次启用或修改配置从下一个时间点生效，不立即补发；「立即推送」只发送最近24小时统计。</p></div></div>
        <div class="field-row"><label>发送机器人</label><div>
          ${bots.length ? `<select class="input" data-ai-usage-report-bot aria-label="采用率日报发送机器人">
            <option value="">请选择机器人</option>
            ${bots.map((asset) => `<option value="${asset.id}" ${Number(asset.id) === botId ? "selected" : ""}>${escapeHtml(asset.name)}${String(asset.config?.appId || "").trim() ? "" : "（应用 ID 未配置）"}</option>`).join("")}
          </select>` : '<span class="field-empty">还没有可用的应用机器人，请先在「资产」里添加后选择。</span>'}
          ${botId && !validBot ? '<p class="field-empty">原选机器人不可用，请重新选择机器人和飞书群。</p>' : ""}
        </div></div>
        <div class="field-row" data-ai-usage-report-chat-field><label>通知群</label><div>
          <select class="input" data-ai-usage-report-chat aria-label="采用率日报通知群" ${!validBot || !groups ? "disabled" : ""}>
            <option value="">${!validBot ? "请先选择机器人" : !groups ? "正在读取飞书群…" : "请选择飞书群"}</option>
            ${chatId && validBot && !(groups || []).some((group) => group.chatId === chatId) ? `<option value="${escapeHtml(chatId)}" selected>${escapeHtml(settings.aiUsageReportChatName || "已保存的群")}（${escapeHtml(chatId)}）</option>` : ""}
            ${(groups || []).map((group) => `<option value="${escapeHtml(group.chatId)}" ${group.chatId === chatId ? "selected" : ""}>${escapeHtml(group.name)}</option>`).join("")}
          </select>
          <p class="field-hint">从所选机器人所在的飞书群中选择；群不在列表里时，先把机器人拉进群。</p>
          ${groups && !groups.length ? '<p class="field-hint">这个机器人暂无可选飞书群，请先把机器人拉进群后刷新页面。</p>' : ""}
        </div></div>
      </div>
      ${on ? "" : '<p class="group-settings-disabled">定时日报未启用；保存机器人和通知群后，仍可按账号立即推送。</p>'}
      <div class="feature-body"><div class="field-row"><label>推送账号</label><div>
        <p class="field-hint">勾选的账号参与每日定时推送，每个账号单独一张卡片；不勾选则不自动推送，新加入的账号需另行勾选并保存。</p>
        ${accounts.length ? accounts.map((account) => {
          const pending = aiUsageReportPushStates[`${currentWorkspaceId}:${account.id}`]?.pending;
          return `<div class="column-row">
            <label class="check-row"><input type="checkbox" data-ai-usage-report-account="${account.id}" ${selected.includes(Number(account.id)) ? "checked" : ""}><span>${escapeHtml(accountName(account))}（ID：${escapeHtml(account.id)}）</span></label>
            <button class="btn btn-sm" type="button" data-ai-usage-report-push="${account.id}" title="推送该账号从昨天此刻至当前的统计（北京时间）" ${pending ? "disabled" : ""}>${pending ? "推送中…" : "立即推送"}</button>
          </div>`;
        }).join("") : '<p class="field-empty">这个分组还没有企微账号，请先在分组管理中分配账号。</p>'}
        <p class="field-hint">所有账号都可立即推送昨天此刻至当前的滚动 24 小时统计，不受日报开关和勾选影响。使用日报已保存的机器人和通知群；修改通知目标后请先保存设置。</p>
      </div></div></div>
    </section>`;
  }

  function aiUsageReportRequestId() {
    if (window.crypto.randomUUID) return window.crypto.randomUUID();
    // 内网 HTTP 页面也能生成标准 UUID v4，兼容接口的 UUID 类型。
    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  async function pushAiUsageReport(accountId, button) {
    const workspaceId = currentWorkspaceId;
    if (!draft || !workspaceId) return;
    if (!draft.settingAi || !savedSettings?.settingAi) {
      toast("请先开启 AI 建议回复并保存设置，再推送统计"); return;
    }
    if (!currentWorkspaceAccounts().some((account) => Number(account.id) === accountId)) {
      toast("该账号已不属于当前分组，请刷新账号列表后重试"); return;
    }
    const key = `${workspaceId}:${accountId}`;
    const state = aiUsageReportPushStates[key] ||= { requestId: "", target: "", pending: false };
    if (state.pending) return;
    if (settingsSaving) { toast("设置正在保存，请保存完成后再立即推送"); return; }
    const botId = Number(savedSettings?.aiUsageReportBot) || 0;
    const chatId = String(savedSettings?.aiUsageReportChat || "").trim();
    const bot = assets.find((asset) => asset.kind === "feishu" && Number(asset.id) === botId);
    if (!bot || !String(bot.config?.appId || "").trim() || !bot.secret || !/^oc_\S+$/.test(chatId)) {
      toast("请先配置并保存有效的日报机器人和通知群，再立即推送"); return;
    }
    if (Number(draft.aiUsageReportBot) !== botId || String(draft.aiUsageReportChat || "").trim() !== chatId) {
      toast("日报机器人或通知群有未保存的更改，请先保存设置后再立即推送"); return;
    }
    // 未确认的请求保留原标识和目标；换群后先由后台取消旧请求，不自动另发一张。
    const target = JSON.stringify([botId, chatId]);
    if (!state.requestId) {
      state.requestId = aiUsageReportRequestId();
      state.target = target;
    }
    const targetChanged = state.target !== target;
    state.pending = true;
    const originalText = button.textContent;
    button.disabled = true;
    button.textContent = "推送中…";
    try {
      const result = await api(`/api/workspaces/${workspaceId}/ai-usage-report/push`, {
        method: "POST", body: JSON.stringify({ accountId, requestId: state.requestId }),
      });
      if (result.ok && ["sent", "cancelled"].includes(result.status)) {
        state.requestId = "";
        state.target = "";
      }
      const statusNames = { sent: "统计已推送", pending: "统计等待推送", sending: "统计正在推送", failed: "统计推送失败", needs_review: "统计推送待人工核对", cancelled: "统计推送已取消" };
      const detail = result.status === "cancelled" && targetChanged
        ? "旧目标的推送已取消；再次点击将使用新目标推送最近24小时统计。" : result.detail;
      toast(`${statusNames[result.status] || "统计推送结果"}${detail ? `：${detail}` : ""}`);
    } catch (error) {
      toast(error.message || "推送请求失败，请重试；重试会复用本次请求标识");
    } finally {
      state.pending = false;
      button.disabled = false;
      button.textContent = originalText;
      if (currentWorkspaceId === workspaceId) {
        const currentButton = document.querySelector(`#groupSettings [data-ai-usage-report-push="${accountId}"]`);
        if (currentButton && currentButton !== button) {
          currentButton.disabled = false;
          currentButton.textContent = "立即推送";
        }
      }
    }
  }

  function refreshAiUsageReportFields(botId = null) {
    if (!draft || (botId !== null && Number(draft.aiUsageReportBot) !== Number(botId))) return;
    const box = document.querySelector("#groupSettings [data-ai-usage-report-fields]");
    if (!box) return;
    if (botId === null) { replaceSettingsBlock(box, aiUsageReportFields(draft)); return; }
    const template = document.createElement("template");
    template.innerHTML = aiUsageReportFields(draft);
    const next = template.content.querySelector("[data-ai-usage-report-chat-field]");
    if (next) replaceSettingsBlock(box.querySelector("[data-ai-usage-report-chat-field]"), next.outerHTML);
  }

  function newFriendFields(settings) {
    const accounts = currentWorkspaceAccounts();
    return `<div data-new-friend-fields>
      <section class="group-settings-subsection" aria-labelledby="newFriendServiceTitle">
        <h3 id="newFriendServiceTitle">服务与客户表</h3>
        ${assetSelect("newFriendAsset", "ai", settings.newFriendAsset)}
        <div class="field-row"><label>客户表</label><div>${tableSelect("newFriendTableId", settings)}
          <p class="field-hint">沿用自由市场的客户表。自动预选后请核对，再统一保存。</p></div></div>
        <div class="field-row"><label>读写表的机器人</label><div>${tableBotSelect(settings, "newFriendTableBot")}
          <p class="field-hint">机器人需要客户表读写权限；没有唯一匹配时请手动选择。</p></div></div>
        <details class="group-settings-help"><summary>固定流程说明</summary><p>私聊话术、等待时长、分支和提示词使用固定流程，模型固定为 deepseek-v4-flash。</p></details>
      </section>
      <section class="group-settings-subsection" aria-labelledby="newFriendGroupTitle">
        <h3 id="newFriendGroupTitle">建群设置</h3>
        <div class="field-row new-friend-members"><label>建群固定成员</label><div>
          ${accounts.length ? accounts.map(newFriendAccountFields).join("") : '<p class="field-empty">这个分组还没有企微账号，请先在分组管理中分配账号。</p>'}
          <p class="field-hint">填写成员的企微ID，解析昵称并核对后添加。保存设置后生效</p></div></div>
        <div class="field-row"><label for="newFriendGroupGreeting">入群招呼语</label><div>
          <textarea class="textarea" id="newFriendGroupGreeting" rows="4" aria-describedby="newFriendGroupGreetingHint">${escapeHtml(settings.newFriendGroupGreeting)}</textarea>
          <p class="field-hint" id="newFriendGroupGreetingHint">建群成功后发到新群。开启时必填，最多${NEW_FRIEND_GROUP_GREETING_MAX_LENGTH}字。</p></div></div>
      </section>
      <section class="group-settings-subsection" aria-labelledby="newFriendResultTitle">
        <h3 id="newFriendResultTitle">结果提醒</h3>
        ${newFriendResultFields(settings)}
      </section>
    </div>`;
  }

  const NEW_FRIEND_STATUS = {
    queued: "已登记", pending_open: "等待发送首条", pending: "待处理", processing: "处理中", planning: "生成话术中", delivering: "执行中", sending: "提交中",
    awaiting_reply: "等待首条回复", awaiting_d2: "等待 D2 表态", done: "完成", completed: "完成", sent: "成功",
    synced: "已同步", confirmed: "已确认", failed: "失败", error: "错误", retry: "等待重试", retrying: "重试中",
    unknown: "结果未知 / 待核对", waiting_confirmation: "结果未知 / 等待核对", needs_review: "待人工核对", blocked: "等待处理", cancelled: "已取消", skipped: "已跳过",
    initial: "初次分流", d2_followup: "D2 后续", finished: "已结束", contact: "建联信息", group: "群信息", unregistered: "未登记",
  };

  const NEW_FRIEND_RESULT_NOTIFY_STATUS = {
    pending: "待发送", sending: "发送中", sent: "已发送", failed: "失败", cancelled: "已取消",
    skipped: "未配置", needs_review: "待人工核对", unregistered: "未登记",
  };

  function newFriendRecordStatus(status, error, stage = "", result = null, statusNames = NEW_FRIEND_STATUS) {
    const tone = ["unknown", "waiting_confirmation", "needs_review"].includes(status) ? "review" : error || ["failed", "error"].includes(status) ? "error" : ["done", "completed", "sent", "synced", "confirmed"].includes(status) ? "ok" : "";
    const detail = result && Object.keys(result).length ? `<details><summary>结果详情</summary><pre>${escapeHtml(JSON.stringify(result, null, 2))}</pre></details>` : "";
    return `<span class="new-friend-status" data-tone="${tone}">${escapeHtml(statusNames[status] || status || "尚无结果")}</span>
      ${stage ? `<small>${escapeHtml(NEW_FRIEND_STATUS[stage] || stage)}</small>` : ""}${error ? `<div class="new-friend-record-error">${escapeHtml(error)}</div>` : ""}${detail}`;
  }

  function newFriendRecordsFields() {
    const state = newFriendRecordState.workspaceId === currentWorkspaceId ? newFriendRecordState : { items: [], total: 0, offset: 0 };
    return `<div class="feature-body new-friend-records" data-new-friend-records>
      <div class="column-row"><strong>运行记录</strong><button class="btn btn-sm" type="button" data-new-friend-refresh ${state.loading ? "disabled" : ""}>${state.loading ? "正在刷新…" : "刷新记录"}</button></div>
      <p class="field-hint">流程、建群、入群招呼语、客户表同步和流程结果提醒分别显示状态。结果未知或待核对时，请先核对实际结果。清除只移除本次流程记录，保留聊天。</p>
      ${state.error ? `<p class="field-empty" role="status">读取记录失败：${escapeHtml(state.error)}，请重新刷新。</p>` : ""}
      ${state.items.length ? `<div class="table-wrap"><table class="account-table"><thead><tr><th>客户 / 登记时间</th><th>流程</th><th>建群</th><th>入群招呼语</th><th>客户表同步</th><th>流程结果提醒</th><th>操作</th></tr></thead><tbody>
        ${state.items.map((item, index) => `<tr><td><strong>${escapeHtml(item.customer_name || item.peer_id || "未命名客户")}</strong><small>${escapeHtml(formatTime(item.created_at))}</small>
          ${item.account_id ? `<small>账号：${escapeHtml(accountName((window.__accounts || []).find((account) => String(account.id) === String(item.account_id)) || { id: item.account_id }))}</small>` : ""}</td>
          <td>${newFriendRecordStatus(item.status, item.error, item.phase)}${item.intent ? `<small>分支：${escapeHtml(item.intent)}</small>` : ""}</td>
          <td>${newFriendRecordStatus(item.group_status, item.group_error, "", item.group_result)}${item.group_id ? `<small>群 ID：${escapeHtml(item.group_id)}</small>` : ""}</td>
          <td>${newFriendRecordStatus(item.greeting_status || "unregistered", item.greeting_error)}${item.greeting_target ? `<small>目标群：${escapeHtml(item.greeting_target)}</small>` : ""}</td>
          <td>${newFriendRecordStatus(item.sync_status, item.sync_error, item.sync_stage, item.sync_result)}</td>
          <td>${newFriendRecordStatus(item.result_notify_status || "unregistered", item.result_notify_error, "", null, NEW_FRIEND_RESULT_NOTIFY_STATUS)}</td>
          <td>${item.requires_review ? '<small class="new-friend-record-error">存在未确认的发送、建群或写表结果；清除前请核对实际记录。</small>' : ""}
            <button class="btn btn-sm" type="button" data-new-friend-clear="${index}" ${item.can_clear === true && !state.loading ? "" : "disabled"} title="${escapeHtml(item.clear_block_reason || "清除这次流程记录，保留聊天")}">清除</button>
            ${item.clear_block_reason ? `<small>${escapeHtml(item.clear_block_reason)}</small>` : ""}</td></tr>`).join("")}
      </tbody></table></div>` : `<p class="field-hint">${state.loading ? "正在读取记录…" : state.error ? "" : "这个分组还没有新好友流程记录。"}</p>`}
      <div class="new-friend-pagination"><span class="field-hint">共 ${Number(state.total) || 0} 条${state.items.length ? `，当前 ${state.offset + 1}–${state.offset + state.items.length} 条` : ""}</span>
        <button class="btn btn-sm" type="button" data-new-friend-record-page="${Math.max(0, state.offset - NEW_FRIEND_RECORD_LIMIT)}" ${state.offset > 0 && !state.loading ? "" : "disabled"}>上一页</button>
        <button class="btn btn-sm" type="button" data-new-friend-record-page="${state.offset + NEW_FRIEND_RECORD_LIMIT}" ${state.offset + state.items.length < state.total && !state.loading ? "" : "disabled"}>下一页</button></div>
    </div>`;
  }

  function refreshNewFriendRecords() {
    const box = document.querySelector("#groupSettings [data-new-friend-records]");
    if (box) replaceSettingsBlock(box, newFriendRecordsFields());
  }

  async function loadNewFriendRecords(offset = 0) {
    const workspaceId = currentWorkspaceId;
    if (!workspaceId) return;
    const requestId = ++newFriendRecordRequest;
    newFriendRecordState = { ...(newFriendRecordState.workspaceId === workspaceId ? newFriendRecordState : { items: [], total: 0, offset: 0 }), workspaceId, loading: true, error: "" };
    refreshNewFriendRecords();
    try {
      const data = await api(`/api/workspaces/${workspaceId}/new-friend/records?limit=${NEW_FRIEND_RECORD_LIMIT}&offset=${offset}`);
      if (requestId !== newFriendRecordRequest || currentWorkspaceId !== workspaceId) return;
      newFriendRecordState = { workspaceId, items: data.items || [], total: data.total || 0, offset: data.offset ?? offset, loading: false, error: "" };
    } catch (error) {
      if (requestId !== newFriendRecordRequest || currentWorkspaceId !== workspaceId) return;
      newFriendRecordState = { ...newFriendRecordState, loading: false, error: error.message || "无法读取记录" };
    }
    refreshNewFriendRecords();
  }

  // 选择一个飞书机器人资产的下拉框
  function tableBotSelect(settings, key = "skuTableAsset", kind = "feishu") {
    const options = assets.filter((asset) => asset.kind === kind);
    if (!options.length) return `<div data-group-settings-bot-field="${key}"><span class="field-empty">还没有可用的应用机器人，请先在「资产」里添加。</span></div>`;
    return `<div data-group-settings-bot-field="${key}"><select class="input" ${dataName(key)}>
        <option value="">请选择</option>
        ${options.map((asset) => `<option value="${asset.id}" ${String(asset.id) === String(settings[key] || "") ? "selected" : ""}>${escapeHtml(asset.name)}${asset.secret ? "" : "（密钥未配置）"}</option>`).join("")}
      </select></div>`;
  }

  // 「管理飞书表」入口：跳到资产页。点击由 groupSettings 上的事件处理，这里只负责显示
  const manageTablesButton = () => `<button class="btn" type="button" data-manage-tables title="到「资产」页添加或修改飞书表">管理飞书表</button>`;

  // 选择一张飞书表资产的下拉框。没有可选的表时提示先去添加
  function tableSelect(key, settings) {
    const options = assets.filter((asset) => asset.kind === "table");
    if (!options.length) {
      return `<div data-group-settings-table-field="${key}"><span class="field-empty">还没有登记飞书表，请先在「资产」页的「飞书表」里添加。</span> ${manageTablesButton()}</div>`;
    }
    return `<div class="column-row" data-group-settings-table-field="${key}">
      <select class="input" ${dataName(key)}>
        <option value="">请选择</option>
        ${options.map((asset) => `<option value="${asset.id}" ${String(asset.id) === String(settings[key] || "") ? "selected" : ""}>${escapeHtml(asset.name)}</option>`).join("")}
      </select>
      ${manageTablesButton()}</div>`;
  }

  // 分组选用的白名单：从所有白名单里选一份，或者不使用
  let whitelistOptions = [];
  // 这个分组的快捷输入条数，显示在快捷输入区块里
  let quickInputCount = 0;

  function whitelistPicker() {
    const chosen = draft.whitelistId;
    const used = FEATURES.some((feature) => feature.scope && draft[feature.key] && draft[feature.scope].includes("whitelistGroups"));
    return `<div>
      <div class="feature-head"><h2>白名单</h2></div>
      <p class="feature-desc">为本组选用一份群名单。各功能是否使用它，由各自的作用范围决定；不限制工作台接收消息。</p>
      <div class="feature-body">
        <div class="field-row"><label for="workspaceWhitelist">使用的白名单</label><div>
          <select class="input" id="workspaceWhitelist">
            <option value="">不使用白名单</option>
            ${whitelistOptions.map((item) => `<option value="${item.id}" ${String(item.id) === String(chosen || "") ? "selected" : ""}>${escapeHtml(item.name)}（${item.count} 个群）</option>`).join("")}
          </select>
          <p class="field-hint">${whitelistOptions.length ? "" : "还没有白名单。请先在「白名单」页面添加。"}${used && !chosen ? " 有功能的作用范围选择了「白名单的群聊」，需要选择一份白名单。" : ""}</p>
          ${chosen ? (() => {
            const item = whitelistOptions.find((entry) => String(entry.id) === String(chosen));
            if (!item) return "";
            return item.error
              ? `<span class="field-hint" style="color:var(--amber)">${escapeHtml(item.error)}<br>继续使用上一次读取成功的名单（${item.count} 个群）。</span>`
              : `<span class="field-hint">最近读取：${escapeHtml(formatTime(item.syncedAt))}，共 ${item.count} 个群。</span>`;
          })() : ""}
        </div></div>
      </div>
    </div>`;
  }

  function featureWarning(feature) {
    if (!draft[feature.key] || !feature.assetKey) return "";
    const chosen = assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind);
    return chosen ? "" : assets.some((asset) => asset.kind === feature.kind) ? "请选择资产" : `请先添加${KIND[feature.kind].label}`;
  }

  function settingsPanelContent(panel) {
    if (panel === "whitelist") return whitelistPicker();
    if (panel === "quick-inputs") return `<div><div class="feature-head"><h2>快捷输入</h2>
      <button class="btn" type="button" id="manageQuickInputs">${icon("edit")}管理快捷输入</button></div>
      <p class="feature-desc">本组账号共用 <span id="quickInputCount">${quickInputCount}</span> 条快捷输入，可含文字和最多五张图片。</p>
      <p class="field-hint">快捷输入在管理窗口内单独保存，不随设置模板载入或保存。账号自己的快捷输入在「企微账号」页面管理。</p></div>`;
    const feature = FEATURES.find((item) => item.panel === panel);
    const on = !!draft[feature.key];
    const extra = feature.extra === "notify" || feature.extra === "sku" ? targetFields(feature.extra, draft)
      : feature.extra === "joinGuide" ? joinGuideFields(draft)
      : feature.extra === "newFriend" ? newFriendFields(draft)
      : feature.extra ? tableSendFields(feature.extra, draft) : "";
    const body = on ? `<div class="feature-body">${feature.scope ? scopeFields(feature) : ""}${feature.assetKey && feature.extra !== "newFriend" ? assetSelect(feature.assetKey, feature.kind, draft[feature.assetKey]) : ""}${extra}</div>`
      : '<p class="group-settings-disabled">此功能未启用。开启上方开关后可配置，点击「保存设置」才会生效。</p>';
    const content = feature.extra === "newFriend" ? `<div class="group-settings-tabs" role="tablist" aria-label="新好友自动建群">
        <button type="button" id="newFriendTab-config" role="tab" data-new-friend-tab="config" aria-controls="newFriendPanel-config">配置</button>
        <button type="button" id="newFriendTab-records" role="tab" data-new-friend-tab="records" aria-controls="newFriendPanel-records">运行记录</button></div>
      <div id="newFriendPanel-config" role="tabpanel" aria-labelledby="newFriendTab-config" data-new-friend-tab-panel="config">${body}</div>
      <div id="newFriendPanel-records" role="tabpanel" aria-labelledby="newFriendTab-records" data-new-friend-tab-panel="records">${newFriendRecordsFields()}</div>` : body;
    return `<div>${toggleHtml(feature.key, feature.title, feature.desc, on, featureWarning(feature))}${content}${panel === "ai" && on ? aiUsageReportFields(draft) : ""}</div>`;
  }

  function loadSettingsLists() {
    for (const purpose of Object.keys(TARGET)) {
      const target = TARGET[purpose];
      if (draft[purpose === "sku" ? "settingSku" : "settingNotify"] && draft[target.asset]) {
        loadFeishuGroups(draft[target.asset]);
        if (draft[target.chat]) loadFeishuMembers(draft[target.asset], draft[target.chat]);
      }
    }
    if (draft.settingNewFriend && draft.newFriendResultBot) loadFeishuGroups(draft.newFriendResultBot);
    if (draft.settingAi && assets.some((asset) => asset.kind === "feishu" && Number(asset.id) === Number(draft.aiUsageReportBot) && String(asset.config?.appId || "").trim())) {
      loadFeishuGroups(draft.aiUsageReportBot);
    }
  }

  function setNewFriendTab(tab) {
    activeNewFriendTab = tab === "records" ? "records" : "config";
    document.querySelectorAll("#groupSettings [data-new-friend-tab]").forEach((button) => {
      const selected = button.dataset.newFriendTab === activeNewFriendTab;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      button.classList.toggle("is-active", selected);
    });
    document.querySelectorAll("#groupSettings [data-new-friend-tab-panel]").forEach((box) => { box.hidden = box.dataset.newFriendTabPanel !== activeNewFriendTab; });
    if (activeNewFriendTab === "records" && newFriendRecordState.workspaceId !== currentWorkspaceId) loadNewFriendRecords();
  }

  function updateSettingsNavigation() {
    if (!draft) return;
    for (const panel of SETTINGS_PANELS) {
      const state = document.querySelector(`[data-group-settings-state="${panel.panel}"]`);
      if (!state) continue;
      state.textContent = panel.key ? draft[panel.key] ? "已启用" : "未启用" : panel.panel === "whitelist" ? draft.whitelistId ? "已选用" : "未选用" : `${quickInputCount} 条`;
      state.dataset.state = panel.key ? draft[panel.key] ? "on" : "off" : panel.panel === "whitelist" && draft.whitelistId ? "on" : "info";
    }
    for (const feature of FEATURES) {
      const warning = document.querySelector(`[data-group-settings-warning="${feature.key}"]`);
      if (warning) { warning.textContent = featureWarning(feature); warning.hidden = !warning.textContent; }
    }
  }

  function refreshSettingsAssetControls() {
    if (!draft) return;
    for (const feature of FEATURES.filter((item) => item.assetKey)) {
      const box = document.querySelector(`[data-group-settings-asset-field="${feature.assetKey}"]`);
      replaceSettingsBlock(box, assetSelect(feature.assetKey, feature.kind, draft[feature.assetKey]));
    }
    document.querySelectorAll("#groupSettings [data-group-settings-bot-field]").forEach((box) => {
      replaceSettingsBlock(box, tableBotSelect(draft, box.dataset.groupSettingsBotField));
    });
    document.querySelectorAll("#groupSettings [data-group-settings-table-field]").forEach((box) => {
      replaceSettingsBlock(box, tableSelect(box.dataset.groupSettingsTableField, draft));
    });
    refreshNewFriendResultFields();
    refreshAiUsageReportFields();
    updateSettingsNavigation();
    loadSettingsLists();
  }

  // 功能切换只改可见性；所有输入和同一份 draft 始终保留。
  function selectSettingsPanel(panel) {
    activeSettingsPanel = SETTINGS_PANELS.some((item) => item.panel === panel) ? panel : "whitelist";
    document.querySelectorAll("#groupSettings [data-group-settings-panel]").forEach((box) => { box.hidden = box.dataset.groupSettingsPanel !== activeSettingsPanel; });
    document.querySelectorAll("#groupSettings [data-group-settings-nav]").forEach((button) => {
      const selected = button.dataset.groupSettingsNav === activeSettingsPanel;
      button.classList.toggle("is-active", selected);
      if (selected) button.setAttribute("aria-current", "true"); else button.removeAttribute("aria-current");
    });
  }

  function updateSettingsButtons() {
    for (const id of ["saveSettingsButton", "loadTemplateButton", "saveTemplateButton"]) $(id).disabled = !draft || settingsSaving;
  }

  function renderGroupSettings(refreshAll = false) {
    const box = $("groupSettings");
    updateSettingsButtons();
    box.setAttribute("aria-busy", String(!draft && !!currentWorkspaceId));
    if (!draft) {
      box.innerHTML = currentWorkspaceId ? '<div class="cell-empty">正在读取这个分组的设置…</div>' : '<div class="cell-empty">请先在「分组管理」里选择一个分组。</div>';
      return;
    }
    if (!$("groupSettingsPanels")) {
      box.innerHTML = `<div class="group-settings-layout"><nav class="group-settings-nav" id="groupSettingsNav" aria-label="分组设置功能">
        <p class="group-settings-nav-title">功能目录</p>${SETTINGS_PANELS.map((item) => `<button class="group-settings-nav-item" type="button" data-group-settings-nav="${item.panel}" aria-controls="groupSettingsPanel-${item.panel}"><span>${escapeHtml(item.title)}</span><small data-group-settings-state="${item.panel}"></small></button>`).join("")}
        <p class="group-settings-nav-note">开关和配置统一保存后生效</p></nav>
        <div class="group-settings-panels" id="groupSettingsPanels">${SETTINGS_PANELS.map((item) => `<section class="feature group-settings-panel" id="groupSettingsPanel-${item.panel}" data-group-settings-panel="${item.panel}" aria-label="${escapeHtml(item.title)}" tabindex="-1" hidden>
          <p class="group-settings-error" data-group-settings-error role="alert" tabindex="-1" hidden></p><div data-group-settings-content>${settingsPanelContent(item.panel)}</div></section>`).join("")}</div></div>`;
    } else {
      const panels = refreshAll ? SETTINGS_PANELS.map((item) => item.panel) : [activeSettingsPanel];
      for (const panel of panels) {
        const content = $(`groupSettingsPanel-${panel}`).querySelector("[data-group-settings-content]");
        replaceSettingsBlock(content, `<div data-group-settings-content>${settingsPanelContent(panel)}</div>`);
      }
    }
    selectSettingsPanel(activeSettingsPanel);
    setNewFriendTab(activeNewFriendTab);
    updateSettingsNavigation();
    loadSettingsLists();
  }

  function clearSettingsError() {
    settingsError = null;
    document.querySelectorAll("#groupSettings [data-group-settings-error]").forEach((box) => { box.hidden = true; box.textContent = ""; });
    document.querySelectorAll('#groupSettings [aria-invalid="true"]').forEach((input) => input.removeAttribute("aria-invalid"));
  }

  function showSettingsError(panel, message, selector = "") {
    selectSettingsPanel(panel);
    if (panel === "new-friend") setNewFriendTab("config");
    clearSettingsError();
    settingsError = { panel, message, selector };
    const box = $(`groupSettingsPanel-${panel}`);
    const error = box.querySelector("[data-group-settings-error]");
    error.hidden = false;
    error.textContent = message;
    const field = selector ? box.querySelector(selector) : null;
    if (field) field.setAttribute("aria-invalid", "true");
    const target = field && !field.disabled ? field : error;
    target.scrollIntoView({ block: "center" });
    target.focus({ preventScroll: true });
    toast(message);
  }

  const markDirty = () => {
    draftRevision += 1;
    $("settingsSaved").textContent = "有未保存的更改";
    $("settingsSaved").dataset.tone = "dirty";
    clearSettingsError();
    updateSettingsNavigation();
  };

  async function loadWorkspaceSettings(workspaceId) {
    if (!workspaceId) { draft = null; savedSettings = null; currentWorkspaceId = null; renderGroupSettings(); return; }
    const requestId = ++workspaceSettingsRequest;
    // 同时读取设置和白名单，迟到的其他分组响应不能覆盖当前草稿。
    const [settings, lists] = await Promise.all([
      api(`/api/workspaces/${workspaceId}/settings`),
      api("/api/whitelists").then((data) => data.items, () => whitelistOptions),
    ]);
    if (currentWorkspaceId !== workspaceId || requestId !== workspaceSettingsRequest) return;
    whitelistOptions = lists;
    savedSettings = JSON.parse(JSON.stringify(settings));
    draft = settings;
    pruneDraftNewFriendMembers();
    pruneDraftAiUsageReportAccounts();
    const suggested = draft.settingNewFriend && suggestNewFriendAssets();
    renderGroupSettings(true);
    $("settingsSaved").textContent = "";
    if (suggested) markDirty();
    refreshQuickInputCount();
    loadNewFriendRecords();
  }

  $("groupSettings").addEventListener("click", (event) => {
    const navigation = event.target.closest("[data-group-settings-nav]");
    if (navigation) { selectSettingsPanel(navigation.dataset.groupSettingsNav); return; }
    const tab = event.target.closest("[data-new-friend-tab]");
    if (tab) { setNewFriendTab(tab.dataset.newFriendTab); return; }
    if (!draft) return;
    const pushReport = event.target.closest("[data-ai-usage-report-push]");
    if (pushReport) { pushAiUsageReport(Number(pushReport.dataset.aiUsageReportPush), pushReport); return; }
    const toggle = event.target.closest("[data-toggle]");
    if (toggle) {
      draft[toggle.dataset.toggle] = !draft[toggle.dataset.toggle];
      if (toggle.dataset.toggle === "settingNewFriend" && draft.settingNewFriend) suggestNewFriendAssets();
      renderGroupSettings(true); markDirty(); return;
    }
    const resolveMember = event.target.closest("[data-new-friend-resolve-member]");
    if (resolveMember) { resolveNewFriendMember(resolveMember.dataset.newFriendResolveMember); return; }
    const confirmMember = event.target.closest("[data-new-friend-confirm-member]");
    if (confirmMember) { confirmNewFriendMember(confirmMember.dataset.newFriendConfirmMember); return; }
    const removeNewFriendMember = event.target.closest("[data-new-friend-remove-member]");
    if (removeNewFriendMember) {
      const accountId = removeNewFriendMember.dataset.newFriendRemoveMember;
      draft.newFriendMembers[accountId].splice(Number(removeNewFriendMember.dataset.memberIndex), 1);
      refreshNewFriendAccount(accountId); markDirty(); return;
    }
    if (event.target.closest("[data-new-friend-refresh]")) { loadNewFriendRecords(newFriendRecordState.offset || 0); return; }
    const recordPage = event.target.closest("[data-new-friend-record-page]");
    if (recordPage) { loadNewFriendRecords(Number(recordPage.dataset.newFriendRecordPage)); return; }
    const clearRecord = event.target.closest("[data-new-friend-clear]");
    if (clearRecord) {
      const item = newFriendRecordState.items[Number(clearRecord.dataset.newFriendClear)];
      if (!item || !item.can_clear) return;
      if (!confirm(`确定清除「${item.customer_name || "该客户"}」这次新好友流程记录吗？聊天记录会保留；再次收到验证通过通知时可重新开始流程。`)) return;
      const requiresReview = item.requires_review === true;
      if (requiresReview && !confirm("请先核对企微消息、群和飞书客户表的实际结果。确认核对后清除，今后再次触发可能重新发送或建群。")) return;
      const workspaceId = currentWorkspaceId;
      clearRecord.disabled = true;
      run(async () => {
        try {
          await api(`/api/workspaces/${workspaceId}/new-friend/records/${encodeURIComponent(item.session_key)}?created_at=${encodeURIComponent(item.created_at)}&reviewed=${requiresReview}`, { method: "DELETE" });
          toast("新好友流程记录已清除，聊天记录保留");
        } finally {
          if (currentWorkspaceId === workspaceId) await loadNewFriendRecords(newFriendRecordState.offset || 0);
        }
      });
      return;
    }
    // 「管理飞书表」：跳到资产页
    if (event.target.closest("[data-manage-tables]")) { document.querySelector('.manager-nav [data-page="assets"]')?.click(); return; }
    // 进群指引：移除一张图片
    const removeGuideImage = event.target.closest("[data-join-guide-remove-image]");
    if (removeGuideImage) {
      draft.joinGuideImages.splice(Number(removeGuideImage.dataset.joinGuideRemoveImage), 1);
      renderGroupSettings(); markDirty(); return;
    }
    // 进群指引：上传图片，补到空出来的位置上
    if (event.target.closest("[data-join-guide-add-image]")) {
      const input = document.createElement("input");
      input.type = "file";
      input.accept = "image/*";
      input.addEventListener("change", async () => {
        const files = Array.from(input.files || []).slice(0, 2 - draft.joinGuideImages.length);
        for (const file of files) {
          try { draft.joinGuideImages.push(await uploadQuickImage(file)); }
          catch (error) { toast(error.message || "图片上传失败"); }
        }
        draft.joinGuideImages = draft.joinGuideImages.slice(0, 2);
        renderGroupSettings(); markDirty();
      });
      input.click();
      return;
    }
    if (event.target.closest("#manageQuickInputs")) {
      const workspace = (window.__workspaces || []).find((item) => item.id === currentWorkspaceId);
      openQuickInputs({ type: "workspace", id: currentWorkspaceId },
        `${workspace ? workspace.name : "分组"} · 快捷输入`,
        "这个分组里的所有账号共用这些快捷输入。账号自己单独的快捷输入在「企微账号」页面里设置。");
      return;
    }
    for (const purpose of Object.keys(TARGET)) {
      const removeMember = event.target.closest(`[${dataName(purpose + "RemoveMember")}]`);
      if (removeMember) {
        draft[TARGET[purpose].members].splice(Number(removeMember.dataset[purpose + "RemoveMember"]), 1);
        renderGroupSettings(); markDirty(); return;
      }
    }
    if (event.target.id === "notifyAtMembers") { draft.notifyAtMembers = event.target.checked; renderGroupSettings(); markDirty(); return; }
    if (event.target.id === "notifyAtOwner") { draft.notifyAtOwner = event.target.checked; renderGroupSettings(); markDirty(); }
  });
  $("groupSettings").addEventListener("input", (event) => {
    if (event.target.hasAttribute("data-new-friend-member-id")) {
      const accountId = event.target.dataset.newFriendMemberId;
      const state = newFriendMemberState(accountId);
      state.input = event.target.value;
      state.member = null;
      state.resolvedInput = "";
      state.request += 1;
      state.loading = false;
      state.error = "";
      refreshNewFriendAccount(accountId);
      return;
    }
    if (event.target.id === "aiUsageReportTime") { draft.aiUsageReportTime = event.target.value; markDirty(); }
    if (event.target.id === "newFriendGroupGreeting") { draft.newFriendGroupGreeting = event.target.value; markDirty(); }
    if (event.target.id === "notifyDelay") { draft.notifyDelayMinutes = Number(event.target.value) || 0; markDirty(); }
    if (event.target.id === "skuModel") { draft.skuModel = event.target.value.trim(); markDirty(); }
    // 进群指引：欢迎语关键词、进群关键词
    if (event.target.id === "joinGuideWelcomeKeyword") { draft.joinGuideWelcomeKeyword = event.target.value.trim(); markDirty(); }
    if (event.target.id === "joinGuideKeywords") { draft.joinGuideKeywords = event.target.value.split(String.fromCharCode(10)).map((line) => line.trim()).filter(Boolean); markDirty(); }
    for (const purpose of Object.keys(TARGET)) {
      if (event.target.hasAttribute(dataName(purpose + "MemberSearch"))) {
        // 只重画这个功能的配置区，并把光标放回搜索框
        memberQueries[purpose] = event.target.value;
        refreshNotifyFields(purpose);
        const search = document.querySelector(`[${dataName(purpose + "MemberSearch")}]`);
        search.focus();
        search.setSelectionRange(search.value.length, search.value.length);
      }
    }
  });
  $("groupSettings").addEventListener("change", (event) => {
    if (event.target.hasAttribute("data-ai-usage-report-account")) {
      const accountId = Number(event.target.dataset.aiUsageReportAccount);
      const selected = (draft.aiUsageReportAccounts || []).filter((id) => id !== accountId);
      draft.aiUsageReportAccounts = event.target.checked ? [...selected, accountId] : selected;
      pruneDraftAiUsageReportAccounts();
      markDirty(); return;
    }
    if (event.target.hasAttribute("data-ai-usage-report-bot")) {
      draft.aiUsageReportBot = Number(event.target.value) || 0;
      draft.aiUsageReportChat = "";
      draft.aiUsageReportChatName = "";
      refreshAiUsageReportFields();
      loadSettingsLists();
      markDirty(); return;
    }
    if (event.target.hasAttribute("data-ai-usage-report-chat")) {
      draft.aiUsageReportChat = event.target.value;
      draft.aiUsageReportChatName = (feishuGroups[draft.aiUsageReportBot] || []).find((group) => group.chatId === event.target.value)?.name || "";
      markDirty(); return;
    }
    if (event.target.hasAttribute("data-new-friend-result-bot")) {
      draft.newFriendResultBot = Number(event.target.value) || 0;
      draft.newFriendResultChat = "";
      refreshNewFriendResultFields();
      if (draft.newFriendResultBot) loadFeishuGroups(draft.newFriendResultBot);
      markDirty(); return;
    }
    if (event.target.hasAttribute("data-new-friend-result-chat")) {
      draft.newFriendResultChat = event.target.value;
      markDirty(); return;
    }
    if (event.target.id === "workspaceWhitelist") {
      draft.whitelistId = Number(event.target.value);
      renderGroupSettings();
      markDirty();
      return;
    }
    const select = event.target.closest("[data-asset-select]");
    if (select) {
      draft[select.dataset.assetSelect] = Number(select.value);
      if (select.dataset.assetSelect === "notifyAsset") {
        // 换了机器人：它所在的群不同，原来的选择作废
        draft.notifyChat = "";
        draft.notifyMembers = [];
        draft.notifyOwners = {};
      }
      // 重新渲染以及时更新标题旁的“请选择资产”提示
      renderGroupSettings();
      markDirty();
      return;
    }
    const scopeBox = event.target.closest("[data-scope-for]");
    if (scopeBox) {
      const key = scopeBox.dataset.scopeFor;
      const value = scopeBox.dataset.scopeValue;
      let chosen = draft[key].filter((item) => item !== value);
      if (scopeBox.checked) {
        // 「全部群聊」和「白名单的群聊」互斥：勾上一个时去掉另一个
        const exclusive = value === "allGroups" ? "whitelistGroups" : value === "whitelistGroups" ? "allGroups" : "";
        if (exclusive) chosen = chosen.filter((item) => item !== exclusive);
        chosen = [...chosen, value];
      }
      draft[key] = SCOPE_OPTIONS.map(([option]) => option).filter((option) => chosen.includes(option));
      renderGroupSettings();
      markDirty();
      return;
    }
    // SKU 补全：读写求购表的机器人、发提醒的机器人
    if (event.target.hasAttribute("data-sku-table-asset")) {
      draft.skuTableAsset = Number(event.target.value);
      renderGroupSettings(); markDirty(); return;
    }
    // 选用哪张飞书表。表地址由后端在保存设置时按选中的表填回
    for (const [attribute, key] of [["data-sku-table-id", "skuTableId"], ["data-table-send-free-table-id", "tableSendFreeTableId"], ["data-table-send-service-table-id", "tableSendServiceTableId"], ["data-new-friend-table-id", "newFriendTableId"]]) {
      if (event.target.hasAttribute(attribute)) { draft[key] = Number(event.target.value); markDirty(); return; }
    }
    // 读表发消息：读写表的机器人、发送账号
    for (const [attribute, key] of [["data-table-send-free-bot", "tableSendFreeBot"], ["data-table-send-service-bot", "tableSendServiceBot"], ["data-new-friend-table-bot", "newFriendTableBot"]]) {
      if (event.target.hasAttribute(attribute)) { draft[key] = Number(event.target.value); renderGroupSettings(); markDirty(); return; }
    }
    if (event.target.hasAttribute("data-sku-notify-asset")) {
      draft.skuNotifyAsset = Number(event.target.value);
      // 换了机器人：它所在的群不同，原来的选择作废
      draft.skuNotifyChat = "";
      draft.skuNotifyMembers = [];
      renderGroupSettings(); markDirty(); return;
    }
    for (const purpose of Object.keys(TARGET)) {
      const target = TARGET[purpose];
      if (event.target.hasAttribute(dataName(target.chat))) {
        draft[target.chat] = event.target.value;
        // 换了群：原来选的成员不一定在新群里
        draft[target.members] = [];
        // 账号对应的人也是从原来那个群里选的，一并清空
        if (purpose === "notify") draft.notifyOwners = {};
        renderGroupSettings();
        markDirty();
        if (draft[target.chat]) loadFeishuMembers(draft[target.asset], draft[target.chat]);
        return;
      }
      const picked = event.target.closest(`[${dataName(purpose + "PickMember")}]`);
      if (picked) {
        const openId = picked.dataset[purpose + "PickMember"];
        if (picked.checked) {
          const member = (feishuMembers[memberKey(draft[target.asset], draft[target.chat])] || []).find((item) => item.openId === openId);
          if (member) draft[target.members].push(member);
        } else {
          draft[target.members] = draft[target.members].filter((item) => item.openId !== openId);
        }
        renderGroupSettings();
        markDirty();
        return;
      }
    }
    const owner = event.target.closest("[data-owner-account]");
    if (owner) {
      draft.notifyOwners = { ...draft.notifyOwners, [owner.dataset.ownerAccount]: owner.value };
      markDirty();
    }
  });
  $("saveSettingsButton").addEventListener("click", () => {
    if (!draft || !currentWorkspaceId) { toast("请先打开一个分组"); return; }
    clearSettingsError();
    const reportError = aiUsageReportError(draft);
    if (reportError) { showSettingsError("ai", reportError.message, reportError.selector); return; }
    const greetingError = newFriendGreetingError(draft);
    if (greetingError) { showSettingsError("new-friend", greetingError, "#newFriendGroupGreeting"); return; }
    const resultTargetError = newFriendResultTargetError(draft);
    if (resultTargetError) { showSettingsError("new-friend", resultTargetError, "[data-new-friend-result-bot]"); return; }
    const missing = FEATURES.find((feature) => draft[feature.key] && feature.assetKey
      && !assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind));
    if (missing) { showSettingsError(missing.panel, `「${missing.title}」还没有选择资产`, `#select_${missing.assetKey}`); return; }
    if (draft.settingSku) {
      if (!draft.skuTableAsset) { showSettingsError("sku", "「SKU 补全」需要选择读写求购表使用的机器人", "[data-sku-table-asset]"); return; }
      if (!draft.skuTableId) { showSettingsError("sku", "「SKU 补全」需要选择一张飞书表", "[data-sku-table-id]"); return; }
      if (!String(draft.skuModel || "").trim()) { showSettingsError("sku", "「SKU 补全」需要填写使用的模型", "#skuModel"); return; }
      if (draft.skuNotifyChat && !draft.skuNotifyAsset) { showSettingsError("sku", "「SKU 补全」选择了通知群，还需要选择发提醒的机器人", "[data-sku-notify-asset]"); return; }
    }
    if (draft.settingNewFriend) {
      if (!draft.newFriendTableId) { showSettingsError("new-friend", "「新好友」需要选择客户表", "[data-new-friend-table-id]"); return; }
      if (!draft.newFriendTableBot) { showSettingsError("new-friend", "「新好友」需要选择读写客户表的机器人", "[data-new-friend-table-bot]"); return; }
      const accounts = currentWorkspaceAccounts();
      if (!accounts.length) { showSettingsError("new-friend", "「新好友」需要先为这个分组分配企微账号"); return; }
      for (const account of accounts) {
        const members = draft.newFriendMembers?.[account.id] || [];
        if (!members.some((item) => item.userId !== String(account.userId || ""))) { showSettingsError("new-friend", `「新好友」需要为「${accountName(account)}」添加至少一位该账号之外的内部固定成员`, `[data-new-friend-member-id="${account.id}"]`); return; }
      }
    }
    if (draft.settingJoinGuide) {
      if (!(draft.joinGuideWelcomeKeyword || "").trim()) { showSettingsError("join-guide", "「进群指引」需要填写欢迎语关键词", "#joinGuideWelcomeKeyword"); return; }
      if (!(draft.joinGuideKeywords || []).length) { showSettingsError("join-guide", "「进群指引」需要填写至少一个进群关键词", "#joinGuideKeywords"); return; }
      if ((draft.joinGuideImages || []).length !== 2) { showSettingsError("join-guide", "「进群指引」需要上传两张图片", "[data-join-guide-add-image]"); return; }
    }
    if (draft.settingNotify) {
      if (!draft.notifyChat) { showSettingsError("notify", "「消息群提醒」需要选择通知群", "[data-notify-chat]"); return; }
      if (draft.notifyAtMembers && !(draft.notifyMembers || []).length) { showSettingsError("notify", "「消息群提醒」勾选了「@ 固定成员」，需要选择至少一位成员", "#notifyAtMembers"); return; }
    }
    for (const [enabled, tableKey, botKey, label, panel] of [
      ["settingTableSendFree", "tableSendFreeTableId", "tableSendFreeBot", "自由市场读表发消息", "table-free"],
      ["settingTableSendService", "tableSendServiceTableId", "tableSendServiceBot", "客服读表发消息", "table-service"],
    ]) {
      if (!draft[enabled]) continue;
      if (!draft[tableKey]) { showSettingsError(panel, `「${label}」需要选择一张飞书表`, `[data-${panel === "table-free" ? "table-send-free" : "table-send-service"}-table-id]`); return; }
      if (!draft[botKey]) { showSettingsError(panel, `「${label}」需要选择读写表使用的机器人`, `[data-${panel === "table-free" ? "table-send-free" : "table-send-service"}-bot]`); return; }
    }
    const emptyScope = FEATURES.find((feature) => feature.scope && draft[feature.key] && !draft[feature.scope].length);
    if (emptyScope) { showSettingsError(emptyScope.panel, `「${emptyScope.title}」需要选择至少一项作用范围`, `[data-scope-for="${emptyScope.scope}"]`); return; }
    const needsWhitelist = FEATURES.find((feature) => feature.scope && draft[feature.key] && draft[feature.scope].includes("whitelistGroups"));
    if (needsWhitelist && !draft.whitelistId) { showSettingsError(needsWhitelist.panel, `「${needsWhitelist.title}」选择了「白名单的群聊」，需要先为这个分组选择一份白名单`); return; }
    const workspaceId = currentWorkspaceId;
    const body = JSON.stringify({ settings: draft });
    const revision = draftRevision;
    settingsSaving = true;
    updateSettingsButtons();
    run(async () => {
      const settings = await api(`/api/workspaces/${workspaceId}/settings`, { method: "PUT", body });
      if (currentWorkspaceId !== workspaceId) return;
      savedSettings = JSON.parse(JSON.stringify(settings));
      const changedDuringSave = draftRevision !== revision;
      if (!changedDuringSave) {
        draft = settings;
        pruneDraftNewFriendMembers();
        pruneDraftAiUsageReportAccounts();
      }
      renderGroupSettings(true);
      if (!changedDuringSave) {
        $("settingsSaved").textContent = "已保存";
        $("settingsSaved").dataset.tone = "success";
      } else markDirty();
      await loadNewFriendRecords();
    }, "设置已保存").finally(() => { settingsSaving = false; updateSettingsButtons(); });
  });

  // ---------- 模板 ----------
  $("saveTemplateButton").addEventListener("click", () => {
    if (!draft) { toast("请先选择一个分组"); return; }
    $("templateName").value = "";
    $("templateDialog").showModal();
    $("templateName").focus();
  });
  $("templateForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const name = $("templateName").value.trim();
    if (!name) return;
    const reportError = aiUsageReportError(draft, false);
    if (reportError) { toast(reportError.message); return; }
    const greetingError = newFriendGreetingError(draft);
    if (greetingError) { toast(greetingError); return; }
    const resultTargetError = newFriendResultTargetError(draft);
    if (resultTargetError) { toast(resultTargetError); return; }
    run(async () => {
      await api("/api/setting-templates", { method: "POST", body: JSON.stringify({ name, settings: draft }) });
      $("templateDialog").close();
    }, "模板已保存");
  });
  ["closeTemplateDialog", "cancelTemplate"].forEach((id) => $(id).addEventListener("click", () => $("templateDialog").close()));

  let templates = [];
  $("loadTemplateButton").addEventListener("click", () => {
    if (!draft) { toast("请先选择一个分组"); return; }
    run(async () => {
      templates = (await api("/api/setting-templates")).items;
      $("templateOptions").innerHTML = templates.map((item) => `
        <label><input type="radio" name="template" value="${item.id}"><span>${escapeHtml(item.name)}</span></label>`).join("")
        || `<div class="template-empty">还没有模板。可以先在当前分组调好设置，再点「保存为模板」。</div>`;
      $("loadTemplateForm").querySelector("[type=submit]").disabled = !templates.length;
      $("loadTemplateDialog").showModal();
    });
  });
  $("loadTemplateForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const chosen = $("loadTemplateForm").querySelector("input[name=template]:checked");
    const item = templates.find((x) => x.id === Number(chosen?.value));
    if (!item) return;
    draft = JSON.parse(JSON.stringify(item.settings));
    // 模板可以载入其他分组，固定成员和日报勾选只保留目标分组的账号
    pruneDraftNewFriendMembers();
    pruneDraftAiUsageReportAccounts();
    // 模板里引用的资产可能已经被删除，载入时把找不到的清空
    for (const feature of FEATURES) {
      if (feature.assetKey && !assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind)) {
        draft[feature.assetKey] = "";
      }
    }
    // 模板里选用的白名单也一样
    if (draft.whitelistId && !whitelistOptions.some((item) => String(item.id) === String(draft.whitelistId))) draft.whitelistId = 0;
    // 模板引用的机器人不可用时清空选择，提醒群随机器人一起清空
    let missingResultBot = false;
    for (const key of ["tableSendFreeBot", "tableSendServiceBot", "newFriendTableBot", "newFriendResultBot"]) {
      if (draft[key] && !assets.some((asset) => String(asset.id) === String(draft[key]) && asset.kind === "feishu")) {
        draft[key] = 0;
        if (key === "newFriendResultBot") { draft.newFriendResultChat = ""; missingResultBot = true; }
      }
    }
    const reportBot = assets.find((asset) => asset.kind === "feishu" && Number(asset.id) === Number(draft.aiUsageReportBot));
    const missingReportBot = !reportBot && !!(draft.aiUsageReportBot || draft.aiUsageReportChat || draft.aiUsageReportChatName);
    if (!reportBot) {
      draft.aiUsageReportBot = 0;
      draft.aiUsageReportChat = "";
      draft.aiUsageReportChatName = "";
    }
    // 选用的飞书表可能已经被删除，载入时把找不到的清空
    for (const [tableKey, urlKey] of [["skuTableId", "skuTableUrl"], ["tableSendFreeTableId", "tableSendFreeUrl"], ["tableSendServiceTableId", "tableSendServiceUrl"], ["newFriendTableId", "newFriendTableUrl"]]) {
      if (draft[tableKey] && !assets.some((asset) => String(asset.id) === String(draft[tableKey]) && asset.kind === "table")) {
        draft[tableKey] = 0;
        draft[urlKey] = "";
      }
    }
    renderGroupSettings(true);
    markDirty();
    $("loadTemplateDialog").close();
    const missingTargets = [missingResultBot ? "流程结果提醒" : "", missingReportBot ? "采用率日报" : ""].filter(Boolean);
    if (missingTargets.length) toast(`模板中的${missingTargets.join("和")}机器人不可用，请重新选择机器人和飞书群`);
  });
  ["closeLoadTemplateDialog", "cancelLoadTemplate"].forEach((id) => $(id).addEventListener("click", () => $("loadTemplateDialog").close()));

  // ---------- 快捷输入 ----------
  // 每条快捷输入是一段文字加最多五张图片。分组和账号各有一份，用同一个对话框管理
  const QUICK_IMAGE_LIMIT = 5;
  let quickOwner = null;        // { type: "workspace" | "account", id }
  let quickItems = [];          // 当前对话框里的快捷输入
  let quickUploading = 0;       // 正在上传的图片数量，上传期间不允许关闭对话框

  const quickBase = () => `/api/quick-inputs/${quickOwner.type}/${quickOwner.id}`;

  async function loadQuickItems() {
    quickItems = (await api(quickBase())).items;
  }

  // 上传一张图片，返回它在服务器上的文件名
  async function uploadQuickImage(file) {
    const response = await fetch("/api/upload", { method: "POST", body: file });
    if (!response.ok) {
      let message = "图片上传失败";
      try { message = (await response.json()).detail || message; } catch {}
      throw new Error(message);
    }
    return (await response.json()).file;
  }

  function renderQuickInputs() {
    const list = $("quickInputList");
    list.innerHTML = quickItems.length ? quickItems.map((item) => `
      <div class="quick-input-row" data-quick-id="${item.id}">
        <div style="flex:1;min-width:0">
          <textarea rows="2" maxlength="2000" data-quick-text placeholder="要发送的文字，可以只发图片">${escapeHtml(item.content)}</textarea>
          <div class="quick-input-images">
            ${item.images.map((name, index) => `<span class="attachment-chip"><img src="/media/${escapeHtml(name)}" alt="图片 ${index + 1}">
              <button class="chip-remove" type="button" data-quick-remove-image="${index}" aria-label="移除这张图片" title="移除">${icon("close")}</button></span>`).join("")}
            ${item.images.length < QUICK_IMAGE_LIMIT ? `<button class="attachment-add" type="button" data-quick-add-image aria-label="添加图片" title="添加图片，最多 ${QUICK_IMAGE_LIMIT} 张">${icon("image")}</button>` : ""}
          </div>
        </div>
        <div class="quick-input-side">
          <button class="icon-btn" type="button" data-quick-up title="上移" aria-label="上移">${icon("up")}</button>
          <button class="icon-btn" type="button" data-quick-down title="下移" aria-label="下移">${icon("down")}</button>
          <button class="icon-btn" type="button" data-quick-delete title="删除" aria-label="删除">${icon("close")}</button>
        </div>
      </div>`).join("") : `<div class="quick-input-empty">还没有快捷输入。点下面的「添加一条」。</div>`;
  }

  // 保存一条的内容（文字或图片有变化时立即保存）
  async function saveQuickItem(id) {
    const item = quickItems.find((entry) => entry.id === id);
    if (!item) return;
    if (!item.content.trim() && !item.images.length) { toast("请填写文字或选择图片"); return; }
    try {
      const saved = await api(`/api/quick-inputs/${id}`, { method: "PUT", body: JSON.stringify({ content: item.content, images: item.images }) });
      Object.assign(item, saved);
    } catch (error) { toast(error.message || "保存失败"); }
    renderQuickInputs();
  }

  async function openQuickInputs(owner, title, note) {
    quickOwner = owner;
    quickItems = [];
    $("quickInputDialogTitle").textContent = title;
    $("quickInputDialogNote").textContent = note;
    renderQuickInputs();
    $("quickInputDialog").showModal();
    try { await loadQuickItems(); } catch (error) { toast(error.message || "无法加载快捷输入"); }
    renderQuickInputs();
    if (owner.type === "workspace") await refreshQuickInputCount();
  }

  // 分组设置页面上显示这个分组有多少条快捷输入
  async function refreshQuickInputCount() {
    try {
      quickInputCount = (await api(`/api/quick-inputs/workspace/${currentWorkspaceId}`)).items.length;
    } catch { return; }
    const counter = document.getElementById("quickInputCount");
    if (counter) counter.textContent = String(quickInputCount);
  }

  $("closeQuickInputDialog").addEventListener("click", () => $("quickInputDialog").close());
  $("closeQuickInputButton").addEventListener("click", () => $("quickInputDialog").close());
  // 图片还在上传时关闭对话框，会使这条快捷输入缺少图片
  $("quickInputDialog").addEventListener("cancel", (event) => { if (quickUploading) event.preventDefault(); });

  $("addQuickInput").addEventListener("click", async () => {
    // 新加的一条先只有一张空白图片的位置不行，所以先加一条只有占位文字的记录再清空
    try {
      const item = await api(quickBase(), { method: "POST", body: JSON.stringify({ content: "新快捷输入", images: [] }) });
      quickItems.push(item);
      renderQuickInputs();
      // 自动进入编辑：选中文字，方便直接替换
      const row = $("quickInputList").querySelector(`[data-quick-id="${item.id}"] textarea`);
      row.focus();
      row.select();
    } catch (error) { toast(error.message || "添加失败"); }
    if (quickOwner.type === "workspace") await refreshQuickInputCount();
  });

  $("quickInputList").addEventListener("input", (event) => {
    const row = event.target.closest("[data-quick-id]");
    const item = quickItems.find((entry) => entry.id === Number(row.dataset.quickId));
    if (event.target.matches("[data-quick-text]")) item.content = event.target.value;
  });
  // 文字改完后离开输入框时保存
  $("quickInputList").addEventListener("focusout", (event) => {
    if (!event.target.matches("[data-quick-text]")) return;
    const row = event.target.closest("[data-quick-id]");
    saveQuickItem(Number(row.dataset.quickId));
  });

  $("quickInputList").addEventListener("click", async (event) => {
    const row = event.target.closest("[data-quick-id]");
    if (!row) return;
    const id = Number(row.dataset.quickId);
    const index = quickItems.findIndex((entry) => entry.id === id);
    const item = quickItems[index];
    if (event.target.closest("[data-quick-add-image]")) {
      if (item.images.length >= QUICK_IMAGE_LIMIT) { toast(`一条快捷输入最多带 ${QUICK_IMAGE_LIMIT} 张图片`); return; }
      const input = document.createElement("input");
      input.type = "file";
      input.accept = "image/*";
      input.multiple = true;
      input.addEventListener("change", async () => {
        const files = Array.from(input.files || []).slice(0, QUICK_IMAGE_LIMIT - item.images.length);
        quickUploading += files.length;
        for (const file of files) {
          try { item.images.push(await uploadQuickImage(file)); }
          catch (error) { toast(error.message || "图片上传失败"); }
          quickUploading -= 1;
        }
        await saveQuickItem(id);
      });
      input.click();
      return;
    }
    const removeImage = event.target.closest("[data-quick-remove-image]");
    if (removeImage) {
      item.images.splice(Number(removeImage.dataset.quickRemoveImage), 1);
      await saveQuickItem(id);
      return;
    }
    if (event.target.closest("[data-quick-up]") && index > 0) {
      quickItems.splice(index, 1); quickItems.splice(index - 1, 0, item);
      await api(`${quickBase()}/reorder`, { method: "POST", body: JSON.stringify({ ids: quickItems.map((entry) => entry.id) }) });
      renderQuickInputs();
      return;
    }
    if (event.target.closest("[data-quick-down]") && index < quickItems.length - 1) {
      quickItems.splice(index, 1); quickItems.splice(index + 1, 0, item);
      await api(`${quickBase()}/reorder`, { method: "POST", body: JSON.stringify({ ids: quickItems.map((entry) => entry.id) }) });
      renderQuickInputs();
      return;
    }
    if (event.target.closest("[data-quick-delete]")) {
      try {
        await api(`/api/quick-inputs/${id}`, { method: "DELETE" });
        quickItems.splice(index, 1);
        renderQuickInputs();
        if (quickOwner.type === "account") window.dispatchEvent(new CustomEvent("quick-inputs:changed"));
        else await refreshQuickInputCount();
      } catch (error) { toast(error.message || "删除失败"); }
    }
  });

  // 企微账号页面上点某个账号的「快捷输入」按钮。事件由 manager.js 在 document 上发出
  document.addEventListener("quick-inputs:open", (event) => {
    const { accountId, accountName } = event.detail;
    openQuickInputs({ type: "account", id: accountId },
      `${accountName} · 快捷输入`,
      "这里只对这个账号生效，会和它所属分组的快捷输入一起显示，排在分组的后面。");
  });

  // ---------- 白名单 ----------
  // 所有分组共用的群名单。每份白名单用机器人从飞书表里读出一列群 ID
  let whitelists = [];
  let editingWhitelistId = null;
  // 读出来的列名。key 是「机器人 ID + 表地址」，换其中任何一个都要重新读取
  const tableColumns = {};

  async function loadWhitelists() {
    whitelists = (await api("/api/whitelists")).items;
    renderWhitelists();
  }

  const formatTime = (timestamp) => {
    if (!timestamp) return "还没有读取过";
    const values = Object.fromEntries(new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    }).formatToParts(new Date(timestamp * 1000)).map((part) => [part.type, part.value]));
    return `${values.year}-${values.month}-${values.day} ${values.hour}:${values.minute}`;
  };

  function whitelistCard(item) {
    const bot = assets.find((asset) => String(asset.id) === String(item.assetId));
    const table = assets.find((asset) => asset.kind === "table" && (String(asset.id) === String(item.tableAssetId) || asset.config.url === item.tableUrl));
    const status = item.error
      ? `<span class="feature-warning">${icon("info")}${escapeHtml(item.error)}<br>继续使用上一次读取成功的名单。</span>`
      : `<span class="asset-badge">${icon("check")}已读取 ${item.count} 个群</span>`;
    return `<article class="asset-card asset-card--list">
      <span class="asset-icon">名</span>
      <div class="asset-main">
        <strong>${escapeHtml(item.name)}<span class="asset-kind">白名单</span></strong>
        <div class="asset-meta">
          <div title="${escapeHtml(bot ? bot.name : "")}">使用的机器人：${escapeHtml(bot ? bot.name : "已删除的机器人")}</div>
          <div title="${escapeHtml(item.tableUrl)}">飞书表：${escapeHtml(table ? table.name : "已删除的飞书表")}</div>
          <div>列名：${escapeHtml(item.columnName)}</div>
          <div>最近读取：${escapeHtml(formatTime(item.syncedAt))}</div>
        </div>
        ${status}
        ${item.groupIds.length ? `<div class="whitelist-ids">${item.groupIds.map((id) => `<code>${escapeHtml(id)}</code>`).join("")}</div>` : ""}
      </div>
      <div class="asset-actions">
        <button class="icon-btn" type="button" data-sync-whitelist="${item.id}" title="立即读取" aria-label="立即读取${escapeHtml(item.name)}">${icon("open")}</button>
        <button class="icon-btn" type="button" data-edit-whitelist="${item.id}" title="编辑" aria-label="编辑${escapeHtml(item.name)}">${icon("edit")}</button>
        <button class="icon-btn" type="button" data-delete-whitelist="${item.id}" title="删除" aria-label="删除${escapeHtml(item.name)}">${icon("close")}</button>
      </div>
    </article>`;
  }

  function renderWhitelists() {
    const box = $("whitelistList");
    if (!box) return;
    box.innerHTML = whitelists.length
      ? whitelists.map(whitelistCard).join("")
      : `<div class="cell-empty">还没有白名单。点击右上角「添加白名单」。</div>`;
  }

  // 填写白名单时，「读取列名」用这个缓存。key 是「机器人 ID + 所选飞书表的地址」
  const selectedTableUrl = () => {
    const table = assets.find((asset) => String(asset.id) === $("whitelistTable").value && asset.kind === "table");
    return table ? table.config.url : "";
  };
  const columnsKey = () => `${$("whitelistBot").value}|${selectedTableUrl()}`;

  async function loadTableColumns() {
    const botId = $("whitelistBot").value;
    const url = selectedTableUrl();
    if (!botId || !url) { toast("请先选择机器人和飞书表"); return; }
    const key = columnsKey();
    try {
      const data = await api(`/api/assets/${botId}/feishu/table-fields?url=${encodeURIComponent(url)}`);
      tableColumns[key] = data.items;
    } catch (error) {
      toast(error.message || "无法读取表里的列名");
      return;
    }
    renderColumnInput();
  }

  // 列名优先从表里读出来的列中选择；还没有读取时直接填写
  function renderColumnInput() {
    const columns = tableColumns[columnsKey()] || [];
    const current = $("whitelistColumn").value;
    $("whitelistColumn").outerHTML = columns.length
      ? `<select class="input" id="whitelistColumn">${columns.map((name) => `<option value="${escapeHtml(name)}" ${name === current ? "selected" : ""}>${escapeHtml(name)}</option>`).join("")}</select>`
      : `<input class="input" id="whitelistColumn" required placeholder="例如：群id" value="${escapeHtml(current)}">`;
  }

  function openWhitelistDialog(item) {
    editingWhitelistId = item ? item.id : null;
    $("whitelistDialogTitle").textContent = item ? "编辑白名单" : "添加白名单";
    $("whitelistName").value = item ? item.name : "";
    const bots = assets.filter((asset) => asset.kind === "feishu");
    $("whitelistBot").innerHTML = bots.length
      ? bots.map((bot) => `<option value="${bot.id}" ${item && String(bot.id) === String(item.assetId) ? "selected" : ""}>${escapeHtml(bot.name)}</option>`).join("")
      : `<option value="">还没有应用机器人，请先在「资产」里添加</option>`;
    const tables = assets.filter((asset) => asset.kind === "table");
    // 编辑时按记录的资产 ID 选中；迁移前的旧记录只有地址，按地址找回对应的表
    const chosen = item ? (item.tableAssetId || (assets.find((asset) => asset.kind === "table" && asset.config.url === item.tableUrl) || {}).id) : "";
    $("whitelistTable").innerHTML = tables.length
      ? tables.map((table) => `<option value="${table.id}" ${String(table.id) === String(chosen || "") ? "selected" : ""}>${escapeHtml(table.name)}</option>`).join("")
      : `<option value="">还没有飞书表，请先在「资产」里添加</option>`;
    $("whitelistColumn").outerHTML = `<input class="input" id="whitelistColumn" required placeholder="例如：群id" value="${escapeHtml(item ? item.columnName : "")}">`;
    $("whitelistDialog").showModal();
    if (!item) $("whitelistName").focus();
  }

  $("addWhitelistButton").addEventListener("click", () => openWhitelistDialog(null));
  ["closeWhitelistDialog", "cancelWhitelist"].forEach((id) => $(id).addEventListener("click", () => $("whitelistDialog").close()));
  $("loadWhitelistColumns").addEventListener("click", loadTableColumns);
  // 换了机器人或飞书表后，原来读到的列名不再适用
  $("whitelistBot").addEventListener("change", renderColumnInput);
  $("whitelistTable").addEventListener("change", renderColumnInput);
  // 「管理飞书表」：跳到资产页
  $("openWhitelistTables").addEventListener("click", () => document.querySelector('.manager-nav [data-page="assets"]')?.click());

  $("whitelistForm").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!$("whitelistBot").value) { toast("请先在「资产」里添加一个应用机器人"); return; }
    if (!$("whitelistTable").value) { toast("请先在「资产」里添加飞书表，再在这里选择"); return; }
    const body = {
      name: $("whitelistName").value.trim(),
      assetId: Number($("whitelistBot").value),
      tableAssetId: Number($("whitelistTable").value),
      columnName: $("whitelistColumn").value.trim(),
    };
    if (!body.name) { toast("请填写白名单名称"); return; }
    if (!body.columnName) { toast("请填写列名"); return; }
    run(async () => {
      await api(editingWhitelistId ? `/api/whitelists/${editingWhitelistId}` : "/api/whitelists",
        { method: editingWhitelistId ? "PUT" : "POST", body: JSON.stringify(body) });
      $("whitelistDialog").close();
      await loadWhitelists();
    }, "白名单已保存");
  });

  $("whitelistList").addEventListener("click", (event) => {
    const sync = event.target.closest("[data-sync-whitelist]");
    if (sync) {
      const id = sync.dataset.syncWhitelist;
      run(() => api(`/api/whitelists/${id}/sync`, { method: "POST", body: "{}" }).then(loadWhitelists), "已读取");
      return;
    }
    const edit = event.target.closest("[data-edit-whitelist]");
    if (edit) { openWhitelistDialog(whitelists.find((item) => String(item.id) === edit.dataset.editWhitelist)); return; }
    const remove = event.target.closest("[data-delete-whitelist]");
    if (remove) {
      const item = whitelists.find((entry) => String(entry.id) === remove.dataset.deleteWhitelist);
      if (confirm(`确定删除白名单「${item.name}」吗？`)) {
        run(() => api(`/api/whitelists/${item.id}`, { method: "DELETE" }).then(loadWhitelists), "白名单已删除");
      }
    }
  });

  // ---------- 通用设置：AI Runtime 的地址 ----------
  async function loadRuntimeUrl() {
    const data = await api("/api/general-settings");
    $("runtimeUrl").value = data.runtimeUrl || "";
  }
  $("saveRuntimeButton").addEventListener("click", () => {
    run(async () => {
      const runtimeUrl = $("runtimeUrl").value.trim();
      await api("/api/general-settings", { method: "PUT", body: JSON.stringify({ runtimeUrl }) });
      $("runtimeSaved").textContent = "已保存";
    }, "通用设置已保存");
  });

  // ---------- 页面切换时加载对应的数据 ----------
  // 进入分组设置页时，加载这个分组自己的设置
  function openGroupSettings(workspaceId) {
    document.body.classList.add("group-settings-open");
    workspaceId = Number(workspaceId) || null;
    if (!workspaceId) { draft = null; savedSettings = null; currentWorkspaceId = null; workspaceSettingsRequest += 1; renderGroupSettings(); return; }
    // 返回同一分组保留未保存的草稿；切换分组先禁用保存，不能保存上一组的数据。
    if (workspaceId === currentWorkspaceId && draft) { loadAssets().catch(() => {}); return; }
    if (workspaceId !== currentWorkspaceId) {
      currentWorkspaceId = workspaceId;
      activeSettingsPanel = "whitelist";
      activeNewFriendTab = "config";
      quickInputCount = 0;
      draftRevision = 0;
      settingsSaving = false;
      settingsError = null;
      draft = null;
      savedSettings = null;
      $("settingsSaved").textContent = "";
      $("settingsSaved").dataset.tone = "";
      $("loadTemplateDialog").close();
      $("templateDialog").close();
      renderGroupSettings();
    }
    // 资产列表用于各个功能的资产下拉框；读取失败不影响设置本身
    loadAssets().catch(() => {});
    run(async () => {
      try {
        await loadWorkspaceSettings(workspaceId);
      } catch (error) {
        if (currentWorkspaceId !== workspaceId) return;
        // 读取失败时说明原因，并提供重新读取的入口，不要停在「请先新建一个分组」
        $("groupSettings").innerHTML = `<div class="cell-empty">无法读取这个分组的设置：${escapeHtml(error.message || "请稍后重试")}
          <button class="btn btn-sm" type="button" id="reloadGroupSettings" style="margin-left:8px">重新读取</button></div>`;
      }
    });
  }
  $("groupSettings").addEventListener("click", (event) => {
    if (event.target.closest("#reloadGroupSettings") && currentWorkspaceId) openGroupSettings(currentWorkspaceId);
  });

  document.addEventListener("workspaces:loaded", () => {
    // 分组列表有变化时，刷新账号列表并清除被移走账号的草稿选择
    pruneDraftNewFriendMembers();
    pruneDraftAiUsageReportAccounts();
    if ($("page-group-settings").hidden === false) renderGroupSettings();
  });
  // 进入某个页面时加载它需要的数据
  function loadPage(page, workspaceId) {
    document.body.classList.toggle("group-settings-open", page === "group-settings");
    if (page === "assets") run(loadAssets);
    if (page === "whitelists") run(async () => { await loadAssets(); await loadWhitelists(); });
    if (page === "general") run(loadRuntimeUrl);
    if (page === "group-settings") openGroupSettings(workspaceId);
  }
  document.addEventListener("page:shown", (event) => {
    const { page, workspaceId } = event.detail;
    loadPage(page, workspaceId);
  });
  // 页面刷新时，manager.js 先于本脚本运行，它切换页面时发出的通知这里还没有开始监听。
  // 所以启动后再看一次当前显示的是哪个页面，需要数据的话在这里加载，否则白名单等页面会是空白
  const shown = document.querySelector(".page-section:not([hidden])");
  if (shown) loadPage(shown.id.replace(/^page-/, ""));
})();
