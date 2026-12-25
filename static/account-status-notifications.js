// 账号页的全局状态提醒设置，独立于账号表的定时刷新。
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const form = $("accountStatusNotificationsForm");
  if (!form) return;

  const endpoint = "/api/account-status-notifications";
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
  const listNames = { bots: "应用机器人列表", accounts: "账号列表", groups: "通知群列表", members: "群成员列表" };
  const lists = Object.fromEntries(Object.keys(listNames).map((key) => [key, { items: [], state: "idle", error: "", request: 0 }]));
  const copyConfig = (data) => ({
    enabled: data.enabled === true,
    botAssetId: data.botAssetId == null ? null : Number(data.botAssetId),
    chatId: data.chatId || "",
    chatName: data.chatName || "",
    owners: { ...(data.owners || {}) },
  });
  let draft = copyConfig({});
  let started = false;
  let loaded = false;
  let loading = false;
  let saving = false;
  let loadError = "";

  async function api(path, options = {}) {
    let response;
    try {
      response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
    } catch {
      throw new Error("无法连接服务，请检查网络后重试");
    }
    if (!response.ok) {
      let message = `服务请求失败（${response.status}），请稍后重试`;
      try {
        const data = await response.json();
        if (typeof data.detail === "string") message = data.detail;
      } catch {}
      throw new Error(message);
    }
    return response.json();
  }

  function notice(text, tone = "") {
    $("accountStatusSaveNote").textContent = text;
    $("accountStatusSaveNote").dataset.tone = tone;
  }

  function markDirty() {
    notice("有未保存的修改，点击保存后生效。");
  }

  const option = (value, label) => `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`;
  function fillSelect(select, items, value, emptyLabel, idKey, fallbackLabel) {
    const selected = value == null ? "" : String(value);
    select.innerHTML = option("", emptyLabel)
      + items.map((item) => option(item[idKey], item.name || item[idKey])).join("")
      + (selected && !items.some((item) => String(item[idKey]) === selected) ? option(selected, fallbackLabel) : "");
    select.value = selected;
  }

  function render() {
    const locked = !loaded || loading || saving;
    const toggle = $("accountStatusEnabled");
    toggle.classList.toggle("is-on", draft.enabled);
    toggle.setAttribute("aria-checked", String(draft.enabled));
    toggle.disabled = locked;
    $("accountStatusEnabledLabel").textContent = draft.enabled ? "已启用" : "未启用";

    const botSelect = $("accountStatusBot");
    fillSelect(botSelect, lists.bots.items, draft.botAssetId, "请选择应用机器人", "id", `已选机器人（资产 ${draft.botAssetId}）`);
    botSelect.disabled = locked;
    $("accountStatusBotHint").textContent = lists.bots.state === "loading" ? "正在加载应用机器人…"
      : lists.bots.state === "ready" && !lists.bots.items.length ? "暂无应用机器人，请先在「资产」中添加，再重新加载列表。"
      : "从「资产」中选择用于发送提醒的应用机器人。";

    const groupSelect = $("accountStatusChat");
    fillSelect(groupSelect, lists.groups.items, draft.chatId, "请选择通知群", "chatId", draft.chatName || `已选群（${draft.chatId}）`);
    groupSelect.disabled = locked || !draft.botAssetId;
    $("accountStatusChatHint").textContent = !draft.botAssetId ? "先选择机器人，再选择所有账号共用的通知群。"
      : lists.groups.state === "loading" ? "正在加载通知群，原选择会保留…"
      : lists.groups.state === "ready" && !lists.groups.items.length ? "机器人暂无可选群，请先将机器人加入通知群，再重新加载列表。"
      : "所有账号的状态提醒都发到这个群；更换机器人或群会清空下方的 @ 成员。";

    $("accountStatusMembersHint").textContent = !draft.chatId ? "先选择通知群，再为各账号选择要 @ 的群成员。"
      : lists.members.state === "loading" ? "正在加载群成员，已选成员会保留…"
      : "每个账号可单独选择一位群成员；选择「不@人」仍会发送群提醒。";

    // 账号列表暂时不可用时，仍展示原配置中的账号及其已选成员。
    const rows = [...lists.accounts.items];
    if (lists.accounts.state !== "ready") {
      const known = new Set(rows.map((account) => String(account.id)));
      for (const id of Object.keys(draft.owners)) {
        if (!known.has(id)) rows.push({ id, username: `账号 ${id}（已保存配置）` });
      }
    }
    $("accountStatusOwnerRows").innerHTML = rows.map((account) => {
      const name = account.username || account.corpName || `账号 ${account.id}`;
      return `<tr><td><strong>${escapeHtml(name)}</strong><small>${escapeHtml(account.corpName ? `${account.corpName} · ` : "")}账号 ID ${escapeHtml(account.id)}</small></td>
        <td><select class="input" data-status-owner="${escapeHtml(account.id)}" aria-label="${escapeHtml(name)}状态变化时要 @ 的成员"></select></td></tr>`;
    }).join("") || `<tr><td colspan="2" class="cell-empty">${lists.accounts.state === "loading" ? "正在加载账号…" : lists.accounts.state === "error" ? "账号列表暂时无法读取，请重新加载。" : "暂无企微账号。"}</td></tr>`;
    for (const select of form.querySelectorAll("[data-status-owner]")) {
      const openId = draft.owners[select.dataset.statusOwner] || "";
      fillSelect(select, lists.members.items, openId, "不@人", "openId", `已选成员（${openId}）`);
      select.disabled = locked || !draft.chatId;
    }

    const errors = [];
    if (loadError) errors.push(`状态提醒设置读取失败：${loadError}。为避免覆盖原配置，请重新读取后再编辑。`);
    for (const [key, list] of Object.entries(lists)) {
      if (list.state === "error") errors.push(`${listNames[key]}加载失败：${list.error}。已保留当前选择，可重新加载列表。`);
    }
    $("accountStatusErrors").innerHTML = errors.map((message) => `<li>${escapeHtml(message)}</li>`).join("");
    $("accountStatusErrors").hidden = !errors.length;
    $("accountStatusSave").disabled = locked;
    $("accountStatusSave").textContent = saving ? "正在保存…" : "保存";
    $("accountStatusReload").textContent = loaded ? "重新加载列表" : "重新读取设置";
    $("accountStatusReload").disabled = loading || saving || Object.values(lists).some((list) => list.state === "loading");
    form.setAttribute("aria-busy", String(loading || saving));
  }

  function resetList(key) {
    const list = lists[key];
    // 递增序号使旧机器人、旧群的异步结果失效，包括 A → B → A 的情况。
    list.request += 1;
    list.items = [];
    list.state = "idle";
    list.error = "";
  }

  async function loadList(key, path) {
    const list = lists[key];
    const request = ++list.request;
    list.state = "loading";
    list.error = "";
    render();
    try {
      const data = await api(path);
      if (request !== list.request) return;
      list.items = key === "bots" ? data.items.filter((asset) => asset.kind === "feishu") : data.items;
      list.state = "ready";
      if (key === "groups") {
        const chosen = list.items.find((group) => group.chatId === draft.chatId);
        if (chosen) draft.chatName = chosen.name;
      }
    } catch (error) {
      if (request !== list.request) return;
      list.state = "error";
      list.error = error.message || "请稍后重试";
    } finally {
      if (request === list.request) render();
    }
  }

  function loadGroups() {
    if (draft.botAssetId) loadList("groups", `/api/assets/${draft.botAssetId}/feishu/groups`);
  }

  function loadMembers() {
    if (draft.botAssetId && draft.chatId) loadList("members", `/api/assets/${draft.botAssetId}/feishu/members?chatId=${encodeURIComponent(draft.chatId)}`);
  }

  async function loadConfig() {
    if (loading) return;
    loading = true;
    loadError = "";
    notice("正在读取状态提醒设置…");
    render();
    try {
      draft = copyConfig(await api(endpoint));
      loaded = true;
      notice("");
      loadGroups();
      loadMembers();
    } catch (error) {
      loadError = error.message || "请稍后重试";
      notice("");
    } finally {
      loading = false;
      render();
    }
  }

  function loadOnce() {
    if (started || $("page-accounts").hidden) return;
    started = true;
    loadConfig();
    loadList("bots", "/api/assets");
    loadList("accounts", "/api/accounts");
  }

  $("accountStatusEnabled").addEventListener("click", () => {
    draft.enabled = !draft.enabled;
    markDirty();
    render();
  });

  $("accountStatusBot").addEventListener("change", (event) => {
    const botId = event.target.value ? Number(event.target.value) : null;
    if (botId === draft.botAssetId) return;
    draft.botAssetId = botId;
    draft.chatId = "";
    draft.chatName = "";
    draft.owners = {};
    resetList("groups");
    resetList("members");
    markDirty();
    render();
    loadGroups();
  });

  $("accountStatusChat").addEventListener("change", (event) => {
    const chatId = event.target.value;
    if (chatId === draft.chatId) return;
    draft.chatId = chatId;
    draft.chatName = lists.groups.items.find((group) => group.chatId === chatId)?.name || "";
    draft.owners = {};
    resetList("members");
    markDirty();
    render();
    loadMembers();
  });

  form.addEventListener("change", (event) => {
    const select = event.target.closest("[data-status-owner]");
    if (!select) return;
    if (select.value) draft.owners[select.dataset.statusOwner] = select.value;
    else delete draft.owners[select.dataset.statusOwner];
    markDirty();
  });

  $("accountStatusReload").addEventListener("click", () => {
    // 手动重试只更新列表，不重新读取已加载的配置，以保留未保存的编辑。
    if (!loaded) loadConfig();
    else { loadGroups(); loadMembers(); }
    loadList("bots", "/api/assets");
    loadList("accounts", "/api/accounts");
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!loaded || loading || saving) return;
    if (draft.enabled && !draft.botAssetId) {
      notice("请先选择用于发送提醒的应用机器人。", "error");
      $("accountStatusBot").focus();
      return;
    }
    if (draft.enabled && !draft.chatId) {
      notice("请先选择所有账号共用的通知群。", "error");
      $("accountStatusChat").focus();
      return;
    }
    saving = true;
    notice("");
    render();
    try {
      const saved = copyConfig(await api(endpoint, { method: "PUT", body: JSON.stringify(copyConfig(draft)) }));
      const botChanged = saved.botAssetId !== draft.botAssetId;
      const chatChanged = saved.chatId !== draft.chatId;
      draft = saved;
      if (botChanged) resetList("groups");
      if (botChanged || chatChanged) resetList("members");
      if (botChanged) loadGroups();
      if (botChanged || chatChanged) loadMembers();
      notice("已保存。保存后仅提醒后续的状态变化。", "success");
    } catch (error) {
      notice(`保存失败：${error.message || "请稍后重试"}。当前编辑已保留。`, "error");
    } finally {
      saving = false;
      render();
    }
  });

  document.addEventListener("page:shown", (event) => {
    if (event.detail?.page === "accounts") loadOnce();
  });
  document.addEventListener("workspaces:loaded", loadOnce);
  render();
  loadOnce();
})();
