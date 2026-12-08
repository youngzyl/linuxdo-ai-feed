/* linux.do AI feed — frontend v0 (vanilla, no build step)
 *
 * Data: GET /api/state  (see CONTRACT.md §1)
 * API origin: public/runtime-config.js (`apiBase`), a trusted build-time value. Empty
 * means same origin (the backend serves this file itself); the GitHub Pages build injects
 * the deployed API origin. Never read from the query string.
 * Owner writes (queue/vote/refresh) need an owner token, kept in sessionStorage only and
 * sent as `Authorization: Bearer`. Without it the page is read-only: browsing, the drawer
 * and the original links keep working, the write controls are disabled with a reason.
 * Dev switch: ?fixture=1 loads fixtures/state.sample.json (served copy lives in
 * public/fixtures/). Dev-only extras: &phase=next loads the "next" fixture,
 * &health=attention fakes the /health attention chip. Fixture mode never talks to the API.
 */
'use strict';

(function () {
  const CFG = {
    state: '/api/state',
    refresh: '/api/refresh',
    health: '/health',
    queue: '/api/queue',
    feedback: '/api/feedback',
    topic: '/api/topic/',   /* one OP body on demand (CONTRACT.md §1.1) */
    fixtureBase: 'fixtures/state.sample.json',
    fixtureNext: 'fixtures/state.sample.next.json',
    lsQueue: 'linuxdo-ai.queue',
    lsSeen: 'linuxdo-ai.seenPicked',
    lsDensity: 'linuxdo-ai.density',
    lsAllLane: 'linuxdo-ai.all-lane',
    lsDrawerSize: 'linuxdo-ai.drawer-size',
    lsRead: 'linuxdo-ai.read',
    lsTagFilter: 'linuxdo-ai.tag-filter', /* U10: selected linux.do tags (JSON string array) */
    ssOwner: 'linuxdo-ai.ownerToken',
    readCap: 1000,        /* bounded browser-local read set (oldest ids are dropped) */
    bodyCap: 50,          /* bounded in-memory body cache (oldest entry is dropped) */
    readDeadlineMs: 30000,/* one bounded deadline per read, list and body alike. Set from the
                             incident HAR: 275712 captured body bytes over 11.791 s of receive
                             time = 23383 B/s (content-length 2718951), so the compressed list
                             shape of ~347 KB needs ~14.8 s on that connection - the previous 12 s
                             bound aborted a read that was still progressing. Dev/harness can
                             shorten it with ?readtimeout=. */
    hoverMs: 250,
    closeMs: 180,
    animMs: 300,     /* FLIP duration (brief: 280-340ms) */
    staggerMs: 14,   /* per-batch delay: a whole-board FLIP must not start at once */
    maxGroups: 12,   /* ⇒ at most 12 batches, ≤154ms extra, never a JS-driven frame loop */
    fadeMs: 160      /* prefers-reduced-motion: opacity only, no movement */
  };

  /* ---------------------------------------------------------------- api origin */
  /* `apiBase` is trusted build-time configuration (public/runtime-config.js). It is never
     read from the URL, localStorage or the DOM, so a crafted link cannot redirect the page
     or its owner token to another host. Only an absolute https:// base (or a localhost
     http:// base for dev) without query/fragment is accepted; anything else falls back to
     same-origin. */
  function apiBaseFrom(value) {
    const raw = (typeof value === 'string') ? value.trim() : '';
    if (!raw) return '';
    let u;
    try { u = new URL(raw); } catch (err) { return ''; }
    const localDev = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(u.hostname);
    if (u.protocol !== 'https:' && !(u.protocol === 'http:' && localDev)) return '';
    if (u.search || u.hash) return '';
    return raw.replace(/\/+$/, '');
  }
  const RUNTIME = (typeof window !== 'undefined' && window.LINUXDO_AI_RUNTIME) || {};
  const API_BASE = apiBaseFrom(RUNTIME.apiBase);
  /* A trusted build-time storage-key override only. Never use it in api(path). */
  const READ_STATE_NAMESPACE = apiBaseFrom(RUNTIME.readStateNamespace) || API_BASE;
  const api = (path) => API_BASE + path;

  const params = new URLSearchParams(location.search);
  /* dev-only knob for the browser harness: a shorter read deadline. Clamped, never
     read from the DOM/localStorage, and it only shortens the client's own timeout. */
  const READ_DEADLINE = (function () {
    const asked = Number(params.get('readtimeout'));
    if (!Number.isFinite(asked) || asked <= 0) return CFG.readDeadlineMs;
    return Math.min(Math.max(asked, 400), 60000);
  })();

  /* the browser test reads these; no token is ever exposed. The body-cache probes exist for
     the bounded-cache checks (size / keys / put) and carry no user data. */
  window.LINUXDO_AI_DEBUG = {
    apiBase: API_BASE,
    sameOrigin: API_BASE === '',
    readDeadlineMs: READ_DEADLINE,
    bodyCacheSize: function () { return bodyCache.size; },
    bodyCacheIds: function () { return Array.from(bodyCache.keys()); },
    bodyCachePut: function (id, text) { cacheBody(Number(id), String(text)); }
  };

  const DEV = params.get('fixture') === '1';
  const DEV_HEALTH = params.get('health');
  const DEV_SLOW = Number(params.get('slow')) || 0; /* dev: hold the fetch to show skeletons */
  const DEV_FAIL = params.get('fail') === '1';      /* dev: force the /api/state error state */
  const DEV_AUTO = Number(params.get('auto')) || 0; /* dev: auto-press 刷新 N times (animation demo) */
  const OPEN_ID = Number(params.get('open')) || 0;  /* dev: open the preview for this topic id */

  const $ = (sel, root) => (root || document).querySelector(sel);

  const el = {
    board: $('#board'),
    countline: $('#countline'),
    cAll: $('#c-all'),
    cPicked: $('#c-picked'),
    cTotal: $('#c-total'),
    cQueue: $('#c-queue'),
    fetched: $('#fetched'),
    model: $('#model'),
    devbadge: $('#devbadge'),
    warnchip: $('#warnchip'),
    empties: $('#empties'),
    emptyC1: $('#empty-c1'),
    emptyC2: $('#empty-c2'),
    emptyC3: $('#empty-c3'),
    errorstate: $('#errorstate'),
    errordetail: $('#errordetail'),
    errortech: $('#errortech'),
    errorfacts: $('#errorfacts'),
    retry: $('#retry'),
    refresh: $('#refresh'),
    density: $('#density'),
    allLane: $('#all-lane'),
    colhead: document.querySelector('.colhead'),
    tabs: $('#tabs'),
    drawer: $('#drawer'),
    scrim: $('#scrim'),
    dState: $('#d-state'),
    dTitle: $('#d-title'),
    dMeta: $('#d-meta'),
    dFilter: $('#d-filter'),
    dScore: $('#d-score'),
    dCat: $('#d-cat'),
    dReason: $('#d-reason'),
    dSummary: $('#d-summary'),
    dHot: $('#d-hot'),
    dHotlist: $('#d-hotlist'),
    dBody: $('#d-body'),
    dBodyNote: $('#d-bodynote'),
    dQueue: $('#d-queue'),
    dKeep: $('#d-keep'),
    dSkip: $('#d-skip'),
    dRead: $('#d-read'),
    dNote: $('#d-note'),
    dTaste: $('#d-taste'),
    dLink: $('#d-link'),
    dClose: $('#d-close'),
    dSize: $('#d-size'),
    owner: $('#owner'),
    authchip: $('#authchip'),
    opstatus: $('#opstatus'),
    tagfilter: $('#tagfilter'),
    tagpanel: $('#tagpanel'),
    tagsearch: $('#tagsearch'),
    tagstatus: $('#tagstatus'),
    tagclear: $('#tagclear'),
    tagclose: $('#tagclose'),
    tagselected: $('#tagselected'),
    taglist: $('#taglist'),
    tagnone: $('#tagnone')
  };

  const S = {
    data: null,
    topics: new Map(),
    seen: new Set(),
    queue: new Set(),
    votes: new Map(), /* id -> 'keep' | 'skip' */
    read: new Set(),  /* ids read in this browser (localStorage, namespaced by apiBase) */
    density: 'gap',
    allLane: 'show',     /* desktop 全部 lane: 'show' | 'hide'. Not a request destination. */
    drawerSize: 'full',  /* mobile preview sheet: 'full' (reading) | 'peek'. Not a request destination. */
    tab: 'all',
    occupied: new Set(), /* 'row:col' slots filled by the previous render */
    flipLog: [],         /* dev-only: batch summary of each FLIP run */
    openId: null,
    lastOkAt: null,   /* client ISO time of the last successful state read */
    pinned: false,
    first: true,
    lastTrigger: null,
    /* U07 — in-memory only, never persisted and never a request destination */
    anchor: null,        /* {id, col, top}: the reading position to keep across a density toggle */
    browseCol: 1,        /* the last lane the reader genuinely browsed */
    laneGen: 0,          /* bumped on every render: the ordered-lane cache is void */
    laneCache: null,
    laneCacheGen: -1,
    selfScrollY: null,   /* the scrollY our own density compensation produced (never a reader scroll) */
    /* U10 — browser-local list filter by linux.do topic tags (OR). List UX only: never sent
       to the API and never touches scoring/Decision. */
    tagFilter: new Set(),
    tagCounts: new Map(), /* tag -> topics in the loaded state carrying it */
    tagCountsFor: null,   /* the S.data object tagCounts was built from */
    tagQuery: ''
  };

  let hoverTimer = 0;
  let closeTimer = 0;
  let hideTimer = 0;
  let tickTimer = 0;
  /* Layout-generated hover: a density reflow can move a row under a pointer that did not move, and
     the browser reports that as a mouseover. While this guard is up such a hover is ignored; only
     the reader's own movement — pointer coordinates we have not seen before — releases it. An
     explicit activation never consults it. */
  let hoverGuard = false;
  let lastPtrX = -1;
  let lastPtrY = -1;
  let lastInput = null; /* 'mouse' | 'touch' | 'keyboard' — decides whether a focus is a keyboard one */
  /* True only while closeDrawer hands the focus back to the row the preview came from: the
     focus event that fires synchronously there is a restoration, not a fresh keyboard preview. */
  let restoringFocus = false;

  /* One drawer visit = one explicit open. `gen` invalidates completions from an earlier visit
     (a closed drawer, or a switch to another topic), `auto` is a pending automatic mark, and
     `manual` records that the reader used a read control, which cancels that automatic mark. */
  const visit = { gen: 0, auto: false, manual: false };

  const mDesktop = window.matchMedia('(min-width: 900px)');
  const reduced = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const isDesktop = () => mDesktop.matches;

  /* ------------------------------------------------------------------ utils */

  function relTime(iso) {
    const ms = Date.parse(iso);
    if (!ms) return '时间未知';
    const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
    if (s < 60) return '刚刚';
    const m = Math.round(s / 60);
    if (m < 60) return m + ' 分钟前';
    const h = Math.floor(m / 60);
    if (h < 24) return h + ' 小时前';
    const d = Math.floor(h / 24);
    if (d < 30) return d + ' 天前';
    return new Date(ms).toISOString().slice(0, 10);
  }

  function absTime(iso) {
    const ms = Date.parse(iso);
    if (!ms) return '';
    const dt = new Date(ms);
    const p = (n) => String(n).padStart(2, '0');
    return dt.getFullYear() + '-' + p(dt.getMonth() + 1) + '-' + p(dt.getDate()) + ' ' +
      p(dt.getHours()) + ':' + p(dt.getMinutes());
  }

  function shortModel(m) {
    if (!m) return '未知';
    return String(m).split('/').pop();
  }

  function readIds(key, cap) {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return new Set();
      const arr = JSON.parse(raw);
      let nums = (Array.isArray(arr) ? arr : [])
        .map((n) => Number(n))
        .filter((n) => Number.isFinite(n));
      if (cap && nums.length > cap) {
        nums = nums.slice(nums.length - cap);  /* keep the most recent entries */
        writeIds(key, new Set(nums), cap);
      }
      const seen = [];
      nums.forEach((n) => { if (seen.indexOf(n) < 0) seen.push(n); });
      return new Set(seen);
    } catch (err) {
      /* malformed JSON or storage blocked — start from empty, never throw */
      return new Set();
    }
  }

  function writeIds(key, set, cap) {
    try {
      let nums = Array.from(set).map((n) => Number(n)).filter((n) => Number.isFinite(n));
      if (cap && nums.length > cap) nums = nums.slice(nums.length - cap);
      localStorage.setItem(key, JSON.stringify(nums));
    } catch (err) {
      /* storage disabled — in-memory only */
    }
  }

  /* --------------------------------------------------------------- read state */
  /* Read state is browser-local on purpose: it is not owner-authenticated, needs no
     server write, survives a reload, and two deployments must not share a reading
     position - hence the namespace, normally derived from trusted apiBase (or the page
     origin in a same-origin build). A build can keep the prior namespace during an API
     port cutover without copying or merging localStorage. It is the one small-scope choice in
     this contract: another device does not see it. */
  function readKey() {
    return CFG.lsRead + ':' + (READ_STATE_NAMESPACE || location.origin);
  }

  function loadRead() {
    return readIds(readKey(), CFG.readCap);
  }

  function markRead(id, value, manual) {
    const n = Number(id);
    if (!Number.isFinite(n)) return;
    /* the reader's own control wins for this visit: no later automatic mark may undo it */
    if (manual) { visit.manual = true; visit.auto = false; }
    const want = (value === undefined) ? !S.read.has(n) : !!value;
    if (want === S.read.has(n)) { syncReadNodes(n); return; }
    if (want) S.read.add(n);
    else S.read.delete(n);
    writeIds(readKey(), S.read, CFG.readCap);
    syncReadNodes(n);
    /* keep the drawer's icon control in step; this never re-marks the topic */
    if (S.openId !== null && Number(S.openId) === n) syncReadControl(S.topics.get(n));
  }

  /* the icon-only control: pressed state + accessible name only (no visible text) */
  function syncReadControl(t) {
    if (!el.dRead || !t) return;
    const read = S.read.has(t.id);
    el.dRead.setAttribute('aria-pressed', read ? 'true' : 'false');
    el.dRead.setAttribute('aria-label', read ? '标记为未读' : '标记为已读');
    el.dRead.title = read ? '标记为未读' : '标记为已读';
  }

  /* every instance of a topic (a topic can hold a 精选 and a 收藏 slot at once) */
  function syncReadNodes(only) {
    el.board.querySelectorAll('.item').forEach((node) => {
      const id = Number(node.dataset.id);
      if (only !== undefined && only !== null && id !== Number(only)) return;
      const read = S.read.has(id);
      node.classList.toggle('is-read', read);
      node.setAttribute('aria-label', itemLabel(S.topics.get(id), read));
    });
  }

  const sleep = (ms) => new Promise((r) => window.setTimeout(r, ms));

  /* the error panel is filled by showError() next to the read-error helpers */
  function clearError() {
    el.errorstate.hidden = true;
    el.errordetail.textContent = '';
    if (el.errorfacts) el.errorfacts.textContent = '';
    if (el.errortech) {
      el.errortech.hidden = true;
      el.errortech.open = false;
    }
  }

  /* per-column empty explanations; on mobile only the visible list gets one.
     Membership: 1 全部 = every topic that is not 精选, 2 精选 = picked, 3 收藏 = bookmarked. */
  function updateEmpties() {
    const topics = visibleTopics();
    const filtered = tagFilterActive();
    const picked = topics.filter((t) => t.state === 'picked').length;
    const ids = new Set(topics.map((t) => t.id));
    let bookmarked = 0;
    S.queue.forEach((id) => { if (ids.has(id)) bookmarked += 1; });
    const show = { c1: false, c2: false, c3: false };

    if (!S.data || el.board.hidden) {
      el.empties.hidden = true;
      return;
    }
    if (filtered && topics.length === 0 && S.data.topics.length > 0) {
      /* U10: the filter removed every row — one notice, not three copies of it. It goes in
         the first visible column (the desktop 全部 lane can be collapsed). */
      if (allLaneCollapsed()) show.c2 = true;
      else show.c1 = true;
    } else if (isDesktop()) {
      show.c1 = topics.length - picked === 0;
      show.c2 = picked === 0;
      show.c3 = bookmarked === 0;
    } else if (S.tab === 'all') {
      show.c1 = topics.length === 0;
    } else if (S.tab === 'picked') {
      show.c2 = picked === 0;
    } else {
      show.c3 = bookmarked === 0;
    }

    const noMatch = filtered && topics.length === 0 && S.data.topics.length > 0;
    el.emptyC1.textContent = noMatch && show.c1 ? TAG_EMPTY_COPY
      : (topics.length ? '所有帖子都已进入精选。' : '还没有抓到帖子。');
    el.emptyC2.textContent = noMatch && show.c2 ? TAG_EMPTY_COPY : '中栏还没有精选的帖子。';
    el.emptyC3.textContent = noMatch ? TAG_EMPTY_COPY : '右栏还没有收藏的帖子。';
    el.emptyC1.hidden = !show.c1;
    el.emptyC2.hidden = !show.c2;
    el.emptyC3.hidden = !show.c3;
    el.empties.hidden = !(show.c1 || show.c2 || show.c3);
  }

  /* -------------------------------------------------------------- data load */

  /* The reader asks for the body-free list shape (?view=list, CONTRACT.md §1.1) plus the old
     cache buster. The plain read is untouched and still carries body_text, so a tab built
     before that split keeps working against this server. Fixture mode is unchanged. */
  function stateUrl(opts) {
    const bust = (opts && opts.bust === false)
      ? ''
      : String((opts && opts.bust) || 't=' + Date.now()).replace(/^\?/, '');
    if (!DEV) return api(CFG.state) + '?view=list' + (bust ? '&' + bust : '');
    const file = (opts && opts.next) ? CFG.fixtureNext : CFG.fixtureBase;
    return file + '?' + (bust || 't=' + Date.now());
  }

  /* One bounded read per pull: a single deadline (CFG.readDeadlineMs) so a hung connection cannot leave the
     board loading forever, and a classified error so the notice tells the truth about
     what happened (HTTP status vs deadline vs connection) instead of guessing why. */
  async function fetchState(opts) {
    if (DEV_FAIL) throw new Error('dev：?fail=1 模拟 /api/state 失败');
    if (DEV_SLOW) await sleep(DEV_SLOW);
    const controller = (typeof AbortController === 'function') ? new AbortController() : null;
    const timer = window.setTimeout(() => { if (controller) controller.abort(); }, READ_DEADLINE);
    try {
      const res = await fetch(stateUrl(opts), {
        cache: 'no-store',
        signal: controller ? controller.signal : undefined
      });
      if (!res.ok) {
        const err = new Error('HTTP ' + res.status);
        err.kind = 'http';
        err.status = res.status;
        throw err;
      }
      try {
        return await res.json();
      } catch (err) {
        /* The deadline can fire while the body is still arriving (the incident HAR had
           headers in 257 ms and the payload still in flight), and aborting rejects the BODY
           read rather than the fetch. Classify that first, so it is reported as the deadline
           it is instead of as a malformed payload. */
        if (controller && controller.signal.aborted) {
          const t = new Error('timeout');
          t.kind = 'timeout';
          throw t;
        }
        const bad = new Error('payload');
        bad.kind = 'payload';
        throw bad;
      }
    } catch (err) {
      if (err && err.kind) throw err;
      if (controller && controller.signal.aborted) {
        const t = new Error('timeout');
        t.kind = 'timeout';
        throw t;
      }
      const net = new Error((err && err.message) ? err.message : '网络错误');
      net.kind = 'network';
      throw net;
    } finally {
      window.clearTimeout(timer);
    }
  }

  /* the four categories a reader can act on: deadline, server status, connection, payload */
  function readErrorCategory(err) {
    const kind = (err && err.kind) || 'network';
    if (kind === 'timeout') return 'timeout';
    if (kind === 'http') return 'http ' + ((err.status != null) ? err.status : '?');
    if (kind === 'payload') return 'payload';
    return 'network';
  }

  /* the deadline as the reader sees it: seconds, one decimal at most (dev can go sub-second) */
  function deadlineSeconds() {
    return String(Math.round(READ_DEADLINE / 100) / 10);
  }

  function describeReadError(err) {
    const kind = err && err.kind;
    /* the incident HAR answerd the headers in 257 ms and then stalled the body: the honest
       sentence is about finishing the read, not about the server never answering */
    if (kind === 'timeout') return '读取超时（' + deadlineSeconds() + ' 秒内未能读完响应）';
    if (kind === 'http') return '服务器返回 HTTP ' + err.status;
    if (kind === 'payload') return '服务器返回的内容不是 JSON';
    return '连不上服务器（' + ((err && err.message) ? err.message : '网络错误') + '）';
  }

  function nowIso() {
    try {
      return new Date().toISOString();
    } catch (err) {
      return '';
    }
  }

  /* Collapsed technical facts, built only from safe values: the category, the fixed
     trusted endpoint path (CFG.state - never a URL with a query or credentials), the
     client-side failure time and the last successful read time. No headers, no tokens,
     no private bodies, and nothing is sent anywhere (no telemetry endpoint). */
  function renderErrorFacts(err) {
    if (!el.errorfacts || !el.errortech) return;
    el.errorfacts.textContent = [
      '分类 ' + readErrorCategory(err),
      '端点 ' + CFG.state,
      '客户端时间 ' + (nowIso() || '—'),
      '上次成功读取 ' + (S.lastOkAt || '—')
    ].join('\n');
    el.errortech.hidden = false;
    el.errortech.open = false;     /* collapsed: no extra visible clutter */
  }

  function showError(detail, err) {
    el.errordetail.textContent = detail;
    renderErrorFacts(err);
    el.errorstate.hidden = false;
    if (!S.data) { /* nothing rendered yet — the error replaces the board */
      el.board.hidden = true;
      el.board.removeAttribute('aria-busy');
      el.empties.hidden = true;
    }
  }

  function validate(data) {
    if (!data || !Array.isArray(data.topics)) throw new Error('payload 缺少 topics');
    return data;
  }

  /* Column membership (settled contract): a topic's own membership - 1 全部 for anything
     not 精选, 2 精选 for picked - never disappears because it is bookmarked, and 3 收藏
     is independent of the valuable flag (a rejected topic can sit there). One row can
     therefore hold two filled cells for the same topic; that is intended, not a bug.
     The intentional same-slot blank mode (the empty-slot marker) and the compact toggle
     keep their old meaning: a cell is blank only when this list has no item for that row. */
  function cellHas(t, col) {
    if (col === 3) return S.queue.has(t.id);
    if (col === 2) return t.state === 'picked';
    return t.state !== 'picked';
  }

  function pickedIds(data) {
    return data.topics.filter((t) => t.state === 'picked').map((t) => t.id);
  }

  /* ------------------------------------------------ U10 tag filter (list UX) */
  /* Client-side only, built from the tags already present in the loaded /api/state payload
     (no API helper). A topic stays when it carries ANY selected tag (OR); an empty selection
     shows everything. The same filtered row list feeds all three columns, so the row
     alignment between 全部 / 精选 / 收藏 is unchanged. The selection lives in localStorage
     under CFG.lsTagFilter, next to the other UI preferences (density, all-lane, drawer size). */
  const TAG_EMPTY_COPY = '没有带所选标签的帖子。';
  const TAG_FILTER_CAP = 50;   /* defensive bound on the stored selection */

  function topicTags(t) {
    if (!t || !Array.isArray(t.tags)) return [];
    const out = [];
    t.tags.forEach((x) => {
      if (typeof x !== 'string') return;
      const name = x.trim();
      if (name && out.indexOf(name) < 0) out.push(name);
    });
    return out;
  }

  function tagFilterActive() {
    return S.tagFilter.size > 0;
  }

  function topicMatchesTagFilter(t) {
    if (!tagFilterActive()) return true;
    const tags = topicTags(t);
    for (let i = 0; i < tags.length; i++) {
      if (S.tagFilter.has(tags[i])) return true;
    }
    return false;
  }

  function visibleTopics() {
    const topics = S.data && Array.isArray(S.data.topics) ? S.data.topics : [];
    if (!tagFilterActive()) return topics;
    return topics.filter(topicMatchesTagFilter);
  }

  function loadTagFilter() {
    try {
      const raw = localStorage.getItem(CFG.lsTagFilter);
      if (!raw) return new Set();
      const arr = JSON.parse(raw);
      const out = new Set();
      (Array.isArray(arr) ? arr : []).forEach((x) => {
        if (typeof x === 'string' && x.trim() && out.size < TAG_FILTER_CAP) out.add(x.trim());
      });
      return out;
    } catch (err) {
      return new Set();   /* malformed JSON or storage blocked — no filter */
    }
  }

  function saveTagFilter() {
    try {
      if (S.tagFilter.size) localStorage.setItem(CFG.lsTagFilter, JSON.stringify(Array.from(S.tagFilter)));
      else localStorage.removeItem(CFG.lsTagFilter);
    } catch (err) { /* storage disabled — in-memory only */ }
  }

  /* distinct tags in the loaded state with topic counts; recomputed once per snapshot */
  function refreshTagCounts() {
    if (S.tagCountsFor === S.data) return;
    const counts = new Map();
    (S.data && Array.isArray(S.data.topics) ? S.data.topics : []).forEach((t) => {
      topicTags(t).forEach((name) => counts.set(name, (counts.get(name) || 0) + 1));
    });
    S.tagCounts = counts;
    S.tagCountsFor = S.data;
  }

  function selectedTagList() {
    return Array.from(S.tagFilter);
  }

  function syncTagFilterButton() {
    if (!el.tagfilter) return;
    const n = S.tagFilter.size;
    el.tagfilter.textContent = n ? '标签 · ' + n : '标签';
    el.tagfilter.setAttribute('aria-pressed', n ? 'true' : 'false');
    el.tagfilter.title = n
      ? '按标签筛选（任一）：' + selectedTagList().join('、')
      : '按 linux.do 标签筛选';
  }

  function renderTagSelected() {
    if (!el.tagselected) return;
    const sel = selectedTagList();
    el.tagselected.hidden = sel.length === 0;
    const frag = document.createDocumentFragment();
    sel.forEach((name) => {
      const chip = document.createElement('span');
      chip.className = 'tagchip';
      const label = document.createElement('span');
      label.textContent = name;
      chip.appendChild(label);
      const x = document.createElement('button');
      x.type = 'button';
      x.className = 'tagchip__x';
      x.dataset.tag = name;
      x.setAttribute('aria-label', '移除标签 ' + name);
      x.title = '移除标签 ' + name;
      x.textContent = '×';
      chip.appendChild(x);
      frag.appendChild(chip);
    });
    el.tagselected.replaceChildren(frag);
  }

  function renderTagOptions() {
    if (!el.taglist) return;
    refreshTagCounts();
    const q = S.tagQuery.trim().toLowerCase();
    const names = new Set(S.tagCounts.keys());
    S.tagFilter.forEach((name) => names.add(name));   /* a stored tag absent now stays removable */
    const options = Array.from(names)
      .filter((name) => !q || name.toLowerCase().indexOf(q) >= 0)
      .sort((a, b) => {
        const d = (S.tagCounts.get(b) || 0) - (S.tagCounts.get(a) || 0);
        return d || a.localeCompare(b, 'zh-Hans-CN');
      });
    const frag = document.createDocumentFragment();
    options.forEach((name) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'tagopt';
      btn.dataset.tag = name;
      const on = S.tagFilter.has(name);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      const label = document.createElement('span');
      label.className = 'tagopt__name';
      label.textContent = name;
      const count = document.createElement('span');
      count.className = 'tagopt__count';
      count.textContent = String(S.tagCounts.get(name) || 0);
      btn.appendChild(label);
      btn.appendChild(count);
      frag.appendChild(btn);
    });
    el.taglist.replaceChildren(frag);
    if (el.tagnone) {
      el.tagnone.hidden = options.length > 0;
      el.tagnone.textContent = S.data ? '没有匹配的标签。' : '列表还没加载，稍后再试。';
    }
  }

  function syncTagStatus() {
    if (!el.tagstatus) return;
    if (!tagFilterActive()) {
      el.tagstatus.textContent = S.tagCounts.size ? S.tagCounts.size + ' 个标签' : '';
    } else {
      const shown = visibleTopics().length;
      const total = S.data && Array.isArray(S.data.topics) ? S.data.topics.length : 0;
      el.tagstatus.textContent = '已选 ' + S.tagFilter.size + ' 个标签 · 匹配 ' + shown + ' / ' + total + ' 条';
    }
    if (el.tagclear) el.tagclear.disabled = !tagFilterActive();
  }

  function syncTagPanel() {
    syncTagFilterButton();
    if (el.tagpanel && !el.tagpanel.hidden) {
      refreshTagCounts();
      renderTagOptions();
      renderTagSelected();
    }
    syncTagStatus();
  }

  function setTagPanelOpen(open, restoreFocus) {
    if (!el.tagpanel || !el.tagfilter) return;
    el.tagpanel.hidden = !open;
    el.tagfilter.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      refreshTagCounts();
      renderTagOptions();
      renderTagSelected();
      syncTagStatus();
      if (el.tagsearch && isDesktop()) el.tagsearch.focus();
    } else if (restoreFocus) {
      el.tagfilter.focus();
    }
  }

  /* applying a selection re-renders the board only: no fetch, no read mark, no write */
  function applyTagFilterChange() {
    saveTagFilter();
    syncTagFilterButton();
    renderTagSelected();
    if (el.tagpanel && !el.tagpanel.hidden) renderTagOptions();
    syncTagStatus();
    if (S.data) {
      hoverGuard = true;
      window.clearTimeout(hoverTimer);
      window.clearTimeout(closeTimer);
      S.anchor = null;   /* rows changed: a remembered reading anchor may no longer be listed */
      render(null, null);
      updateCounts();
    }
  }

  function toggleTag(name) {
    if (typeof name !== 'string' || !name) return;
    if (S.tagFilter.has(name)) S.tagFilter.delete(name);
    else S.tagFilter.add(name);
    applyTagFilterChange();
  }

  function clearTagFilter() {
    if (!tagFilterActive()) return;
    S.tagFilter.clear();
    applyTagFilterChange();
  }

  /* --------------------------------------------------------------- rendering */

  function metaText(t) {
    const bits = [
      t.author || '匿名',
      relTime(t.created_at),
      '回复 ' + (t.reply_count || 0),
      '浏览 ' + (t.views || 0),
      t.category || '未分类'
    ];
    if (Array.isArray(t.tags) && t.tags.length) bits.push(t.tags.join('/'));
    return bits.join(' · ');
  }

  function itemLabel(t, read) {
    const topic = t || {};
    const score = (topic.filter && typeof topic.filter.score === 'number') ? ('，模型评分 ' + topic.filter.score) : '';
    const base = topic.title
      ? '打开预览：' + topic.title + '。' + metaText(topic) + score
      : '打开预览';
    return base + (read ? '。已读' : '');
  }

  /* tags: at most two rendered, the rest folded into +N with the full list in
     the element's title so the row always stays a single meta line */
  function tagSummary(t) {
    const tags = Array.isArray(t.tags) ? t.tags.filter(Boolean) : [];
    const shown = tags.slice(0, 2).join('/');
    const extra = Math.max(0, tags.length - 2);
    return { all: tags, extra: extra, text: extra > 0 ? shown + ' +' + extra : shown };
  }

  function buildScoreChip(t) {
    const chip = document.createElement('span');
    chip.className = 'chip-score';
    chip.textContent = '评分 ' + t.filter.score;
    chip.title = '模型评分 · ' + (t.filter.category || '未分类');
    return chip;
  }

  function buildLine(cls, text) {
    const p = document.createElement('p');
    p.className = cls;
    p.textContent = text;
    return p;
  }

  /* the OP body only earns a row line when it is short; long bodies stay in the
     drawer so the picked row keeps its scannable hierarchy. The line is built from the
     excerpt only: /api/state no longer carries body_text (CONTRACT.md §1.1), so nothing a
     row renders may depend on it. The title and filter.summary already have their own rows,
     and the body itself is fetched on demand when the drawer opens. */
  const SHORT_EXCERPT_MAX = 140;
  function shortExcerpt(t) {
    const text = String(t.excerpt || '').replace(/\s+/g, ' ').trim();
    if (!text || text.length > SHORT_EXCERPT_MAX) return '';
    return text;
  }

  function buildMeta(t, opts) {
    const meta = document.createElement('p');
    meta.className = 'item__meta';

    const wantsChip = !opts || opts.chip !== false;
    if (wantsChip && t.filter && typeof t.filter.score === 'number') {
      meta.appendChild(buildScoreChip(t));
    }

    const text = document.createElement('span');
    text.className = 'item__meta-text';
    const tg = tagSummary(t);

    const time = document.createElement('span');
    time.className = 'item__time';
    time.textContent = relTime(t.created_at);
    time.title = absTime(t.created_at);

    const bits = [t.author || '匿名', time, '回复 ' + (t.reply_count || 0)];
    /* mobile keeps the meta to one line: views move to the drawer */
    if (isDesktop()) bits.push('浏览 ' + (t.views || 0));
    appendBits(text, bits);
    meta.appendChild(text);

    /* classification group is never truncated — the +N fold stays readable.
       Mobile drops it (and views) so author · time · replies always fit. */
    if (isDesktop()) {
      const tags = document.createElement('span');
      tags.className = 'item__meta-tags';
      const tagBits = [t.category || '未分类'];
      if (tg.text) tagBits.push(tg.text);
      appendBits(tags, tagBits);
      if (tg.extra > 0) tags.title = '标签 · 共 ' + tg.all.length + ' 个：' + tg.all.join('、');
      meta.appendChild(tags);
    }
    return meta;
  }

  function appendBits(host, bits) {
    bits.forEach((bit, i) => {
      if (i) {
        const dot = document.createElement('span');
        dot.className = 'dot';
        dot.textContent = ' · ';
        host.appendChild(dot);
      }
      if (bit === null) return; /* nothing to render (defensive) */
      if (typeof bit === 'string') {
        host.appendChild(document.createTextNode(bit));
        return;
      }
      host.appendChild(bit);
    });
  }

  function buildItem(t) {
    const node = document.createElement('article');
    node.className = 'item item--' + t.state;
    node.dataset.id = String(t.id);
    node.tabIndex = 0;
    node.setAttribute('role', 'button');
    const read = S.read.has(t.id);
    node.setAttribute('aria-label', itemLabel(t, read));
    /* read state is carried by the title weight/colour and a quiet unread dot only -
       never by a per-row 已读 badge */
    if (read) node.classList.add('is-read');

    const title = document.createElement('h3');
    title.className = 'item__title';
    title.textContent = t.title;
    node.appendChild(title);

    /* the picked column leads with what the filter found valuable */
    const picked = t.state === 'picked' && !!t.filter;
    if (picked) {
      const value = document.createElement('p');
      value.className = 'item__value';
      if (typeof t.filter.score === 'number') value.appendChild(buildScoreChip(t));
      if (t.filter.category) {
        const cat = document.createElement('span');
        cat.className = 'item__cat';
        cat.textContent = '判定 · ' + t.filter.category;
        value.appendChild(cat);
      }
      node.appendChild(value);

      if (t.filter.reason) node.appendChild(buildLine('item__reason', t.filter.reason));
      if (t.filter.summary) node.appendChild(buildLine('item__note', t.filter.summary));
      const short = shortExcerpt(t);
      if (short) node.appendChild(buildLine('item__excerpt', short));
    }

    node.appendChild(buildMeta(t, { chip: !picked }));

    if (t.id === S.openId) node.classList.add('is-current');
    return node;
  }

  function wrapItem(t, col) {
    const cell = document.createElement('div');
    cell.className = 'cell' + (col ? ' cell--c' + col : '');
    cell.appendChild(buildItem(t));
    return cell;
  }

  function buildCell(row, col, topic, appearing) {
    const cell = document.createElement('div');
    cell.className = 'cell cell--c' + col;
    /* Auto-placement in a 3-column grid keeps row i aligned; do not set
       inline gridColumn — those leak into the mobile 1-col template as
       implicit extra columns and overflow the viewport. */
    if (topic && cellHas(topic, col)) {
      cell.appendChild(buildItem(topic));
    } else {
      cell.classList.add('cell--empty');
      if (appearing) cell.classList.add('cell--appearing');
      cell.setAttribute('aria-hidden', 'true');
      const mark = document.createElement('span');
      mark.className = 'slot__mark';
      cell.appendChild(mark);
    }
    return cell;
  }

  function captureRects() {
    const map = new Map();
    el.board.querySelectorAll('.item').forEach((node) => {
      const r = node.getBoundingClientRect();
      map.set(Number(node.dataset.id), r);
    });
    return map;
  }

  /* ------------------------------------------- U07: the reading-position anchor
     An ephemeral {id, col, top} triple of PLAIN values — never DOM references, so a bookmark
     redraw or a density re-render cannot detach it — and never persisted: a reload starts a new
     session (no cross-reload resume). It is independent of the read set and of the bookmark or
     density preference, and it never becomes a request destination. */
  const ANCHOR_SAMPLE_MS = 140;   /* trailing debounce of the passive viewport sample */
  const ANCHOR_BAND = 4;          /* how many lane rows the "near the top" probe may inspect */
  const ANCHOR_MIN_VISIBLE = 24;  /* a sliver at the viewport edge is not the article being read */

  function laneOf(node) {
    const cell = node && node.closest ? node.closest('.cell--c1, .cell--c2, .cell--c3') : null;
    if (!cell) return 0;
    const m = /cell--c(\d)/.exec(cell.className || '');
    return m ? Number(m[1]) : 0;
  }

  /* ordered lane nodes, cached per render: a render replaces the DOM, so the cache is void */
  function laneNodes(col) {
    if (!S.laneCache || S.laneCacheGen !== S.laneGen) {
      S.laneCache = new Map();
      S.laneCacheGen = S.laneGen;
    }
    let list = S.laneCache.get(col);
    if (!list) {
      list = [];
      el.board.querySelectorAll('.cell--c' + col + ' > .item').forEach((node) => {
        list.push({ id: Number(node.dataset.id), node: node });
      });
      S.laneCache.set(col, list);
    }
    return list;
  }

  function laneEntry(id, col) {
    const list = laneNodes(col);
    for (let i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  }

  function laneVisible(col) {
    return !(col === 1 && S.allLane === 'hide' && isDesktop());
  }

  /* the masthead is not sticky: while it is on screen the reader is travelling to or from the
     density control, so the sample freezes instead of adopting the article at the page top */
  function mastheadVisible() {
    const r = el.density.getBoundingClientRect();
    return r.bottom > 0 && r.top < window.innerHeight;
  }

  /* the first article of a lane that is really inside the viewport, found by a bounded binary
     search over the lane's ordered nodes — a handful of probes, never a per-frame scan of
     every topic's bounds. Only a truly visible node is returned: a sparse lane can leave the
     whole viewport blank, and then the answer is null, never an off-screen row. */
  function firstVisibleNearTop(col) {
    const list = laneNodes(col);
    if (!list.length) return null;
    let lo = 0;
    let hi = list.length - 1;
    let found = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (list[mid].node.getBoundingClientRect().bottom > 0) { found = mid; hi = mid - 1; }
      else lo = mid + 1;
    }
    if (found < 0) return null;                    /* nothing of this lane reaches the viewport */
    for (let i = found; i < Math.min(list.length, found + ANCHOR_BAND); i++) {
      if (visibleEnough(list[i].node)) return list[i].node;
    }
    return null;                                   /* only a sliver (or a gap): not on screen */
  }

  /* an explicit activation records its originating lane and visible offset BEFORE it opens or
     rebuilds anything; a bookmark action afterwards keeps that origin instead of moving to
     column 3, and closing the preview never erases it */
  function rememberAnchor(node, opts) {
    if (!node || !S.data || !isDesktop() || !document.contains(node)) return;
    const col = laneOf(node);
    if (!col) return;
    S.anchor = { id: Number(node.dataset.id), col: col, top: node.getBoundingClientRect().top };
    if (opts && opts.browse) S.browseCol = col;
  }

  /* "On screen" is ONE rule everywhere: the height of the row's intersection with the viewport,
     which must reach ANCHOR_MIN_VISIBLE px or the row's own height, whichever is smaller (a short
     row counts when it really is fully visible). The old asymmetric test
     (bottom > ANCHOR_MIN_VISIBLE && top < innerHeight - 1) accepted a ~2 px sliver at the edge. */
  function visibleEnough(node) {
    if (!node || !document.contains(node)) return false;
    const r = node.getBoundingClientRect();
    if (r.height <= 0) return false;
    const inter = Math.min(r.bottom, window.innerHeight) - Math.max(r.top, 0);
    return inter >= Math.min(ANCHOR_MIN_VISIBLE, r.height);
  }

  /* Passive browsing: keep the explicit article while it is visible (refreshing its remembered
     offset to where it actually sits now), otherwise take the first article near the viewport top
     of the last genuinely browsed lane. It never marks read, never opens a preview, never fetches
     a body and never writes feedback. */
  function sampleReadingAnchor() {
    if (!S.data || !isDesktop()) return;
    /* The density handler scrolls the document itself to keep the reader's article. That scroll is
       not the reader browsing: this sample ignores it for exactly as long as the position is still
       the one we produced, and re-arms the moment the position differs — anything the reader did,
       however soon after the toggle, is therefore never discarded. */
    const y = Math.round(window.scrollY);
    if (S.selfScrollY !== null) {
      if (y === S.selfScrollY) return;
      S.selfScrollY = null;
    }
    if (mastheadVisible()) return;                  /* at the header: frozen, not overwritten */
    const current = S.anchor ? laneEntry(S.anchor.id, S.anchor.col) : null;
    if (S.anchor && !current) {
      /* The remembered pair is gone (its bookmark was removed, the list changed): the question is
         still about ITS OWN lane. Replace it only with something genuinely visible in that lane;
         otherwise keep the missing pair and adopt nothing. Taking another lane's article here
         would make the following toggle restore a cross-lane article — the same-lane rule in
         densityAnchorPlan would then be too late, because this sample already rewrote the pair. */
      const same = firstVisibleNearTop(S.anchor.col);
      if (same) {
        S.anchor = { id: Number(same.dataset.id), col: laneOf(same) || S.anchor.col,
                     top: same.getBoundingClientRect().top };
      }
      return;
    }
    if (current && visibleEnough(current.node)) {
      S.anchor = { id: S.anchor.id, col: S.anchor.col,
                   top: current.node.getBoundingClientRect().top };
      return;
    }
    const order = [S.browseCol || 1, 1, 2, 3].filter((v, i, arr) => v && arr.indexOf(v) === i && laneVisible(v));
    for (let i = 0; i < order.length; i++) {
      const node = firstVisibleNearTop(order[i]);
      if (node) {
        S.anchor = { id: Number(node.dataset.id), col: laneOf(node) || order[i],
                     top: node.getBoundingClientRect().top };
        return;
      }
    }
  }

  /* What the density toggle must keep: the anchor pair plus the offset to keep it at. */
  function densityAnchorPlan() {
    if (!S.data || !isDesktop()) return null;
    const a = S.anchor;
    if (a) {
      const entry = laneEntry(a.id, a.col);
      if (entry) {
        /* The masthead is on screen, so the reader is at the density control and the sample froze
           while they travelled there: the remembered offset decides — even when that article is
           also still visible after the header navigation, because using its current top there
           would negate the freeze for exactly the near-header articles. Deeper in the list, with
           the masthead off screen, a genuinely visible article uses its current top and a sliver
           or an off-screen one keeps the remembered reading offset. */
        if (mastheadVisible()) return { id: a.id, col: a.col, top: a.top };
        if (visibleEnough(entry.node)) return { id: a.id, col: a.col,
                                                top: entry.node.getBoundingClientRect().top };
        return { id: a.id, col: a.col, top: a.top };
      }
      /* The remembered pair is gone (its bookmark was removed, the list changed). Only a visible
         fallback inside the SAME lane may replace it; if that lane has nothing on screen the
         toggle forces no scroll at all — never a cross-lane jump into another lane's article or
         into the same topic's other copy. A brand-new board (no anchor at all) still gets the
         browsed-lane-first search below. */
      const alt = firstVisibleNearTop(a.col);
      if (alt) return { id: Number(alt.dataset.id), col: laneOf(alt) || a.col,
                        top: alt.getBoundingClientRect().top };
      return null;
    }
    const order = [S.browseCol || 1, 1, 2, 3].filter((v, i, arr) => v && arr.indexOf(v) === i && laneVisible(v));
    for (let i = 0; i < order.length; i++) {
      const node = firstVisibleNearTop(order[i]);
      if (node) {
        return { id: Number(node.dataset.id), col: laneOf(node) || order[i],
                 top: node.getBoundingClientRect().top };
      }
    }
    return null;                                   /* empty board: force no scroll at all */
  }

  /* Synchronous compensation: measure the untransformed layout once, scroll the delta, keep the
     pair. Nothing is queued, so a following toggle or a user scroll cannot be fought. */
  function restoreDensityAnchor(plan) {
    if (!plan) return false;
    const entry = laneEntry(plan.id, plan.col);
    if (!entry) {
      /* the pair is gone (its bookmark was removed, the list changed): fall back inside the SAME
         lane — never a surprise jump to the same topic's copy in another lane */
      const alt = firstVisibleNearTop(plan.col);
      if (alt) {
        S.anchor = { id: Number(alt.dataset.id), col: laneOf(alt) || plan.col,
                     top: Math.max(0, alt.getBoundingClientRect().top) };
      }
      return false;
    }
    const now = entry.node.getBoundingClientRect().top;
    const delta = now - plan.top;
    if (Math.abs(delta) >= 0.5) window.scrollTo(0, Math.max(0, window.scrollY + delta));
    S.anchor = { id: plan.id, col: plan.col, top: plan.top };
    return true;
  }

  /* ------------------------------------------------------------------ the passive hover (F2)
     A density reflow moves rows under a pointer that did not move, and the browser reports that
     as a hover — "the row came to the cursor". Such a hover must not open a preview: it can cover
     the very control the reader is using, and the next click lands on the preview instead. The
     reflow raises hoverGuard; only the reader's own movement (coordinates we have not seen
     before) releases it, and a genuine move that finds the pointer already inside a row schedules
     the usual delayed hover for that row — the mouseover that would have armed it was the
     layout's and was swallowed. `trigger` is recorded so the preview keeps its existing close
     semantics. */
  function schedulePassiveHover(node) {
    if (!node || S.pinned) return;
    window.clearTimeout(closeTimer);
    window.clearTimeout(hoverTimer);
    hoverTimer = window.setTimeout(() => openDrawer(Number(node.dataset.id), { trigger: node }),
                                   CFG.hoverMs);
  }

  /* Real pointer positions only: a keyboard activation's synthetic click reports (0,0), which is
     not where the physical pointer is, and it emits no movement event at all. Hover resumption is a
     MOUSE gesture — a finger crossing a row (or resting on it after the density control was tapped)
     is not the reader hovering, so touch movement may neither release the guard nor arm a preview.
     A mouse is recognised only when the engine types its input (pointerType), on the pointer stream;
     nothing here guesses from timing, event shape or the absence of a capability. */
  function notePointerPosition(ev) {
    if (ev.pointerType !== 'mouse') return;        /* only a mouse, and only when the engine says so */
    const x = ev.clientX;
    const y = ev.clientY;
    if (!x && !y) return;                          /* the (0,0) sentinel of a synthetic event */
    const moved = x !== lastPtrX || y !== lastPtrY;
    lastPtrX = x;
    lastPtrY = y;
    if (!hoverGuard || !moved) return;             /* the layout's hover: coordinates unchanged */
    hoverGuard = false;                            /* the reader moved: hover is theirs again */
    const node = ev.target && ev.target.closest ? ev.target.closest('.item') : null;
    if (node) schedulePassiveHover(node);
  }

  /* FLIP primitive — transform/opacity only, delayed by `delay` ms.
     prefers-reduced-motion: no movement at all, an entering item only fades. */
  function animate(node, dx, dy, fade, delay) {
    const wait = delay || 0;
    if (reduced()) {
      if (!fade) return;
      node.style.transition = 'none';
      node.style.opacity = '0';
      void node.offsetWidth;
      requestAnimationFrame(() => {
        node.style.transition = 'opacity ' + CFG.fadeMs + 'ms linear';
        node.style.opacity = '1';
        const done = () => { node.style.transition = ''; node.style.opacity = ''; };
        node.addEventListener('transitionend', done, { once: true });
        window.setTimeout(done, CFG.fadeMs + 120);
      });
      return;
    }

    node.classList.add('is-flipping');
    node.style.transition = 'none';
    node.style.transform = 'translate(' + dx + 'px,' + dy + 'px)';
    if (fade) node.style.opacity = '0';
    void node.offsetWidth;
    requestAnimationFrame(() => {
      node.style.transition = 'transform ' + CFG.animMs + 'ms cubic-bezier(.2,.7,.2,1) ' + wait + 'ms' +
        (fade ? ', opacity ' + CFG.animMs + 'ms linear ' + wait + 'ms' : '');
      node.style.transform = 'translate(0,0)';
      if (fade) node.style.opacity = '1';
      const done = () => {
        node.style.transition = '';
        node.style.transform = '';
        node.style.opacity = '';
        node.classList.remove('is-flipping');
      };
      node.addEventListener('transitionend', done, { once: true });
      window.setTimeout(done, CFG.animMs + wait + 140);
    });
  }

  /* loading state: skeleton rows in all three columns, sized like real rows so
     the list does not jump when data lands (no spinner) */
  const SKELETON_ROWS = 14;
  function renderSkeleton() {
    el.board.hidden = false;
    el.board.dataset.tab = S.tab;
    el.board.classList.remove('is-compact');
    applyAllLaneClass();
    el.board.setAttribute('aria-busy', 'true');
    el.empties.hidden = true;

    const frag = document.createDocumentFragment();
    for (let row = 1; row <= SKELETON_ROWS; row++) {
      for (let col = 1; col <= 3; col++) {
        const cell = document.createElement('div');
        cell.className = 'cell cell--c' + col;
        const pickedRow = col === 2 && row % 6 === 2; /* ≈ the real picked density */
        if (col === 1 || pickedRow) {
          const sk = document.createElement('div');
          sk.className = 'skeleton' + (col === 2 ? ' skeleton--picked' : '');
          sk.setAttribute('aria-hidden', 'true');
          const bars = col === 2
            ? ['sk--title', 'sk--value', 'sk--reason', 'sk--note', 'sk--meta']
            : ['sk--title', 'sk--meta'];
          bars.forEach((bar, i) => {
            const b = document.createElement('span');
            b.className = 'sk ' + bar + (i === 0 && row % 3 === 0 ? ' sk--title-short' : '');
            sk.appendChild(b);
          });
          cell.appendChild(sk);
        } else {
          cell.classList.add('cell--empty');
          cell.setAttribute('aria-hidden', 'true');
          const mark = document.createElement('span');
          mark.className = 'slot__mark';
          cell.appendChild(mark);
        }
        frag.appendChild(cell);
      }
    }
    el.board.replaceChildren(frag);
  }

  function render(prevRects, newIds) {
    /* U10: the tag filter drops whole rows, so a surviving topic keeps the same row in every
       column and the 全部 / 精选 / 收藏 alignment still means what it did. */
    S.rows = visibleTopics().map((t, i) => ({ t: t, row: i + 1 }));
    el.board.dataset.tab = S.tab;
    /* gap: one shared grid, every topic sits at its own row index and the other
       two cells of that row stay as empty slots. compact: three independent
       stacks, so surviving items pull up per column. */
    const compact = isDesktop() && S.density === 'compact';
    el.board.classList.toggle('is-compact', compact);
    applyAllLaneClass();

    /* slots that were filled last render and are empty now fade in with their
       row (opacity only) instead of popping */
    const prevOccupied = S.occupied || new Set();
    const occupied = new Set();
    S.rows.forEach((r) => {
      [1, 2, 3].forEach((c) => { if (cellHas(r.t, c)) occupied.add(r.row + ':' + c); });
    });
    const appearing = new Set();
    prevOccupied.forEach((key) => { if (!occupied.has(key)) appearing.add(key); });
    S.occupied = occupied;

    const frag = document.createDocumentFragment();
    if (compact) {
      for (let col = 1; col <= 3; col++) {
        const stack = document.createElement('div');
        stack.className = 'col col--c' + col;
        S.rows.forEach((r) => { if (cellHas(r.t, col)) stack.appendChild(wrapItem(r.t, col)); });
        frag.appendChild(stack);
      }
    } else {
      S.rows.forEach((r) => {
        for (let col = 1; col <= 3; col++) {
          frag.appendChild(buildCell(r.row, col, r.t, appearing.has(r.row + ':' + col)));
        }
      });
    }
    el.board.replaceChildren(frag);
    S.laneGen += 1;          /* the DOM was replaced: the ordered-lane cache is void */
    S.laneCache = null;

    flipItems(prevRects, newIds);

    S.first = false;
    updateEmpties();
  }

  /* FLIP: one batched geometry read, then transform/opacity-only writes, spread
     over at most CFG.maxGroups batches so a whole-board move cannot stutter */
  function flipItems(prevRects, newIds) {
    if (!prevRects) return;
    const moves = [];
    el.board.querySelectorAll('.item').forEach((node) => {
      const id = Number(node.dataset.id);
      const prev = prevRects.get(id);
      const isNew = !!(newIds && newIds.has(id));
      if (!prev) {
        if (isNew) moves.push({ node: node, dx: 0, dy: 0, fade: true });
        return;
      }
      const now = node.getBoundingClientRect();
      const dx = prev.left - now.left;
      const dy = prev.top - now.top;
      if (!isNew && Math.abs(dx) < 1 && Math.abs(dy) < 1) return;
      moves.push({ node: node, dx: dx, dy: dy, fade: isNew });
    });

    if (!moves.length) {
      if (DEV) { S.flipLog.push('moves=0 new=0'); el.board.dataset.flips = S.flipLog.join(' | '); }
      return;
    }
    const groups = Math.max(1, Math.min(CFG.maxGroups, moves.length));
    let maxDelay = 0;
    moves.forEach((m, i) => {
      const batch = Math.floor((i * groups) / moves.length);
      maxDelay = Math.max(maxDelay, batch * CFG.staggerMs);
      animate(m.node, m.dx, m.dy, m.fade, batch * CFG.staggerMs);
    });

    /* dev-only diagnostic: headless runs cannot observe a 300ms transition, so
       the batch summary is parked on the board (visible in a DOM dump) */
    if (DEV) {
      const first = moves[0];
      const entry = 'moves=' + moves.length + ' new=' + moves.filter((m) => m.fade).length +
        ' batches=' + groups + ' maxDelay=' + maxDelay + 'ms' +
        (reduced() ? ' mode=reduced-opacity-only' : ' mode=transform') +
        ' first=' + Math.round(first.dx) + ',' + Math.round(first.dy);
      S.flipLog.push(entry);
      el.board.dataset.flips = S.flipLog.join(' | ');
    }
  }

  function updateCounts() {
    const topics = visibleTopics();
    const picked = topics.filter((t) => t.state === 'picked').length;
    const ids = new Set(topics.map((t) => t.id));
    let bookmarked = 0;
    S.queue.forEach((id) => { if (ids.has(id)) bookmarked += 1; });
    el.cAll.textContent = String(topics.length);
    el.cTotal.textContent = String(topics.length);
    el.cPicked.textContent = String(picked);
    el.cQueue.textContent = String(bookmarked);
    el.countline.setAttribute('aria-label',
      '全部 ' + topics.length + ' 条，精选 ' + picked + ' 条，收藏 ' + bookmarked + ' 条');
  }

  function updateHeader() {
    if (!S.data) return;
    const f = S.data.filter || {};
    el.model.textContent = shortModel(f.model);
    el.fetched.textContent = '抓取于 ' + relTime((S.data.source || {}).fetched_at || S.data.generated_at);
    el.fetched.title = 'fetched_at ' + (((S.data.source || {}).fetched_at) || '') +
      ' · generated_at ' + (S.data.generated_at || '');
  }

  function refreshTimes() {
    updateHeader();
    el.board.querySelectorAll('.item').forEach((node) => {
      const t = S.topics.get(Number(node.dataset.id));
      if (!t) return;
      const time = $('.item__time', node);
      if (time) {
        time.textContent = relTime(t.created_at);
        time.title = absTime(t.created_at);
      }
    });
    if (S.openId) fillDrawer(S.topics.get(S.openId));
  }

  /* ------------------------------------------------------------ state pulls */

  function applyState(data, prevRects) {
    /* A newly accepted snapshot invalidates everything the previous one promised: the in-flight
       reads are aborted and their slots released (so a fresh explicit open can request the
       CURRENT data immediately instead of deduping onto a dead request), and no cached body or
       failure note survives the refresh. */
    snapshotGen += 1;
    bodyPending.forEach((req) => {
      if (req.controller) req.controller.abort();
      window.clearTimeout(req.timer);
    });
    bodyPending.clear();
    bodyCache.clear();
    bodyFail.clear();
    S.data = data;
    S.topics.clear();
    data.topics.forEach((t) => S.topics.set(t.id, t));

    el.board.hidden = false;
    el.board.removeAttribute('aria-busy');

    const nowPicked = pickedIds(data);
    const newIds = new Set();
    if (!S.first) nowPicked.forEach((id) => { if (!S.seen.has(id)) newIds.add(id); });
    nowPicked.forEach((id) => S.seen.add(id));
    writeIds(CFG.lsSeen, S.seen);

    render(prevRects, newIds);
    updateCounts();
    updateHeader();
    syncTagPanel();
    if (S.openId && !S.topics.has(S.openId)) closeDrawer(false);
  }

  /* deduplicated: a refresh, a retry and the 30s tick that overlap share one read */
  let pullPromise = null;

  function pull(opts) {
    if (pullPromise) return pullPromise;
    pullPromise = doPull(opts).then((ok) => ok, () => false).finally(() => { pullPromise = null; });
    return pullPromise;
  }

  async function doPull(opts) {
    const prevRects = S.data ? captureRects() : null;
    let data;
    try {
      data = validate(await fetchState(opts));
    } catch (err) {
      /* an existing successful snapshot stays rendered, with a stale/error notice */
      const hint = DEV
        ? '无法读取 ' + stateUrl({ next: opts && opts.next }) +
          '（file:// 下浏览器会拦截 fetch，请用本地 http 服务打开；细节见 CONTRACT §6）'
        : describeReadError(err) + '。' + (S.data ? '仍显示上一次成功的数据。' : '') + '点「重试」再读一次。';
      showError(hint, err);
      return false;
    }
    clearError();
    applyState(data, prevRects);
    S.lastOkAt = nowIso();     /* feeds the collapsed facts of a later failure */
    return true;
  }

  /* ---------------------------------------------------------------- drawer  */

  const STATE_LABEL = { picked: '精选', rejected: '未入选', pending: '待筛选' };

  /* --------------------------------------------------- the OP body, on demand */
  /* The list shape carries has_body instead of body_text (CONTRACT.md §1.1), so the drawer
     fetches the one body it is about to show. `has_body` is NOT displayed content: it only
     schedules that fetch. Bodies live in an in-memory cache keyed by topic id, oldest evicted
     first (CFG.bodyCap), and the cache is dropped whenever a new state snapshot is accepted,
     so a body can never outlive the list that announced it. Fixture mode (`?fixture=1`) ships
     body_text in the file itself and never talks to the API. */
  const bodyCache = new Map();     /* topic id -> body_text */
  /* One in-flight detail request per topic, keyed by topic id but identified by the request
     object itself: {snapshotGen, visitGen, controller, timer}. A request belongs to the snapshot
     that asked for it AND to the drawer visit that subscribed to it, so a close/reopen can
     subscribe to a read already in flight and a refreshed snapshot can start a fresh one
     immediately instead of waiting for the old one to end. */
  const bodyPending = new Map();
  const bodyFail = new Set();      /* ids whose current read failed (retried on a new open) */
  let snapshotGen = 0;             /* bumped on every accepted /api/state snapshot */
  const EMPTY_BODY_COPY = '正文未抓取。可以点原文链接查看。';
  const LOADING_BODY_COPY = '正在读取正文…';
  const BODY_FAIL_NOTE = '正文读取失败，可点原文链接查看。';

  function cacheBody(id, text) {
    if (bodyCache.has(id)) bodyCache.delete(id);   /* re-insert: newest goes last */
    bodyCache.set(id, text);
    while (bodyCache.size > CFG.bodyCap) bodyCache.delete(bodyCache.keys().next().value);
  }

  /* the cache first, then a payload that shipped the body itself (dev fixtures) */
  function knownBody(t) {
    if (!t) return '';
    if (bodyCache.has(t.id)) return bodyCache.get(t.id);
    if (typeof t.body_text === 'string' && t.body_text) {
      cacheBody(t.id, t.body_text);
      return t.body_text;
    }
    return '';
  }

  /* has_body is authoritative when the payload carries it; a fixture payload without the
     flag is read from its own body_text, so a topic that has a body is never rendered as
     if it had none */
  function topicHasBody(t) {
    if (!t) return false;
    if (typeof t.has_body === 'boolean') return t.has_body;
    return !!String(t.body_text || '').trim();
  }

  /* what the drawer is SHOWING: a cached body or a non-empty excerpt. has_body is not
     content - it is a promise that a read can still deliver one. */
  function displayedContent(t) {
    return !!String((t && t.excerpt) || '').trim() || !!knownBody(t);
  }

  function setBody(text, opts) {
    el.dBody.textContent = text;
    el.dBody.hidden = false;
    el.dBody.classList.toggle('is-empty', !!(opts && opts.empty));
  }

  function bodyNote(text) {
    if (!el.dBodyNote) return;
    el.dBodyNote.textContent = text || '';
    el.dBodyNote.hidden = !text;
  }

  /* Whatever is known right now: the body, else the excerpt, else an honest placeholder -
     the loading line while a known body is on its way, the 未抓取 line when nothing is coming.
     renderBody never blanks the drawer and never guesses about the backend. */
  function renderBody(t) {
    const id = t ? Number(t.id) : 0;
    const failed = bodyFail.has(id);
    const loading = !failed && bodyPending.has(id);
    bodyNote(failed ? BODY_FAIL_NOTE : '');
    const body = knownBody(t);
    if (body) return setBody(body, { empty: false });
    if (t && String(t.excerpt || '').trim()) return setBody(t.excerpt, { empty: false });
    if (loading && topicHasBody(t)) return setBody(LOADING_BODY_COPY, { empty: true });
    return setBody(EMPTY_BODY_COPY, { empty: true });
  }

  function redrawBody(id) {
    const t = S.topics.get(id);
    if (t) renderBody(t);
  }

  /* One bounded read per explicit open, and only when the topic really has a body that is
     not cached yet. A hover/focus preview is a prefetch of the row, never a read, so it does
     not fetch either. The deadline is the same one /api/state uses and the timer is always
     cleared, so a retry after a timeout really retries.

     A read already in flight for the CURRENT snapshot is not duplicated: the current explicit
     visit simply subscribes to it (its visitGen is rebound), which is what lets a close/reopen
     still mark read when that body arrives. visit.auto and visit.manual are never re-armed or
     cleared here - a manual 未读 keeps winning. A request left over from a snapshot that has
     since been replaced is discarded so a fresh visit can ask for the CURRENT data at once. */
  function ensureBody(t, opts) {
    if (!t || !opts || !opts.explicit) return;
    const id = Number(t.id);
    if (!Number.isFinite(id) || !topicHasBody(t) || knownBody(t)) return;

    const existing = bodyPending.get(id);
    if (existing && existing.snapshotGen === snapshotGen) {
      existing.visitGen = visit.gen;           /* subscribe the current visit to this read */
      return;
    }
    if (existing) {                            /* from a snapshot we no longer show */
      if (existing.controller) existing.controller.abort();
      window.clearTimeout(existing.timer);
      bodyPending.delete(id);
    }

    const controller = (typeof AbortController === 'function') ? new AbortController() : null;
    const req = { snapshotGen: snapshotGen, visitGen: visit.gen, controller: controller, timer: 0 };
    req.timer = window.setTimeout(() => { if (controller) controller.abort(); }, READ_DEADLINE);
    bodyPending.set(id, req);
    bodyFail.delete(id);                       /* a real retry is loading, not failed */
    if (S.openId === id) renderBody(t);        /* the honest loading line, not 正文未抓取 */
    fetch(api(CFG.topic + id), { cache: 'no-store', signal: controller ? controller.signal : undefined })
      .then((res) => {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then((data) => {
        if (!ownsSlot(id, req)) return;        /* replaced or stale snapshot: never touch it */
        const text = (data && typeof data.body_text === 'string') ? data.body_text : '';
        if (data && Array.isArray(data.hot_comments)) {
          const curHot = S.topics.get(id);
          if (curHot) {
            curHot.hot_comments = data.hot_comments;
            if (S.openId === id) renderHotComments(curHot);
          }
        }
        if (!text) {
          /* the list said there is a body and the read says otherwise: stop promising one */
          const cur = S.topics.get(id);
          if (cur) cur.has_body = false;
          if (S.openId === id) redrawBody(id);
          return;
        }
        cacheBody(id, text);
        bodyFail.delete(id);
        if (S.openId !== id) return;           /* another topic is on screen: leave it alone */
        redrawBody(id);                        /* the body is displayed now */
        markReadOnBodyShown(id, req);
      })
      .catch(() => {
        if (!ownsSlot(id, req)) return;        /* a replacement owns the slot: not our failure */
        bodyFail.add(id);
        if (S.openId === id) renderBody(S.topics.get(id));   /* keep the excerpt, add the note */
      })
      .finally(() => {
        window.clearTimeout(req.timer);        /* always release our own deadline timer */
        if (!ownsSlot(id, req)) return;        /* do not clear or redraw a replacement's slot */
        bodyPending.delete(id);
        /* Whatever happened, the drawer must stop claiming a read is in flight: a dropped
           (stale) or failed answered read falls back to the honest placeholder. */
        if (S.openId === id) renderBody(S.topics.get(id));
      });
  }

  /* A callback may only act while it still owns the topic's slot AND its slot still belongs to
     the snapshot on screen. */
  function ownsSlot(id, req) {
    return bodyPending.get(id) === req && req.snapshotGen === snapshotGen;
  }

  /* The automatic mark a body-only topic earns: only for the visit that subscribed to this
     request, only while that visit is the pinned, explicit one on screen, only once, and never
     after the reader took over with a manual toggle. */
  function markReadOnBodyShown(id, req) {
    if (!visit.auto || visit.manual) return;
    if (!S.pinned || S.openId !== id || visit.gen !== req.visitGen) return;
    const t = S.topics.get(id);
    if (!t || !String(knownBody(t) || '').trim()) return;    /* nothing displayed yet */
    visit.auto = false;
    markRead(id, true);
  }

  function renderHotComments(t) {
    if (!el.dHot || !el.dHotlist) return;
    const rows = (t && Array.isArray(t.hot_comments)) ? t.hot_comments : [];
    el.dHotlist.textContent = '';
    if (!rows.length) {
      el.dHot.hidden = true;
      return;
    }
    el.dHot.hidden = false;
    rows.forEach((row) => {
      if (!row || typeof row !== 'object') return;
      const li = document.createElement('li');
      li.className = 'drawer__hotitem';
      const meta = document.createElement('p');
      meta.className = 'drawer__hotmeta';
      const user = row.username ? ('@' + String(row.username)) : '@-';
      const likes = (row.like_count != null) ? row.like_count : 0;
      const replies = (row.reply_count != null) ? row.reply_count : 0;
      const heat = (row.heat != null) ? row.heat : 0;
      meta.textContent = user + ' · 赞 ' + likes + ' · 回复 ' + replies + ' · 热度 ' + heat;
      const excerpt = document.createElement('p');
      excerpt.className = 'drawer__hotexcerpt';
      excerpt.textContent = String(row.excerpt || '').trim() || '（无正文）';
      li.appendChild(meta);
      li.appendChild(excerpt);
      el.dHotlist.appendChild(li);
    });
  }

  function fillDrawer(t) {
    if (!t) return;
    el.dState.textContent = '预览 · ' + (STATE_LABEL[t.state] || t.state);
    el.dTitle.textContent = t.title;

    const bits = [
      t.author || '匿名',
      relTime(t.created_at),
      '回复 ' + (t.reply_count || 0),
      '浏览 ' + (t.views || 0),
      t.category || '未分类'
    ];
    if (Array.isArray(t.tags) && t.tags.length) bits.push(t.tags.join('/'));
    el.dMeta.textContent = bits.join(' · ');
    el.dMeta.title = 'created_at ' + (t.created_at || '') + ' · bumped_at ' + (t.bumped_at || '');

    if (t.filter) {
      el.dFilter.hidden = false;
      el.dScore.textContent = (t.filter.score != null) ? String(t.filter.score) : '—';
      el.dCat.textContent = t.filter.category || '—';
      el.dReason.textContent = t.filter.reason || '';
      el.dReason.hidden = !t.filter.reason;
      el.dSummary.textContent = t.filter.summary || '';
      el.dSummary.hidden = !t.filter.summary;
    } else {
      el.dFilter.hidden = true;
    }

    renderHotComments(t);

    /* the body if it is cached, else the excerpt, else the existing notice; ensureBody()
       fills it in once an explicit open has asked for it */
    renderBody(t);

    el.dLink.href = t.url;
    el.dLink.setAttribute('aria-label', '在新标签打开原文：' + t.title);

    /* 收藏 is available for every topic - a rejected one can be bookmarked too */
    el.dQueue.hidden = false;
    const queued = S.queue.has(t.id);
    el.dQueue.textContent = queued ? '取消收藏' : '收藏';
    el.dQueue.setAttribute('aria-pressed', queued ? 'true' : 'false');

    const vote = S.votes.get(t.id);
    el.dKeep.setAttribute('aria-pressed', vote === 'keep' ? 'true' : 'false');
    el.dSkip.setAttribute('aria-pressed', vote === 'skip' ? 'true' : 'false');
    /* fixed labels: the active preference is the pressed state plus the one-line note */
    el.dKeep.textContent = '纳入精选';
    el.dSkip.textContent = '排除';
    if (vote === 'keep') {
      el.dTaste.hidden = false;
      el.dTaste.textContent = '已纳入精选';
    } else if (vote === 'skip') {
      el.dTaste.hidden = false;
      el.dTaste.textContent = '已排除';
    } else {
      el.dTaste.hidden = true;
    }

    /* the read control reflects (never changes) the browser-local state: opening the
       drawer again or the 30s time refresh must not undo a manual 未读 toggle */
    syncReadControl(t);
    if (el.dNote && document.activeElement !== el.dNote) el.dNote.value = '';
  }

  /* scrim only exists under 900px, and only while the sheet is open */
  function syncScrim() {
    el.scrim.hidden = !(!el.drawer.hidden && !isDesktop());
  }

  /* a topic can hold two slots at once (精选 + 收藏): every instance follows the drawer */
  function itemNodes(id) {
    return Array.from(el.board.querySelectorAll('.item[data-id="' + id + '"]'));
  }

  function unmarkCurrent(id) {
    itemNodes(id).forEach((n) => {
      n.classList.remove('is-current');
      n.removeAttribute('aria-expanded');
    });
  }

  /* The settled read trigger, corrected for the body split. An explicit open - click, tap,
     keyboard activation or the ?open= dev deep link - marks the topic read as soon as the
     preview SHOWS content: a non-empty excerpt or a cached body. `has_body` on its own is not
     content, so a body-only topic stays unread while its body loads and if that read fails,
     and only becomes read once the body is really displayed during the current explicit visit.
     A hover/focus preview never marks and never fetches.

     Re-opening the topic the drawer already shows does NOT arm the mark again, closing the
     drawer or switching topic cancels a pending mark, and a manual 已读/未读 toggle cancels it
     for the rest of that visit. */
  function beginVisitMark(t, opts) {
    if (!opts || !opts.explicit) return;
    const id = Number(t.id);
    bodyFail.delete(id);              /* a new explicit visit retries a read that failed */
    if (displayedContent(t)) { markRead(id, true); return; }
    if (topicHasBody(t)) visit.auto = true;
  }

  function openDrawer(id, opts) {
    const t = S.topics.get(id);
    if (!t) return;
    /* A pinned preview is the reader's explicit choice: a passive preview (the 250 ms hover
       timer, a keyboard focus, a re-entry after the pointer left) may neither replace it nor
       clear the pin. Only an explicit activation, the close control, Escape or a genuine
       outside click ends it. */
    if (S.pinned && !(opts && opts.explicit)) return;
    const wasOpen = S.openId;
    const wasCommitted = wasOpen === id && S.pinned;  /* same topic, already explicitly open */
    if (wasOpen && wasOpen !== id) unmarkCurrent(wasOpen);
    S.openId = id;
    S.pinned = !!(opts && opts.pinned);
    if (opts && opts.trigger) S.lastTrigger = opts.trigger;

    /* Only a genuinely new visit resets the read intent. Re-opening the topic the drawer
       already pins must keep the pending automatic mark alive AND keep a manual 未读 applied. */
    if (!wasCommitted) {
      visit.gen += 1;            /* a new visit: completions from an earlier one are stale */
      visit.auto = false;
      visit.manual = false;
    }

    fillDrawer(t);
    if (!wasCommitted) beginVisitMark(t, opts);
    ensureBody(t, opts);

    itemNodes(id).forEach((node) => {
      node.classList.add('is-current');
      node.setAttribute('aria-expanded', 'true');
    });

    window.clearTimeout(hideTimer);
    if (!el.drawer.hidden) {
      el.drawer.classList.add('is-open');
      syncScrim();
      return;
    }
    el.drawer.hidden = false;
    syncScrim();
    if (reduced()) {
      el.drawer.classList.add('is-open');
      return;
    }
    requestAnimationFrame(() => el.drawer.classList.add('is-open'));
  }

  function closeDrawer(restoreFocus) {
    if (el.drawer.hidden) return;
    const id = S.openId;
    if (id) unmarkCurrent(id);
    S.openId = null;
    S.pinned = false;
    visit.gen += 1;      /* a pending automatic mark dies with the drawer */
    visit.auto = false;
    visit.manual = true;
    /* No timer of the closed preview may reopen it (a hover that was still pending) or close
       whatever comes next (a close that was still pending). */
    window.clearTimeout(hoverTimer);
    window.clearTimeout(closeTimer);
    el.drawer.classList.remove('is-open');
    const finish = () => { el.drawer.hidden = true; syncScrim(); };
    syncScrim();
    if (reduced()) finish();
    else {
      window.clearTimeout(hideTimer);
      hideTimer = window.setTimeout(finish, CFG.animMs + 40);
    }
    if (restoreFocus && S.lastTrigger && document.contains(S.lastTrigger)) {
      /* The returned focus is a restoration, not a fresh keyboard preview: the focus event
         fires synchronously inside focus(), so the flag is held for exactly this call. */
      restoringFocus = true;
      try { S.lastTrigger.focus({ preventScroll: true }); } catch (err) { /* noop */ }
      finally { restoringFocus = false; }
    }
  }

  function scheduleClose() {
    window.clearTimeout(closeTimer);
    closeTimer = window.setTimeout(() => {
      if (S.pinned) return;
      if (el.drawer.contains(document.activeElement)) return;
      closeDrawer(false);
    }, CFG.closeMs);
  }

  /* --------------------------------------------------------------- owner auth  */
  /* The owner token lives in sessionStorage only: never in the URL, localStorage, the
     source or a log line. Without it the page is read-only - browsing, the drawer and the
     original links keep working, the write controls are disabled with an explicit reason. */
  let OWNER = false;

  function ownerToken() {
    try { return sessionStorage.getItem(CFG.ssOwner) || ''; } catch (err) { return ''; }
  }

  function setOwnerToken(value) {
    const token = (value || '').trim();
    try {
      if (token) sessionStorage.setItem(CFG.ssOwner, token);
      else sessionStorage.removeItem(CFG.ssOwner);
    } catch (err) { /* storage blocked: stay read-only */ }
    OWNER = !!token;
    return OWNER;
  }

  function canWrite() { return DEV || OWNER; }

  function authHeaders(extra) {
    const h = Object.assign({}, extra || {});
    const token = ownerToken();
    if (token) h.Authorization = 'Bearer ' + token;
    return h;
  }

  function setOpStatus(message, ok) {
    if (!el.opstatus) return;
    el.opstatus.hidden = !message;
    el.opstatus.textContent = message || '';
    el.opstatus.title = message || '';
    el.opstatus.classList.toggle('chip--warn', !ok && !!message);
    el.opstatus.classList.toggle('chip--ok', !!ok && !!message);
  }

  const WRITE_CONTROLS = () => [
    [el.refresh, '刷新'],
    [el.dQueue, '收藏'],
    [el.dKeep, '筛选'],
    [el.dSkip, '筛选']
  ];

  function refreshAuthUi() {
    OWNER = !!ownerToken();
    const writable = canWrite();
    if (el.authchip) {
      /* the small indicator carries the auth state - the 管理 button never changes label */
      el.authchip.hidden = false;
      el.authchip.textContent = DEV ? 'DEV · 只读' : (OWNER ? '已连接 · 可写' : '只读');
      el.authchip.title = OWNER
        ? 'owner token 保存在本标签页的 sessionStorage，关掉标签页即失效'
        : '只读：写入（收藏/筛选/刷新）已禁用。点「管理」粘贴 owner token 后开启。';
      el.authchip.classList.toggle('chip--ok', OWNER && !DEV);
    }
    if (el.owner) {
      el.owner.textContent = '管理';
      el.owner.dataset.owner = OWNER ? 'on' : 'off';
      el.owner.title = OWNER
        ? '已连接（token 只在本标签页）；点这里可更换或清除'
        : '未连接 · 点这里粘贴 owner token（只保存在本标签页）';
    }
    WRITE_CONTROLS().forEach((pair) => {
      const btn = pair[0];
      if (!btn) return;
      btn.disabled = !writable;
      btn.title = writable ? '' : '只读模式：' + pair[1] + '需要 owner token，点「管理」填入';
    });
  }

  function opErrorText(status, data) {
    if (status === 401) return '写入被拒（401）：token 无效或已失效，请重新点「管理」';
    if (status === 403) return '请求被拒（403）：来源不在后端允许列表';
    if (status === 404) return '写入失败（404）：目标不存在';
    if (status === 413) return '写入失败（413）：请求体过大';
    if (status === 503) return '写入已关闭（503）：后端还没有配置 owner token';
    return '写入失败：HTTP ' + status + ((data && data.error) ? ' · ' + data.error : '');
  }

  /* Every write goes through here. It waits for the server's acknowledgement, surfaces the
     failure instead of pretending success, and re-enables the control in `finally`. */
  async function mutate(path, body, btn) {
    if (DEV) return { ok: true, dev: true, data: {} };   /* fixture mode: local only */
    if (!OWNER) {
      setOpStatus('只读模式：点「管理」填入 owner token 才能写入', false);
      return { ok: false, reason: 'read-only' };
    }
    if (btn) { btn.disabled = true; btn.setAttribute('aria-busy', '1'); }
    try {
      const res = await fetch(api(path), {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(body || {})
      });
      let data = null;
      try { data = await res.json(); } catch (err) { data = null; }
      if (!res.ok) {
        setOpStatus(opErrorText(res.status, data), false);
        return { ok: false, status: res.status, data: data };
      }
      setOpStatus('', true);
      return { ok: true, status: res.status, data: data || {} };
    } catch (err) {
      setOpStatus('网络错误：' + ((err && err.message) ? err.message : '写入请求失败'), false);
      return { ok: false, reason: 'network' };
    } finally {
      if (btn) { btn.removeAttribute('aria-busy'); btn.disabled = !canWrite(); }
    }
  }

  /* ----------------------------------------------------------------- queue  */

  /* The server's queue is authoritative: replace the local copy with the queue from the
     mutation response (or from GET /api/queue) instead of unioning a stale cache. */
  function applyQueueSnapshot(data) {
    if (data && Array.isArray(data.queue)) {
      S.queue = new Set(data.queue.map(Number).filter(Number.isFinite));
      writeIds(CFG.lsQueue, S.queue);
    }
    render(captureRects(), null);
    updateCounts();
    if (S.openId) {
      const t = S.topics.get(S.openId);
      if (t) fillDrawer(t);
    }
  }

  async function toggleQueue(id) {
    const t = S.topics.get(id);
    if (!t) return;
    if (DEV) {          /* fixture mode: a local interaction, no backend behind it */
      const prevRects = captureRects();
      if (S.queue.has(id)) S.queue.delete(id);
      else S.queue.add(id);
      writeIds(CFG.lsQueue, S.queue);
      render(prevRects, null);
      updateCounts();
      if (S.openId === id) fillDrawer(t);
      return;
    }
    if (!OWNER) {
      setOpStatus('只读模式：收藏需要 owner token，点「管理」填入', false);
      return;
    }
    const add = !S.queue.has(id);
    const res = await mutate(CFG.queue, add ? { add: id } : { remove: id }, S.openId === id ? el.dQueue : null);
    if (!res.ok) return;               /* the column only moves after the server agrees */
    applyQueueSnapshot(res.data);
  }

  async function applyVote(id, vote) {
    const t = S.topics.get(id);
    if (!t) return;
    if (DEV) {          /* fixture mode: exercise the interaction locally */
      const prevRects = captureRects();
      S.votes.set(id, vote);
      if (vote === 'keep') {
        t.state = 'picked';
        t.rescued = true;
      } else {
        t.state = 'rejected';
        t.skipped = true;
      }
      /* the vote moves 全部 <-> 精选 only; 收藏 is a separate signal and is untouched */
      render(prevRects, null);
      updateCounts();
      redrawOpen();
      return;
    }
    if (!OWNER) {
      setOpStatus('只读模式：筛选需要 owner token，点「管理」填入', false);
      return;
    }
    const note = (el.dNote && el.dNote.value || '').trim();
    const btn = vote === 'keep' ? el.dKeep : el.dSkip;
    /* one request: the server stores the override and saves before answering */
    const res = await mutate(CFG.feedback, { id: id, vote: vote, note: note }, btn);
    if (!res.ok) return;               /* nothing changes locally on failure */
    const payload = res.data || {};
    if (payload.topic) {
      t.state = payload.topic.state;
      if (payload.topic.rescued) t.rescued = true;
      if (payload.topic.skipped) t.skipped = true;
    }
    S.votes.set(id, vote);
    /* the vote moves the topic between 全部 and 精选 only. The response's queue is
       deliberately not applied: a vote can never add or remove a 收藏. */
    render(captureRects(), null);
    updateCounts();
    redrawOpen();
  }

  function redrawOpen() {
    if (!S.openId) return;
    const cur = S.topics.get(S.openId);
    if (cur) fillDrawer(cur);
  }

  /* ---------------------------------------------------------------- events */

  /* The one activation path, for every column and every input: a click/tap or Enter/Space on a
     row opens the preview on that topic and PINS it. It never writes: 收藏/取消收藏 belongs to
     the drawer button only, in 精选 exactly as everywhere else. */
  function activateTopic(node) {
    const t = S.topics.get(Number(node.dataset.id));
    if (!t) return;
    /* the reading position is recorded from the originating lane BEFORE the preview opens and
       before any rebuild (a bookmark afterwards does not move it to column 3) */
    rememberAnchor(node, { browse: true });
    /* an explicit activation beats every pending passive timer, and the reader is demonstrably
       interacting with a specific row, so a layout hover block no longer applies */
    hoverGuard = false;
    window.clearTimeout(hoverTimer);
    window.clearTimeout(closeTimer);
    openDrawer(t.id, { pinned: true, explicit: true, trigger: node });
  }

  el.board.addEventListener('mouseover', (ev) => {
    if (S.pinned) return;            /* a pinned preview owns the drawer: no passive rival */
    if (hoverGuard) return;          /* the row came to the cursor: not a hover the reader made */
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    if (!node) return;
    const from = ev.relatedTarget && ev.relatedTarget.closest ? ev.relatedTarget.closest('.item') : null;
    if (from === node) return;
    schedulePassiveHover(node);
  });

  el.board.addEventListener('mouseout', (ev) => {
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    if (!node) return;
    const to = ev.relatedTarget && ev.relatedTarget.closest ? ev.relatedTarget.closest('.item') : null;
    if (to === node) return;
    window.clearTimeout(hoverTimer);
    if (S.pinned) return;            /* a pinned preview does not close because the pointer left */
    scheduleClose();
  });

  el.board.addEventListener('focusin', (ev) => {
    if (restoringFocus || S.pinned) return;   /* neither a returned focus nor a rival for a pin */
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    if (!node) return;
    /* keyboard focus only — a mouse click focuses the item too, and that click is the
       activation itself */
    if (lastInput !== 'keyboard' && !node.matches(':focus-visible')) return;
    window.clearTimeout(closeTimer);
    window.clearTimeout(hoverTimer);
    openDrawer(Number(node.dataset.id), { trigger: node });
  });

  document.addEventListener('focusin', (ev) => {
    if (!S.openId || S.pinned) return;
    if (ev.target.closest && (ev.target.closest('.item') || ev.target.closest('.drawer'))) return;
    closeDrawer(false);
  });

  el.board.addEventListener('pointerdown', (ev) => {
    lastInput = (ev.pointerType === 'touch') ? 'touch' : 'mouse';
  }, true);

  el.board.addEventListener('click', (ev) => {
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    if (!node) return;
    activateTopic(node);
  });

  el.board.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' && ev.key !== ' ' && ev.key !== 'Spacebar') return;
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    if (!node) return;
    ev.preventDefault();
    activateTopic(node);
  });

  /* U07: the passive viewport sample behind the reading-position anchor. Debounced, bounded
     (it probes a handful of lane nodes) and inert: it reads geometry and writes only the
     in-memory anchor — no read mark, no preview, no body fetch, no feedback. */
  let anchorTimer = 0;
  window.addEventListener('scroll', () => {
    window.clearTimeout(anchorTimer);
    anchorTimer = window.setTimeout(sampleReadingAnchor, ANCHOR_SAMPLE_MS);
  }, { passive: true });

  /* The last lane the reader genuinely browsed: pointer or keyboard inside the board. A masthead
     control (刷新 / 紧凑 / 管理) is not browsing, so it never re-targets the sample. */
  el.board.addEventListener('pointermove', (ev) => {
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    const col = laneOf(node);
    if (col) S.browseCol = col;
  }, { passive: true });

  el.board.addEventListener('focusin', (ev) => {
    const node = ev.target.closest ? ev.target.closest('.item') : null;
    const col = laneOf(node);
    if (col) S.browseCol = col;
  });

  /* Real pointer movement releases the layout-hover guard: the coordinates decide, so the reflow's
     own hover — same coordinates — cannot. One stream only: where PointerEvent exists, pointermove is
     authoritative and its pointerType tells a mouse from a finger — the compatibility mousemove a
     touch also produces is deliberately NOT watched, or a finger would resume hover again. Without
     that typing there is no reliable way to tell a mouse from a finger, so nothing is watched at all
     and the guard stands until an explicit activation (click / tap / Enter / Space) — the declared
     click-only fallback for legacy engines, documented in CONTRACT's U07 section. */
  if (typeof window.PointerEvent === 'function') {
    document.addEventListener('pointermove', notePointerPosition, { passive: true });
  }

  /* A deliberate input ends the "that scroll was mine" bookkeeping, so a genuine scroll can never
     be mistaken for our own compensation — whatever position it lands on. */
  ['wheel', 'keydown', 'pointerdown', 'touchstart'].forEach((kind) => {
    document.addEventListener(kind, () => { S.selfScrollY = null; },
                              { passive: true, capture: true });
  });

  document.addEventListener('keydown', (ev) => {
    lastInput = 'keyboard';
    /* U10: an open tag panel takes Escape first; a second Escape reaches the preview */
    if (ev.key === 'Escape' && el.tagpanel && !el.tagpanel.hidden) {
      ev.preventDefault();
      setTagPanelOpen(false, true);
      return;
    }
    if (ev.key === 'Escape' && S.openId) {
      ev.preventDefault();
      closeDrawer(true);
    }
  });

  /* A genuine click elsewhere dismisses the preview - pinned or not. What is NOT "elsewhere":
     the preview panel itself, the mobile scrim (own handler) and a valid row activation on the
     board (that click IS the activation). Everything else is outside - blank space, the header
     and its controls (刷新 / 紧凑 / 管理 / tabs), any inert chrome - and dismisses the preview
     while still doing its own job. */
  document.addEventListener('click', (ev) => {
    if (el.drawer.hidden) return;
    const target = ev.target;
    if (!target || !target.closest) return;
    if (target.closest('.item, .drawer, .drawer-scrim')) return;
    closeDrawer(false);              /* outside: the reader's focus stays where they clicked */
  });

  el.drawer.addEventListener('mouseenter', () => window.clearTimeout(closeTimer));
  el.drawer.addEventListener('mouseleave', () => { if (!S.pinned) scheduleClose(); });

  /* mobile: tapping the dimmed area closes the sheet */
  el.scrim.addEventListener('click', () => closeDrawer(true));

  el.dClose.addEventListener('click', () => closeDrawer(true));

  /* U09: the handle is the sheet-size toggle. It only resizes the preview — it never opens
     or closes the drawer, marks read, fetches anything, or touches the pin. */
  if (el.dSize) el.dSize.addEventListener('click', () => {
    S.drawerSize = S.drawerSize === 'full' ? 'peek' : 'full';
    try { localStorage.setItem(CFG.lsDrawerSize, S.drawerSize); } catch (err) { /* noop */ }
    syncDrawerSize();
  });

  el.dQueue.addEventListener('click', () => {
    if (S.openId) toggleQueue(S.openId);
  });
  if (el.dKeep) el.dKeep.addEventListener('click', () => { if (S.openId) applyVote(S.openId, 'keep'); });
  if (el.dSkip) el.dSkip.addEventListener('click', () => { if (S.openId) applyVote(S.openId, 'skip'); });

  /* icon-only, reversible, browser-local (never a server write) */
  if (el.dRead) el.dRead.addEventListener('click', () => { if (S.openId) markRead(S.openId, undefined, true); });

  /* opening the original link counts as reading even when no body was fetched */
  el.dLink.addEventListener('click', () => { if (S.openId) markRead(S.openId, true, true); });

  /* ------------------------------------------------------------ U10 tag filter */
  if (el.tagfilter) el.tagfilter.addEventListener('click', () => {
    setTagPanelOpen(el.tagpanel.hidden, false);
  });

  if (el.tagclose) el.tagclose.addEventListener('click', () => setTagPanelOpen(false, true));

  if (el.tagclear) el.tagclear.addEventListener('click', () => clearTagFilter());

  if (el.taglist) el.taglist.addEventListener('click', (ev) => {
    const btn = ev.target.closest ? ev.target.closest('.tagopt') : null;
    if (!btn) return;
    toggleTag(btn.dataset.tag);
    /* the option list was rebuilt: keep keyboard focus on the same tag */
    const again = Array.from(el.taglist.querySelectorAll('.tagopt')).find((b) => b.dataset.tag === btn.dataset.tag);
    if (again && lastInput === 'keyboard') again.focus();
  });

  if (el.tagselected) el.tagselected.addEventListener('click', (ev) => {
    const btn = ev.target.closest ? ev.target.closest('.tagchip__x') : null;
    if (!btn) return;
    if (S.tagFilter.has(btn.dataset.tag)) toggleTag(btn.dataset.tag);
  });

  if (el.tagsearch) el.tagsearch.addEventListener('input', () => {
    S.tagQuery = el.tagsearch.value || '';
    renderTagOptions();
  });

  /* a click outside the panel and its toggle collapses the panel (the click still does its
     own job, e.g. dismissing a preview) */
  document.addEventListener('click', (ev) => {
    if (!el.tagpanel || el.tagpanel.hidden) return;
    const target = ev.target;
    if (target && target.closest && target.closest('#tagpanel, #tagfilter')) return;
    setTagPanelOpen(false, false);
  });

  el.density.addEventListener('click', () => {
    /* A genuine scroll can outrun the 140 ms trailing sample: the reader's last scroll may still
       sit inside its debounce window when the toggle arrives, and the plan would then be resolved
       from an article their own scroll has already pushed off screen. Flush that pending sample
       synchronously, on the current viewport, before anything is resolved — it still freezes at a
       visible masthead, still ignores only our own compensated position, still respects the
       vanished-pair same-lane restriction, and still never marks read, opens a preview, fetches a
       body or writes feedback. */
    window.clearTimeout(anchorTimer);
    anchorTimer = 0;
    sampleReadingAnchor();
    /* Resolve what must be kept BEFORE the reflow: the plan is plain {id, col, top} values, so
       replacing the DOM cannot invalidate it. */
    const plan = densityAnchorPlan();
    S.density = S.density === 'compact' ? 'gap' : 'compact';
    el.density.setAttribute('aria-pressed', S.density === 'compact' ? 'true' : 'false');
    el.density.title = '空位显示方式：' + (S.density === 'compact' ? '紧凑（空位折叠）' : '间隙（空位保留）');
    try { localStorage.setItem(CFG.lsDensity, S.density); } catch (err) { /* noop */ }
    /* EVERY density render reflows the board — with or without a remembered pair — and a reflow
       moves rows under a stationary pointer: nothing passive may be pending across it and the
       layout's own hover must not open one. The compensation below is the only part that depends
       on the plan; a null plan keeps it a harmless no-op with no forced scroll. Nothing is
       queued here. */
    hoverGuard = true;
    window.clearTimeout(hoverTimer);
    window.clearTimeout(closeTimer);
    /* Keep the reader's article: a density-only reflow skips FLIP, native scroll anchoring is
       suspended so it cannot add a second correction, and the sampler ignores exactly the scroll
       position this compensation produces — a reader scroll that lands elsewhere (or any real
       input) re-arms it immediately. Nothing is queued or delayed. */
    S.selfScrollY = null;
    const root = document.documentElement;
    const prevOverflowAnchor = root.style.overflowAnchor;
    root.style.overflowAnchor = 'none';
    try {
      render(null, null);
      restoreDensityAnchor(plan);
    } finally {
      root.style.overflowAnchor = prevOverflowAnchor;
    }
    S.selfScrollY = Math.round(window.scrollY);
  });

  if (el.allLane) el.allLane.addEventListener('click', () => {
    /* Collapsing a lane changes which article is in view, so this is not a density reflow:
       do not sample, do not restore scroll. A reflow can still move a row under a stationary
       pointer — reuse the density hover guard so that does not open a passive preview. */
    hoverGuard = true;
    window.clearTimeout(hoverTimer);
    window.clearTimeout(closeTimer);
    S.allLane = S.allLane === 'hide' ? 'show' : 'hide';
    if (S.allLane === 'hide') {
      if (S.anchor && S.anchor.col === 1) S.anchor = null;
      if (S.browseCol === 1) S.browseCol = 2;
    }
    syncAllLaneControl();
    try { localStorage.setItem(CFG.lsAllLane, S.allLane); } catch (err) { /* noop */ }
    render(null, null);
  });

  el.refresh.addEventListener('click', async () => {
    if (el.refresh.getAttribute('aria-busy') === '1') return;
    el.refresh.setAttribute('aria-busy', '1');
    el.refresh.textContent = '刷新中';
    try {
      if (DEV) {
        /* dev: pretend the backend returned a newer state */
        const ok = await pull({ next: true });
        if (!ok) await pull({});
      } else {
        if (!OWNER) {
          setOpStatus('只读模式：刷新会触发服务端抓取，需要 owner token（点「管理」）', false);
          return;
        }
        /* explicit acknowledgement: a refused refresh stays visible instead of looking fine */
        const res = await mutate(CFG.refresh, {}, el.refresh);
        if (!res.ok) return;
        await sleep(1200);
        await pull({});
      }
    } finally {
      el.refresh.removeAttribute('aria-busy');
      el.refresh.textContent = '刷新';
      el.refresh.disabled = !canWrite();
    }
  });

  el.owner.addEventListener('click', async () => {
    if (DEV) {
      setOpStatus('fixture 模式：交互只在本地生效，不需要 token', true);
      return;
    }
    const entered = window.prompt(
      OWNER ? 'owner token（留空清除，只保存在本标签页）' : 'owner token（只保存在本标签页）',
      ''
    );
    if (entered === null) return;               /* cancelled: keep whatever was there */
    setOwnerToken(entered);
    refreshAuthUi();
    if (!OWNER) {
      setOpStatus('已清除 token：回到只读模式', true);
      return;
    }
    /* verify against the server instead of claiming it works */
    try {
      const res = await fetch(api(CFG.feedback), { cache: 'no-store', headers: authHeaders() });
      if (res.ok) setOpStatus('已连接：可以收藏 / 筛选 / 刷新', true);
      else setOpStatus(opErrorText(res.status, null) + '（token 已保留，可改后再试）', false);
    } catch (err) {
      setOpStatus('token 已保存，但校验请求失败：' + ((err && err.message) ? err.message : '网络错误'), false);
    }
    await loadVotes();
  });

  el.retry.addEventListener('click', async () => {
    if (el.retry.getAttribute('aria-busy') === '1') return;
    el.retry.setAttribute('aria-busy', '1');
    el.retry.textContent = '重试中';
    clearError();
    /* with no data yet the board is hidden: show skeletons again while retrying */
    if (!S.data) renderSkeleton();
    try {
      await pull({});
    } finally {
      el.retry.removeAttribute('aria-busy');
      el.retry.textContent = '重试';
    }
  });

  el.tabs.addEventListener('click', (ev) => {
    const btn = ev.target.closest ? ev.target.closest('.tab') : null;
    if (!btn) return;
    selectTab(btn.dataset.tab);
  });

  el.tabs.addEventListener('keydown', (ev) => {
    if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
    const tabs = Array.from(el.tabs.querySelectorAll('.tab'));
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    ev.preventDefault();
    const next = tabs[(i + (ev.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
    next.focus();
    selectTab(next.dataset.tab);
  });

  function selectTab(tab) {
    if (!tab || tab === S.tab) return;
    const prevRects = captureRects();
    S.tab = tab;
    el.tabs.querySelectorAll('.tab').forEach((b) => {
      b.setAttribute('aria-selected', b.dataset.tab === tab ? 'true' : 'false');
    });
    render(prevRects, null);
  }

  window.addEventListener('resize', () => {
    /* grid placement switches between explicit rows (desktop) and flow (mobile) */
    if (S.data) render(captureRects(), null);
    syncScrim();
  });

  if (mDesktop.addEventListener) mDesktop.addEventListener('change', () => {
    if (S.data) render(captureRects(), null);
    syncScrim();
  });

  /* mobile: swipe left/right between the three lists; taps stay on the tabs */
  let swipeX = 0;
  let swipeY = 0;
  let swipeT = 0;

  el.board.addEventListener('touchstart', (ev) => {
    if (isDesktop() || ev.touches.length !== 1) return;
    swipeX = ev.touches[0].clientX;
    swipeY = ev.touches[0].clientY;
    swipeT = Date.now();
  }, { passive: true });

  el.board.addEventListener('touchend', (ev) => {
    if (isDesktop() || !swipeT) return;
    const touch = ev.changedTouches[0];
    const dx = touch.clientX - swipeX;
    const dy = touch.clientY - swipeY;
    const dt = Date.now() - swipeT;
    swipeT = 0;
    if (dt > 700 || Math.abs(dx) < 48 || Math.abs(dy) > 40) return;
    const order = ['all', 'picked', 'queue'];
    const i = order.indexOf(S.tab);
    const next = order[i + (dx < 0 ? 1 : -1)];
    if (next) selectTab(next);
  }, { passive: true });

  /* ------------------------------------------------------------------ init  */

  async function loadVotes() {
    if (DEV || !OWNER) return;   /* owner notes are not public: no anonymous request */
    try {
      const res = await fetch(api(CFG.feedback), { cache: 'no-store', headers: authHeaders() });
      if (!res.ok) {
        if (res.status === 401) setOpStatus('owner token 无效（401）：写入被拒，请重新点「管理」', false);
        else if (res.status === 503) setOpStatus('后端未配置 owner token（503）：写入整体关闭', false);
        return;
      }
      const data = await res.json();
      const rows = Array.isArray(data.feedback) ? data.feedback : [];
      rows.forEach((row) => {
        const n = Number(row.id);
        if (Number.isFinite(n) && (row.vote === 'keep' || row.vote === 'skip')) S.votes.set(n, row.vote);
      });
    } catch (err) { /* offline: votes stay empty until the next successful fetch */ }
  }

  async function loadQueue() {
    if (DEV) {                       /* fixture mode: the local copy is the whole story */
      S.queue = readIds(CFG.lsQueue);
      return;
    }
    try {
      const res = await fetch(api(CFG.queue), { cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      const ids = Array.isArray(data.queue) ? data.queue.map(Number).filter(Number.isFinite) : [];
      /* the server's list replaces the local copy: no union with a stale cache */
      S.queue = new Set(ids);
      writeIds(CFG.lsQueue, S.queue);
      if (S.data) { render(captureRects(), null); updateCounts(); }
    } catch (err) {
      S.queue = readIds(CFG.lsQueue);   /* offline: last known copy, clearly provisional */
      setOpStatus('收藏列表来自本地缓存（没连上后端）', false);
    }
  }

  async function checkHealth() {
    if (DEV) {
      if (DEV_HEALTH === 'attention') {
        el.warnchip.hidden = false;
        el.warnchip.title = 'dev：模拟 /health attention.needed = true';
      }
      return;
    }
    try {
      const res = await fetch(api(CFG.health), { cache: 'no-store' });
      if (!res.ok) return;
      const h = await res.json();
      const att = h.attention || {};
      if (att.needed) {
        el.warnchip.hidden = false;
        el.warnchip.title = att.reason || '需要人工排查';
      } else {
        el.warnchip.hidden = true;
      }
      if (h.auth && h.auth.token_configured === false && el.authchip) {
        /* the backend has no token at all: writes are closed for everyone, not just here */
        el.authchip.title = el.authchip.title + '（后端未配置 owner token：写入整体关闭）';
      }
    } catch (err) { /* health is optional for rendering */ }
  }

  function initFromUrl() {
    if (DEV) {
      el.devbadge.hidden = false;
      el.devbadge.title = 'dev 模式：数据来自 ' + (params.get('phase') === 'next' ? CFG.fixtureNext : CFG.fixtureBase) +
        '，刷新按钮会加载 ' + CFG.fixtureNext + '（若存在）';
    }
    try {
      const d = localStorage.getItem(CFG.lsDensity);
      if (d === 'compact' || d === 'gap') S.density = d;
    } catch (err) { /* noop */ }
    try {
      const lane = localStorage.getItem(CFG.lsAllLane);
      if (lane === 'show' || lane === 'hide') S.allLane = lane;
    } catch (err) { /* noop */ }
    try {
      const size = localStorage.getItem(CFG.lsDrawerSize);
      if (size === 'full' || size === 'peek') S.drawerSize = size;
    } catch (err) { /* noop */ }
    /* ?tab=picked|queue — deep link into one list (same code path as tap/swipe) */
    const wanted = params.get('tab');
    if (wanted === 'all' || wanted === 'picked' || wanted === 'queue') {
      S.tab = wanted;
      el.tabs.querySelectorAll('.tab').forEach((b) => {
        b.setAttribute('aria-selected', b.dataset.tab === S.tab ? 'true' : 'false');
      });
    }
    el.density.setAttribute('aria-pressed', S.density === 'compact' ? 'true' : 'false');
    el.density.title = '空位显示方式：' + (S.density === 'compact' ? '紧凑（空位折叠）' : '间隙（空位保留）');
    syncAllLaneControl();
    syncDrawerSize();
  }

  /* The sheet-size control: aria-expanded reflects the reading size (the default), and the
     label/title name the ACTION the tap performs. */
  function syncDrawerSize() {
    if (!el.dSize) return;
    const full = S.drawerSize === 'full';
    el.drawer.classList.toggle('is-peek', !full);
    el.dSize.setAttribute('aria-expanded', full ? 'true' : 'false');
    const action = full ? '收起预览' : '展开阅读';
    el.dSize.setAttribute('aria-label', action);
    el.dSize.title = action;
  }

  function allLaneCollapsed() {
    return S.allLane === 'hide' && isDesktop();
  }

  function applyAllLaneClass() {
    const on = allLaneCollapsed();
    el.board.classList.toggle('is-all-collapsed', on);
    if (el.colhead) el.colhead.classList.toggle('is-all-collapsed', on);
    if (el.empties) el.empties.classList.toggle('is-all-collapsed', on);
  }

  function syncAllLaneControl() {
    if (!el.allLane) return;
    const shown = S.allLane !== 'hide';
    el.allLane.setAttribute('aria-pressed', shown ? 'true' : 'false');
    el.allLane.title = shown ? '收起全部栏' : '显示全部栏';
    applyAllLaneClass();
  }

  async function init() {
    initFromUrl();
    refreshAuthUi();
    S.tagFilter = loadTagFilter();
    syncTagFilterButton();
    S.seen = readIds(CFG.lsSeen);
    S.read = loadRead();
    renderSkeleton();
    S.occupied = new Set();
    await loadQueue();
    await loadVotes();
    await pull({ next: DEV && params.get('phase') === 'next' });
    openFromUrl();
    autoDemo();
    checkHealth();
    tickTimer = window.setInterval(refreshTimes, 30000);
  }

  /* ?open=<id> — dev helper: open the preview panel without a hover */
  function openFromUrl() {
    if (!OPEN_ID) return;
    const node = el.board.querySelector('.item[data-id="' + OPEN_ID + '"]');
    if (!node) return;
    /* an explicit open: the deep link is a navigation, so it marks read when the
       preview really carries content */
    rememberAnchor(node, { browse: true });
    openDrawer(OPEN_ID, { pinned: true, explicit: true, trigger: node });
  }

  /* ?auto=<n> — dev helper: press 刷新 n times so refresh-driven animation
     (newly picked FLIP) can be observed or screenshotted headlessly */
  async function autoDemo() {
    if (!DEV_AUTO) return;
    for (let i = 0; i < DEV_AUTO; i++) {
      await sleep(1200);
      el.refresh.click();
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) window.clearInterval(tickTimer);
    else { refreshTimes(); tickTimer = window.setInterval(refreshTimes, 30000); }
  });

  /* another tab of the same deployment marked something read: mirror the change */
  window.addEventListener('storage', (ev) => {
    if (!ev || ev.key !== readKey()) return;
    S.read = loadRead();
    syncReadNodes();
  });

  init();
})();
