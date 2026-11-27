// Visual Builder: turn a ComfyUI template into a simple "App Mode" app.
//
// Runs inside a ComfyUI page (window.app). buildAppSpec(graph, outputNodeIds)
// picks the knobs a non-expert actually wants — prompts, the images/video/
// audio you bring, shape/size and length — and skips the engineering ones
// (models, samplers, steps, seeds, cfg). openTemplateAsApp(name, outputs, spec)
// loads the template, applies the spec (App Mode inputs + plain labels) and
// switches the page into App Mode.
(function () {
  if (window.VB) return;

  const SKIP_TYPES = /^(Note|MarkdownNote|Reroute|PrimitiveString|PrimitiveInt|PrimitiveFloat|PrimitiveBoolean)$/;
  const MEDIA = {                       // node type -> [widget name, label]
    LoadImage: ['image', 'Your image'], LoadImageMask: ['image', 'Your image'],
    LoadImageOutput: ['image', 'Your image'], LoadVideo: ['file', 'Your video'],
    LoadAudio: ['audio', 'Your audio'], Load3D: ['model_file', 'Your 3D model'],
  };
  const PROMPT = /^(text|prompt|positive|positive_prompt|prompt_text|caption|text_g|user_prompt|instruction|edit_prompt)$/i;
  const NEGATIVE = /negative/i;
  const EXTRA = {                       // widget name -> label
    lyrics: 'Lyrics', tags: 'Style (tags)', aspect_ratio: 'Shape', resolution: 'Size',
    width: 'Width', height: 'Height', length: 'Length (frames)', num_frames: 'Length (frames)',
    frames: 'Length (frames)', duration: 'Length (seconds)', seconds: 'Length (seconds)',
    upscale_by: 'Upscale by', scale_by: 'Scale by', switch: 'Let AI improve my prompt',
  };

  function label(n, w) {
    return (w.label && w.label !== w.name ? w.label : w.name) || '';
  }

  function isPromptWidget(n, w) {
    if (typeof w.value !== 'string') return false;
    if (/^(filename_prefix|format|sampler_name|scheduler)$/.test(w.name)) return false;
    const multiline = w.type === 'customtext' || (w.options && w.options.multiline);
    return PROMPT.test(w.name) || PROMPT.test(label(n, w)) || NEGATIVE.test(w.name) ||
           (multiline && !/model|path|url|json|system/i.test(w.name));
  }

  function buildAppSpec(graph, outputNodeIds) {
    const inputs = [];
    const seen = new Set();
    const add = (n, wname, text) => {
      const k = n.id + '|' + wname;
      if (seen.has(k)) return;
      seen.add(k);
      inputs.push({ node: n.id, widget: wname, label: text });
    };
    const nodes = graph.nodes.filter(n => (n.mode === 0 || n.mode === undefined) && !SKIP_TYPES.test(n.type));
    // 1) prompts (positive first, then "leave out")
    const negs = [];
    for (const n of nodes) {
      for (const w of n.widgets || []) {
        if (!isPromptWidget(n, w)) continue;
        if (NEGATIVE.test(w.name) || NEGATIVE.test(label(n, w)) || NEGATIVE.test(n.title || '')) negs.push([n, w]);
        else add(n, w.name, w.name === 'lyrics' ? 'Lyrics' : 'Describe what you want');
      }
    }
    // A primitive "string" node feeding a prompt (older templates).
    for (const n of graph.nodes) {
      if (n.type === 'PrimitiveNode' && (n.widgets || [])[0] && typeof n.widgets[0].value === 'string' &&
          /prompt|text/i.test(n.title || '')) {
        if (NEGATIVE.test(n.title)) negs.push([n, n.widgets[0]]);
        else add(n, n.widgets[0].name, 'Describe what you want');
      }
    }
    // 2) what you bring: images, video, audio, 3D
    let mediaCount = 0;
    const media = nodes.filter(n => MEDIA[n.type]);
    for (const n of media) {
      const [wname, text] = MEDIA[n.type];
      if (!(n.widgets || []).some(w => w.name === wname)) continue;
      mediaCount++;
      const custom = n.title && n.title !== n.type && !/^Load/i.test(n.title) ? n.title : null;
      add(n, wname, custom || (media.length > 1 ? text + ' ' + mediaCount : text));
    }
    for (const [n, w] of negs) add(n, w.name, 'Leave out (optional)');
    // 3) shape / size / length / music fields (a shape picker replaces raw width/height)
    const hasShape = nodes.some(m => (m.widgets || []).some(x => x.name === 'aspect_ratio'));
    for (const n of nodes) {
      for (const w of n.widgets || []) {
        if (!EXTRA[w.name]) continue;
        if ((w.name === 'width' || w.name === 'height') && hasShape) continue;
        if (w.name === 'switch' && !/refine|enhance|improve/i.test(label(n, w))) continue;
        add(n, w.name, EXTRA[w.name]);
      }
    }
    const outputs = (outputNodeIds || []).filter(id => graph.getNodeById(id));
    if (!outputs.length) {
      // Save*/Preview* nodes, and *Preview ones such as MaskPreview (background removal, segmentation).
      for (const n of nodes) if (/^(Save|Preview)|Preview$/.test(n.type)) outputs.push(n.id);
    }
    // Keep it short: nothing past 8 inputs.
    return { inputs: inputs.slice(0, 8), outputs };
  }

  function applySpec(wf, spec) {
    wf.extra = wf.extra || {};
    wf.extra.linearMode = true;
    wf.extra.linearData = {
      inputs: spec.inputs.map(i => [i.node, i.widget]),
      outputs: spec.outputs,
    };
    // Plain-English labels on the knobs App Mode shows.
    for (const i of spec.inputs) {
      const n = wf.nodes.find(x => String(x.id) === String(i.node));
      if (!n) continue;
      n.inputs = n.inputs || [];
      let slot = n.inputs.find(s => (s.widget || {}).name === i.widget);
      if (!slot) {
        slot = { name: i.widget, type: '*', widget: { name: i.widget }, link: null };
        n.inputs.push(slot);
      }
      slot.label = i.label;
    }
    return wf;
  }

  // ------------------------------------------------------------------ readiness
  // window.app exists well before ComfyUI has finished starting: its startup then
  // restores the last open workflow (a draft kept in browser storage, often the
  // previous app's ".app" draft). Loading our template before that finishes races
  // it, and the restore can land on top of ours. So "ready" means: the app and
  // canvas exist, the startup spinner is gone, the workflow store has an active
  // workflow and says its tabs are restored (newer frontends), and the graph has
  // not changed for STABLE_MS. Older frontends without those fields fall back to
  // the stability check alone. After READY_MAX_MS we carry on anyway.
  const STABLE_MS = 600, READY_MAX_MS = 60000, POLL_MS = 100;
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  function workflowStore() {
    try { return (window.app.extensionManager || {}).workflow || null; } catch (e) { return null; }
  }
  function activeWorkflow() {
    const s = workflowStore();
    try { return s ? s.activeWorkflow || null : null; } catch (e) { return null; }
  }
  function startupDone() {
    try {
      const em = window.app.extensionManager || {};
      if (em.spinner === true) return false;                 // startup (or a file drop) still loading
      const s = em.workflow;
      if (!s) return true;                                   // older frontend: rely on stability only
      if (s.tabsRestored === true) return true;              // set at the very end of startup
      if (s.tabsRestored === false) return false;
      return !!s.activeWorkflow;                             // frontends without tabsRestored
    } catch (e) {
      return true;
    }
  }
  // Changes whenever a different workflow or graph is loaded.
  function graphSig() {
    const g = window.app && window.app.graph;
    const wf = activeWorkflow();
    const nodes = g ? (g._nodes || g.nodes || []) : [];
    return [wf ? (wf.path || wf.key || wf.filename || '?') : '', g ? (g.id || '') : '', nodes.length].join('|');
  }
  async function waitStable(maxMs, needStartup) {
    const t0 = Date.now();
    let last = null, since = t0;
    while (Date.now() - t0 < maxMs) {
      const sig = graphSig();
      if (sig !== last) { last = sig; since = Date.now(); }
      else if ((!needStartup || startupDone()) && Date.now() - since >= STABLE_MS) return true;
      await sleep(POLL_MS);
    }
    return false;
  }

  async function waitReady() {
    const t0 = Date.now();
    while (!(window.app && window.app.graph && window.LiteGraph)) {
      if (Date.now() - t0 > READY_MAX_MS) return false;
      await sleep(POLL_MS);
    }
    return waitStable(Math.max(1000, READY_MAX_MS - (Date.now() - t0)), true);
  }

  // Is the page showing OUR app: App Mode on, and the active workflow is the file that
  // loadGraphData(..., "<title>.app") made, "<title>.app.json"? When that name is taken
  // ComfyUI numbers the new one, and where the number goes depends on the frontend:
  //   1.58+ (knows the ".app.json" suffix):  "<title> (2).app.json"   (filename "<title> (2)")
  //   older (suffix is just "json"):         "<title>.app (2).json"   (filename "<title>.app (2)")
  // So match the full file name, which carries the whole suffix on every version.
  function escRe(s) { return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
  function showsApp(title) {
    const g = window.app && window.app.graph;
    if (!g || !(g.extra || {}).linearMode) return false;
    const wf = activeWorkflow();
    if (!wf) return true;                                    // no workflow store: App Mode is all we can check
    const base = String(title).split('/').pop();
    let full = '';
    try {
      full = String(wf.fullFilename || String(wf.path || wf.key || '').split('/').pop() || '');
      if (!full && wf.filename) full = String(wf.filename) + '.json';   // very old: only a bare name
    } catch (e) { return false; }
    const re = new RegExp('^' + escRe(base) + '(?:\\.app(?: \\(\\d+\\))?| \\(\\d+\\)\\.app)\\.json$');
    return re.test(full);
  }

  async function fetchTemplate(name) {
    const r = await fetch('/templates/' + encodeURIComponent(name) + '.json');
    if (!r.ok) throw new Error('this ComfyUI has no template called ' + name);
    return r.text();
  }

  // Load a template, compute (or reuse) its app spec, open it in App Mode.
  async function openNow(name, outputNodeIds, spec, title) {
    title = title || name;
    await waitReady();
    const raw = await fetchTemplate(name);                   // kept as text: every load gets a fresh copy
    if (!spec || !Array.isArray(spec.inputs)) {
      await window.app.loadGraphData(JSON.parse(raw), true, false, name);
      spec = buildAppSpec(window.app.graph, outputNodeIds);
    }
    const loadApp = () => window.app.loadGraphData(applySpec(JSON.parse(raw), spec), true, true, title + '.app');
    await loadApp();
    // A restore that was already in flight can still replace it: check once things
    // settle and load the app again (once) if something else is showing.
    await waitStable(5000, false);
    if (!showsApp(title)) {
      await loadApp();
      await waitStable(5000, false);
    }
    return spec;
  }

  // One open at a time (the Suite can inject twice if the page reloads mid-load).
  let chain = Promise.resolve();
  function openTemplateAsApp(name, outputNodeIds, spec, title) {
    const p = chain.then(() => openNow(name, outputNodeIds, spec, title));
    chain = p.catch(() => {});
    return p;
  }

  // Compute specs for many templates without opening them as apps (audit).
  async function specsFor(list) {
    await waitReady();
    const res = {};
    for (const t of list) {
      try {
        const wf = JSON.parse(await fetchTemplate(t.name));
        await window.app.loadGraphData(wf, true, false, t.name);
        res[t.name] = buildAppSpec(window.app.graph, t.outputs);
      } catch (e) {
        res[t.name] = { error: String(e).slice(0, 200) };
      }
    }
    return res;
  }

  window.VB = { buildAppSpec, applySpec, openTemplateAsApp, specsFor, waitReady, showsApp };
})();
