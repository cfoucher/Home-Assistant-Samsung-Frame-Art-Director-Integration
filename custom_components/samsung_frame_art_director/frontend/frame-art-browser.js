class FrameArtBrowser extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._index = null;
    this._error = null;
    this._view = null;        // null | "all" | "fav" | tag name
    this._builder = false;
    this._groups = [{ inc: new Set(), exc: new Set(), fav: false, favExc: false }];
    this._group = 0;
    this._retriedLoad = false;
    this._builderLoaded = false;
    this._lightbox = null;
    this._scroll = { view: 0, builder: 0, light: 0 };
    this._scrollView = null;
    this._visible = 60;
    this._loadedAt = 0;
    this._libraryState = null;
    this._lastLibraryLoad = 0;
    this._applying = false;
    this._applyError = "";
    this._applyOk = "";
    this._rebuilding = false;
    this._pendingRebuild = false;
    this._detached = false;
    this._externalRefreshTimer = null;
    this._status = "";
    this._loading = false;
    this._rotationOverride = null;
    this._lastViewButton = null;
    this._lastRule = null;
    this._lastWrittenRule = null;
  }

  static getStubConfig() {
    return { type: "custom:frame-art-browser" };
  }

  setConfig(config) {
    this._config = {
      index_url: "/api/frameart_media/.browser/index.json",
      tv_entity: "media_player.living_room_frame",
      filter_entity: "text.living_room_frame_slideshow_filter",
      index_service: "shell_command.frameart_index",
      include_entity: "input_text.frame_art_include",
      rule_entity: "input_text.frame_art_rule",
      exclude_entity: "input_text.frame_art_exclude",
      view_button: "input_button.frame_art_view_rotation",
      marker: "current rotation",
      library_entity: "sensor.living_room_frame_art_library",
      title: "Art",
      page_size: 60,
      ...config,
    };
    if (!this._index) this._index = this._readCache();
    this._load();
  }

  set hass(hass) {
    this._hass = hass;
    const value = this._rotation();
    if (this._rotationOverride !== null && value === this._rotationOverride) {
      this._rotationOverride = null;
    }
    const btn = hass.states[this._config.view_button];
    if (btn) {
      if (this._lastViewButton !== null && btn.state !== this._lastViewButton) {
        this._view = this._config.marker;
        this._render();
      }
      this._lastViewButton = btn.state;
    }
    const rule = hass.states[this._config.rule_entity];
    if (rule && rule.state !== this._lastRule) {
      const firstRule = this._lastRule === null;
      this._lastRule = rule.state;
      if (rule.state !== this._lastWrittenRule) {
        this._builderLoaded = false;
        if (!firstRule && !["", "unknown", "unavailable", "none"].includes(rule.state)) {
          this._scheduleExternalRefresh();
        }
        if (this._builder || this._lightbox) {
          this._ensureSelection();
          this._render();
        }
      }
    }
    const library = hass.states[this._config.library_entity];
    if (library) {
      const count = String(library.state);
      if (/^\d+$/.test(count)) {
        if (this._libraryState === null) {
          this._libraryState = count;
        } else if (count !== this._libraryState && !this._loading
                   && Date.now() - this._lastLibraryLoad > 30000) {
          this._lastLibraryLoad = Date.now();
          this._libraryState = count;
          this._load();
        }
      }
    }
    if (!this._index && !this._loading && this._error && !this._retriedLoad) {
      this._retriedLoad = true;
      this._load();
    }
  }

  connectedCallback() {
    this._detached = false;
    if (!this._index && !this._loading) this._load();
    if (!this._visBound) {
      this._visBound = true;
      this._onVisible = () => {
        if (document.visibilityState === "visible"
            && Date.now() - this._loadedAt > 60000 && !this._loading) {
          this._load();
        }
      };
      document.addEventListener("visibilitychange", this._onVisible);
    }
  }

  disconnectedCallback() {
    this._detached = true;
    clearTimeout(this._externalRefreshTimer);
    if (this._visBound && this._onVisible) {
      document.removeEventListener("visibilitychange", this._onVisible);
      this._visBound = false;
    }
  }

  _rotation() {
    if (this._rotationOverride !== null) return this._rotationOverride;
    const state = this._hass && this._hass.states[this._config.filter_entity];
    return state ? state.state || "" : "";
  }

  _flasher(message, ms = 2500) {
    this._status = message;
    this._render();
    clearTimeout(this._statusTimer);
    this._statusTimer = setTimeout(() => { this._status = ""; this._render(); }, ms);
  }

  _cur() {
    if (!this._groups.length) {
      this._groups = [{ inc: new Set(), exc: new Set(), fav: false, favExc: false }];
      this._group = 0;
    }
    if (this._group >= this._groups.length) this._group = this._groups.length - 1;
    return this._groups[this._group];
  }

  _timeout(ms, message) {
    return new Promise((resolve, reject) => {
      setTimeout(() => reject(new Error(message || "timeout")), ms);
    });
  }

  _fetchWithTimeout(url, options, ms) {
    const signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout
      ? AbortSignal.timeout(ms)
      : undefined;
    if (signal) return fetch(url, { ...options, signal });
    return Promise.race([fetch(url, options), this._timeout(ms, "fetch timeout")]);
  }

  _cacheKey() {
    return `frameart.index.v1:${this._config.index_url}`;
  }

  _readCache() {
    try {
      const raw = localStorage.getItem(this._cacheKey());
      if (!raw) return null;
      const data = JSON.parse(raw);
      return data && Array.isArray(data.items) && data.items.length ? data : null;
    } catch (err) {
      return null;
    }
  }

  _writeCache(data) {
    try {
      localStorage.setItem(this._cacheKey(), JSON.stringify(data));
    } catch (err) {
      /* storage full or disabled */
    }
  }

  async _fetchIndex() {
    let data = null;
    let error = "";

    if (this._hass && this._hass.callApi) {
      try {
        data = await Promise.race([
          this._hass.callApi("GET", "frameart_browser/index"),
          this._timeout(15000, "callApi timeout"),
        ]);
      } catch (err) {
        error = String(err);
      }
    }

    if (!data) {
      try {
        const raw = localStorage.getItem("hassTokens");
        const token = raw ? JSON.parse(raw).access_token : null;
        if (token) {
          const res = await this._fetchWithTimeout("/api/frameart_browser/index", {
            headers: { Authorization: `Bearer ${token}` },
            cache: "no-store",
          }, 20000);
          if (res.ok) {
            data = await res.json();
          } else {
            error = error || `authorised index ${res.status}`;
          }
        }
      } catch (err) {
        error = error || String(err);
      }
    }

    if (!data) {
      const signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout
        ? AbortSignal.timeout(20000)
        : undefined;
      const res = await fetch(`${this._config.index_url}?t=${Date.now()}`, { cache: "no-store", signal });
      if (!res.ok) throw new Error(error ? `${error}; public index ${res.status}` : `public index ${res.status}`);
      data = await res.json();
    }
    if (!data || !Array.isArray(data.items)) {
      throw new Error("index payload has no items");
    }
    return data;
  }

  async _load() {
    this._loading = true;
    this._error = null;
    this._render();
    try {
      const data = await this._fetchIndex();
      this._index = data;
      this._writeCache(data);
      this._loadedAt = Date.now();
      this._error = null;
    } catch (err) {
      this._error = String(err);
    } finally {
      this._loading = false;
      this._render();
    }
  }

  _scheduleExternalRefresh() {
    clearTimeout(this._externalRefreshTimer);
    this._externalRefreshTimer = setTimeout(() => { this._watchExternalIndex(); }, 4000);
  }

  async _watchExternalIndex() {
    if (this._rebuilding) return;
    this._rebuilding = true;
    try {
      await this._watchIndex(Date.now() + 45000, false);
    } finally {
      this._rebuilding = false;
      if (this._pendingRebuild) {
        this._pendingRebuild = false;
        this._rebuildIndex();
      }
    }
  }

  async _watchIndex(deadline, announce = true) {
    const before = this._index ? this._index.generated : null;
    while (Date.now() < deadline) {
      if (this._detached) return;
      await new Promise((resolve) => setTimeout(resolve, 3000));
      if (this._detached) return;
      try {
        const data = await this._fetchIndex();
        if (!before || data.generated !== before) {
          this._index = data;
          this._writeCache(data);
          this._loadedAt = Date.now();
          this._error = null;
          this._render();
          return;
        }
      } catch (err) {
        /* the build may still be running */
      }
    }
    if (announce) {
      this._status = "The index is still building; reload in a minute";
      this._render();
    }
  }

  async _rebuildIndex() {
    if (this._detached) return;
    if (this._rebuilding) {
      this._pendingRebuild = true;
      return;
    }
    this._rebuilding = true;
    try {
      try {
        if (this._hass) {
          const [domain, service] = this._config.index_service.split(".");
          await this._hass.callService(domain, service, {});
        }
      } catch (err) {
        this._status = `Index rebuild failed: ${err}`;
        this._render();
        return;
      }
      await this._watchIndex(Date.now() + 90000);
    } finally {
      this._rebuilding = false;
      if (this._pendingRebuild) {
        this._pendingRebuild = false;
        this._rebuildIndex();
      }
    }
  }

  _viewItems() {
    if (!this._index || !this._view) return [];
    if (this._view === "all") return this._index.items;
    if (this._view === "fav") return this._index.items.filter((i) => i.fav);
    return this._index.items.filter((i) => i.tags.includes(this._view));
  }

  _viewTitle() {
    if (this._view === "all") return "All art";
    if (this._view === "fav") return "Favorites";
    if (this._view === this._config.marker) return "Current rotation";
    return this._view || "";
  }

  _call(service, data) {
    if (!this._hass) return;
    this._hass.callService("samsung_frame_art_director", service, data, {
      entity_id: this._config.tv_entity,
    });
  }

  _toggleFav(item) {
    this._call("toggle_favorite", { content_id: item.id });
    item.fav = !item.fav;
    this._status = item.fav ? "Added to favorites" : "Removed from favorites";
    this._render();
    clearTimeout(this._statusTimer);
    this._statusTimer = setTimeout(() => { this._status = ""; this._render(); }, 2500);
  }

  _sendToTv(item) {
    this._call("upload_art", { path: item.id });
    this._status = `Sending ${item.name} to the Frame`;
    this._render();
    clearTimeout(this._statusTimer);
    this._statusTimer = setTimeout(() => { this._status = ""; this._render(); }, 3000);
  }

  _splitGroup(text) {
    const source = this._index
      ? this._index.all_tags || (this._index.tags || []).map((t) => t.tag)
      : [];
    const known = new Set(source.map((t) => String(t).toLowerCase()));
    const pieces = [];
    let op = "+";
    let word = "";
    for (const char of String(text || "")) {
      if (char === "+" || char === "-") {
        if (word.trim()) pieces.push([op, word.trim()]);
        op = char;
        word = "";
      } else {
        word += char;
      }
    }
    if (word.trim()) pieces.push([op, word.trim()]);
    const merged = [];
    let index = 0;
    while (index < pieces.length) {
      let [currentOp, currentText] = pieces[index];
      let cursor = index + 1;
      while (cursor < pieces.length && pieces[cursor][0] === "-") {
        const candidate = `${currentText}-${pieces[cursor][1]}`;
        if (!known.has(candidate.toLowerCase())) break;
        currentText = candidate;
        cursor += 1;
      }
      merged.push([currentOp, currentText]);
      index = cursor;
    }
    return merged;
  }

  _parseRule(value) {
    const groups = [];
    for (const raw of String(value || "").split(",")) {
      const text = raw.trim();
      if (!text) continue;
      const group = { inc: new Set(), exc: new Set(), fav: false, favExc: false };
      for (const [op, term] of this._splitGroup(text)) {
        const name = term.trim().toLowerCase().replace(/\s+/g, " ");
        if (["favorites", "favourites", "favorite", "favourite", "faves"].includes(name)) {
          if (op === "-") group.favExc = true; else group.fav = true;
        } else if (op === "-") {
          group.exc.add(name);
        } else {
          group.inc.add(name);
        }
      }
      groups.push(group);
    }
    return groups;
  }

  _ensureSelection() {
    if (this._builderLoaded) return;
    let value = "";
    if (this._hass) {
      const rule = this._hass.states[this._config.rule_entity];
      if (rule) value = rule.state || "";
      if (!value) {
        const inc = this._hass.states[this._config.include_entity];
        const exc = this._hass.states[this._config.exclude_entity];
        const incList = inc && inc.state ? inc.state.split(",").map((t) => t.trim()).filter(Boolean) : [];
        const excList = exc && exc.state ? exc.state.split(",").map((t) => t.trim()).filter(Boolean) : [];
        if (incList.length || excList.length) {
          value = incList.join("+") + excList.map((t) => `-${t}`).join("");
        }
      }
    }
    const parsed = this._parseRule(value);
    this._groups = parsed.length
      ? parsed
      : [{ inc: new Set(), exc: new Set(), fav: false, favExc: false }];
    if (this._group >= this._groups.length) this._group = 0;
    this._builderLoaded = true;
  }

  _openBuilder() {
    this._applyOk = "";
    this._applyError = "";
    this._ensureSelection();
    this._builder = true;
    this._render();
  }

  _groupText(group) {
    const parts = [...group.inc];
    if (group.fav) parts.push("favorites");
    let text = parts.join("+");
    text += [...group.exc].map((t) => `-${t}`).join("");
    if (group.favExc) text += "-favorites";
    return text;
  }

  _ruleText() {
    const parts = this._groups.map((g) => this._groupText(g)).filter(Boolean);
    return parts.length ? parts.join(", ") : "none yet";
  }

  _groupMatches(group, tags, fav) {
    if (group.fav && !fav) return false;
    if (group.favExc && fav) return false;
    for (const tag of group.inc) if (!tags.includes(tag)) return false;
    for (const tag of group.exc) if (tags.includes(tag)) return false;
    return true;
  }

  _previewCount() {
    if (!this._index) return 0;
    const groups = this._groups.filter((group) => group.inc.size || group.fav);
    if (!groups.length) return 0;
    return this._index.items.filter((item) => {
      const tags = item.tags.map((t) => t.toLowerCase());
      return groups.some((group) => this._groupMatches(group, tags, !!item.fav));
    }).length;
  }

  _groupLabel(group, index) {
    const inc = [...group.inc];
    const first = inc.length ? inc[0] : group.fav ? "favorites" : "empty";
    const extra = (inc.length > 1 ? inc.length - 1 : 0)
      + group.exc.size
      + (group.fav && inc.length ? 1 : 0)
      + (group.favExc ? 1 : 0);
    return `${index + 1} ${first}${extra ? `+${extra}` : ""}`;
  }

  _ruleLine() {
    const count = this._previewCount();
    const tail = count === 0
      ? `<span class="warn">no matches</span>`
      : `<span class="c">${count} photos</span>`;
    return `<div class="ruleline"><span class="rl-label">Current Rotation Tags:</span> <b>${this._esc(this._ruleText())}</b>${tail}</div>`;
  }

  _applyMarkerLocally() {
    if (!this._index) return;
    const marker = this._config.marker.toLowerCase();
    const groups = this._groups.filter((group) => group.inc.size || group.fav);
    if (!groups.length) return;
    let count = 0;
    for (const item of this._index.items) {
      const base = item.tags.filter((tag) => tag.toLowerCase() !== marker);
      const lower = base.map((tag) => tag.toLowerCase());
      const hit = groups.some((group) => this._groupMatches(group, lower, !!item.fav));
      const has = item.tags.some((tag) => tag.toLowerCase() === marker);
      if (hit) {
        count++;
        if (!has) item.tags.push(marker);
      } else if (has) {
        item.tags = item.tags.filter((tag) => tag.toLowerCase() !== marker);
      }
    }
    const existing = this._index.tags.find((tag) => tag.tag === marker);
    if (count >= 3) {
      if (existing) existing.count = count;
      else this._index.tags.push({ tag: marker, count });
      this._index.tags.sort((a, b) => b.count - a.count || a.tag.localeCompare(b.tag));
    } else if (existing) {
      this._index.tags = this._index.tags.filter((tag) => tag.tag !== marker);
    }
    this._render();
  }

  async _applyBuilder() {
    this._applyError = "";
    this._applyOk = "";
    const bad = this._groups.findIndex((group) => !group.inc.size && !group.fav);
    if (bad !== -1) {
      this._applyError = `Group ${bad + 1} needs at least one + tag or favorites`;
      this._render();
      return;
    }
    const first = this._groups[0];
    const include = [...first.inc].join(",");
    const exclude = [...first.exc].join(",");
    const rule = this._ruleText();
    if (rule.length > 255) {
      this._applyError = "The rule is longer than 255 characters";
      this._render();
      return;
    }
    this._applying = true;
    this._status = "Applying selection…";
    this._render();
    try {
      if (this._hass) {
        const result = await this._hass.callService(
          "frameart_media",
          "apply_selection",
          { rule, include, exclude, tag: this._config.marker },
          {},
          true,
          true
        );
        const response = result && result.response ? result.response : null;
        if (response && response.error) {
          this._applying = false;
          this._applyError = String(response.error);
          this._status = String(response.error);
          this._render();
          clearTimeout(this._statusTimer);
          this._statusTimer = setTimeout(() => { this._status = ""; this._render(); }, 4000);
          return;
        }
        this._lastWrittenRule = rule;
        await this._hass.callService("input_text", "set_value", { value: rule }, { entity_id: this._config.rule_entity });
        await this._hass.callService("input_text", "set_value", { value: include }, { entity_id: this._config.include_entity });
        await this._hass.callService("input_text", "set_value", { value: exclude }, { entity_id: this._config.exclude_entity });
        await this._hass.callService("text", "set_value", { value: this._config.marker }, { entity_id: this._config.filter_entity });
        this._rotationOverride = this._config.marker;
        this._builder = false;
        this._builderLoaded = false;
        const matched = response ? response.matched : null;
        this._applying = false;
        this._applyOk = matched === null ? "Selection applied" : `Applied: ${matched} artworks marked`;
        this._status = this._applyOk;
        if (matched !== null) this._applyMarkerLocally();
        this._render();
        await this._rebuildIndex();
      } else {
        this._applying = false;
        this._applyError = "Not connected to Home Assistant";
        this._render();
      }
    } catch (err) {
      this._applying = false;
      this._status = `Apply failed: ${err}`;
      this._applyError = this._status;
    }
    this._render();
    clearTimeout(this._statusTimer);
    this._statusTimer = setTimeout(() => { this._status = ""; this._render(); }, 4000);
  }

  _tile(item) {
    return `<div class="tile" data-id="${item.id}">
      <img loading="lazy" src="${item.thumb}" alt="${this._esc(item.name)}">
      <button class="ov fav ${item.fav ? "on" : ""}" data-act="fav" data-id="${item.id}"
        title="${item.fav ? "Remove from favorites" : "Add to favorites"}">${item.fav ? "♥" : "♡"}</button>
      <button class="ov tv" data-act="tv" data-id="${item.id}" title="Send to the Frame">▣</button>
    </div>`;
  }

  _grid(items, cap) {
    if (!items.length) return `<div class="muted pad">Nothing here yet.</div>`;
    const shown = cap ? items.slice(0, cap) : items;
    const more = cap && items.length > cap;
    return `
      <div class="grid">${shown.map((i) => this._tile(i)).join("")}</div>
      ${more ? `<button class="more" data-act="more">Show more (${items.length - shown.length} left)</button>` : ""}`;
  }

  _esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  _render() {
    const prevView = this.shadowRoot.querySelector(".panel.viewer .scroll");
    const prevBuilder = this.shadowRoot.querySelector(".bgrid.scroll");
    const prevLight = this.shadowRoot.querySelector(".panel.light");
    if (prevView) this._scroll.view = prevView.scrollTop;
    if (prevBuilder) this._scroll.builder = prevBuilder.scrollTop;
    if (prevLight) this._scroll.light = prevLight.scrollTop;
    if (this._scrollView !== this._view) {
      this._scroll.view = 0;
      this._scrollView = this._view;
    }
    const total = this._index ? this._index.items.length : 0;
    const favCount = this._index ? this._index.items.filter((i) => i.fav).length : 0;
    const allTags = this._index
      ? [...this._index.tags].sort((a, b) => a.tag.localeCompare(b.tag))
      : [];
    const markerTag = allTags.find((t) => t.tag === this._config.marker);
    const tags = allTags.filter((t) => t.tag !== this._config.marker);

    const pills = [
      `<button class="chip ${this._view === "all" ? "active" : ""}" data-act="all">All <span class="c">${total}</span></button>`,
      `<button class="chip ${this._view === "fav" ? "active" : ""}" data-act="favs">Favorites <span class="c">${favCount}</span></button>`,
      markerTag
        ? `<button class="chip marker ${this._view === this._config.marker ? "active" : ""}" data-act="tag" data-tag="${this._esc(this._config.marker)}">Current Rotation <span class="c">${markerTag.count}</span></button>`
        : "",
    ].join("");
    const searchInput = `<input class="search" type="search" placeholder="Filter tags" aria-label="Filter tags">`;
    const tagChips = tags
      .map((t) => `<button class="chip tag ${this._view === t.tag ? "active" : ""}" data-act="tag" data-tag="${this._esc(t.tag)}">${this._esc(t.tag)} <span class="c">${t.count}</span></button>`)
      .join("");

    let panel = "";
    if (this._view) {
      const items = this._viewItems();
      panel = `<div class="overlay${this._lightbox ? " behind" : ""}" data-panel="viewer">
        <div class="panel viewer">
          <div class="panel-head">
            <strong>${this._esc(this._viewTitle())}</strong>
            <span class="muted">${items.length} artworks</span>
            <button class="close" data-act="close-panel" title="Close">✕</button>
          </div>
          <div class="scroll">${this._grid(items, 300)}</div>
        </div>
      </div>`;
    }

    let builder = "";
    if (this._builder) {
      const cur = this._cur();
      const groupChips = this._groups
        .map((g, i) => `<button class="gchip ${i === this._group ? "on" : ""}" data-act="g-select" data-i="${i}">Group ${i + 1}</button>`)
        .join("");
      const rows = tags
        .map((t) => {
          const inc = cur.inc.has(t.tag);
          const exc = cur.exc.has(t.tag);
          return `<div class="brow">
            <button class="b ${inc ? "inc" : ""}" data-act="b-inc" data-tag="${this._esc(t.tag)}" title="Require this tag">+</button>
            <button class="b ${exc ? "exc" : ""}" data-act="b-exc" data-tag="${this._esc(t.tag)}" title="Exclude this tag">−</button>
            <span class="bt">${this._esc(t.tag)}</span>
            <span class="c">${t.count}</span>
          </div>`;
        })
        .join("");
      builder = `<div class="overlay" data-panel="builder">
        <div class="panel builder">
          <div class="panel-head">
            <strong>Build current rotation</strong>
            <button class="close" data-act="close-builder" title="Close">✕</button>
          </div>
          ${this._ruleLine()}
          <div class="groups">
            ${groupChips}
            <button class="gchip add" data-act="g-add" title="Add a group">+ Group</button>
            ${this._groups.length > 1 ? `<button class="gchip del" data-act="g-del" title="Remove this group">× Group ${this._group + 1}</button>` : ""}
          </div>
          <div class="bgrid scroll">
            <div class="brow">
              <button class="b ${cur.fav ? "inc" : ""}" data-act="fav-inc" title="Only favorites in this group">+</button>
              <button class="b ${cur.favExc ? "exc" : ""}" data-act="fav-exc" title="Exclude favorites from this group">−</button>
              <span class="bt">favorites</span>
              <span class="c">${favCount}</span>
            </div>
            ${rows}
          </div>
          ${this._applyError ? `<div class="warn" style="margin:6px 0">${this._esc(this._applyError)}</div>` : ""}
          ${!this._applyError && this._applyOk ? `<div class="ok" style="margin:6px 0">${this._esc(this._applyOk)}</div>` : ""}
          <div class="row">
            <button class="pill" data-act="apply" ${this._applying ? "disabled" : ""}>${this._applying ? "Applying…" : "Apply"}</button>
            <button class="pill" data-act="clear">Clear group</button>
          </div>
          <div class="muted">Groups are joined with OR. Inside a group + requires a tag and − excludes it. Comma separates groups. Apply marks the matches and sets the rotation to Current rotation.</div>
        </div>
      </div>`;
    }

    const lightbox = this._lightboxHtml();

    const ready = !!this._index;
    let body;
    if (this._error) {
      body = `<div class="muted pad">${ready ? "Could not refresh" : "Could not load"} the index: ${this._esc(this._error)}</div>
              <div class="row"><button class="pill" data-act="retry">Retry</button></div>`;
    } else if (!ready) {
      body = `<div class="loading"><span class="spinner"></span>Loading art</div>`;
    } else {
      body = "";
    }

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 12px; }
        .head { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
        .head h3 { margin: 0; font-size: 16px; flex: 1; }
        .head .search { flex: 0 1 260px; min-width: 150px; }
        .muted { color: var(--secondary-text-color); font-size: 12px; }
        .pad { padding: 18px 4px; }
        .loading { display: flex; align-items: center; justify-content: center; gap: 10px;
          padding: 22px 4px; color: var(--secondary-text-color); font-size: 13px; }
        .spinner { width: 20px; height: 20px; border-radius: 50%; display: inline-block;
          border: 2.5px solid var(--divider-color); border-top-color: var(--primary-color);
          animation: fa-spin 0.9s linear infinite; }
        @keyframes fa-spin { to { transform: rotate(360deg); } }
        .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; align-items: center; }
        .chip { border: 1px solid var(--divider-color); background: var(--card-background-color);
          color: var(--primary-text-color); border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
        .chip.active { background: var(--primary-color); color: var(--text-primary-color); border-color: var(--primary-color); }
        .chip.marker.active { background: var(--primary-color); color: var(--text-primary-color); }
        .chip .c { opacity: .65; font-size: 11px; margin-left: 3px; }
        .search { flex: 1 1 140px; min-width: 120px; padding: 5px 10px; border-radius: 999px; font-size: 12px;
          border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); gap: 8px; }
        .tile { position: relative; border-radius: 8px; overflow: hidden; background: var(--secondary-background-color); cursor: zoom-in; }
        .tile img { display: block; width: 100%; aspect-ratio: 1 / 1; object-fit: cover; }
        .ov { position: absolute; bottom: 4px; width: 26px; height: 26px; border-radius: 50%;
          border: 0; background: rgba(0,0,0,.55); color: #fff; font-size: 15px; line-height: 1; cursor: pointer; }
        .ov.fav { left: 4px; }
        .ov.fav.on { color: #ff5a7a; }
        .ov.tv { right: 4px; }
        .more { margin-top: 10px; width: 100%; padding: 8px; border-radius: 8px; cursor: pointer;
          border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
        .overlay { position: fixed; inset: 0; background: rgba(0,0,0,.65); z-index: 9999;
          display: flex; align-items: center; justify-content: center; padding: 16px; }
        .overlay.behind { visibility: hidden; }
        .panel { background: var(--card-background-color); color: var(--primary-text-color);
          border-radius: 12px; padding: 12px; width: min(1100px, 96vw); max-height: 90vh; overflow: auto; }
        .panel-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px;
          padding: 4px 2px 8px; border-bottom: 1px solid var(--divider-color); z-index: 2; }
        .panel-head strong { flex: 1; }
        .close { border: 0; background: transparent; color: var(--primary-text-color); font-size: 18px;
          cursor: pointer; padding: 4px 8px; border-radius: 8px; }
        .close:hover { background: var(--secondary-background-color); }
        .light { width: min(1500px, 97vw); text-align: center; }
        .light-head { position: static; }
        .big { max-width: 100%; max-height: 78vh; border-radius: 8px; cursor: default; object-fit: contain; }
        .row { display: flex; gap: 8px; justify-content: center; margin: 10px 0 6px; }
        .pill { padding: 8px 14px; border-radius: 999px; cursor: pointer; border: 1px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); }
        .pill.small { padding: 5px 10px; font-size: 12px; }
        .pill.on { border-color: var(--primary-color); color: var(--primary-color); }
        .pill[disabled] { opacity: 0.55; cursor: default; }
        .tags { margin-top: 8px; display: flex; flex-wrap: wrap; gap: 6px; justify-content: center; }
        .tchip { display: inline-flex; align-items: center; gap: 2px; border: 1px solid var(--divider-color);
          border-radius: 999px; padding: 2px 4px 2px 10px; font-size: 12px; color: var(--secondary-text-color); }
        .tchip.inc { border-color: var(--primary-color); color: var(--primary-color); }
        .tchip.exc { border-color: #b3261e; color: #e0695f; }
        .tb { width: 20px; height: 20px; border: 0; border-radius: 50%; cursor: pointer;
          background: var(--secondary-background-color); color: var(--primary-text-color); line-height: 1; }
        .status { font-size: 12px; color: var(--primary-color); min-height: 16px; margin-top: 8px; }
        .warn { color: #e0695f; }
        .ok { color: var(--success-color, #43a047); }
        .ruleline { display: flex; flex-wrap: wrap; align-items: center; justify-content: center;
          gap: 6px; font-size: 13px; margin: 10px 0 4px; color: var(--primary-text-color); }
        .ruleline .rl-label { color: var(--secondary-text-color); }
        .ruleline .c { color: var(--secondary-text-color); font-size: 12px; }
        .ruleline .warn { color: #e0695f; font-size: 12px; }
        .groups { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 8px; }
        .light-groups { justify-content: center; margin: 10px 0 6px; }
        .gchip { border: 1px solid var(--divider-color); background: var(--card-background-color);
          color: var(--primary-text-color); border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
        .gchip.on { background: var(--primary-color); color: var(--text-primary-color); border-color: var(--primary-color); }
        .gchip.add { border-style: dashed; }
        .gchip.del { color: #e0695f; border-color: #b3261e; }
        .favtoggle { display: inline-flex; align-items: center; gap: 4px; margin-left: 8px;
          font-size: 12px; color: var(--secondary-text-color); }
        .favtoggle .bt { margin-right: 2px; }
        .bgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 4px 12px; margin-bottom: 10px; }
        .panel.builder { display: flex; flex-direction: column; overflow: hidden; }
        .panel.viewer { display: flex; flex-direction: column; overflow: hidden; }
        .scroll { flex: 1 1 auto; min-height: 0; overflow: auto; }
        .bgrid.scroll { flex: 1 1 auto; min-height: 0; overflow: auto; }
        .brow { display: flex; align-items: center; gap: 6px; font-size: 12px; }
        .brow .bt { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .brow .c { color: var(--secondary-text-color); font-size: 11px; }
        .b { width: 22px; height: 22px; border-radius: 6px; border: 1px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); cursor: pointer; line-height: 1; }
        .b.inc { background: var(--primary-color); color: var(--text-primary-color); border-color: var(--primary-color); }
        .b.exc { background: #b3261e; color: #fff; border-color: #b3261e; }
      </style>
      <ha-card>
        <div class="head">
          <h3>${this._esc(this._config.title)}</h3>
          ${ready ? searchInput : ""}
          ${ready ? `<button class="close" data-act="builder" title="Build rotation">⚙</button>
          <button class="close" data-act="refresh" title="Rebuild index">⟳</button>` : ""}
        </div>
        ${ready ? `<div class="chips">${pills}</div>
        <div class="chips">${tagChips}</div>` : ""}
        ${body}
        ${this._status ? `<div class="status">${this._esc(this._status)}</div>` : ""}
      </ha-card>
      ${panel}
      ${builder}
      ${lightbox}`;

    if (!this._bound) {
      this._bound = true;
      this.shadowRoot.addEventListener("click", (event) => this._onClick(event));
      this.shadowRoot.addEventListener("input", (event) => {
        const field = event.target;
        if (!field || !field.classList || !field.classList.contains("search")) return;
        const query = field.value.trim().toLowerCase();
        this.shadowRoot.querySelectorAll(".chip.tag").forEach((chip) => {
          const tag = (chip.dataset.tag || "").toLowerCase();
          chip.style.display = !query || tag.includes(query) ? "" : "none";
        });
      });
    }
    if (this._view) {
      const el = this.shadowRoot.querySelector(".panel.viewer .scroll");
      if (el) el.scrollTop = this._scroll.view;
    }
    if (this._builder) {
      const el = this.shadowRoot.querySelector(".bgrid.scroll");
      if (el) el.scrollTop = this._scroll.builder;
    }
    if (this._lightbox) {
      const el = this.shadowRoot.querySelector(".panel.light");
      if (el) el.scrollTop = this._scroll.light;
    }
  }

  _lightboxHtml() {
    if (!this._lightbox) return "";
    const item = this._lightbox;
    const cur = this._cur();
    const groupChips = this._groups
      .map((g, i) => `<button class="gchip ${i === this._group ? "on" : ""}" data-act="g-select" data-i="${i}">${this._esc(this._groupLabel(g, i))}</button>`)
      .join("");
    return `<div class="overlay" data-panel="lightbox">
      <div class="panel light">
        <div class="panel-head light-head">
          <strong class="ttl">${this._esc(item.name)}</strong>
          <button class="close round" data-act="close-light" title="Close">✕</button>
        </div>
        <img class="big" src="${item.full || item.thumb}" alt="${this._esc(item.name)}">
        <div class="row">
          <button class="pill" data-act="fav" data-id="${item.id}">${item.fav ? "♥ Unfavorite" : "♡ Favorite"}</button>
          <button class="pill" data-act="tv" data-id="${item.id}">▣ Send to Frame</button>
        </div>
        <div class="groups light-groups">
          ${groupChips}
          <button class="gchip add" data-act="g-add" title="Add a group">+ Group</button>
          ${this._groups.length > 1 ? `<button class="gchip del" data-act="g-del" title="Remove this group">× Group ${this._group + 1}</button>` : ""}
        </div>
        <div class="tags">
          <span class="tchip ${cur.fav ? "inc" : ""} ${cur.favExc ? "exc" : ""}">favorites<button class="tb" data-act="fav-inc" title="Only favorites in this group">+</button><button class="tb" data-act="fav-exc" title="Exclude favorites from this group">−</button></span>
          ${item.tags.filter((t) => t !== this._config.marker).map((t) => {
            const group = this._cur();
            const inc = group.inc.has(t);
            const exc = group.exc.has(t);
            return `<span class="tchip ${inc ? "inc" : ""} ${exc ? "exc" : ""}">${this._esc(t)}<button class="tb" data-act="b-inc" data-tag="${this._esc(t)}" title="Require this tag">+</button><button class="tb" data-act="b-exc" data-tag="${this._esc(t)}" title="Exclude this tag">−</button></span>`;
          }).join("")}
        </div>
        ${this._ruleLine()}
        ${this._applyError ? `<div class="warn" style="margin:6px 0">${this._esc(this._applyError)}</div>` : ""}
        ${!this._applyError && this._applyOk ? `<div class="ok" style="margin:6px 0">${this._esc(this._applyOk)}</div>` : ""}
        <div class="row"><button class="pill" data-act="apply" ${this._applying ? "disabled" : ""}>${this._applying ? "Applying…" : "Apply to rotation"}</button></div>
      </div>
    </div>`;
  }

  _openLightbox(item) {
    this._lightbox = item;
    this._applyOk = "";
    this._applyError = "";
    const viewer = this.shadowRoot.querySelector('[data-panel="viewer"]');
    if (viewer) viewer.style.visibility = "hidden";
    const old = this.shadowRoot.querySelector('[data-panel="lightbox"]');
    if (old) old.remove();
    const tpl = document.createElement("template");
    tpl.innerHTML = this._lightboxHtml();
    const node = tpl.content.firstElementChild;
    if (node) this.shadowRoot.appendChild(node);
  }

  _closeLightbox() {
    this._lightbox = null;
    this._applyOk = "";
    this._applyError = "";
    const node = this.shadowRoot.querySelector('[data-panel="lightbox"]');
    if (node) node.remove();
    const viewer = this.shadowRoot.querySelector('[data-panel="viewer"]');
    if (viewer) {
      viewer.classList.remove("behind");
      viewer.style.visibility = "";
    }
  }

  _onClick(event) {
    const button = event.target.closest("button[data-act]");
    if (button) {
      const act = button.dataset.act;
      if (act.startsWith("b-") || act === "fav-inc" || act === "fav-exc" || act === "clear"
          || act === "g-select" || act === "g-add" || act === "g-del") {
        this._applyError = "";
        this._applyOk = "";
      }
      if (act === "all") { this._view = "all"; this._visible = this._config.page_size; this._render(); return; }
      if (act === "favs") { this._view = "fav"; this._visible = this._config.page_size; this._render(); return; }
      if (act === "tag") { this._view = button.dataset.tag; this._visible = this._config.page_size; this._render(); return; }
      if (act === "close-panel") { this._view = null; this._render(); return; }
      if (act === "close-light") { this._closeLightbox(); return; }
      if (act === "refresh") { this._rebuildIndex(); return; }
      if (act === "retry") { this._load(); return; }
      if (act === "more") { this._visible += this._config.page_size; this._render(); return; }
      if (act === "builder") { this._openBuilder(); return; }
      if (act === "close-builder") {
        this._builder = false;
        this._applyOk = "";
        this._applyError = "";
        this._render();
        return;
      }
      if (act === "b-inc") {
        this._ensureSelection();
        const tag = button.dataset.tag;
        const group = this._cur();
        group.exc.delete(tag);
        if (group.inc.has(tag)) group.inc.delete(tag); else group.inc.add(tag);
        this._render();
        return;
      }
      if (act === "b-exc") {
        this._ensureSelection();
        const tag = button.dataset.tag;
        const group = this._cur();
        group.inc.delete(tag);
        if (group.exc.has(tag)) group.exc.delete(tag); else group.exc.add(tag);
        this._render();
        return;
      }
      if (act === "fav-inc") {
        this._ensureSelection();
        const group = this._cur();
        group.fav = !group.fav;
        if (group.fav) group.favExc = false;
        this._render();
        return;
      }
      if (act === "fav-exc") {
        this._ensureSelection();
        const group = this._cur();
        group.favExc = !group.favExc;
        if (group.favExc) group.fav = false;
        this._render();
        return;
      }
      if (act === "g-select") {
        this._ensureSelection();
        this._group = Number(button.dataset.i) || 0;
        this._render();
        return;
      }
      if (act === "g-add") {
        this._ensureSelection();
        this._groups.push({ inc: new Set(), exc: new Set(), fav: false, favExc: false });
        this._group = this._groups.length - 1;
        this._render();
        return;
      }
      if (act === "g-del") {
        this._ensureSelection();
        if (this._groups.length > 1) {
          this._groups.splice(this._group, 1);
          this._group = Math.max(0, this._group - 1);
        }
        this._render();
        return;
      }
      if (act === "apply") { this._applyBuilder(); return; }
      if (act === "clear") {
        this._ensureSelection();
        const group = this._cur();
        group.inc.clear();
        group.exc.clear();
        group.fav = false;
        group.favExc = false;
        this._render();
        return;
      }
      if (act === "fav" || act === "tv") {
        const item = this._index && this._index.items.find((i) => i.id === button.dataset.id);
        if (!item) return;
        if (act === "fav") this._toggleFav(item); else this._sendToTv(item);
        return;
      }
      return;
    }

    const tile = event.target.closest(".tile");
    if (tile && this._index) {
      const item = this._index.items.find((i) => i.id === tile.dataset.id);
      if (item) {
        this._ensureSelection();
        const tags = item.tags.map((t) => t.toLowerCase());
        const hit = this._groups.findIndex((group) => (group.inc.size || group.fav) && this._groupMatches(group, tags, !!item.fav));
        if (hit !== -1) this._group = hit;
        this._openLightbox(item);
      }
      return;
    }

    if (event.target.classList && event.target.classList.contains("overlay")) {
      if (event.target.dataset.panel === "lightbox") {
        this._closeLightbox();
        return;
      }
      this._view = null;
      this._builder = false;
      this._lightbox = null;
      this._render();
    }
  }

  getCardSize() {
    return 5;
  }
}

customElements.define("frame-art-browser", FrameArtBrowser);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "frame-art-browser",
  name: "Frame Art Browser",
  description: "Browse the Frame art library by tag, favourites, send to TV and a rotation builder.",
  preview: false,
});
