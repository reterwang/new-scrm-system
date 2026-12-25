(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  // 图标地址带上打开页面时的时间标记，每次打开都重新获取图标文件，不沿用浏览器缓存
const ICONS_URL = `./icons.svg?v=${Date.now().toString(36)}`;
const icon = (name) => `<svg aria-hidden="true"><use href="${ICONS_URL}#i-${name}"></use></svg>`;
  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);

  // 所有数据来自后端；所有工作台共用一套配置。
  let accounts = [];
  let state = { workspaces: [] };
  let editingId = null;
  let toastTimer;
  let aliasAccountId = null;

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    if (!response.ok) {
      let message = `请求失败（${response.status}）`;
      try { message = (await response.json()).detail || message; } catch {}
      throw new Error(message);
    }
    return response.json();
  }

  const ownerOf = (id) => state.workspaces.find((workspace) => workspace.accountIds.includes(id));
  const findWorkspace = (id) => state.workspaces.find((workspace) => workspace.id === id);
  // 工作台链接用本系统在局域网里的地址，由后端给出。
  // 不用页面当前的地址：从 127.0.0.1 打开管理中台时，复制出来的链接在别的电脑上打不开
  let siteBaseUrl = "";
  const workspaceURL = (slug) => `${siteBaseUrl || ""}/index.html?workspace=${encodeURIComponent(slug)}`;
  const TONES = ["", "avatar--b", "avatar--c", "avatar--d", "avatar--e"];
  const accountName = (account) => account.username || account.corpName || `账号 ${account.id}`;
  const accountMark = (account) => (account.username || "账").slice(0, 1);
  const avatar = (account) => `<span class="avatar avatar--sm ${TONES[account.id % TONES.length]}">${escapeHtml(accountMark(account))}</span>`;
  const loginStatus = (account) => account.loggedIn ? "online" : "offline";
  const statusLabel = (account) => account.loggedIn ? "登录" : "未登录";
  const lastMessageLabel = (account) => account.lastMessageReceivedAt
    ? new Date(account.lastMessageReceivedAt * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false,
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
    : "尚未收到消息";
  const badge = (account) => `<span class="badge ${loginStatus(account) === "online" ? "badge--on" : "badge--off"}" title="最近收到消息：${escapeHtml(lastMessageLabel(account))}">${statusLabel(account)}</span>`;

  function toast(message) {
    $("toast").textContent = message;
    $("toast").classList.add("is-visible");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => $("toast").classList.remove("is-visible"), 2000);
  }

  async function loadAll() {
    const [workspaces, accountsData] = await Promise.all([api("/api/workspaces"), api("/api/accounts")]);
    state.workspaces = workspaces.items;
    accounts = accountsData.items;
    // 设置页需要分组列表来选择要编辑的分组
    window.__workspaces = state.workspaces;
    window.__accounts = accounts;
    renderAll();
    document.dispatchEvent(new CustomEvent("workspaces:loaded"));
  }

  const pages = { workbenches: "分组管理", accounts: "企微账号", assets: "资产", whitelists: "白名单", general: "通用设置", commands: "常用命令" };
  function showPage(page) {
    if (!pages[page]) page = "workbenches";
    document.querySelectorAll(".page-section").forEach((section) => { section.hidden = section.id !== `page-${page}`; });
    document.querySelectorAll(".manager-nav .nav-item").forEach((item) => {
      const active = item.dataset.page === page;
      item.classList.toggle("is-active", active);
      if (active) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current");
    });
    $("pageTitle").textContent = pages[page];
    document.title = `${pages[page]} · 管理中台`;
    if (location.hash !== `#${page}`) location.hash = page;
    document.dispatchEvent(new CustomEvent("page:shown", { detail: { page } }));
  }

  // 打开一个分组的设置页。它不在左侧导航里，进入后仍然高亮“分组管理”
  async function openGroupSettings(groupId) {
    // 页面上的分组列表可能是旧的（例如刚在别处新建了这个分组）：找不到时先刷新列表
    let workspace = findWorkspace(groupId);
    if (!workspace) { await loadAll(); workspace = findWorkspace(groupId); }
    if (!workspace) { toast("这个分组不存在，请刷新页面"); return; }
    document.querySelectorAll(".page-section").forEach((section) => { section.hidden = section.id !== "page-group-settings"; });
    document.querySelectorAll(".manager-nav .nav-item").forEach((item) => {
      const active = item.dataset.page === "workbenches";
      item.classList.toggle("is-active", active);
      if (active) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current");
    });
    $("pageTitle").textContent = `${workspace.name} · 设置`;
    $("groupSettingsTitle").textContent = workspace.name;
    document.title = `${workspace.name} 设置 · 管理中台`;
    document.dispatchEvent(new CustomEvent("page:shown", { detail: { page: "group-settings", workspaceId: groupId } }));
  }

  function renderAll() {
    renderWorkspaces();
    renderAccounts();
    renderQuickCounts();
  }

  function renderWorkspaces() {
    $("workspaceCards").innerHTML = state.workspaces.map((workspace) => {
      const members = accounts.filter((account) => workspace.accountIds.includes(account.id));
      return `<article class="workspace-row">
        <div class="workspace-id">${members[0] ? avatar(members[0]) : ""}<div><strong>${escapeHtml(workspace.name)}</strong><small>${members.length ? `${members.length} 个企微账号` : "尚未分配账号"}</small></div></div>
        <a class="workspace-link" href="${escapeHtml(workspaceURL(workspace.slug))}" target="_blank" rel="noopener" title="打开客服工作台">${icon("link")}<span>${escapeHtml(workspaceURL(workspace.slug))}</span></a>
        <div class="workspace-members">${members.slice(0, 4).map(avatar).join("")}${members.length ? `<small>${members.filter((account) => loginStatus(account) === "online").length} 已登录</small>` : ""}</div>
        <div class="workspace-actions">
          <button class="icon-btn" type="button" data-copy="${escapeHtml(workspace.slug)}" title="复制链接" aria-label="复制${escapeHtml(workspace.name)}链接">${icon("copy")}</button>
          <button class="btn btn-sm" type="button" data-settings-for="${workspace.id}">${icon("sliders")}设置</button>
          <button class="btn btn-sm" type="button" data-manage="${workspace.id}">${icon("users")}管理账号</button>
        </div>
      </article>`;
    }).join("") || `<div class="cell-empty">还没有分组，点击右上角新建。</div>`;
  }

  function renderAccounts() {
    const query = $("accountSearch").value.trim().toLowerCase();
    const matches = accounts.filter((account) => [accountName(account), account.avatarAlias || "", account.nodeIp, String(account.clientId), account.userId, ownerOf(account.id)?.name || "未分配"]
      .join(" ").toLowerCase().includes(query));
    $("accountRows").innerHTML = matches.map((account) => {
      const owner = ownerOf(account.id);
      return `<tr>
        <td><div class="account-cell">${avatar(account)}<div><strong>${escapeHtml(accountName(account))}</strong><small>企微 ID ${escapeHtml(account.userId || "待补全")}</small>${account.avatarAlias ? `<small>头像别名：${escapeHtml(account.avatarAlias)}</small>` : ""}</div></div></td>
        <td><strong style="font-weight:500">${escapeHtml(account.nodeIp)}</strong></td>
        <td><span class="cell-muted">${account.clientId > 0 ? account.clientId : "未绑定"}</span></td>
        <td>${badge(account)}</td>
        <td>${owner ? `<a class="cell-link" href="${escapeHtml(workspaceURL(owner.slug))}" target="_blank" rel="noopener">${escapeHtml(owner.name)}${icon("open")}</a>` : `<span class="badge">未分配</span>`}</td>
        <td><div class="row-actions"><button class="btn btn-sm" type="button" data-quick-inputs="${account.id}" title="这个账号自己的快捷输入">${icon("edit")}快捷输入<span class="btn-count" data-quick-count="${account.id}"></span></button>
          <button class="btn btn-sm" type="button" data-account-alias="${account.id}">别名</button>
          <button class="btn btn-sm" type="button" data-assign-group="${account.id}">${owner ? "调整" : "分配"}</button></div></td>
      </tr>`;
    }).join("") || `<tr><td class="cell-empty" colspan="6">${accounts.length ? "没有匹配的账号" : "还没有账号。把微灵的回调地址指向本系统，收到消息后会自动出现在这里。"}</td></tr>`;
  }

  function openMembership(workspaceId) {
    if (!workspaceId) { showPage("workbenches"); toast("请先新建一个分组，再分配账号"); return; }
    editingId = Number(workspaceId);
    const workspace = findWorkspace(editingId);
    $("membershipTitle").textContent = `管理账号 · ${workspace.name}`;
    $("membershipOptions").innerHTML = accounts.map((account) => {
      const owner = ownerOf(account.id);
      const disabled = owner && owner.id !== workspace.id;
      return `<label class="membership-option ${disabled ? "is-disabled" : ""}" title="${disabled ? `已属于「${escapeHtml(owner.name)}」` : ""}">
        <input type="checkbox" name="account" value="${account.id}" ${workspace.accountIds.includes(account.id) ? "checked" : ""} ${disabled ? "disabled" : ""}>
        ${avatar(account)}<span class="membership-copy"><strong>${escapeHtml(accountName(account))}</strong><small>${escapeHtml(account.nodeIp)} · Client ${account.clientId > 0 ? account.clientId : "未绑定"}${disabled ? ` · 已属于「${escapeHtml(owner.name)}」` : ""}</small></span>${badge(account)}
      </label>`;
    }).join("") || `<p class="cell-empty">还没有账号</p>`;
    $("membershipDialog").showModal();
  }

  // 把一个账号调整到别的分组。只改这一个账号的归属，不动目标分组里的其他账号
  let assigningAccountId = null;
  function openGroupAssign(accountId) {
    const account = accounts.find((item) => item.id === accountId);
    if (!account) return;
    if (!state.workspaces.length) { toast("还没有分组，请先新建一个分组"); return; }
    assigningAccountId = accountId;
    const owner = ownerOf(accountId);
    $("groupAssignNote").innerHTML = `正在调整：<strong>${escapeHtml(accountName(account))}</strong><small>${escapeHtml(account.nodeIp)} · Client ${account.clientId > 0 ? account.clientId : "未绑定"}</small>`;
    $("groupAssignOptions").innerHTML = state.workspaces.map((workspace) => `
      <label class="membership-option"><input type="radio" name="group" value="${workspace.id}" ${owner && owner.id === workspace.id ? "checked" : ""}>
        <span class="membership-copy"><strong>${escapeHtml(workspace.name)}</strong><small>${workspace.accountIds.length} 个账号</small></span></label>`).join("")
      // 系统允许账号不属于任何分组，所以保留“暂不分组”这个选项
      + `<label class="membership-option"><input type="radio" name="group" value="" ${owner ? "" : "checked"}><span class="membership-copy"><strong>暂不分组</strong></span></label>`;
    $("groupAssignDialog").showModal();
  }

  async function copyLink(slug) {
    const text = workspaceURL(slug);
    try { await navigator.clipboard.writeText(text); toast("链接已复制"); }
    catch { window.prompt("复制工作台链接", text); }
  }

  async function run(task, message) {
    try { await task(); if (message) toast(message); }
    catch (error) { toast(error.message || "操作失败"); }
  }


  function openAccountAlias(accountId) {
    const account = accounts.find((item) => item.id === accountId);
    if (!account) return;
    aliasAccountId = accountId;
    $("accountAliasNote").textContent = accountName(account);
    $("accountAliasInput").value = account.avatarAlias || "";
    $("accountAliasDialog").showModal();
    $("accountAliasInput").focus();
  }

  document.addEventListener("click", (event) => {
    const alias = event.target.closest("[data-account-alias]");
    if (alias) { openAccountAlias(Number(alias.dataset.accountAlias)); return; }
    const nav = event.target.closest("[data-page]");
    if (nav) { showPage(nav.dataset.page); return; }
    const copy = event.target.closest("[data-copy]");
    if (copy) { copyLink(copy.dataset.copy); return; }
    const manage = event.target.closest("[data-manage]");
    if (manage) { openMembership(manage.dataset.manage); return; }
    const assignGroup = event.target.closest("[data-assign-group]");
    if (assignGroup) { openGroupAssign(Number(assignGroup.dataset.assignGroup)); return; }
    const settingsFor = event.target.closest("[data-settings-for]");
    if (settingsFor) {
      run(() => openGroupSettings(Number(settingsFor.dataset.settingsFor)));
      return;
    }
    // 打开某个账号自己的快捷输入。对话框在 settings.js 里，通过页面事件通知它
    const quick = event.target.closest("[data-quick-inputs]");
    if (quick) {
      const account = accounts.find((item) => String(item.id) === quick.dataset.quickInputs);
      document.dispatchEvent(new CustomEvent("quick-inputs:open", {
        detail: { accountId: Number(quick.dataset.quickInputs), accountName: account ? accountName(account) : "账号" },
      }));
    }
  });

  // 账号自己的快捷输入数量，显示在按钮上
  async function renderQuickCounts() {
    const counters = [...document.querySelectorAll("[data-quick-count]")];
    await Promise.all(counters.map(async (counter) => {
      try {
        const data = await api(`/api/accounts/${counter.dataset.quickCount}/quick-inputs/count`);
        counter.textContent = data.count ? String(data.count) : "";
      } catch { counter.textContent = ""; }
    }));
  }
  document.addEventListener("quick-inputs:changed", renderQuickCounts);
  // 每次进入「企微账号」页面时刷新数量：在对话框里增删快捷输入后，回到这里能看到最新的数字
  document.addEventListener("page:shown", (event) => {
    // 进入「企微账号」页面时重新读取一次：登录状态由后台定时检测，列表里显示的要是最新结果
    if (event.detail.page === "accounts") { loadAccounts(); renderQuickCounts(); }
    // 每次进入「常用命令」页面时读取一次：服务端地址或端口变了，命令也跟着变
    if (event.detail.page === "commands") loadCommands();
  });

  // 只重新读取账号列表（分组不变），用于刷新登录状态
  async function loadAccounts() {
    try {
      accounts = (await api("/api/accounts")).items;
      window.__accounts = accounts;
      renderAccounts();
      renderWorkspaces();
    } catch {}
  }
  // 停在「企微账号」或「分组管理」页面时，登录状态每 10 秒刷新一次。页面在后台时不刷新
  setInterval(() => {
    if (document.visibilityState !== "visible") return;
    const current = [...document.querySelectorAll(".page-section")].find((section) => !section.hidden);
    if (current && ["page-accounts", "page-workbenches"].includes(current.id)) loadAccounts();
  }, 10000);

  // 常用命令：从后端读取，命令里带着当前的服务端地址和微灵端口
  let commands = null;
  async function loadCommands() {
    const list = $("commandList");
    try {
      commands = (await api("/api/commands")).items;
    } catch (error) {
      list.innerHTML = `<div class="cell-empty">${escapeHtml(error.message || "无法读取常用命令")}</div>`;
      return;
    }
    list.innerHTML = commands.map((item, index) => `
      <section class="feature">
        <div class="feature-head"><h2>${escapeHtml(item.title)}</h2>
          <button class="btn btn-sm" type="button" data-copy-command="${index}">${icon("copy")}${escapeHtml(item.copyLabel || "复制命令")}</button></div>
        <p class="feature-desc">${escapeHtml(item.description)}</p>
        <div class="feature-body"><code class="command-block" data-command-text="${index}">${escapeHtml(item.command)}</code>
          ${item.note ? `<p class="field-hint">${escapeHtml(item.note)}</p>` : ""}</div>
      </section>`).join("") || `<div class="cell-empty">暂无常用命令</div>`;
  }

  // 复制一条常用命令
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy-command]");
    if (!button || !commands) return;
    const item = commands[Number(button.dataset.copyCommand)];
    try { await navigator.clipboard.writeText(item.command); toast(item.toast || "命令已复制，请在运行微灵的电脑上以管理员身份运行"); }
    catch { window.prompt("复制命令", item.command); }
  });

  $("accountSearch").addEventListener("input", renderAccounts);

  const nameInput = $("workspaceNameInput");
  const slugInput = $("workspaceSlugInput");
  $("createWorkspaceButton").addEventListener("click", () => {
    $("workspaceForm").reset();
    slugInput.setCustomValidity("");
    let number = state.workspaces.length + 1;
    while (state.workspaces.some((workspace) => workspace.slug === `workspace-${number}`)) number++;
    slugInput.value = `workspace-${number}`;
    $("workspaceDialog").showModal();
    nameInput.focus();
  });
  $("workspaceForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const name = nameInput.value.trim();
    const slug = slugInput.value.trim().replace(/[^a-zA-Z0-9-]/g, "-");
    if (!name || !slug) return;
    run(async () => {
      try {
        await api("/api/workspaces", { method: "POST", body: JSON.stringify({ name, slug }) });
      } catch (error) {
        if (String(error.message).includes("已被使用")) { slugInput.setCustomValidity("该链接标识已被使用"); slugInput.reportValidity(); return; }
        throw error;
      }
      $("workspaceDialog").close();
      await loadAll();
      toast("工作台已创建");
      openMembership(state.workspaces.at(-1).id);
    });
  });
  $("membershipForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const selected = [...event.currentTarget.querySelectorAll('input[name="account"]:checked:not(:disabled)')].map((input) => Number(input.value));
    run(async () => {
      await api(`/api/workspaces/${editingId}/accounts`, { method: "PUT", body: JSON.stringify({ accountIds: selected }) });
      $("membershipDialog").close();
      await loadAll();
    }, "工作台账号已更新");
  });
  $("groupAssignForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const accountId = assigningAccountId;
    const chosen = event.currentTarget.querySelector("input[name=group]:checked");
    if (!chosen) return;
    const targetId = chosen.value ? Number(chosen.value) : null;
    run(async () => {
      // 保存前重新读取一次分组，用最新的成员列表合并，不覆盖这期间别人的改动
      const latest = (await api("/api/workspaces")).items;
      const owner = latest.find((workspace) => workspace.accountIds.includes(accountId));
      // 选的还是当前分组：什么都没有变化，不写
      if ((owner?.id || null) === targetId) { $("groupAssignDialog").close(); return; }
      if (targetId) {
        // 接口写入的是分组的完整成员，所以要把目标分组已有的账号一起传过去
        const target = latest.find((workspace) => workspace.id === targetId);
        const accountIds = [...new Set([...(target?.accountIds || []), accountId])];
        await api(`/api/workspaces/${targetId}/accounts`, { method: "PUT", body: JSON.stringify({ accountIds }) });
      } else if (owner) {
        // 改成不分组：接口没有单独的移出操作，把原分组里其余的账号重新写一遍
        await api(`/api/workspaces/${owner.id}/accounts`, { method: "PUT", body: JSON.stringify({ accountIds: owner.accountIds.filter((id) => id !== accountId) }) });
      }
      $("groupAssignDialog").close();
      await loadAll();
    }, targetId ? "所属分组已调整" : "已设为暂不分组");
  });
  $("accountAliasForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const accountId = aliasAccountId;
    const button = $("saveAccountAlias");
    if (accountId === null || button.disabled) return;
    const alias = $("accountAliasInput").value.trim();
    button.disabled = true;
    try {
      await api(`/api/accounts/${accountId}/avatar-alias`, { method: "PUT", body: JSON.stringify({ alias }) });
      if (aliasAccountId === accountId) $("accountAliasDialog").close();
      await loadAccounts();
      toast(alias ? "头像别名已保存" : "已恢复账号首字头像");
    } catch (error) {
      toast(error.message || "别名保存失败");
    } finally {
      button.disabled = false;
    }
  });
  ["closeAccountAliasDialog", "cancelAccountAlias"].forEach((id) => $(id).addEventListener("click", () => $("accountAliasDialog").close()));
  ["closeGroupAssignDialog", "cancelGroupAssign"].forEach((id) => $(id).addEventListener("click", () => $("groupAssignDialog").close()));
  ["closeWorkspaceDialog", "cancelWorkspace"].forEach((id) => $(id).addEventListener("click", () => $("workspaceDialog").close()));
  ["closeMembershipDialog", "cancelMembership"].forEach((id) => $(id).addEventListener("click", () => $("membershipDialog").close()));
  window.addEventListener("hashchange", () => showPage(location.hash.slice(1)));
  $("backToGroups").addEventListener("click", () => showPage("workbenches"));

  // 服务重启后，页面上运行的脚本可能已经过期。定时检查一次，发现服务重启过就重新加载页面。
  // 有未保存的更改、或者有对话框开着时先不 reload，等这些情况结束后再更新
  function watchServerRestart() {
    const opened = performance.timeOrigin;
    setInterval(async () => {
      if (document.visibilityState !== "visible") return;
      let startedAt;
      try { startedAt = (await api("/health")).startedAt; } catch { return; }
      // 服务是在本页面打开之后才启动的，说明重启过
      if (!(startedAt * 1000 > opened) || document.querySelector("dialog[open]")) return;
      if (document.getElementById("settingsSaved")?.textContent === "有未保存的更改") return;
      location.reload();
    }, 30000);
  }
  watchServerRestart();

  showPage(location.hash.slice(1));
  // 顶栏显示回调地址，方便填进微灵；地址由后端给出，避免误用 127.0.0.1
  api("/api/callback-address")
    .then((data) => { $("callbackAddress").textContent = `微灵回调地址：${data.url}`; })
    .catch(() => {});
  // 局域网地址读到后再显示分组，保证页面上的工作台链接是完整的局域网地址
  api("/api/site-address")
    .then((data) => { siteBaseUrl = data.baseUrl; })
    .catch(() => {})
    .finally(() => run(loadAll));
})();
