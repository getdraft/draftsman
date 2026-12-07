/* Interactive diagrams for a Software Deployment Pattern detail page.
 *
 * window.DraftSdpDiagram.mount(container, sdp, ctx) draws two views from the
 * browser data alone (nothing is fetched and nothing is inferred):
 *
 *   Application  service groups as clusters, components inside them in tier
 *                rows, recorded relationships (sdpConnections) as connectors
 *                coloured by protocol family. Pan, zoom, hover to trace,
 *                click to open, collapse a group, find, colour by, list mode.
 *   Tiers        one column per diagram tier holding a card per service group,
 *                with the same relationships drawn between the cards.
 *
 * ctx: { lookup: {uid: object}, targets: [{id,name,provider}], open(uid) }.
 * Layout uses dagre when it is loaded and a built-in layered layout otherwise.
 */
(function () {
  'use strict';

  // ---------------------------------------------------------------- vocab
  const TIERS = ['presentation', 'application', 'data', 'utility'];
  const TIER_L = { presentation: 'Presentation', application: 'Application', data: 'Data', utility: 'Utility' };
  const TIER_C = { presentation: '--dx-t-pres', application: '--dx-t-app', data: '--dx-t-data', utility: '--dx-t-util' };
  const TIER_ALIAS = {
    presentation: 'presentation', frontend: 'presentation', web: 'presentation', client: 'presentation', edge: 'presentation', public: 'presentation',
    application: 'application', app: 'application', service: 'application', backend: 'application',
    data: 'data', storage: 'data', database: 'data',
    utility: 'utility', ops: 'utility', operations: 'utility', shared: 'utility', platform: 'utility', management: 'utility'
  };
  const KIND = {
    product_component: { label: 'Product component', short: 'component', c: '--dx-k-prod', icon: 'box' },
    runtime_service: { label: 'Runtime service', short: 'runtime', c: '--dx-k-run', icon: 'cpu' },
    data_store_service: { label: 'Data store', short: 'data store', c: '--dx-k-data', icon: 'db' },
    data_component: { label: 'Data component', short: 'data', c: '--dx-k-data', icon: 'table' },
    network_service: { label: 'Network service', short: 'network', c: '--dx-k-net', icon: 'globe' },
    ai_gateway: { label: 'AI gateway', short: 'ai gateway', c: '--dx-k-net', icon: 'globe' },
    host: { label: 'Host', short: 'host', c: '--dx-k-host', icon: 'monitor' },
    technology_component: { label: 'Technology component', short: 'technology', c: '--dx-k-host', icon: 'doc' }
  };
  const KIND_OTHER = { label: 'Object', short: 'object', c: '--dx-k-other', icon: 'box' };
  const kindOf = t => KIND[t] || KIND_OTHER;
  const LIFE = {
    preferred: { label: 'Preferred', cls: 'good', c: '--dx-good' },
    candidate: { label: 'Candidate', cls: 'warn', c: '--dx-warn' },
    'existing-only': { label: 'Existing only', cls: '', c: '--dx-k-prod' },
    deprecated: { label: 'Deprecated', cls: 'bad', c: '--dx-bad' },
    retired: { label: 'Retired', cls: '', c: '--dx-ink-3' },
    unset: { label: 'Unclassified', cls: '', c: '--dx-ink-3' }
  };
  const LIFE_ORDER = ['preferred', 'candidate', 'existing-only', 'deprecated', 'retired'];
  const lifeOf = o => (o && LIFE[o.lifecycleStatus]) ? o.lifecycleStatus : 'unset';
  const FAMS = [
    { k: 'mesh', l: 'Service mesh (mTLS)', c: '--dx-p-mesh', t: /mesh|envoy|istio|linkerd|mtls/i },
    { k: 'grpc', l: 'gRPC', c: '--dx-p-grpc', t: /grpc|http\/2/i },
    { k: 'ship', l: 'Delivery and packages', c: '--dx-p-ship', t: /argo|gitops|npm|package|artifact/i },
    { k: 'msg', l: 'Messaging and events', c: '--dx-p-msg', t: /amqp|kafka|sqs|sns|eventbridge|kinesis|pub\/?sub|mqtt|nats|queue|stream/i },
    { k: 'sql', l: 'Database and cache', c: '--dx-p-sql', t: /sql|postgres|mysql|mariadb|oracle|jdbc|odbc|tds|mongo|redis|memcache|database|dynamo|cassandra/i },
    { k: 'http', l: 'HTTP(S), REST, WebSocket', c: '--dx-p-http', t: /http|rest|soap|graphql|websocket|api/i },
    { k: 'other', l: 'Other protocols', c: '--dx-p-other', t: /./ }
  ];
  const FAM_NONE = { k: 'none', l: 'Protocol not recorded', c: '--dx-p-none' };
  const famOf = p => (p ? FAMS.find(f => f.t.test(p)) : FAM_NONE);
  const FAM_BY = {};
  FAMS.concat([FAM_NONE]).forEach(f => { FAM_BY[f.k] = f; });
  const PROV = {
    aws: '--dx-v-aws', azure: '--dx-v-azure', gcp: '--dx-v-gcp', google: '--dx-v-gcp', colocation: '--dx-v-colo', 'on-premises': '--dx-v-colo',
    'on-prem': '--dx-v-colo', datacenter: '--dx-v-colo', customer: '--dx-v-customer', saas: '--dx-v-saas', internal: '--dx-v-internal'
  };
  const TEAM_PAL = ['--dx-k-prod', '--dx-k-run', '--dx-k-data', '--dx-k-net', '--dx-accent-3', '--dx-good', '--dx-accent-2', '--dx-p-grpc', '--dx-p-ship', '--dx-p-mesh'];

  // ---------------------------------------------------------------- utils
  const RM = () => { try { return matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) { return false; } };
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const pl = (n, w, p) => n + ' ' + (n === 1 ? w : (p || w + 's'));
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const trunc = (s, n) => (!s ? '' : s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s);
  const v = name => 'var(' + name + ')';
  const _cv = document.createElement('canvas').getContext('2d');
  const _mc = {};
  function tw(t, font) { const k = font + '|' + t; if (_mc[k] != null) return _mc[k]; _cv.font = font; return (_mc[k] = _cv.measureText(t).width); }
  function clip(t, px, font) {
    if (!t) return '';
    if (tw(t, font) <= px) return t;
    let lo = 0, hi = t.length;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (tw(t.slice(0, mid) + '…', font) <= px) lo = mid; else hi = mid - 1; }
    return t.slice(0, lo).trimEnd() + '…';
  }
  const NODE_FONT = '500 12px "IBM Plex Sans", ui-sans-serif, system-ui, sans-serif';
  const HEAD_FONT = '600 13px "IBM Plex Sans", ui-sans-serif, sans-serif';
  const MONO_FONT = '400 10.5px "IBM Plex Mono", ui-monospace, monospace';
  function wrapName(t, px) {
    if (tw(t, NODE_FONT) <= px) return [t];
    const words = t.split(' ');
    let l1 = '', i = 0;
    for (; i < words.length; i++) { const nx = l1 ? l1 + ' ' + words[i] : words[i]; if (tw(nx, NODE_FONT) <= px) l1 = nx; else break; }
    if (!l1) return [clip(t, px, NODE_FONT)];
    return [l1, clip(words.slice(i).join(' '), px, NODE_FONT)];
  }

  const ICONS = {
    box: '<path d="m12 3 8 4.2v9.6L12 21l-8-4.2V7.2L12 3Z"/><path d="m4 7.2 8 4.3 8-4.3M12 11.5V21"/>',
    cpu: '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx=".8"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>',
    db: '<ellipse cx="12" cy="6" rx="7" ry="2.8"/><path d="M5 6v6c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8V6M5 12v6c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8v-6"/>',
    table: '<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M4 10h16M4 14.5h16M10 5v14"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.6 2.6 3.8 5.6 3.8 9S14.6 18.4 12 21c-2.6-2.6-3.8-5.6-3.8-9S9.4 5.6 12 3Z"/>',
    monitor: '<rect x="3.4" y="4.4" width="17.2" height="11.8" rx="1.8"/><path d="M9 20h6M12 16.2V20"/>',
    doc: '<path d="M6 2.8h8.2L18 6.6v14.6H6z"/><path d="M14 2.8v4h4M9 10h6M9 13.4h6M9 16.8h4"/>',
    search: '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>',
    plus: '<path d="M12 5v14M5 12h14"/>', minus: '<path d="M5 12h14"/>',
    fit: '<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>',
    diagram: '<rect x="3.5" y="4" width="7" height="5" rx="1.4"/><rect x="13.5" y="4" width="7" height="5" rx="1.4"/><rect x="8.5" y="15" width="7" height="5" rx="1.4"/><path d="M7 9v2.5h10V9M12 11.5V15"/>',
    layers: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>',
    list: '<path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="18" r="1"/>',
    play: '<path d="M8 5.5v13l10.5-6.5L8 5.5Z"/>', pause: '<path d="M8 5.5v13M16 5.5v13"/>',
    expand: '<path d="M7 9l5-5 5 5M7 15l5 5 5-5"/>', collapse: '<path d="M7 4l5 5 5-5M7 20l5-5 5 5"/>',
    chev: '<path d="m9 6 6 6-6 6"/>', info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    graph: '<circle cx="6" cy="6" r="2.2"/><circle cx="18" cy="8" r="2.2"/><circle cx="12" cy="18" r="2.2"/><path d="M8 6.6l7.8 1M7 8l4 8M16.8 10l-3.6 6"/>',
    pulse: '<path d="M3 12h4l2.5-6 4 12 2.5-6H21"/>'
  };
  const icon = (n, s) => '<svg class="i" viewBox="0 0 24 24" aria-hidden="true"' + (s ? ' style="width:' + s + 'px;height:' + s + 'px"' : '') + '>' + (ICONS[n] || ICONS.info) + '</svg>';
  const kglyph = t => { const k = kindOf(t); return '<span class="dx-kg" style="--kc:' + v(k.c) + '">' + icon(k.icon, 14) + '</span>'; };
  const lifePill = o => { const l = LIFE[lifeOf(o)]; return '<span class="dx-pill ' + l.cls + '"><i></i>' + esc(l.label) + '</span>'; };

  // ---------------------------------------------------------------- model
  function normTier(t) { return TIER_ALIAS[String(t || '').toLowerCase()] || null; }
  function buildModel(sdp, ctx) {
    const lookup = ctx.lookup || {};
    const targets = {};
    (ctx.targets || []).forEach(t => { if (t && t.id) targets[t.id] = t; });
    const zoneTier = {}, zoneName = {};
    (sdp.networkZones || []).forEach(z => { if (z && z.id) { zoneTier[z.id] = normTier(z.tier); zoneName[z.id] = z.name || z.id; } });
    const groups = (sdp.serviceGroups || []).map((g, gi) => {
      const items = (g.deployableObjects || []).filter(d => d && d.ref).map((d, ii) => {
        const o = lookup[d.ref] || { id: d.ref, name: d.ref, type: 'unknown' };
        const tier = normTier(d.diagramTier) || zoneTier[d.networkZone] || 'application';
        return { key: 'n' + gi + '_' + ii, ref: d.ref, o, tier, zone: d.networkZone || '', inst: d.instance || '', gi };
      });
      const ext = (g.externalInteractions || []).filter(x => x && x.type !== 'internal' && (x.name || x.ref))
        .map(x => ({ name: (x.ref && lookup[x.ref] && lookup[x.ref].name) || x.name || x.ref, note: x.notes || '' }));
      const target = g.deploymentTarget || '';
      const T = targets[target];
      return {
        gi, name: g.name || 'Service group ' + (gi + 1), target, items, ext,
        targetName: T ? (T.name || target) : target,
        provider: T ? String(T.provider || '').toLowerCase() : '',
        substrate: g.substrate && lookup[g.substrate] ? lookup[g.substrate].name : '',
        unit: g.scalingUnit || ''
      };
    });
    const gs = groups.filter(g => g.items.length);
    const refs = new Set();
    gs.forEach(g => g.items.forEach(it => refs.add(it.ref)));
    const seen = new Set();
    const E = (sdp.sdpConnections || []).map(c => ({ s: c.from, t: c.to, l: c.label || '', p: c.protocol || '', d: String(c.direction || '').toLowerCase() }))
      .filter(e => {
        const k = e.s + '|' + e.t + '|' + e.l + '|' + e.p;
        if (seen.has(k) || !refs.has(e.s) || !refs.has(e.t) || e.s === e.t) return false;
        seen.add(k);
        return true;
      });
    return { sdp, gs, E, refs, zoneName, n: refs.size, nItems: gs.reduce((a, g) => a + g.items.length, 0) };
  }
  const isAsync = d => /async|event|message|queue|publish/.test(d || '');
  const groupColor = g => (g.target ? (PROV[g.provider] || '--dx-v-internal') : '--dx-v-none');

  // ---------------------------------------------------------------- layout
  const NW = 186, NH = 46, GPAD = 14, GHEAD = 50, GGAP = 12, GCOL = 30, EXW = 180, EXH = 42;
  const tierIdx = t => { const i = TIERS.indexOf(t); return i < 0 ? 9 : i; };

  function layeredRun(nodes, edges, dir, sp) {
    // Longest-path ranking with a cycle guard, then barycentre ordering inside each rank.
    const ids = nodes.map(n => n.id), by = {};
    nodes.forEach(n => { by[n.id] = n; });
    const rank = {};
    ids.forEach(id => { rank[id] = 0; });
    const E = edges.filter(([a, b]) => a !== b && by[a] && by[b]);
    for (let it = 0; it < ids.length; it++) {
      let changed = false;
      E.forEach(([a, b]) => { if (rank[b] < rank[a] + 1 && rank[a] + 1 < ids.length) { rank[b] = rank[a] + 1; changed = true; } });
      if (!changed) break;
    }
    const ranks = [];
    ids.forEach(id => { (ranks[rank[id]] = ranks[rank[id]] || []).push(id); });
    const order = {};
    ranks.forEach(r => (r || []).forEach((id, i) => { order[id] = i; }));
    for (let pass = 0; pass < 4; pass++) {
      ranks.forEach(r => {
        if (!r) return;
        const bc = id => { const nb = E.filter(e => e[1] === id).map(e => order[e[0]]); return nb.length ? nb.reduce((a, b) => a + b, 0) / nb.length : order[id]; };
        r.sort((a, b) => bc(a) - bc(b));
        r.forEach((id, i) => { order[id] = i; });
      });
    }
    const pos = {}, H = dir === 'TB';
    let main = 0, W = 0, Hh = 0;
    ranks.forEach(r => {
      if (!r) return;
      let cross = 0, thick = 0;
      r.forEach(id => {
        const n = by[id];
        pos[id] = H ? { x: cross, y: main } : { x: main, y: cross };
        cross += (H ? n.w : n.h) + sp.ns;
        thick = Math.max(thick, H ? n.h : n.w);
      });
      main += thick + sp.rs;
    });
    nodes.forEach(n => { W = Math.max(W, pos[n.id].x + n.w); Hh = Math.max(Hh, pos[n.id].y + n.h); });
    return { pos, w: W, h: Hh };
  }
  function dagreRun(nodes, edges, dir, sp) {
    if (typeof dagre === 'undefined' || !dagre.graphlib) return layeredRun(nodes, edges, dir, sp);
    const g = new dagre.graphlib.Graph();
    g.setGraph({ rankdir: dir || 'LR', nodesep: sp.ns, ranksep: sp.rs, marginx: 0, marginy: 0 });
    g.setDefaultEdgeLabel(() => ({}));
    nodes.forEach(n => g.setNode(n.id, { width: n.w, height: n.h }));
    edges.forEach(([a, b]) => { if (a !== b) g.setEdge(a, b); });
    dagre.layout(g);
    let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    const pos = {};
    nodes.forEach(n => { const p = g.node(n.id); const x = p.x - n.w / 2, y = p.y - n.h / 2; pos[n.id] = { x, y }; x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x + n.w); y1 = Math.max(y1, y + n.h); });
    nodes.forEach(n => { pos[n.id].x -= x0; pos[n.id].y -= y0; });
    return { pos, w: x1 - x0, h: y1 - y0 };
  }
  function layoutGraph(nodes, edges, dir, sp) {
    // Lay out each connected component separately, then shelf-pack them.
    const par = {};
    nodes.forEach(n => { par[n.id] = n.id; });
    const find = x => (par[x] === x ? x : (par[x] = find(par[x])));
    edges.forEach(([a, b]) => { if (par[a] != null && par[b] != null) par[find(a)] = find(b); });
    const by = {};
    nodes.forEach(n => { (by[find(n.id)] = by[find(n.id)] || []).push(n); });
    const comps = Object.values(by).map(ns => { const ids = new Set(ns.map(n => n.id)); return { r: dagreRun(ns, edges.filter(([a, b]) => ids.has(a) && ids.has(b)), dir, sp), ns }; });
    comps.sort((a, b) => b.r.w * b.r.h - a.r.w * a.r.h);
    if (comps.length === 1) return comps[0].r;
    const area = comps.reduce((a, c) => a + (c.r.w + 40) * (c.r.h + 40), 0);
    const maxW = Math.max(comps[0].r.w, Math.sqrt(area * 1.8), 900);
    const pos = {};
    let x = 0, y = 0, rowH = 0, W = 0;
    comps.forEach(c => {
      if (x > 0 && x + c.r.w > maxW) { x = 0; y += rowH + 44; rowH = 0; }
      c.ns.forEach(n => { pos[n.id] = { x: x + c.r.pos[n.id].x, y: y + c.r.pos[n.id].y }; });
      x += c.r.w + 44; rowH = Math.max(rowH, c.r.h); W = Math.max(W, x - 44);
    });
    return { pos, w: W, h: y + rowH };
  }
  function routeEdges(list, R) {
    list.forEach(e => {
      const a = R[e.a], b = R[e.b];
      const dxg = Math.max(b.x - (a.x + a.w), a.x - (b.x + b.w)), dyg = Math.max(b.y - (a.y + a.h), a.y - (b.y + b.h));
      if (dxg >= 0 && (dyg <= 0 || dxg * 1.2 >= dyg)) { e.h = true; e.sa = b.x > a.x ? 'r' : 'l'; e.sb = e.sa === 'r' ? 'l' : 'r'; }
      else { e.h = false; e.sa = (b.y + b.h / 2) > (a.y + a.h / 2) ? 'b' : 't'; e.sb = e.sa === 'b' ? 't' : 'b'; }
    });
    const slots = {};
    list.forEach(e => { [['a', e.sa, e.b], ['b', e.sb, e.a]].forEach(([end, side, other]) => { const k = e[end] + '|' + side; (slots[k] = slots[k] || []).push({ e, end, other }); }); });
    Object.keys(slots).forEach(k => {
      const L = slots[k], parts = k.split('|'), r = R[parts[0]], side = parts[1], horiz = side === 'l' || side === 'r';
      L.sort((p, q) => { const pr = R[p.other], qr = R[q.other]; return horiz ? (pr.y + pr.h / 2) - (qr.y + qr.h / 2) : (pr.x + pr.w / 2) - (qr.x + qr.w / 2); });
      const len = horiz ? r.h : r.w, step = Math.min(9, (len - 16) / Math.max(1, L.length));
      L.forEach((it, i) => { it.e['o' + it.end] = (i - (L.length - 1) / 2) * step; });
    });
    const pt = (r, side, off) => side === 'r' ? [r.x + r.w, r.y + r.h / 2 + off] : side === 'l' ? [r.x, r.y + r.h / 2 + off] : side === 'b' ? [r.x + r.w / 2 + off, r.y + r.h] : [r.x + r.w / 2 + off, r.y];
    const f = n => n.toFixed(1);
    list.forEach(e => {
      const [sx, sy] = pt(R[e.a], e.sa, e.oa || 0), [tx, ty] = pt(R[e.b], e.sb, e.ob || 0);
      if (e.h) { const c = clamp(Math.abs(tx - sx) * 0.5, 28, 220) * (e.sa === 'r' ? 1 : -1); e.path = 'M' + f(sx) + ' ' + f(sy) + 'C' + f(sx + c) + ' ' + f(sy) + ' ' + f(tx - c) + ' ' + f(ty) + ' ' + f(tx) + ' ' + f(ty); }
      else { const c = clamp(Math.abs(ty - sy) * 0.5, 28, 220) * (e.sa === 'b' ? 1 : -1); e.path = 'M' + f(sx) + ' ' + f(sy) + 'C' + f(sx) + ' ' + f(sy + c) + ' ' + f(tx) + ' ' + f(ty - c) + ' ' + f(tx) + ' ' + f(ty); }
      e.lx = (sx + tx) / 2; e.ly = (sy + ty) / 2 - (e.h ? 6 : 0);
    });
  }
  function summarize(e) {
    const cnt = {};
    e.es.forEach(x => { const fm = famOf(x.p); cnt[fm.k] = (cnt[fm.k] || 0) + (fm.k === 'none' ? 0.5 : 1); });
    e.fam = Object.keys(cnt).sort((a, b) => cnt[b] - cnt[a])[0];
    const x = e.es[0];
    e.count = e.es.length; e.agg = e.count > 1; e.l = x.l; e.p = x.p; e.dir = x.d;
    e.lab = e.agg ? e.count + ' links' : trunc(x.p || x.l || '', 24);
    return e;
  }
  function bboxOf(rects) {
    let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    rects.forEach(r => { x0 = Math.min(x0, r.x); y0 = Math.min(y0, r.y); x1 = Math.max(x1, r.x + r.w); y1 = Math.max(y1, r.y + r.h); });
    return x0 > x1 ? { x: 0, y: 0, w: 400, h: 300 } : { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }
  function instIndex(m) {
    const inst = {};
    m.gs.forEach(g => g.items.forEach(it => (inst[it.ref] = inst[it.ref] || []).push({ key: it.key, gi: g.gi })));
    return (a, b) => {
      const A = inst[a], B = inst[b];
      if (!A || !B) return null;
      for (const x of A) for (const y of B) if (x.gi === y.gi) return [x, y];
      return [A[0], B[0]];
    };
  }
  function defaultCollapsed(m) {
    const set = new Set();
    if (m.gs.length < 2) return set;
    let vis = m.nItems;
    const order = m.gs.slice().sort((a, b) => b.items.length - a.items.length);
    for (const g of order) { if (vis <= 48) break; if (g.items.length >= 5) { set.add(g.gi); vis -= g.items.length; } }
    return set;
  }
  function layoutApp(m, collapsed) {
    const groups = m.gs.map(g => {
      const col = collapsed.has(g.gi);
      const items = g.items.slice().sort((a, b) => tierIdx(a.tier) - tierIdx(b.tier) || String(a.o.name).localeCompare(String(b.o.name)));
      const n = items.length, maxCols = n <= 2 ? n : n <= 6 ? 3 : n <= 12 ? 4 : n <= 30 ? 5 : 6;
      const rows = [];
      TIERS.forEach(t => { const L = items.filter(i => i.tier === t); for (let i = 0; i < L.length; i += maxCols) rows.push(L.slice(i, i + maxCols)); });
      let w, h;
      const nodes = [];
      if (col) { w = 256; h = GHEAD + 46; }
      else {
        const cmax = Math.max(1, ...rows.map(r => r.length));
        w = Math.max(GPAD * 2 + cmax * NW + (cmax - 1) * GCOL, 236);
        h = GHEAD + GPAD + rows.length * NH + (rows.length - 1) * GGAP + GPAD;
        rows.forEach((r, ri) => r.forEach((it, ci) => nodes.push({ key: it.key, ref: it.ref, it, o: it.o, gi: g.gi, lx: GPAD + ci * (NW + GCOL), ly: GHEAD + ri * (NH + GGAP), w: NW, h: NH })));
      }
      const kinds = {};
      g.items.forEach(it => { kinds[it.o.type] = (kinds[it.o.type] || 0) + 1; });
      return { g, gi: g.gi, id: 'g' + g.gi, col, w, h, nodes, kinds, n };
    });
    const gmap = {};
    groups.forEach(G => { gmap[G.gi] = G; });
    const ext = [], extBy = {};
    groups.forEach(G => G.g.ext.forEach(x => {
      let X = extBy[x.name];
      if (!X) { X = extBy[x.name] = { id: 'x' + ext.length, key: 'x' + ext.length, name: x.name, note: x.note, gis: [], w: EXW, h: EXH, isExt: true }; ext.push(X); }
      if (!X.gis.includes(G.gi)) X.gis.push(G.gi);
    }));
    const pick = instIndex(m);
    const gEdges = new Set(), pairs = [];
    m.E.forEach(e => { const p = pick(e.s, e.t); if (!p) return; const [a, b] = p; if (a.gi !== b.gi) { const k = a.gi + '>' + b.gi; if (!gEdges.has(k)) { gEdges.add(k); pairs.push(['g' + a.gi, 'g' + b.gi]); } } });
    ext.forEach(X => X.gis.forEach(gi => pairs.push(['g' + gi, X.id])));
    const lay = layoutGraph(groups.map(G => ({ id: G.id, w: G.w, h: G.h })).concat(ext.map(X => ({ id: X.id, w: X.w, h: X.h }))), pairs, 'LR', { ns: 34, rs: 96 });
    groups.forEach(G => { const p = lay.pos[G.id]; G.x = p.x; G.y = p.y; G.nodes.forEach(n => { n.x = G.x + n.lx; n.y = G.y + n.ly; }); });
    ext.forEach(X => { const p = lay.pos[X.id]; X.x = p.x; X.y = p.y; });
    const R = {};
    groups.forEach(G => { R[G.id] = G; G.nodes.forEach(n => { R[n.key] = n; }); });
    ext.forEach(X => { R[X.id] = X; });
    const emap = new Map();
    m.E.forEach(e => {
      const p = pick(e.s, e.t); if (!p) return;
      const [a, b] = p, ga = gmap[a.gi], gb = gmap[b.gi];
      const A = ga.col ? ga.id : a.key, B = gb.col ? gb.id : b.key;
      if (A === B) return;
      const k = A + '>' + B;
      let o = emap.get(k);
      if (!o) { o = { id: 'e' + emap.size, a: A, b: B, es: [] }; emap.set(k, o); }
      o.es.push(e);
    });
    ext.forEach(X => X.gis.forEach(gi => { emap.set('x' + X.id + '_' + gi, { id: 'e' + emap.size, a: 'g' + gi, b: X.id, es: [{ s: '', t: '', l: 'interacts with', p: '', d: 'external' }], ext: true }); }));
    const edges = [...emap.values()].map(summarize);
    routeEdges(edges, R);
    return { groups, ext, nodes: groups.flatMap(G => G.nodes), edges, bbox: bboxOf(groups.concat(ext)), R };
  }

  // ---------------------------------------------------------------- pan / zoom
  function panZoom(wrap, g, getBox, opts) {
    const O = opts || {};
    let tf = { x: 0, y: 0, k: 1 }, anim = 0;
    const KMIN = O.minK || 0.08, KMAX = O.maxK || 3;
    const apply = () => { g.setAttribute('transform', 'translate(' + tf.x.toFixed(2) + ' ' + tf.y.toFixed(2) + ') scale(' + tf.k.toFixed(4) + ')'); wrap.classList.toggle('lod', tf.k < 0.55); };
    const set = t => { tf = t; apply(); };
    const go = (t, ms) => {
      cancelAnimationFrame(anim);
      if (!ms || RM()) { set(t); return; }
      const a = Object.assign({}, tf), t0 = performance.now();
      const step = now => { const p = Math.min(1, (now - t0) / ms), e = 1 - Math.pow(1 - p, 3); set({ x: a.x + (t.x - a.x) * e, y: a.y + (t.y - a.y) * e, k: a.k + (t.k - a.k) * e }); if (p < 1) anim = requestAnimationFrame(step); };
      anim = requestAnimationFrame(step);
    };
    const fitT = () => {
      const b = getBox(), r = wrap.getBoundingClientRect();
      if (!r.width || !b) return null;
      const pad = 44, k = clamp(Math.min((r.width - pad * 2) / b.w, (r.height - pad * 2) / b.h), 0.1, 1.15);
      return { k, x: (r.width - b.w * k) / 2 - b.x * k, y: (r.height - b.h * k) / 2 - b.y * k };
    };
    const api = {
      fit: ms => { const t = fitT(); if (t) go(t, ms); },
      zoom: f => { const r = wrap.getBoundingClientRect(), k = clamp(tf.k * f, KMIN, KMAX), s = k / tf.k, mx = r.width / 2, my = r.height / 2; go({ k, x: mx - (mx - tf.x) * s, y: my - (my - tf.y) * s }, 220); },
      focus: (x, y, k) => { const r = wrap.getBoundingClientRect(), kk = k || Math.max(tf.k, 0.9); go({ k: kk, x: r.width / 2 - x * kk, y: r.height / 2 - y * kk }, 450); },
      get: () => tf, set
    };
    const pts = new Map();
    let pan = null, pinch = null, moved = false;
    wrap.addEventListener('wheel', e => {
      e.preventDefault();
      const r = wrap.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
      const k = clamp(tf.k * Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0016)), KMIN, KMAX), s = k / tf.k;
      cancelAnimationFrame(anim);
      set({ k, x: mx - (mx - tf.x) * s, y: my - (my - tf.y) * s });
    }, { passive: false });
    wrap.addEventListener('pointerdown', e => {
      if (e.target.closest && e.target.closest('.dx-panel,button,input,select,summary')) return;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pts.size === 1) { pan = { sx: e.clientX, sy: e.clientY, ox: tf.x, oy: tf.y, id: e.pointerId }; moved = false; cancelAnimationFrame(anim); }
      else if (pts.size === 2) { const [a, b] = [...pts.values()]; pinch = { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, k: tf.k, cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2, ox: tf.x, oy: tf.y }; pan = null; }
    });
    wrap.addEventListener('pointermove', e => {
      if (!pts.has(e.pointerId)) return;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pinch && pts.size >= 2) {
        const [a, b] = [...pts.values()], d = Math.hypot(a.x - b.x, a.y - b.y), r = wrap.getBoundingClientRect();
        const k = clamp(pinch.k * d / pinch.d, KMIN, KMAX), s = k / pinch.k, cx = pinch.cx - r.left, cy = pinch.cy - r.top;
        set({ k, x: cx - (cx - pinch.ox) * s, y: cy - (cy - pinch.oy) * s });
        return;
      }
      if (pan && e.pointerId === pan.id) {
        const dx = e.clientX - pan.sx, dy = e.clientY - pan.sy;
        if (!moved && Math.abs(dx) + Math.abs(dy) > 5) { moved = true; wrap.classList.add('panning'); try { wrap.setPointerCapture(e.pointerId); } catch (_) { /* ignore */ } }
        if (moved) set({ k: tf.k, x: pan.ox + dx, y: pan.oy + dy });
      }
    });
    const up = e => { pts.delete(e.pointerId); if (pts.size < 2) pinch = null; if (pts.size === 0) { pan = null; wrap.classList.remove('panning'); } };
    wrap.addEventListener('pointerup', up);
    wrap.addEventListener('pointercancel', up);
    // A click right after a drag must not open the node under the pointer.
    wrap.addEventListener('click', e => { if (moved) { e.stopPropagation(); e.preventDefault(); moved = false; } }, true);
    return api;
  }

  // ---------------------------------------------------------------- application view
  function colorOfNode(nd, colorBy, teams) {
    const o = nd.o;
    if (colorBy === 'life') return LIFE[lifeOf(o)].c;
    if (colorBy === 'team') return TEAM_PAL[(teams[(o.owner && o.owner.team) || '~'] || 0) % TEAM_PAL.length];
    if (colorBy === 'tier') return TIER_C[nd.it.tier] || '--dx-ink-3';
    return kindOf(o.type).c;
  }
  function markers(prefix, size) {
    return FAMS.concat([FAM_NONE]).map(f => '<marker id="' + prefix + f.k + '" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="' + size + '" markerHeight="' + size + '" orient="auto-start-reverse"><path d="M1 1.5 L9 5 L1 8.5 z" fill="' + v(f.c) + '"/></marker>').join('');
  }
  let UID = 0;

  function AppView(host, m, ctx) {
    const st = { mode: (typeof innerWidth === 'number' && innerWidth < 560) ? 'list' : 'diagram', collapsed: defaultCollapsed(m), q: '', animate: !RM(), labels: m.E.length > 0 && m.E.length <= 40, colorBy: 'kind' };
    const mid = 'dx' + (++UID) + '-';
    let lay = null, pz = null, matches = [], mi = 0;
    host.innerHTML = '<div class="dx-wrap"><div class="dx-bar"></div><div class="dx-body"></div></div><div class="dx-foot"></div>';
    const bar = host.querySelector('.dx-bar'), body = host.querySelector('.dx-body'), foot = host.querySelector('.dx-foot');

    function barMarkup() {
      const seg = '<div class="dx-seg" role="group" aria-label="Diagram or list"><button data-mode="diagram" aria-pressed="' + (st.mode === 'diagram') + '">' + icon('diagram', 14) + 'Diagram</button><button data-mode="list" aria-pressed="' + (st.mode === 'list') + '">' + icon('list', 14) + 'List</button></div>';
      if (st.mode === 'list') return seg + '<span class="sp"></span><span class="muted" style="font-size:12.5px">Every component with its outgoing relationships.</span>';
      const allOpen = st.collapsed.size === 0;
      return seg
        + '<label class="dx-field">' + icon('search', 15) + '<input data-q value="' + esc(st.q) + '" placeholder="Find in diagram" aria-label="Find a component in the diagram"><span class="muted num" data-qn style="font-size:11px"></span></label>'
        + '<label class="cb">Color by<select class="dx-sel" data-color aria-label="Color nodes by">' + [['kind', 'Kind'], ['tier', 'Tier'], ['life', 'Lifecycle'], ['team', 'Owner']].map(([k, l]) => '<option value="' + k + '"' + (st.colorBy === k ? ' selected' : '') + '>' + l + '</option>').join('') + '</select></label>'
        + '<span class="sp"></span>'
        + (m.gs.length > 1 ? '<button class="dx-btn" data-all>' + icon(allOpen ? 'collapse' : 'expand', 14) + (allOpen ? 'Collapse all' : 'Expand all') + '</button>' : '')
        + (m.E.length ? '<button class="dx-btn" data-labels aria-pressed="' + st.labels + '">Edge labels</button>' : '')
        + '<button class="dx-btn" data-anim aria-pressed="' + st.animate + '">' + icon(st.animate ? 'pause' : 'play', 13) + 'Flow</button>';
    }
    function drawBar() {
      bar.innerHTML = barMarkup();
      const qi = bar.querySelector('[data-q]');
      if (qi) {
        qi.addEventListener('input', () => onSearch(qi.value));
        qi.addEventListener('keydown', e => { if (e.key === 'Enter' && matches.length && pz) { const n = matches[mi % matches.length]; pz.focus(n.x + n.w / 2, n.y + n.h / 2, 1.1); mi++; } });
      }
    }
    bar.addEventListener('click', e => {
      const b = e.target.closest('button'); if (!b) return;
      if (b.dataset.mode) { if (st.mode !== b.dataset.mode) { st.mode = b.dataset.mode; drawBar(); drawBody(true); } }
      else if ('all' in b.dataset) { st.collapsed = st.collapsed.size === 0 ? new Set(m.gs.map(g => g.gi)) : new Set(); drawBar(); drawBody(true); }
      else if ('labels' in b.dataset) { st.labels = !st.labels; b.setAttribute('aria-pressed', st.labels); canvasClasses(); }
      else if ('anim' in b.dataset) { st.animate = !st.animate; drawBar(); canvasClasses(); }
    });
    bar.addEventListener('change', e => { if (e.target.matches('[data-color]')) { st.colorBy = e.target.value; drawBody(false); } });

    function onSearch(val) {
      st.q = val; mi = 0;
      const t = val.trim().toLowerCase();
      if (t) {
        const hit = new Set();
        m.gs.forEach(g => { if (st.collapsed.has(g.gi) && g.items.some(it => String(it.o.name).toLowerCase().includes(t))) hit.add(g.gi); });
        if (hit.size) { hit.forEach(x => st.collapsed.delete(x)); drawBody(true); return; }
      }
      markMatches();
    }
    function markMatches() {
      const t = st.q.trim().toLowerCase();
      matches = t && lay ? lay.nodes.filter(n => String(n.o.name).toLowerCase().includes(t) || String(n.o.description || '').toLowerCase().includes(t)) : [];
      const set = new Set(matches.map(n => n.key));
      body.querySelectorAll('.dn[data-k]').forEach(el => el.classList.toggle('m', set.has(el.dataset.k)));
      const c = body.querySelector('.dx-canvas'); if (c) c.classList.toggle('sq', !!t);
      const qn = bar.querySelector('[data-qn]'); if (qn) qn.textContent = t ? String(matches.length) : '';
    }
    function canvasClasses() {
      const c = body.querySelector('.dx-canvas'); if (!c) return;
      c.classList.toggle('labels', st.labels);
      c.classList.toggle('noanim', !st.animate);
      c.classList.toggle('many', !!(lay && lay.edges.length > 70));
    }

    function svgMarkup() {
      const teams = {};
      [...new Set(lay.nodes.map(n => (n.o.owner && n.o.owner.team) || '~'))].sort().forEach((x, i) => { teams[x] = i; });
      const groupEls = lay.groups.map(G => {
        const gc = groupColor(G.g), und = !G.g.target;
        const sub = (und ? 'deployment target not recorded' : G.g.targetName) + (G.g.substrate ? ' · on ' + G.g.substrate : '');
        const kinds = G.col ? '<g transform="translate(14 ' + (GHEAD + 4) + ')"><text class="gcnt" x="0" y="16">' + esc(pl(G.n, 'component')) + '</text>' + Object.keys(G.kinds).map((k, i) => '<g transform="translate(' + (112 + i * 38) + ' 12)"><circle r="4" fill="' + v(kindOf(k).c) + '"/><text class="gcnt" x="8" y="4">' + G.kinds[k] + '</text></g>').join('') + '</g>' : '';
        return '<g class="gbox' + (G.col ? ' col' : '') + (und ? ' und' : '') + '" data-gk="' + G.id + '" transform="translate(' + G.x + ' ' + G.y + ')" style="--gc:' + v(gc) + '">'
          + '<rect class="gb" width="' + G.w + '" height="' + G.h + '" rx="14"/>'
          + '<path d="M14 0.8H' + (G.w - 14) + '" stroke="' + v(gc) + '" stroke-width="2.4" stroke-linecap="round" fill="none"/>'
          + '<text class="gname" x="14" y="23">' + esc(clip(G.g.name, G.w - 70, HEAD_FONT)) + '</text>'
          + '<text class="gsub" x="14" y="39">' + esc(clip(sub, G.w - 60, MONO_FONT)) + '</text>'
          + '<g class="gbtn" data-gtoggle="' + G.gi + '" tabindex="0" role="button" aria-expanded="' + !G.col + '" aria-label="' + (G.col ? 'Expand ' : 'Collapse ') + esc(G.g.name) + '" transform="translate(' + (G.w - 38) + ' 8)"><rect width="28" height="28" rx="8"/><path d="' + (G.col ? 'M9 12l5 5 5-5' : 'M9 16l5-5 5 5') + '"/></g>'
          + kinds + '</g>';
      }).join('');
      const extEls = lay.ext.map(X => '<g class="dn ext" data-k="' + X.id + '" transform="translate(' + X.x + ' ' + X.y + ')" style="--nc:var(--dx-ink-3)" role="img" aria-label="' + esc(X.name) + ', external system"><rect class="bg" width="' + X.w + '" height="' + X.h + '" rx="10"/><text class="nm" x="12" y="18">' + esc(clip(X.name, X.w - 24, NODE_FONT)) + '</text><text class="sb" x="12" y="32">external system</text></g>').join('');
      const edgeEls = lay.edges.map(e => {
        const fm = e.ext ? FAM_NONE : (FAM_BY[e.fam] || FAM_NONE);
        const cls = 'e' + ((isAsync(e.dir) || e.ext) ? ' asy' : '') + (e.agg ? ' cnt' : '');
        return '<g class="' + cls + '" data-eid="' + e.id + '" style="--ec:' + v(fm.c) + '"><path class="eh" d="' + e.path + '"/><path class="eb" d="' + e.path + '" marker-end="url(#' + mid + fm.k + ')"/><path class="fl" d="' + e.path + '"/>'
          + (e.lab && !e.ext ? '<text class="el" x="' + e.lx + '" y="' + e.ly + '" text-anchor="middle">' + esc(e.lab) + '</text>' : '') + '</g>';
      }).join('');
      const nodeEls = lay.nodes.map(nd => {
        const o = nd.o, c = colorOfNode(nd, st.colorBy, teams), k = kindOf(o.type), lf = lifeOf(o);
        const lines = wrapName(String(o.name), NW - 48), two = lines.length > 1;
        const text = two
          ? '<text class="nm" x="36" y="19">' + esc(lines[0]) + '</text><text class="nm" x="36" y="33">' + esc(lines[1]) + '</text>'
          : '<text class="nm" x="36" y="21">' + esc(lines[0]) + '</text><text class="sb" x="36" y="35">' + esc(k.short + ' · ' + nd.it.tier) + '</text>';
        const dot = (lf === 'deprecated' || lf === 'candidate' || lf === 'preferred') ? '<circle class="lf" cx="' + (NW - 11) + '" cy="11" r="3.2" fill="' + v(LIFE[lf].c) + '"><title>' + LIFE[lf].label + '</title></circle>' : '';
        return '<g class="dn" data-k="' + nd.key + '" data-ref="' + esc(nd.ref) + '" transform="translate(' + nd.x + ' ' + nd.y + ')" style="--nc:' + v(c) + '" tabindex="0" role="button" aria-label="' + esc(o.name + ', ' + k.label + ', ' + nd.it.tier + ' tier, ' + LIFE[lf].label + '. Press Enter for details.') + '">'
          + '<rect class="bg" width="' + NW + '" height="' + NH + '" rx="10"/><rect class="stripe" x="0" y="9" width="3" height="' + (NH - 18) + '" rx="1.5"/>'
          + '<g class="ic" transform="translate(13 ' + (two ? 15 : 13) + ') scale(.66)">' + ICONS[k.icon] + '</g>' + text + dot + '</g>';
      }).join('');
      const legend = legendMarkup(teams);
      return { svg: '<svg class="dx-svg" role="group" aria-label="Application diagram of ' + esc(m.sdp.name || '') + '"><defs>' + markers(mid, 7) + '</defs><g data-root>' + groupEls + extEls + edgeEls + nodeEls + '</g></svg>', legend };
    }
    function legendMarkup(teams) {
      const kinds = [...new Set(lay.nodes.map(n => n.o.type))];
      const fams = [...new Set(lay.edges.filter(e => !e.ext).map(e => e.fam))];
      const sq = (c, l) => '<div><span class="sq" style="--c:' + v(c) + '"></span>' + esc(l) + '</div>';
      let main;
      if (st.colorBy === 'kind') main = '<b>Component kind</b>' + kinds.map(k => sq(kindOf(k).c, kindOf(k).label)).join('');
      else if (st.colorBy === 'life') main = '<b>Lifecycle</b>' + LIFE_ORDER.concat(['unset']).map(l => sq(LIFE[l].c, LIFE[l].label)).join('');
      else if (st.colorBy === 'tier') main = '<b>Tier</b>' + TIERS.map(t => sq(TIER_C[t], TIER_L[t])).join('');
      else main = '<b>Owner</b>' + Object.keys(teams).slice(0, 8).map(t => sq(TEAM_PAL[teams[t] % TEAM_PAL.length], t === '~' ? 'Unassigned' : t)).join('');
      const hasAsy = lay.edges.some(e => isAsync(e.dir));
      return '<details class="dx-panel dx-leg"><summary>Legend</summary>' + main
        + (fams.length ? '<div class="hr"></div><b>Protocol</b>' + fams.map(k => '<div><span class="sw" style="--c:' + v(FAM_BY[k].c) + '"></span>' + esc(FAM_BY[k].l) + '</div>').join('') : '')
        + ((lay.ext.length || hasAsy) ? '<div class="hr"></div>' : '')
        + (lay.ext.length ? '<div><span class="sq" style="background:transparent;border:1.5px dashed var(--dx-ink-3)"></span>External system</div>' : '')
        + (hasAsy ? '<div><span class="sw" style="background:repeating-linear-gradient(90deg,var(--dx-ink-3) 0 4px,transparent 4px 7px)"></span>Asynchronous or event</div>' : '')
        + '</details>';
    }

    function drawBody(relayout) {
      if (st.mode === 'list') { pz = null; body.innerHTML = listMarkup(); foot.textContent = ''; return; }
      const keep = !relayout && pz ? pz.get() : null;
      lay = layoutApp(m, st.collapsed);
      const parts = svgMarkup();
      body.innerHTML = '<div class="dx-canvas">' + parts.svg + '<div class="dx-tip" aria-hidden="true"></div>'
        + '<div class="dx-panel dx-zoom"><button data-z="in" aria-label="Zoom in">' + icon('plus') + '</button><button data-z="out" aria-label="Zoom out">' + icon('minus') + '</button><button data-z="fit" aria-label="Fit to screen">' + icon('fit') + '</button></div>'
        + parts.legend
        + (m.E.length === 0 ? '<div class="dx-panel dx-note">' + icon('info', 16) + '<span>No relationships are recorded for this pattern yet. Service groups are shown with the components they contain.</span></div>' : '<div class="dx-panel dx-hint">Drag to pan, scroll to zoom, hover to trace, click for details</div>')
        + '</div>';
      const canvas = body.querySelector('.dx-canvas');
      pz = panZoom(canvas, canvas.querySelector('[data-root]'), () => lay.bbox);
      canvasClasses();
      wireCanvas(canvas);
      if (keep) pz.set(keep);
      else { pz.fit(0); requestAnimationFrame(() => pz && pz.fit(0)); }
      markMatches();
      const nc = st.collapsed.size;
      foot.textContent = pl(m.n, 'component') + ' in ' + pl(m.gs.length, 'service group') + ', ' + pl(m.E.length, 'relationship')
        + (lay.ext.length ? ', ' + pl(lay.ext.length, 'external system') : '') + '.'
        + (nc ? ' ' + nc + ' large ' + (nc > 1 ? 'groups are' : 'group is') + ' collapsed to keep the diagram readable; use the chevron on a group to open it.' : '');
    }

    function wireCanvas(canvas) {
      const svg = canvas.querySelector('svg'), tip = canvas.querySelector('.dx-tip');
      const E = { nodes: new Map(), groups: new Map(), edges: new Map() };
      svg.querySelectorAll('[data-k]').forEach(el => E.nodes.set(el.dataset.k, el));
      svg.querySelectorAll('[data-gk]').forEach(el => E.groups.set(el.dataset.gk, el));
      svg.querySelectorAll('[data-eid]').forEach(el => E.edges.set(el.dataset.eid, el));
      const byKey = new Map();
      lay.nodes.forEach(n => byKey.set(n.key, n));
      lay.ext.forEach(x => byKey.set(x.id, x));
      const edgeById = new Map(lay.edges.map(e => [e.id, e]));
      const adj = new Map();
      const ga = k => { let x = adj.get(k); if (!x) { x = { nodes: new Set(), edges: [] }; adj.set(k, x); } return x; };
      lay.edges.forEach(e => { ga(e.a).nodes.add(e.b); ga(e.a).edges.push(e.id); ga(e.b).nodes.add(e.a); ga(e.b).edges.push(e.id); });
      const H = { key: null, list: [] };
      const clear = () => { H.list.forEach(el => el.classList.remove('on')); H.list = []; H.key = null; canvas.classList.remove('hl'); };
      const add = el => { if (el) { el.classList.add('on'); H.list.push(el); } };
      const mark = k => { add(E.nodes.get(k)); add(E.groups.get(k)); const n = byKey.get(k); if (n && n.gi != null) add(E.groups.get('g' + n.gi)); };
      const hover = key => {
        if (H.key === key) return;
        clear();
        if (!key) return;
        H.key = key; canvas.classList.add('hl');
        mark(key);
        const A = adj.get(key);
        if (A) { A.nodes.forEach(mark); A.edges.forEach(id => add(E.edges.get(id))); }
      };
      const showTip = (e, h) => {
        tip.innerHTML = h; tip.classList.add('show');
        const r = canvas.getBoundingClientRect();
        const x = clamp(e.clientX - r.left + 14, 8, r.width - tip.offsetWidth - 8), y = clamp(e.clientY - r.top + 16, 8, r.height - tip.offsetHeight - 8);
        tip.style.transform = 'translate(' + x + 'px,' + y + 'px)';
      };
      const hideTip = () => tip.classList.remove('show');
      const nameOf = k => { const n = byKey.get(k); if (n) return n.o ? n.o.name : n.name; const G = lay.R[k]; return G && G.g ? G.g.name : ''; };
      svg.addEventListener('pointermove', e => {
        if (e.buttons) return;
        const t = e.target.closest && e.target.closest('[data-k],[data-gk],[data-eid]');
        if (!t) { hover(null); hideTip(); return; }
        if (t.dataset.eid) {
          const ed = edgeById.get(t.dataset.eid);
          clear(); H.key = 'e:' + ed.id; canvas.classList.add('hl'); add(t);
          showTip(e, '<b>' + esc(nameOf(ed.a)) + ' → ' + esc(nameOf(ed.b)) + '</b><small>' + esc(ed.agg ? ed.count + ' relationships grouped' : (ed.l || 'relates to') + (ed.p ? ' · ' + ed.p : '')) + '</small>');
          return;
        }
        const key = t.dataset.k || t.dataset.gk;
        hover(key);
        const n = byKey.get(key);
        if (n && n.o) showTip(e, '<b>' + esc(n.o.name) + '</b><small>' + esc(kindOf(n.o.type).label + ' · ' + LIFE[lifeOf(n.o)].label + ((n.o.owner && n.o.owner.team) ? ' · ' + n.o.owner.team : '')) + '</small>');
        else if (n && n.isExt) showTip(e, '<b>' + esc(n.name) + '</b><small>External system' + (n.note ? '. ' + esc(trunc(n.note, 160)) : '') + '</small>');
        else { const G = lay.R[key]; if (G && G.g) showTip(e, '<b>' + esc(G.g.name) + '</b><small>' + esc(pl(G.n, 'component') + ' · ' + (G.g.targetName || 'target not recorded')) + '</small>'); }
      });
      svg.addEventListener('pointerleave', () => { hover(null); hideTip(); });
      const toggle = gi => { if (st.collapsed.has(gi)) st.collapsed.delete(gi); else st.collapsed.add(gi); drawBar(); drawBody(false); };
      const act = (e, keyed) => {
        const tg = e.target.closest && e.target.closest('[data-gtoggle]');
        if (tg) { if (keyed) e.preventDefault(); toggle(+tg.dataset.gtoggle); return; }
        const t = e.target.closest && e.target.closest('[data-ref]');
        if (t && ctx.open) { if (keyed) e.preventDefault(); ctx.open(t.dataset.ref); }
      };
      svg.addEventListener('click', e => act(e, false));
      svg.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') act(e, true); });
      svg.addEventListener('focusin', e => { const t = e.target.closest && e.target.closest('[data-k],[data-gk]'); if (t) hover(t.dataset.k || t.dataset.gk); });
      svg.addEventListener('focusout', () => hover(null));
      canvas.querySelector('.dx-zoom').addEventListener('click', e => {
        const b = e.target.closest('[data-z]'); if (!b || !pz) return;
        if (b.dataset.z === 'in') pz.zoom(1.3); else if (b.dataset.z === 'out') pz.zoom(0.77); else pz.fit(350);
      });
    }

    function listMarkup() {
      const nm = r => esc((ctx.lookup[r] && ctx.lookup[r].name) || r);
      return '<div class="dx-list dx-pane" role="region" aria-label="Application diagram as a list">' + m.gs.map((g, i) => {
        const rows = g.items.map(it => {
          const outs = m.E.filter(e => e.s === it.ref), ins = m.E.filter(e => e.t === it.ref);
          return '<div class="dx-lr"><button class="who" data-open="' + esc(it.ref) + '">' + kglyph(it.o.type) + '<span><b>' + esc(it.o.name) + '</b><span class="muted" style="font-size:12px">' + esc(kindOf(it.o.type).short + ' · ' + it.tier) + '</span></span></button>'
            + '<div class="out">' + (outs.length ? outs.map(e => '<button class="dx-le" style="--ec:' + v(famOf(e.p).c) + '" data-open="' + esc(e.t) + '" title="' + esc((e.l || 'calls') + (e.p ? ' · ' + e.p : '')) + '"><i></i>' + nm(e.t) + (e.p ? '<em>' + esc(trunc(e.p, 18)) + '</em>' : '') + '</button>').join('') : '<span class="muted" style="font-size:12px">No outgoing relationships</span>')
            + (ins.length ? '<span class="muted" style="font-size:12px;flex-basis:100%">Used by ' + ins.slice(0, 6).map(e => nm(e.s)).join(', ') + (ins.length > 6 ? ' and ' + (ins.length - 6) + ' more' : '') + '</span>' : '')
            + '</div></div>';
        }).join('');
        const ext = g.ext.map(x => '<div class="dx-lx"><b>External: ' + esc(x.name) + '</b>' + (x.note ? ' · ' + esc(trunc(x.note, 170)) : '') + '</div>').join('');
        return '<details class="dx-lg"' + ((i < 3 || m.gs.length <= 4) ? ' open' : '') + '><summary><span class="chev">' + icon('chev', 14) + '</span><span class="nmx">' + esc(g.name) + '</span>' + targetPill(g) + '<span class="muted num" style="font-size:12px;font-weight:500">' + esc(pl(g.items.length, 'component')) + '</span></summary>' + rows + ext + '</details>';
      }).join('') + '</div>';
    }
    body.addEventListener('click', e => { const b = e.target.closest('[data-open]'); if (b && ctx.open) ctx.open(b.dataset.open); });

    drawBar();
    drawBody(true);
    return { refit: () => pz && pz.fit(0) };
  }
  function targetPill(g) {
    if (!g.target) return '<span class="dx-pill warn">Target not recorded</span>';
    return '<span class="dx-pill pv" style="--pc:' + v(groupColor(g)) + '"><i></i>' + esc(g.targetName) + '</span>';
  }

  // ---------------------------------------------------------------- tier view
  function TierView(host, m, ctx) {
    const st = { links: true, flow: !RM(), hov: null };
    const mid = 'dxt' + (++UID) + '-';
    const pick = instIndex(m);
    const tedges = (() => {
      const map = new Map();
      m.E.forEach(e => {
        const p = pick(e.s, e.t); if (!p || p[0].key === p[1].key) return;
        const k = p[0].key + '>' + p[1].key;
        let o = map.get(k);
        if (!o) { o = { id: 't' + map.size, a: p[0].key, b: p[1].key, es: [] }; map.set(k, o); }
        o.es.push(e);
      });
      return [...map.values()].map(o => { summarize(o); o.lab = o.agg ? o.es.length + ' links' : trunc(o.es[0].p || o.es[0].l || '', 26); return o; });
    })();
    const adj = {};
    tedges.forEach(e => { (adj[e.a] = adj[e.a] || new Set()).add(e.b); (adj[e.b] = adj[e.b] || new Set()).add(e.a); });
    const fams = [...new Set(tedges.map(e => e.fam))].map(k => FAM_BY[k]).filter(Boolean);
    let ix = 0;
    const cols = TIERS.map(t => ({ t, cards: m.gs.map(g => ({ g, items: g.items.filter(i => i.tier === t) })).filter(c => c.items.length) }));
    const colsHtml = cols.map(c => {
      const cards = c.cards.length ? c.cards.map(({ g, items }) => {
        const i = ix++;
        return '<div class="dx-gcard" style="--i:' + Math.min(i, 24) + '"><div class="dx-gcard-h"><b>' + esc(g.name) + '</b><div class="row">' + targetPill(g) + (g.unit ? '<span class="dx-pill acc">' + esc(g.unit) + '</span>' : '') + (g.substrate ? '<span class="dx-pill">on ' + esc(g.substrate) + '</span>' : '') + '</div></div>'
          + items.map(it => '<button class="dx-ti" data-ik="' + it.key + '" data-open="' + esc(it.ref) + '">' + kglyph(it.o.type) + '<span class="tt"><b>' + esc(it.o.name) + '</b><small>' + lifePill(it.o) + (it.zone ? '<span class="dx-ztag" title="Network zone">' + esc(m.zoneName[it.zone] || it.zone) + '</span>' : '') + (it.inst ? '<span style="font-family:var(--dx-mono)">' + esc(trunc(it.inst, 34)) + '</span>' : '') + '</small></span></button>').join('')
          + '</div>';
      }).join('') : '<div class="dx-empty">No ' + c.t + ' services.</div>';
      const n = c.cards.reduce((a, x) => a + x.items.length, 0);
      return '<section class="dx-tcol" style="--tc:' + v(TIER_C[c.t]) + '" aria-label="' + TIER_L[c.t] + ' tier"><div class="dx-tcol-h"><i></i>' + TIER_L[c.t] + '<span class="n">' + esc(pl(n, 'component')) + '</span></div>' + cards + '</section>';
    }).join('');
    host.innerHTML = '<div class="dx-pane"><div class="dx-units" role="group" aria-label="Diagram options">'
      + '<button class="dx-btn" data-links aria-pressed="true">' + icon('graph', 14) + 'Connectors <span class="muted num">' + tedges.length + '</span></button>'
      + '<button class="dx-btn" data-flow aria-pressed="' + st.flow + '">' + icon('pulse', 14) + 'Flow</button></div>'
      + (fams.length ? '<div class="dx-legend" style="margin:-2px 0 12px">' + fams.map(f => '<span><i class="sw" style="--c:' + v(f.c) + '"></i>' + esc(f.l) + '</span>').join('') + '<span class="muted">Hover a component to trace its connections. Dashed lines are asynchronous.</span></div>' : '')
      + (!tedges.length ? '<div class="dx-empty" style="margin-bottom:12px">No relationships are recorded between these components, so there are no connectors to draw.</div>' : '')
      + '<div class="dx-topo-wrap"><div class="dx-topo' + (tedges.length ? ' wl' : '') + '">' + colsHtml + '</div><svg class="dx-tlinks" aria-hidden="true"></svg></div></div>';
    const wrap = host.querySelector('.dx-topo-wrap'), svg = host.querySelector('.dx-tlinks');
    const btnLinks = host.querySelector('[data-links]'), btnFlow = host.querySelector('[data-flow]');

    function draw() {
      if (!st.links || !tedges.length || !wrap.isConnected) { svg.innerHTML = ''; return; }
      const wr = wrap.getBoundingClientRect();
      if (!wr.width) return;
      const R = {};
      wrap.querySelectorAll('[data-ik]').forEach(el => { const r = el.getBoundingClientRect(); R[el.dataset.ik] = { x: r.left - wr.left, y: r.top - wr.top, w: r.width, h: r.height }; });
      const list = tedges.filter(e => R[e.a] && R[e.b]).map(e => Object.assign({}, e));
      list.forEach(e => { const a = R[e.a], b = R[e.b]; if (b.x >= a.x + a.w - 8) { e.sa = 'r'; e.sb = 'l'; } else if (b.x + b.w <= a.x + 8) { e.sa = 'l'; e.sb = 'r'; } else { e.sa = 'r'; e.sb = 'r'; e.loop = true; } });
      const slots = {};
      list.forEach(e => { [['a', e.sa, e.b], ['b', e.sb, e.a]].forEach(([end, side, other]) => { const k = e[end] + '|' + side; (slots[k] = slots[k] || []).push({ e, end, other }); }); });
      Object.keys(slots).forEach(k => { const L = slots[k], r = R[k.split('|')[0]]; L.sort((p, q) => R[p.other].y - R[q.other].y); const step = Math.min(7, Math.max(2, (r.h - 14) / Math.max(1, L.length))); L.forEach((it, i) => { it.e['o' + it.end] = (i - (L.length - 1) / 2) * step; }); });
      const f = n => n.toFixed(1);
      const html = list.map(e => {
        const a = R[e.a], b = R[e.b];
        const sx = e.sa === 'r' ? a.x + a.w : a.x, sy = a.y + a.h / 2 + (e.oa || 0), tx = e.sb === 'r' ? b.x + b.w : b.x, ty = b.y + b.h / 2 + (e.ob || 0);
        let path, lx, ly;
        if (e.loop) { const L = 26 + Math.min(60, Math.abs(ty - sy) * 0.12); path = 'M' + f(sx) + ' ' + f(sy) + 'C' + f(sx + L) + ' ' + f(sy) + ' ' + f(tx + L) + ' ' + f(ty) + ' ' + f(tx) + ' ' + f(ty); lx = Math.max(sx, tx) + L * 0.75; ly = (sy + ty) / 2; }
        else { const c = clamp(Math.abs(tx - sx) * 0.5, 24, 200) * (e.sa === 'r' ? 1 : -1); path = 'M' + f(sx) + ' ' + f(sy) + 'C' + f(sx + c) + ' ' + f(sy) + ' ' + f(tx - c) + ' ' + f(ty) + ' ' + f(tx) + ' ' + f(ty); lx = (sx + tx) / 2; ly = (sy + ty) / 2 - 6; }
        const fm = FAM_BY[e.fam] || FAM_NONE;
        const s0 = ctx.lookup[e.es[0].s], t0 = ctx.lookup[e.es[0].t];
        return '<g class="e' + (isAsync(e.dir) ? ' asy' : '') + (e.agg ? ' cnt' : '') + '" data-a="' + e.a + '" data-b="' + e.b + '" style="--ec:' + v(fm.c) + '"><path class="eb" d="' + path + '" marker-end="url(#' + mid + fm.k + ')"><title>' + esc((s0 ? s0.name : '') + ' to ' + (t0 ? t0.name : '') + (e.p ? ', ' + e.p : '')) + '</title></path><path class="fl" d="' + path + '"/><circle cx="' + f(sx) + '" cy="' + f(sy) + '" r="2.6" fill="' + v(fm.c) + '"/>'
          + (e.lab ? '<text class="el" x="' + f(lx) + '" y="' + f(ly) + '" text-anchor="middle" style="display:none">' + esc(e.lab) + '</text>' : '') + '</g>';
      }).join('');
      svg.setAttribute('width', wr.width); svg.setAttribute('height', wr.height);
      svg.innerHTML = '<defs>' + markers(mid, 6) + '</defs>' + html;
      svg.classList.toggle('many', tedges.length > 60);
      svg.classList.toggle('noflow', !st.flow);
      applyHover();
    }
    function applyHover() {
      const h = st.links ? st.hov : null;
      wrap.classList.toggle('hl', !!h);
      svg.classList.toggle('hl', !!h);
      wrap.querySelectorAll('[data-ik]').forEach(el => { const k = el.dataset.ik; el.classList.toggle('self', h === k); el.classList.toggle('rel', !!(h && h !== k && adj[h] && adj[h].has(k))); });
      svg.querySelectorAll('g.e').forEach(g => { const on = !!h && (g.dataset.a === h || g.dataset.b === h); g.classList.toggle('on', on); const t = g.querySelector('text'); if (t) t.style.display = on ? '' : 'none'; });
    }
    wrap.addEventListener('pointerover', e => { const t = e.target.closest('[data-ik]'); const k = t ? t.dataset.ik : null; if (k !== st.hov) { st.hov = k; applyHover(); } });
    wrap.addEventListener('pointerleave', () => { st.hov = null; applyHover(); });
    wrap.addEventListener('focusin', e => { const t = e.target.closest('[data-ik]'); st.hov = t ? t.dataset.ik : null; applyHover(); });
    wrap.addEventListener('focusout', () => { st.hov = null; applyHover(); });
    wrap.addEventListener('click', e => { const b = e.target.closest('[data-open]'); if (b && ctx.open) ctx.open(b.dataset.open); });
    btnLinks.addEventListener('click', () => { st.links = !st.links; btnLinks.setAttribute('aria-pressed', st.links); btnFlow.disabled = !st.links; draw(); });
    btnFlow.addEventListener('click', () => { st.flow = !st.flow; btnFlow.setAttribute('aria-pressed', st.flow); svg.classList.toggle('noflow', !st.flow); });
    let raf = 0;
    const schedule = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(draw); };
    let ro = null;
    if (typeof ResizeObserver !== 'undefined') { ro = new ResizeObserver(() => { if (!wrap.isConnected) { ro.disconnect(); return; } schedule(); }); ro.observe(wrap); }
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(schedule).catch(() => {});
    // Cards rise in with a staggered animation; redraw once they have settled.
    setTimeout(schedule, 50); setTimeout(schedule, 900);
    return { refresh: schedule };
  }

  // ---------------------------------------------------------------- mount
  function mount(container, sdp, ctx) {
    ctx = Object.assign({ lookup: {}, targets: [], open: null }, ctx || {});
    const m = buildModel(sdp, ctx);
    container.classList.add('dx');
    if (!m.gs.length) {
      container.innerHTML = '<div class="dx-empty">This pattern has no service groups with deployable objects, so there is nothing to draw yet. Once its service groups list their components, the application and tier diagrams fill in automatically.</div>';
      return {};
    }
    const tabs = [
      { id: 'app', label: 'Application', icon: 'diagram', n: m.E.length },
      { id: 'tier', label: 'Tiers', icon: 'layers', n: new Set(m.gs.flatMap(g => g.items.map(it => it.tier))).size }
    ];
    container.innerHTML = '<div class="dx-tabs" role="tablist" aria-label="Diagram views">' + tabs.map((t, i) => '<button role="tab" data-tab="' + t.id + '" aria-selected="' + (i === 0) + '" tabindex="' + (i === 0 ? 0 : -1) + '">' + icon(t.icon, 15) + t.label + '<span class="n">' + t.n + '</span></button>').join('') + '<i class="ind"></i></div>'
      + '<div data-pane="app"></div><div data-pane="tier" hidden></div>';
    const tl = container.querySelector('.dx-tabs');
    const panes = { app: container.querySelector('[data-pane="app"]'), tier: container.querySelector('[data-pane="tier"]') };
    const views = { app: AppView(panes.app, m, ctx), tier: null };
    const ind = () => { const b = tl.querySelector('[aria-selected="true"]'); if (b) { tl.style.setProperty('--x', b.offsetLeft + 'px'); tl.style.setProperty('--w', b.offsetWidth + 'px'); } };
    const select = id => {
      tl.querySelectorAll('[data-tab]').forEach(b => { const on = b.dataset.tab === id; b.setAttribute('aria-selected', on); b.tabIndex = on ? 0 : -1; });
      Object.keys(panes).forEach(k => { panes[k].hidden = k !== id; });
      if (id === 'tier') { if (!views.tier) views.tier = TierView(panes.tier, m, ctx); else views.tier.refresh(); }
      else views.app.refit();
      ind();
    };
    tl.addEventListener('click', e => { const b = e.target.closest('[data-tab]'); if (b) select(b.dataset.tab); });
    tl.addEventListener('keydown', e => {
      if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
      const ids = tabs.map(t => t.id), cur = ids.indexOf(tl.querySelector('[aria-selected="true"]').dataset.tab);
      const next = ids[(cur + (e.key === 'ArrowRight' ? 1 : ids.length - 1)) % ids.length];
      e.preventDefault(); select(next); tl.querySelector('[data-tab="' + next + '"]').focus();
    });
    requestAnimationFrame(ind);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(ind).catch(() => {});
    return { select };
  }

  window.DraftSdpDiagram = { mount, _buildModel: buildModel, _layoutApp: layoutApp };
})();
