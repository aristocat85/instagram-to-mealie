"""Self-contained HTML5 dashboard renderer for the Web UI."""

from __future__ import annotations

_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Instagram to Mealie — Dashboard</title>
  <style>
    :root {
      --bg: #f5f7fb;
      --surface: #ffffff;
      --surface-alt: #f0f3f9;
      --border: #dde3ee;
      --text: #182030;
      --muted: #5a667d;
      --accent: #2563eb;
      --accent-hover: #1d4ed8;
      --accent-soft: rgba(37, 99, 235, 0.12);
      --danger: #dc2626;
      --danger-hover: #b91c1c;
      --danger-soft: rgba(220, 38, 38, 0.12);
      --warn: #d97706;
      --warn-soft: rgba(217, 119, 6, 0.14);
      --ok: #16a34a;
      --ok-soft: rgba(22, 163, 74, 0.14);
      --info: #0284c7;
      --info-soft: rgba(2, 132, 199, 0.14);
      --neutral: #64748b;
      --neutral-soft: rgba(100, 116, 139, 0.14);
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.08), 0 1px 2px rgba(15, 23, 42, 0.04);
      --radius: 10px;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0f1420;
        --surface: #171e2e;
        --surface-alt: #1e273b;
        --border: #2b364f;
        --text: #e6ecf7;
        --muted: #9aa7c0;
        --accent: #60a5fa;
        --accent-hover: #3b82f6;
        --accent-soft: rgba(96, 165, 250, 0.16);
        --danger: #f87171;
        --danger-hover: #ef4444;
        --danger-soft: rgba(248, 113, 113, 0.16);
        --warn: #fbbf24;
        --warn-soft: rgba(251, 191, 36, 0.16);
        --ok: #4ade80;
        --ok-soft: rgba(74, 222, 128, 0.16);
        --info: #38bdf8;
        --info-soft: rgba(56, 189, 248, 0.16);
        --neutral: #94a3b8;
        --neutral-soft: rgba(148, 163, 184, 0.16);
        --shadow: 0 2px 6px rgba(0, 0, 0, 0.35);
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    .container {
      max-width: 1380px;
      margin: 0 auto;
      padding: 20px 16px 40px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
    }
    .title-group {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    h1 {
      margin: 0;
      font-size: 1.4rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .version-badge {
      font-family: var(--mono);
      font-size: 0.78rem;
      padding: 3px 8px;
      border-radius: 999px;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .header-actions {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .toggle-label {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.88rem;
      color: var(--muted);
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 6px 10px;
      border-radius: 8px;
      cursor: pointer;
      user-select: none;
    }
    button, select, input[type="search"] {
      font: inherit;
      color: inherit;
    }
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 7px 13px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--surface);
      cursor: pointer;
      font-size: 0.88rem;
      font-weight: 600;
      transition: background 0.15s, border-color 0.15s, opacity 0.15s;
    }
    .btn:hover:not(:disabled) {
      background: var(--surface-alt);
    }
    .btn:disabled {
      opacity: 0.48;
      cursor: not-allowed;
    }
    .btn-primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }
    .btn-primary:hover:not(:disabled) {
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }
    .btn-danger {
      background: var(--danger);
      border-color: var(--danger);
      color: #ffffff;
    }
    .btn-danger:hover:not(:disabled) {
      background: var(--danger-hover);
      border-color: var(--danger-hover);
    }
    .btn-sm {
      padding: 4px 9px;
      font-size: 0.8rem;
      border-radius: 6px;
    }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
      gap: 10px;
      margin-bottom: 16px;
    }
    .kpi-card {
      text-align: left;
      padding: 12px 14px;
      border-radius: var(--radius);
      border: 1px solid var(--border);
      background: var(--surface);
      box-shadow: var(--shadow);
      cursor: pointer;
      transition: border-color 0.15s, transform 0.1s;
    }
    .kpi-card:hover {
      border-color: var(--accent);
      transform: translateY(-1px);
    }
    .kpi-card.active {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px var(--accent-soft);
    }
    .kpi-label {
      font-size: 0.74rem;
      font-weight: 700;
      letter-spacing: 0.03em;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .kpi-value {
      font-size: 1.55rem;
      font-weight: 700;
      line-height: 1.1;
    }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 12px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      margin-bottom: 14px;
    }
    .filter-group, .bulk-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .control {
      padding: 7px 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg);
      font-size: 0.88rem;
    }
    .search-input {
      min-width: 240px;
      flex: 1 1 240px;
    }
    .banner {
      display: none;
      padding: 10px 14px;
      border-radius: 8px;
      margin-bottom: 14px;
      font-size: 0.9rem;
      font-weight: 500;
      border: 1px solid transparent;
    }
    .banner.visible { display: block; }
    .banner.ok {
      background: var(--ok-soft);
      border-color: var(--ok);
      color: var(--text);
    }
    .banner.error {
      background: var(--danger-soft);
      border-color: var(--danger);
      color: var(--text);
    }
    .table-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      overflow: hidden;
    }
    .table-meta {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      font-size: 0.84rem;
      color: var(--muted);
    }
    .table-wrap {
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.88rem;
    }
    th, td {
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }
    th {
      background: var(--surface-alt);
      font-size: 0.78rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--muted);
      white-space: nowrap;
    }
    th.sortable {
      cursor: pointer;
      user-select: none;
    }
    th.sortable:hover {
      color: var(--text);
    }
    tbody tr:hover {
      background: var(--surface-alt);
    }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.74rem;
      font-weight: 700;
      white-space: nowrap;
    }
    .badge-PENDING { background: var(--info-soft); color: var(--info); }
    .badge-PROCESSING { background: var(--accent-soft); color: var(--accent); }
    .badge-PROCESSED { background: var(--ok-soft); color: var(--ok); }
    .badge-SKIPPED_NO_RECIPE { background: var(--neutral-soft); color: var(--neutral); }
    .badge-FAILED { background: var(--warn-soft); color: var(--warn); }
    .badge-FAILED_PERMANENT { background: var(--danger-soft); color: var(--danger); }
    .mono {
      font-family: var(--mono);
      font-size: 0.8rem;
    }
    .muted {
      color: var(--muted);
      font-size: 0.8rem;
    }
    .caption-preview {
      max-width: 340px;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      word-break: break-word;
    }
    .error-preview {
      margin-top: 4px;
      max-width: 340px;
      font-size: 0.78rem;
      color: var(--danger);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .links-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 4px;
      font-size: 0.8rem;
    }
    a {
      color: var(--accent);
      text-decoration: none;
    }
    a:hover {
      text-decoration: underline;
    }
    .actions-cell {
      white-space: nowrap;
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }
    .empty-state {
      padding: 36px 16px;
      text-align: center;
      color: var(--muted);
    }
    dialog {
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      color: var(--text);
      max-width: 720px;
      width: calc(100% - 24px);
      padding: 0;
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.35);
    }
    dialog::backdrop {
      background: rgba(15, 23, 42, 0.6);
    }
    .modal-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 14px 18px;
      border-bottom: 1px solid var(--border);
    }
    .modal-head h2 {
      margin: 0;
      font-size: 1.05rem;
    }
    .modal-body {
      padding: 16px 18px;
      max-height: 70vh;
      overflow-y: auto;
    }
    .detail-block {
      margin-bottom: 14px;
    }
    .detail-label {
      font-size: 0.76rem;
      font-weight: 700;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .detail-pre {
      margin: 0;
      padding: 10px 12px;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      white-space: pre-wrap;
      word-break: break-word;
      font-family: inherit;
      font-size: 0.88rem;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>Instagram to Mealie</h1>
        <span id="version-badge" class="version-badge">v--</span>
      </div>
      <div class="header-actions">
        <label class="toggle-label">
          <input id="auto-refresh-toggle" type="checkbox" checked>
          Auto-refresh (15s)
        </label>
        <button id="refresh-btn" class="btn" type="button">Refresh</button>
      </div>
    </header>

    <section id="kpi-grid" class="kpi-grid" aria-label="Status summary"></section>

    <div id="status-banner" class="banner" role="status" aria-live="polite"></div>

    <section class="toolbar" aria-label="Filters and actions">
      <div class="filter-group">
        <input id="search-input" class="control search-input" type="search"
               placeholder="Search media ID, shortcode, author, caption, slug, error...">
        <select id="status-filter" class="control" aria-label="Filter by status">
          <option value="">All statuses</option>
          <option value="PENDING">PENDING</option>
          <option value="PROCESSING">PROCESSING</option>
          <option value="PROCESSED">PROCESSED</option>
          <option value="SKIPPED_NO_RECIPE">SKIPPED_NO_RECIPE</option>
          <option value="FAILED">FAILED</option>
          <option value="FAILED_PERMANENT">FAILED_PERMANENT</option>
        </select>
        <select id="sort-by" class="control" aria-label="Sort field">
          <option value="fetched_at">Sort: fetched_at</option>
          <option value="updated_at">Sort: updated_at</option>
          <option value="status">Sort: status</option>
          <option value="author">Sort: author</option>
          <option value="retry_count">Sort: retry_count</option>
        </select>
        <select id="sort-order" class="control" aria-label="Sort order">
          <option value="desc">Order: desc</option>
          <option value="asc">Order: asc</option>
        </select>
      </div>
      <div class="bulk-group">
        <button id="reset-selected-btn" class="btn btn-primary" type="button" disabled>
          Reset Selected (0)
        </button>
        <button id="reset-failed-perm-btn" class="btn btn-danger" type="button">
          Reset All FAILED_PERMANENT
        </button>
      </div>
    </section>

    <section class="table-card" aria-label="Posts table">
      <div class="table-meta">
        <span id="table-summary">Loading posts...</span>
        <span id="last-updated"></span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th><input id="select-all" type="checkbox" aria-label="Select all visible posts"></th>
              <th class="sortable" data-sort="status">Status</th>
              <th class="sortable" data-sort="author">Author / Post</th>
              <th>Caption / Details</th>
              <th>Mealie</th>
              <th class="sortable" data-sort="retry_count">Retries</th>
              <th class="sortable" data-sort="fetched_at">Fetched</th>
              <th class="sortable" data-sort="updated_at">Updated</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="posts-tbody"></tbody>
        </table>
      </div>
    </section>
  </div>

  <dialog id="detail-dialog">
    <div class="modal-head">
      <h2 id="modal-title">Post Details</h2>
      <button id="modal-close" class="btn btn-sm" type="button">Close</button>
    </div>
    <div id="modal-body" class="modal-body"></div>
  </dialog>

  <script>
    (function () {
      const STATUSES = [
        "PENDING",
        "PROCESSING",
        "PROCESSED",
        "SKIPPED_NO_RECIPE",
        "FAILED",
        "FAILED_PERMANENT"
      ];

      const state = {
        status: "",
        search: "",
        sortBy: "fetched_at",
        sortOrder: "desc",
        posts: [],
        counts: {},
        total: 0,
        mealieBaseUrl: "",
        selected: new Set(),
        timerId: null
      };

      const el = {
        versionBadge: document.getElementById("version-badge"),
        autoRefresh: document.getElementById("auto-refresh-toggle"),
        refreshBtn: document.getElementById("refresh-btn"),
        kpiGrid: document.getElementById("kpi-grid"),
        banner: document.getElementById("status-banner"),
        searchInput: document.getElementById("search-input"),
        statusFilter: document.getElementById("status-filter"),
        sortBy: document.getElementById("sort-by"),
        sortOrder: document.getElementById("sort-order"),
        resetSelectedBtn: document.getElementById("reset-selected-btn"),
        resetFailedPermBtn: document.getElementById("reset-failed-perm-btn"),
        selectAll: document.getElementById("select-all"),
        tableSummary: document.getElementById("table-summary"),
        lastUpdated: document.getElementById("last-updated"),
        tbody: document.getElementById("posts-tbody"),
        dialog: document.getElementById("detail-dialog"),
        modalTitle: document.getElementById("modal-title"),
        modalBody: document.getElementById("modal-body"),
        modalClose: document.getElementById("modal-close")
      };

      function safeHttpUrl(rawUrl) {
        if (!rawUrl || typeof rawUrl !== "string") return null;
        try {
          const parsed = new URL(rawUrl.trim());
          if (parsed.protocol === "http:" || parsed.protocol === "https:") {
            return parsed.href;
          }
        } catch (_err) {
          return null;
        }
        return null;
      }

      function createEl(tag, options) {
        const node = document.createElement(tag);
        if (!options) return node;
        if (options.className) node.className = options.className;
        if (options.text !== undefined) node.textContent = String(options.text);
        if (options.attrs) {
          for (const [key, val] of Object.entries(options.attrs)) {
            if (val !== undefined && val !== null) node.setAttribute(key, String(val));
          }
        }
        if (options.dataset) {
          for (const [key, val] of Object.entries(options.dataset)) {
            if (val !== undefined && val !== null) node.dataset[key] = String(val);
          }
        }
        if (options.children) {
          for (const child of options.children) {
            if (child) node.appendChild(child);
          }
        }
        return node;
      }

      function createExternalLink(rawUrl, label) {
        const safeHref = safeHttpUrl(rawUrl);
        if (!safeHref) return null;
        const link = document.createElement("a");
        link.href = safeHref;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = label;
        return link;
      }

      function formatTimestamp(iso) {
        if (!iso) return "—";
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return String(iso);
        return d.toLocaleString();
      }

      function showBanner(message, kind) {
        el.banner.textContent = message;
        el.banner.className = "banner visible " + (kind === "error" ? "error" : "ok");
      }

      function hideBanner() {
        el.banner.className = "banner";
        el.banner.textContent = "";
      }

      function updateBulkButtons() {
        const visibleIds = new Set(state.posts.map((p) => p.media_id));
        for (const id of Array.from(state.selected)) {
          if (!visibleIds.has(id)) state.selected.delete(id);
        }
        const count = state.selected.size;
        el.resetSelectedBtn.textContent = "Reset Selected (" + count + ")";
        el.resetSelectedBtn.disabled = count === 0;
        const permCount = state.counts.FAILED_PERMANENT || 0;
        el.resetFailedPermBtn.disabled = permCount === 0;
        el.selectAll.checked = state.posts.length > 0 && count === state.posts.length;
      }

      function renderKpis() {
        const cards = [{ key: "", label: "All Posts", value: state.total }];
        for (const s of STATUSES) {
          cards.push({ key: s, label: s, value: state.counts[s] || 0 });
        }
        const nodes = cards.map((card) => {
          const isActive = state.status === card.key;
          return createEl("button", {
            className: "kpi-card" + (isActive ? " active" : ""),
            attrs: { type: "button" },
            dataset: { status: card.key },
            children: [
              createEl("div", { className: "kpi-label", text: card.label }),
              createEl("div", { className: "kpi-value", text: card.value })
            ]
          });
        });
        el.kpiGrid.replaceChildren(...nodes);
      }

      function buildMealieRecipeUrl(slug) {
        if (!slug || !state.mealieBaseUrl) return null;
        const base = state.mealieBaseUrl.replace(/[/]+$/, "");
        return safeHttpUrl(base + "/g/home/r/" + encodeURIComponent(slug));
      }

      function buildPostRow(post) {
        const checkbox = createEl("input", {
          className: "row-select",
          attrs: { type: "checkbox" },
          dataset: { id: post.media_id }
        });
        checkbox.checked = state.selected.has(post.media_id);

        const statusClass = STATUSES.includes(post.status) ? post.status : "UNKNOWN";
        const statusBadge = createEl("span", {
          className: "badge badge-" + statusClass,
          text: post.status
        });

        const igLink = createExternalLink(post.url, "Instagram");
        const authorChildren = [
          createEl("div", { children: [createEl("strong", { text: "@" + post.author })] }),
          createEl("div", { className: "mono muted", text: post.shortcode })
        ];
        if (igLink) {
          authorChildren.push(createEl("div", { className: "links-row", children: [igLink] }));
        }

        const captionChildren = [
          createEl("div", {
            className: "caption-preview",
            text: post.caption || "(no caption)"
          })
        ];
        if (post.last_error) {
          captionChildren.push(
            createEl("div", {
              className: "error-preview",
              text: post.last_error,
              attrs: { title: post.last_error }
            })
          );
        }

        let mealieContent;
        if (post.mealie_slug) {
          const mealieLink = createExternalLink(
            buildMealieRecipeUrl(post.mealie_slug),
            post.mealie_slug
          );
          mealieContent = mealieLink || createEl("span", {
            className: "mono",
            text: post.mealie_slug
          });
        } else {
          mealieContent = createEl("span", { className: "muted", text: "—" });
        }

        const retryChildren = [createEl("strong", { text: post.retry_count })];
        if (post.next_retry_at) {
          retryChildren.push(
            createEl("div", {
              className: "muted",
              text: "Next: " + formatTimestamp(post.next_retry_at)
            })
          );
        }

        const actions = createEl("div", {
          className: "actions-cell",
          children: [
            createEl("button", {
              className: "btn btn-sm inspect-btn",
              text: "Details",
              attrs: { type: "button" },
              dataset: { id: post.media_id }
            }),
            createEl("button", {
              className: "btn btn-sm btn-primary reset-one-btn",
              text: "Reset",
              attrs: { type: "button" },
              dataset: { id: post.media_id }
            })
          ]
        });

        return createEl("tr", {
          children: [
            createEl("td", { children: [checkbox] }),
            createEl("td", { children: [statusBadge] }),
            createEl("td", { children: authorChildren }),
            createEl("td", { children: captionChildren }),
            createEl("td", { children: [mealieContent] }),
            createEl("td", { children: retryChildren }),
            createEl("td", { className: "muted", text: formatTimestamp(post.fetched_at) }),
            createEl("td", { className: "muted", text: formatTimestamp(post.updated_at) }),
            createEl("td", { children: [actions] })
          ]
        });
      }

      function renderTable() {
        updateBulkButtons();
        el.tableSummary.textContent =
          "Showing " + state.posts.length + " of " + state.total + " post(s)";

        document.querySelectorAll("th.sortable").forEach((th) => {
          const field = th.getAttribute("data-sort");
          const baseLabel = th.textContent.replace(/ [▲▼]$/, "");
          if (field === state.sortBy) {
            th.textContent = baseLabel + (state.sortOrder === "asc" ? " ▲" : " ▼");
          } else {
            th.textContent = baseLabel;
          }
        });

        if (state.posts.length === 0) {
          const emptyRow = createEl("tr", {
            children: [
              createEl("td", {
                className: "empty-state",
                text: "No posts match the current filter.",
                attrs: { colspan: "9" }
              })
            ]
          });
          el.tbody.replaceChildren(emptyRow);
          return;
        }

        el.tbody.replaceChildren(...state.posts.map(buildPostRow));
      }

      async function parseJsonResponse(resp) {
        const text = await resp.text();
        let data = {};
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (_err) {
            if (!resp.ok) {
              throw new Error("Request failed (" + resp.status + ")");
            }
            throw new Error("Invalid JSON response from server");
          }
        }
        if (!resp.ok) {
          throw new Error(data.error || "Request failed (" + resp.status + ")");
        }
        return data;
      }

      async function fetchPosts() {
        const params = new URLSearchParams();
        if (state.status) params.set("status", state.status);
        if (state.search.trim()) params.set("search", state.search.trim());
        params.set("sort_by", state.sortBy);
        params.set("sort_order", state.sortOrder);

        try {
          const resp = await fetch("api/posts?" + params.toString(), { cache: "no-store" });
          const data = await parseJsonResponse(resp);
          state.posts = data.posts || [];
          state.counts = data.counts || {};
          state.total = data.total || 0;
          state.mealieBaseUrl = data.mealie_base_url || "";
          el.versionBadge.textContent = "v" + (data.version || "--");
          el.lastUpdated.textContent = "Updated " + new Date().toLocaleTimeString();
          renderKpis();
          renderTable();
        } catch (err) {
          showBanner(String(err.message || err), "error");
        }
      }

      async function postAction(url, bodyObj) {
        const init = {
          method: "POST",
          headers: { "Content-Type": "application/json" }
        };
        if (bodyObj !== undefined) {
          init.body = JSON.stringify(bodyObj);
        }
        const resp = await fetch(url, init);
        return parseJsonResponse(resp);
      }

      async function resetSingle(mediaId) {
        hideBanner();
        try {
          const res = await postAction("api/posts/" + encodeURIComponent(mediaId) + "/reset");
          showBanner("Reset post " + res.media_id + " back to PENDING.", "ok");
          state.selected.delete(mediaId);
          await fetchPosts();
        } catch (err) {
          showBanner(String(err.message || err), "error");
        }
      }

      async function resetBulk() {
        const ids = Array.from(state.selected);
        if (ids.length === 0) return;
        hideBanner();
        try {
          const res = await postAction("api/posts/reset-bulk", { media_ids: ids });
          showBanner("Reset " + res.reset + " selected post(s) back to PENDING.", "ok");
          state.selected.clear();
          await fetchPosts();
        } catch (err) {
          showBanner(String(err.message || err), "error");
        }
      }

      async function resetFailedPermanent() {
        hideBanner();
        try {
          const res = await postAction("api/posts/reset-failed-permanent");
          showBanner("Reset " + res.reset + " FAILED_PERMANENT post(s) back to PENDING.", "ok");
          await fetchPosts();
        } catch (err) {
          showBanner(String(err.message || err), "error");
        }
      }

      function createDetailBlock(label, contentNode) {
        return createEl("div", {
          className: "detail-block",
          children: [
            createEl("div", { className: "detail-label", text: label }),
            contentNode
          ]
        });
      }

      function openDetails(mediaId) {
        const post = state.posts.find((p) => p.media_id === mediaId);
        if (!post) return;
        el.modalTitle.textContent = "@" + post.author + " (" + post.shortcode + ")";

        const blocks = [
          createDetailBlock(
            "Identifiers",
            createEl("div", {
              className: "mono",
              text: "media_id: " + post.media_id + " | status: " + post.status
            })
          )
        ];

        const links = [
          createExternalLink(post.url, "Open on Instagram"),
          createExternalLink(buildMealieRecipeUrl(post.mealie_slug), "Open in Mealie")
        ].filter(Boolean);
        blocks.push(
          createDetailBlock(
            "Links",
            links.length > 0
              ? createEl("div", { className: "links-row", children: links })
              : createEl("span", { className: "muted", text: "—" })
          )
        );

        blocks.push(
          createDetailBlock(
            "Caption",
            createEl("pre", { className: "detail-pre", text: post.caption || "(no caption)" })
          )
        );

        if (post.last_error) {
          blocks.push(
            createDetailBlock(
              "Last Error",
              createEl("pre", { className: "detail-pre", text: post.last_error })
            )
          );
        }

        el.modalBody.replaceChildren(...blocks);
        if (typeof el.dialog.showModal === "function") {
          if (!el.dialog.open) el.dialog.showModal();
        } else {
          el.dialog.setAttribute("open", "open");
        }
      }

      function syncAutoRefresh() {
        if (state.timerId !== null) {
          clearInterval(state.timerId);
          state.timerId = null;
        }
        if (el.autoRefresh.checked) {
          state.timerId = setInterval(fetchPosts, 15000);
        }
      }

      let searchDebounce = null;
      el.searchInput.addEventListener("input", () => {
        state.search = el.searchInput.value;
        clearTimeout(searchDebounce);
        searchDebounce = setTimeout(fetchPosts, 220);
      });

      el.statusFilter.addEventListener("change", () => {
        state.status = el.statusFilter.value;
        fetchPosts();
      });

      el.sortBy.addEventListener("change", () => {
        state.sortBy = el.sortBy.value;
        fetchPosts();
      });

      el.sortOrder.addEventListener("change", () => {
        state.sortOrder = el.sortOrder.value;
        fetchPosts();
      });

      el.kpiGrid.addEventListener("click", (event) => {
        const card = event.target.closest(".kpi-card");
        if (!card) return;
        const nextStatus = card.getAttribute("data-status") || "";
        state.status = nextStatus;
        el.statusFilter.value = nextStatus;
        fetchPosts();
      });

      document.querySelectorAll("th.sortable").forEach((th) => {
        th.addEventListener("click", () => {
          const field = th.getAttribute("data-sort");
          if (!field) return;
          if (state.sortBy === field) {
            state.sortOrder = state.sortOrder === "asc" ? "desc" : "asc";
          } else {
            state.sortBy = field;
            state.sortOrder = field === "author" || field === "status" ? "asc" : "desc";
          }
          el.sortBy.value = state.sortBy;
          el.sortOrder.value = state.sortOrder;
          fetchPosts();
        });
      });

      el.selectAll.addEventListener("change", () => {
        if (el.selectAll.checked) {
          state.posts.forEach((p) => state.selected.add(p.media_id));
        } else {
          state.selected.clear();
        }
        renderTable();
      });

      el.tbody.addEventListener("change", (event) => {
        const box = event.target.closest(".row-select");
        if (!box) return;
        const id = box.getAttribute("data-id");
        if (!id) return;
        if (box.checked) {
          state.selected.add(id);
        } else {
          state.selected.delete(id);
        }
        updateBulkButtons();
      });

      el.tbody.addEventListener("click", (event) => {
        const resetBtn = event.target.closest(".reset-one-btn");
        if (resetBtn) {
          const id = resetBtn.getAttribute("data-id");
          if (id) resetSingle(id);
          return;
        }
        const inspectBtn = event.target.closest(".inspect-btn");
        if (inspectBtn) {
          const id = inspectBtn.getAttribute("data-id");
          if (id) openDetails(id);
        }
      });

      el.resetSelectedBtn.addEventListener("click", resetBulk);
      el.resetFailedPermBtn.addEventListener("click", resetFailedPermanent);
      el.refreshBtn.addEventListener("click", fetchPosts);
      el.autoRefresh.addEventListener("change", syncAutoRefresh);
      el.modalClose.addEventListener("click", () => {
        if (typeof el.dialog.close === "function") {
          el.dialog.close();
        } else {
          el.dialog.removeAttribute("open");
        }
      });

      syncAutoRefresh();
      fetchPosts();
    })();
  </script>
</body>
</html>
"""


def render_dashboard_html() -> str:
    """Return the self-contained HTML5 Web UI dashboard document."""
    return _DASHBOARD_HTML
