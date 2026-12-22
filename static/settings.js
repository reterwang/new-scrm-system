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
  // 当前页面上的分组设置，点保存才生效
  let draft = null;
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
    { key: "settingAi", title: "AI 建议回复", desc: "客户发来消息后生成回复建议，由客服决定是否发送。地址在「通用设置」里配置。", scope: "aiScope" },
    { key: "settingSku", title: "SKU 补全", desc: "客户连续发来的消息先合在一起（等 15 秒没有新消息），识别里面的产品并补全品牌、型号和属性，写入求购表，再往飞书通知群发提醒。不会回复客户，也不改动客户的原话。", assetKey: "skuAsset", kind: "ai", extra: "sku", scope: "skuScope" },
    { key: "settingNotify", title: "消息群提醒", desc: "客户发来消息后，把消息发到飞书群并 @ 相关同事，提醒他们去工作台查看。不会回复客户。客户连续发来的消息会合成一张卡片（等 15 秒没有新消息）。SKU 补全之后的提醒是另一个功能，在「SKU 补全」里设置。", assetKey: "notifyAsset", kind: "feishu", extra: "notify", scope: "notifyScope" },
    { key: "settingTableSendFree", title: "自由市场读表发消息", desc: "每隔 20 秒读取挑货记录表，把日期是今天、还没发送的记录用企微发出去：先发文字，再按顺序发图片，全部发完后把表里的「是否已发送」改成「是」。表里没有发送人，由这个分组里在目标群里的账号发送。", extra: "tableSendFree" },
    { key: "settingJoinGuide", title: "进群指引", desc: "私聊里，我方发过包含「欢迎语关键词」的消息后，客户再说到「进群关键词」，就自动按顺序发两张图片（进群申请指引、资源顾问的企微码），不带文字。每段咨询只发一次。不经过 AI。", extra: "joinGuide" },
    { key: "settingTableSendService", title: "客服读表发消息", desc: "每隔 20 秒读取客服发消息表，把日期是今天、到了设定时间、还没发送的记录用企微发出去。表里「发送方ID」填的是哪个账号，就由哪个账号发送。发送失败时把原因写进表里的「错误信息」，清空后会重新发送。", extra: "tableSendService" },
  ];

  const toggleHtml = (key, title, desc, on, warning = "") => `
    <div class="feature-head">
      <h2>${escapeHtml(title)}</h2>
      ${warning ? `<span class="feature-warning">${icon("info")}${escapeHtml(warning)}</span>` : ""}
      ${desc ? `<button class="help-dot" type="button" aria-label="${escapeHtml(title)}说明" title="${escapeHtml(desc)}">?</button>` : ""}
      <button class="toggle ${on ? "is-on" : ""}" id="toggle_${key}" type="button" role="switch" aria-checked="${on}" aria-label="${escapeHtml(title)}" data-toggle="${key}"></button>
    </div>`;

  // 功能的作用范围：多选。「全部群聊」和「白名单的群聊」互斥，勾上一个时取消另一个
  function scopeFields(feature) {
    const chosen = draft[feature.scope] || [];
    const needsWhitelist = !draft.whitelistId;
    return `<div class="field-row"><label>作用范围</label><div>
      ${SCOPE_OPTIONS.map(([key, label]) => `<label class="check-row"><input type="checkbox" value="${key}" ${chosen.includes(key) ? "checked" : ""} data-scope-for="${feature.scope}" data-scope-value="${key}">${label}</label>`).join("")}
      <p class="field-hint">至少选择一项。${needsWhitelist && chosen.includes("whitelistGroups") ? "选择了「白名单的群聊」，需要先为这个分组选择一份白名单。" : "「全部群聊」和「白名单的群聊」不能同时选择。"}</p></div></div>`;
  }

  // 选择资产的下拉框；功能打开但没有可选资产时提示先去添加
  function assetSelect(key, kind, value) {
    const options = assets.filter((asset) => asset.kind === kind);
    if (!options.length) {
      return `<div class="field-row"><label>使用资产</label><div><span class="field-empty">还没有可用的${KIND[kind].label}，请先在「资产」里添加。</span></div></div>`;
    }
    return `<div class="field-row"><label for="select_${key}">使用资产</label>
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
    refreshNotifyFields("notify");
    refreshNotifyFields("sku");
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
    refreshNotifyFields("notify");
    refreshNotifyFields("sku");
  }

  // 重新渲染一个功能的配置区（purpose 是 notify 或 sku），保留当前正在输入的搜索词
  function refreshNotifyFields(purpose = "notify") {
    const box = document.querySelector(`#groupSettings [data-${purpose}-fields]`);
    if (box) box.outerHTML = targetFields(purpose, draft);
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
    const chatBox = `<div class="field-row"><label>通知群</label><div>
          <select class="input" ${dataName(target.chat)}>
            <option value="">不发送</option>
            ${(groups || []).map((group) => `<option value="${escapeHtml(group.chatId)}" ${group.chatId === chatId ? "selected" : ""}>${escapeHtml(group.name)}</option>`).join("")}
          </select>
          <p class="field-hint">列出的是这个机器人所在的飞书群。群不在这个列表里时，先把机器人拉进群。</p></div></div>`;
    const memberBox = `<div class="field-row"><label>@ 的成员</label><div>
          ${members.length ? members.map((item, index) => `<span class="mention-chip" style="margin:0 6px 6px 0">@${escapeHtml(item.name)}<button type="button" ${dataName(purpose + "RemoveMember")}="${index}" aria-label="移除${escapeHtml(item.name)}">${icon("close")}</button></span>`).join("") : '<span class="field-hint">还没有选择成员。</span>'}
          <div style="margin-top:6px">${chatId ? memberPicker(purpose, botId, chatId, memberIds) : '<span class="field-hint">先选择通知群，再选择成员。</span>'}</div>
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
        ${settings.notifyAtOwner ? `<div class="field-row"><label>账号对应的人</label><div>
          ${accounts.length ? accounts.map((account) => `<div class="owner-row"><span>${escapeHtml(accountName(account))}</span>
            <select class="input" data-owner-account="${account.id}">
              <option value="">不提醒</option>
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

  // 选择一个飞书机器人资产的下拉框
  function tableBotSelect(settings, key = "skuTableAsset", kind = "feishu") {
    const options = assets.filter((asset) => asset.kind === kind);
    if (!options.length) return '<span class="field-empty">还没有可用的应用机器人，请先在「资产」里添加。</span>';
    return `<select class="input" ${dataName(key)}>
        <option value="">请选择</option>
        ${options.map((asset) => `<option value="${asset.id}" ${String(asset.id) === String(settings[key] || "") ? "selected" : ""}>${escapeHtml(asset.name)}${asset.secret ? "" : "（密钥未配置）"}</option>`).join("")}
      </select>`;
  }

  // 「管理飞书表」入口：跳到资产页。点击由 groupSettings 上的事件处理，这里只负责显示
  const manageTablesButton = () => `<button class="btn" type="button" data-manage-tables title="到「资产」页添加或修改飞书表">管理飞书表</button>`;

  // 选择一张飞书表资产的下拉框。没有可选的表时提示先去添加
  function tableSelect(key, settings) {
    const options = assets.filter((asset) => asset.kind === "table");
    if (!options.length) {
      return `<span class="field-empty">还没有登记飞书表，请先在「资产」页的「飞书表」里添加。</span> ${manageTablesButton()}`;
    }
    return `<div class="column-row">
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
    return `<section class="feature feature--wide">
      <div class="feature-head"><h2>白名单</h2>
        <button class="help-dot" type="button" aria-label="白名单说明" title="一份群名单，在「白名单」页面管理。作用范围里选了「白名单的群聊」的功能，只对这份名单里的群生效。">?</button></div>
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
    </section>`;
  }

  function renderGroupSettings() {
    const box = $("groupSettings");
    if (!draft) {
      box.innerHTML = currentWorkspaceId
        ? `<div class="cell-empty">正在读取这个分组的设置…</div>`
        : `<div class="cell-empty">请先在「分组管理」里选择一个分组。</div>`;
      return;
    }
    // 每个功能各自成一个区块
    box.innerHTML = whitelistPicker() + FEATURES.map((feature) => {
      const on = !!draft[feature.key];
      // 消息群提醒、SKU 补全和读表发消息的配置区自带内容
      const extra = feature.extra === "notify" || feature.extra === "sku" ? targetFields(feature.extra, draft)
        : feature.extra === "joinGuide" ? joinGuideFields(draft)
        : feature.extra ? tableSendFields(feature.extra, draft) : "";
      // 功能打开后显示它的配置：作用范围、选用的资产，以及这个功能自己的其他设置
      const body = !on
        ? ""
        : `<div class="feature-body">${feature.scope ? scopeFields(feature) : ""}${feature.assetKey ? assetSelect(feature.assetKey, feature.kind, draft[feature.assetKey]) : ""}${extra}</div>`;
      const chosen = assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind);
      const kindAssets = assets.some((asset) => asset.kind === feature.kind);
      const warning = on && feature.assetKey && !chosen ? (kindAssets ? "请选择资产" : `请先添加${KIND[feature.kind].label}`) : "";
      // 消息群提醒和 SKU 补全：功能打开时读取发提醒的机器人所在的群；选了群就读取群成员
      if ((feature.extra === "notify" || feature.extra === "sku") && on) {
        const target = TARGET[feature.extra];
        if (draft[target.asset]) {
          loadFeishuGroups(draft[target.asset]);
          if (draft[target.chat]) loadFeishuMembers(draft[target.asset], draft[target.chat]);
        }
      }
      return `<section class="feature">${toggleHtml(feature.key, feature.title, feature.desc, on, warning)}${body}</section>`;
    }).join("") + `
      <section class="feature feature--wide">
        <div class="feature-head"><h2>快捷输入</h2>
          <button class="help-dot" type="button" aria-label="快捷输入说明" title="客服常用的一句话，可以带最多五张图片。这里的快捷输入对这个分组里的所有账号生效；账号也可以有自己的快捷输入。">?</button>
          <button class="btn btn-sm" type="button" id="manageQuickInputs">${icon("edit")}管理</button></div>
        <p class="feature-desc">这个分组里的所有账号共用这些快捷输入，共 <span id="quickInputCount">${quickInputCount}</span> 条。账号自己单独的快捷输入在「企微账号」页面里设置。</p>
      </section>`;
  }

  const markDirty = () => { $("settingsSaved").textContent = "有未保存的更改"; };

  async function loadWorkspaceSettings(workspaceId) {
    if (!workspaceId) { draft = null; currentWorkspaceId = null; renderGroupSettings(); return; }
    // 同时读取这个分组的设置、所有白名单和资产；白名单读取失败时仍然显示设置
    const [settings, lists] = await Promise.all([
      api(`/api/workspaces/${workspaceId}/settings`),
      api("/api/whitelists").then((data) => data.items, () => whitelistOptions),
    ]);
    if (currentWorkspaceId !== workspaceId) return;
    whitelistOptions = lists;
    draft = settings;
    renderGroupSettings();
    $("settingsSaved").textContent = "";
    refreshQuickInputCount();
  }

  $("groupSettings").addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-toggle]");
    if (toggle) { draft[toggle.dataset.toggle] = !draft[toggle.dataset.toggle]; renderGroupSettings(); markDirty(); return; }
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
    // 三处选用哪张飞书表。表地址由后端在保存设置时按选中的表填回
    for (const [attribute, key] of [["data-sku-table-id", "skuTableId"], ["data-table-send-free-table-id", "tableSendFreeTableId"], ["data-table-send-service-table-id", "tableSendServiceTableId"]]) {
      if (event.target.hasAttribute(attribute)) { draft[key] = Number(event.target.value); markDirty(); return; }
    }
    // 读表发消息：读写表的机器人、发送账号
    for (const [attribute, key] of [["data-table-send-free-bot", "tableSendFreeBot"], ["data-table-send-service-bot", "tableSendServiceBot"]]) {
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
    const missing = FEATURES.filter((feature) => draft[feature.key] && feature.assetKey
      && !assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind));
    if (missing.length) {
      toast(`「${missing.map((feature) => feature.title).join("」「")}」还没有选择资产`);
      renderGroupSettings();
      return;
    }
    // SKU 补全要写入求购表：需要读写表的机器人、选中的飞书表和模型
    if (draft.settingSku) {
      if (!draft.skuTableAsset) { toast("「SKU 补全」需要选择读写求购表使用的机器人"); return; }
      if (!draft.skuTableId) { toast("「SKU 补全」需要选择一张飞书表"); return; }
      if (!draft.skuModel.trim()) { toast("「SKU 补全」需要填写使用的模型"); return; }
      if (draft.skuNotifyChat && !draft.skuNotifyAsset) { toast("「SKU 补全」选择了通知群，还需要选择发提醒的机器人"); return; }
    }
    // 进群指引：打开后要有欢迎语关键词、进群关键词和两张图片
    if (draft.settingJoinGuide) {
      if (!(draft.joinGuideWelcomeKeyword || "").trim()) { toast("「进群指引」需要填写欢迎语关键词"); return; }
      if (!(draft.joinGuideKeywords || []).length) { toast("「进群指引」需要填写至少一个进群关键词"); return; }
      if ((draft.joinGuideImages || []).length !== 2) { toast("「进群指引」需要上传两张图片"); return; }
    }
    // 消息群提醒：打开后要选通知群；勾了「@ 固定成员」就要选至少一位成员
    if (draft.settingNotify) {
      if (!draft.notifyChat) { toast("「消息群提醒」需要选择通知群"); return; }
      if (draft.notifyAtMembers && !(draft.notifyMembers || []).length) { toast("「消息群提醒」勾选了「@ 固定成员」，需要选择至少一位成员"); return; }
    }
    // 读表发消息：需要选中的飞书表和读写表的机器人
    for (const [enabled, tableKey, botKey, label] of [
      ["settingTableSendFree", "tableSendFreeTableId", "tableSendFreeBot", "自由市场读表发消息"],
      ["settingTableSendService", "tableSendServiceTableId", "tableSendServiceBot", "客服读表发消息"],
    ]) {
      if (!draft[enabled]) continue;
      if (!draft[tableKey]) { toast(`「${label}」需要选择一张飞书表`); return; }
      if (!draft[botKey]) { toast(`「${label}」需要选择读写表使用的机器人`); return; }
    }
    // 各功能的作用范围：开启的功能至少选一项；用到「白名单的群聊」时必须选用一份白名单
    const emptyScope = FEATURES.find((feature) => feature.scope && draft[feature.key] && !draft[feature.scope].length);
    if (emptyScope) { toast(`「${emptyScope.title}」需要选择至少一项作用范围`); return; }
    const needsWhitelist = FEATURES.find((feature) => feature.scope && draft[feature.key] && draft[feature.scope].includes("whitelistGroups"));
    if (needsWhitelist && !draft.whitelistId) { toast(`「${needsWhitelist.title}」选择了「白名单的群聊」，需要先为这个分组选择一份白名单`); return; }
    run(async () => {
      draft = await api(`/api/workspaces/${currentWorkspaceId}/settings`, { method: "PUT", body: JSON.stringify({ settings: draft }) });
      renderGroupSettings();
      $("settingsSaved").textContent = "已保存";
    }, "设置已保存");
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
    draft = item.settings;
    // 模板里引用的资产可能已经被删除，载入时把找不到的清空
    for (const feature of FEATURES) {
      if (feature.assetKey && !assets.some((asset) => String(asset.id) === String(draft[feature.assetKey]) && asset.kind === feature.kind)) {
        draft[feature.assetKey] = "";
      }
    }
    // 模板里选用的白名单也一样
    if (draft.whitelistId && !whitelistOptions.some((item) => String(item.id) === String(draft.whitelistId))) draft.whitelistId = 0;
    // 读表发消息引用的机器人可能已经被删除，载入时把找不到的清空
    for (const key of ["tableSendFreeBot", "tableSendServiceBot"]) {
      if (draft[key] && !assets.some((asset) => String(asset.id) === String(draft[key]) && asset.kind === "feishu")) draft[key] = 0;
    }
    // 选用的飞书表可能已经被删除，载入时把找不到的清空
    for (const [tableKey, urlKey] of [["skuTableId", "skuTableUrl"], ["tableSendFreeTableId", "tableSendFreeUrl"], ["tableSendServiceTableId", "tableSendServiceUrl"]]) {
      if (draft[tableKey] && !assets.some((asset) => String(asset.id) === String(draft[tableKey]) && asset.kind === "table")) {
        draft[tableKey] = 0;
        draft[urlKey] = "";
      }
    }
    renderGroupSettings();
    markDirty();
    $("loadTemplateDialog").close();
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
    if (!workspaceId) { draft = null; currentWorkspaceId = null; renderGroupSettings(); return; }
    if (workspaceId !== currentWorkspaceId) {
      currentWorkspaceId = workspaceId;
      draft = null;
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
    // 分组列表有变化时，刷新分组设置页里的账号列表
    if ($("page-group-settings").hidden === false) renderGroupSettings();
  });
  // 进入某个页面时加载它需要的数据
  function loadPage(page, workspaceId) {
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
