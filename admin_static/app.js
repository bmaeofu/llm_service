'use strict';

const $ = id => document.getElementById(id);
const editor = $('editor');
const list = $('list');
const dialog = $('create');
const sections = {providers: 'Anbieter', tasks: 'Aufgaben', options: 'Optionen'};
const builtins = new Set(['chat', 'decision', 'regex', 'epg', 'plot_local']);
const localTasks = new Set(['regex', 'epg', 'plot_local']);
const protocols = {openai: 'OpenAI', ollama: 'Ollama', decisions: 'Decisions', systemone: 'SystemOne'};
const typed = api => api === 'decisions' || api === 'systemone';
const selected = {providers: '', tasks: ''};
let tab = 'providers';
let saved, config, dirty, conflict;
let issues = [];
let updates = new Map();
let paths = new WeakMap();
let observers = [];

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function group(cls, ...children) {
  const node = el('div', null, cls);
  node.append(...children);
  return node;
}
const row = (...children) => group('row', ...children);
const fields = (...children) => group('fields', ...children);
const grow = text => el('strong', text, 'grow');
const note = (text, cls) => el('p', text, cls);
function button(text, action, cls, disabled = false) {
  const node = el('button', text, cls);
  node.type = 'button';
  node.disabled = disabled;
  node.onclick = action;
  return node;
}
function details(title, ...children) {
  const node = el('details');
  node.append(el('summary', title), ...children);
  return node;
}
function watch(callback) {
  observers.push(callback);
  callback();
}
function status(text) {
  $('status').textContent = text;
  $('apply').disabled = !!conflict || (!dirty && saved.configured);
  $('discard').disabled = !dirty && !conflict;
}
function changed() {
  dirty = true;
  status(conflict ? 'Neuere Version vorhanden. Bitte neu laden.' : 'Ungespeicherte Änderungen');
  for (const refresh of observers) refresh();
}
function redraw(focus) {
  observers = [];
  changed();
  if (!conflict) issues = [];
  render(focus);
}
function wipe() {
  for (const input of document.querySelectorAll('input[type=password]')) input.value = '';
  updates.clear();
}
function reset(message) {
  wipe();
  config = structuredClone(saved.config);
  dirty = conflict = false;
  issues = [];
  $('login').hidden = true;
  $('admin').hidden = false;
  $('draft').hidden = saved.configured;
  $('revision').textContent = saved.configured ? `Revision ${saved.revision}` : 'Entwurf';
  status(message || (saved.configured ? 'Keine Änderungen' : 'Noch nicht übernommen'));
  render();
}
function signOut(message = '') {
  wipe();
  if (dialog.open) dialog.close();
  config = saved = null;
  dirty = false;
  issues = [];
  observers = [];
  tab = 'providers';
  selected.providers = selected.tasks = '';
  for (const node of [editor, list, $('errors'), $('new-fields')]) node.replaceChildren();
  $('admin').hidden = true;
  $('login').hidden = false;
  $('login-error').textContent = message;
  $('password').focus();
}
async function request(path, method = 'GET', body) {
  const response = await fetch('/api/' + path, {
    method, redirect: 'error', cache: 'no-store', mode: 'same-origin',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw {status: response.status, detail: data.detail};
  }
  if (path === 'config') return response.json();
}
async function busy(work) {
  $('admin').inert = true;
  $('login').querySelector('button').disabled = true;
  try { await work(); }
  finally {
    $('admin').inert = false;
    $('login').querySelector('button').disabled = false;
  }
}
async function load(initial = false) {
  try {
    saved = await request('config');
    reset();
  } catch (error) {
    if (error.status === 401) signOut(initial ? '' : 'Sitzung abgelaufen. Bitte erneut anmelden.');
    else if (!saved) signOut('Konfiguration nicht erreichbar. Bitte erneut anmelden.');
    else showErrors([{msg: 'Laden fehlgeschlagen. Bitte erneut versuchen.'}]);
  }
}
$('login').onsubmit = event => {
  event.preventDefault();
  busy(async () => {
    const login = request('login', 'POST', {password: $('password').value});
    $('password').value = '';
    try { await login; }
    catch (error) {
      signOut(error.status === 429 ? 'Zu viele Versuche. Bitte eine Minute warten.' : 'Anmeldung fehlgeschlagen. Passwort und Verbindung prüfen.');
      return;
    }
    await load();
  });
};
$('logout').onclick = () => {
  if (dirty && !confirm('Änderungen verwerfen und abmelden?')) return;
  busy(async () => {
    signOut('Abmeldung läuft …');
    try { await request('logout', 'POST', {}); signOut(); }
    catch { signOut('Abmeldung nicht bestätigt. Bitte alle Browserfenster schließen.'); }
  });
};
window.addEventListener('beforeunload', event => {
  if (dirty) { event.preventDefault(); event.returnValue = true; }
});
window.addEventListener('pagehide', wipe);
window.addEventListener('pageshow', event => {
  if (event.persisted) { signOut(); busy(() => load(true)); }
});
function reload() {
  if (!dirty || confirm('Ungespeicherte Änderungen verwerfen und neu laden?')) busy(() => load());
}
$('discard').onclick = () => {
  if (conflict) reload();
  else if (confirm('Alle Änderungen verwerfen?')) reset('Änderungen verworfen');
};
$('apply').onclick = () => busy(async () => {
  const secret_updates = [];
  for (const provider of config.providers) {
    for (const key of provider.keys) {
      if (updates.has(key)) secret_updates.push({provider_id: provider.id, ref: key.ref, value: updates.get(key)});
    }
  }
  status('Konfiguration wird geprüft …');
  try {
    saved = await request('config', 'PUT', {revision: saved.revision, config, secret_updates});
  } catch (error) {
    if (error.status === 401) return signOut('Sitzung abgelaufen. Bitte erneut anmelden.');
    conflict = error.status === 409;
    status('Nicht übernommen');
    if (conflict) return showErrors([{msg: 'Eine neuere Revision ist aktiv. Laden Sie sie vor dem Bearbeiten neu.'}]);
    const items = Array.isArray(error.detail) ? error.detail : [{msg: typeof error.detail === 'string' ? error.detail : 'Übernahme nicht bestätigt. Verbindung prüfen und neu laden.'}];
    showErrors(items.map(({loc = [], msg}) => {
      const path = loc.filter(part => !['body', 'config'].includes(part));
      if (!path.length && error.status === 422) return validationIssue(msg);
      if (path[0] === 'secret_updates') {
        const update = secret_updates[path[1]];
        const provider = config.providers.find(p => p.id === update?.provider_id);
        const key = provider?.keys.find(k => k.ref === update.ref);
        return {path: paths.get(key) + '.value', msg: 'API-Schlüssel prüfen.'};
      }
      return {path: path.join('.'), msg};
    }));
    return;
  }
  reset('Übernommen. Media aktualisiert die Einstellungen innerhalb von 15 Sekunden.');
});

function validationIssue(msg) {
  const id = msg.split(':', 1)[0];
  for (const p of config.providers) {
    const key = p.keys.find(k => `${p.id}/${k.ref}` === id);
    if (key) return {path: paths.get(key) + (updates.has(key) ? '.value' : '.name'), msg};
  }
  const task = config.tasks.find(t => t.id === id);
  const model = config.models.find(m => m.id === id);
  if (task && msg.includes('Modell')) return {path: `${paths.get(task)}.enabled`, msg};
  if (model) return {path: `${paths.get(model)}.${msg.includes('Schlüssel') && owner(model).keys.length ? 'key_refs' : 'model'}`, msg};
  return {msg};
}

function showErrors(items) {
  issues = items;
  render();
  requestAnimationFrame(() => $('errors').focus());
}
function summary() {
  const box = $('errors');
  box.replaceChildren();
  box.hidden = !issues.length;
  if (!issues.length) return;
  box.append(el('strong', 'Konfiguration nicht übernommen'));
  for (const {path, msg} of issues) {
    if (!path) box.append(el('div', msg));
    else box.append(button(`${path}: ${msg}`, () => {
      const [kind, index] = path.split('.');
      const obj = config[kind]?.[index];
      if (kind === 'models') {
        tab = 'providers';
        selected.providers = owner(obj)?.id;
      } else if (Object.hasOwn(sections, kind)) {
        tab = kind;
        if (obj) selected[kind] = obj.id;
      }
      render(path);
    }));
  }
  if (conflict) box.append(button('Neu laden', reload));
}
function indexPaths(obj, prefix = '') {
  paths.set(obj, prefix);
  for (const [key, value] of Object.entries(obj)) {
    if (value && typeof value === 'object') indexPaths(value, prefix ? `${prefix}.${key}` : key);
  }
}
function focusPath(path) {
  let input;
  while (path && !input) {
    input = editor.querySelector(`[data-path="${CSS.escape(path)}"]:not(:disabled)`);
    if (!input) input = editor.querySelector(`[data-path^="${CSS.escape(path)}."]:not(:disabled)`);
    path = path.split('.').slice(0, -1).join('.');
  }
  for (let parent = input?.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === 'DETAILS') parent.open = true;
  }
  (input || editor).focus();
}
function field(obj, key, title, opts = {}) {
  const checkbox = opts.type === 'checkbox';
  const label = el('label', null, checkbox ? 'check' : opts.wide ? 'wide' : '');
  const input = el(opts.choices ? 'select' : 'input');
  if (opts.choices) {
    for (const [value, text] of Object.entries(opts.choices)) input.add(new Option(text, value));
  } else {
    input.type = opts.type || 'text';
    input.autocomplete = 'off';
    if (opts.placeholder) input.placeholder = opts.placeholder;
    if (opts.min != null) input.min = opts.min;
    if (opts.max != null) input.max = opts.max;
    if (opts.step) input.step = opts.step;
  }
  input.disabled = !!opts.disabled;
  input.required = !!opts.required;
  const value = opts.get ? opts.get() : obj[key];
  if (checkbox) { input.checked = !!value; label.append(input, title); }
  else { input.value = value ?? ''; label.append(title, input); }
  const path = `${paths.get(obj)}.${key}`;
  input.dataset.path = path;
  const issue = issues.find(item => item.path === path);
  if (issue) {
    input.setAttribute('aria-invalid', 'true');
    label.append(el('small', issue.msg, 'error'));
  }
  input.oninput = () => {
    let next = checkbox ? input.checked : input.value;
    if (opts.type === 'number') next = next === '' ? null : Number(next);
    if (opts.nullable && next === '') next = null;
    if (opts.set) opts.set(next);
    else obj[key] = next;
    if (!dialog.open) changed();
  };
  if (opts.refresh) input.onchange = () => render(path);
  return label;
}
const check = (obj, key, title, opts) => field(obj, key, title, {type: 'checkbox', ...opts});
const number = (obj, key, title, opts) => field(obj, key, title, {type: 'number', min: 1, ...opts});
const choice = (obj, key, title, choices, opts) => field(obj, key, title, {choices, ...opts});
const active = obj => check(obj, 'enabled', 'Aktiv', {refresh: true});
const named = obj => field(obj, 'name', 'Name');
const byId = items => Object.fromEntries(items.map(item => [item.id, `${item.name || item.id} (${item.id})`]));
const slug = name => name.toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9_-]+/g, '-').replace(/^[^a-z]+/, '').slice(0, 63);
function unique(base, all) {
  let id = base;
  for (let i = 2; all.includes(id); i++) id = `${base.slice(0, 54)}-${i}`;
  return id;
}
function create(title, ids, add, options = {}) {
  const draft = {name: '', id: '', kind: 'chat', ...options.defaults};
  const name = field(draft, 'name', 'Name', {required: true});
  const id = field(draft, 'id', 'Feste ID', {required: true});
  const idInput = id.querySelector('input');
  let edited = false;
  idInput.addEventListener('input', () => { edited = true; });
  name.querySelector('input').addEventListener('input', () => {
    if (!edited) idInput.value = draft.id = unique(slug(draft.name) || 'eintrag', ids);
  });
  $('dialog-title').textContent = title;
  $('new-fields').replaceChildren(...(options.idOnly ? [] : [name]), id,
    note('Die ID bleibt nach dem Anlegen unverändert.'), ...(options.extra?.(draft) || []));
  $('dialog-error').textContent = '';
  dialog.querySelector('form').onsubmit = event => {
    event.preventDefault();
    if ((!options.idOnly && !draft.name.trim()) || !/^[a-z][a-z0-9_-]{0,62}$/.test(draft.id) || ids.includes(draft.id)) {
      $('dialog-error').textContent = 'Name und eindeutige ID angeben. ID: Kleinbuchstabe zuerst, danach Kleinbuchstaben, Zahlen, - oder _. Maximal 63 Zeichen.';
      return;
    }
    dialog.close();
    add(draft);
  };
  dialog.showModal();
}
$('cancel').onclick = () => dialog.close();
dialog.onclose = () => {
  $('new-fields').replaceChildren();
  dialog.querySelector('form').onsubmit = null;
};
function remove(items, obj, title, dependencies = [], after) {
  return button('Löschen', () => {
    const refs = typeof dependencies === 'function' ? dependencies() : dependencies;
    if (refs.length) {
      alert(`„${title}“ wird noch verwendet. Zuerst Zuordnungen entfernen: ${refs.join(', ')}.`);
      return;
    }
    if (!confirm(`„${title}“ wirklich löschen?`)) return;
    items.splice(items.indexOf(obj), 1);
    after?.();
    redraw('');
  }, 'danger');
}
function section(title, action) {
  return group('section row', el('h3', title, 'grow'), ...(action ? [action] : []));
}

function origin(url) {
  try {
    const value = new URL(url);
    if (/^https?:$/.test(value.protocol) && !value.username && !value.password && !value.search && !value.hash) return value.origin;
  } catch { /* The address may still be incomplete while typing. */ }
  return '';
}
const endpoints = () => config.providers.flatMap(p => p.endpoints);
const owner = model => config.providers.find(p => p.endpoints.some(e => e.id === model?.endpoint));
const endpoint = model => owner(model)?.endpoints.find(e => e.id === model.endpoint);
const modelFor = step => config.models.find(m => m.id === step.model_id);
const modelsFor = provider => config.models.filter(m => owner(m) === provider);
const assigned = model => config.tasks.filter(t => t.steps.some(s => s.model_id === model.id));
const matches = (key, ep) => key.origin === origin(ep.base_url);
const eligible = key => key.enabled && (updates.has(key) ? !!updates.get(key).trim() : key.has_secret);
const matchingRefs = ep => owner({endpoint: ep.id}).keys.filter(k => matches(k, ep) && eligible(k)).map(k => k.ref);
function projects(model) {
  const ep = endpoint(model);
  if (!model.key_refs.length && ep.api === 'ollama') return 1;
  return new Set(owner(model).keys.filter(k => model.key_refs.includes(k.ref) && matches(k, ep) && eligible(k)).map(k => k.project)).size;
}
function unavailable(model) {
  if (!owner(model).enabled) return 'Anbieter deaktiviert';
  if (!model.enabled) return 'Modell deaktiviert';
  const ep = endpoint(model);
  if (!origin(ep.base_url)) return 'Adresse prüfen';
  if (!model.model) return 'Modellkennung fehlt';
  if (owner(model).keys.some(k => model.key_refs.includes(k.ref) && !matches(k, ep))) return 'Herkunft prüfen';
  if (!projects(model)) return 'Aktiver API-Schlüssel fehlt';
  return '';
}
function listStatus(item) {
  if (!item.enabled) return 'Deaktiviert';
  if (tab === 'tasks') {
    if (!item.steps.length) return 'Keine Schritte';
    if (item.steps.every(s => unavailable(modelFor(s)))) return 'Kein nutzbares Modell';
    return item.steps.length === 1 ? '1 Schritt' : `${item.steps.length} Schritte`;
  }
  const models = modelsFor(item).filter(m => m.enabled);
  if (!models.length) return 'Keine aktiven Modelle';
  return models.map(unavailable).find(Boolean) || (models.length === 1 ? '1 aktives Modell' : `${models.length} aktive Modelle`);
}
function addItem() {
  const providers = tab === 'providers';
  create(providers ? 'Anbieter hinzufügen' : 'Aufgabe hinzufügen', config[tab].map(item => item.id), ({id, name, kind}) => {
    const item = providers ? {id, name, enabled: true, endpoints: [], keys: []} : {id, name, enabled: true, kind, params: {}, steps: []};
    config[tab].push(item);
    selected[tab] = id;
    redraw(item);
  }, {extra: d => providers ? [] : [choice(d, 'kind', 'Anfragetyp', {chat: 'Chat', decision: 'Decision (typisierte Fragen)'})]});
}
function render(focus) {
  observers = [];
  paths = new WeakMap();
  indexPaths(config);
  for (const id of Object.keys(sections)) {
    if (id === tab) $(id).setAttribute('aria-current', 'page');
    else $(id).removeAttribute('aria-current');
  }
  summary();
  list.replaceChildren();
  for (const input of editor.querySelectorAll('input[type=password]')) input.value = '';
  editor.replaceChildren();
  list.hidden = tab === 'options';
  if (list.hidden) editOptions();
  else {
    const items = config[tab];
    const current = items.find(item => item.id === selected[tab]) || items[0];
    selected[tab] = current?.id;
    list.append(el('h2', sections[tab]));
    for (const item of items) {
      const entry = button('', () => { selected[tab] = item.id; render(''); }, 'entry');
      if (item === current) entry.setAttribute('aria-current', 'true');
      const name = el('span');
      const state = el('small');
      entry.append(name, state);
      watch(() => {
        name.textContent = item.name || item.id;
        state.textContent = listStatus(item);
        state.className = item.enabled && !/^\d/.test(state.textContent) ? 'warning' : '';
      });
      list.append(entry);
    }
    list.append(button(tab === 'providers' ? 'Anbieter hinzufügen' : 'Aufgabe hinzufügen', addItem));
    if (!current) editor.append(note('Legen Sie zuerst einen Anbieter an.'));
    else if (tab === 'providers') editProvider(current);
    else editTask(current);
  }
  if (focus !== undefined) focusPath(typeof focus === 'string' ? focus : paths.get(focus));
}
for (const id of Object.keys(sections)) $(id).onclick = () => {
  tab = id;
  render();
};
$('local').onclick = () => {
  if (!confirm('Alle nicht lokalen Modelle, Aufgaben ohne aktives lokales Modell und das Bezahlmodell deaktivieren?')) return;
  for (const model of config.models) if (endpoint(model).api !== 'ollama') model.enabled = false;
  for (const task of config.tasks) {
    if (!task.steps.some(s => !unavailable(modelFor(s)))) task.enabled = false;
  }
  config.options.paid_model_id = null;
  tab = 'tasks';
  selected.tasks = 'regex';
  redraw('');
  status('Lokale Auswahl vorbereitet. Zum Aktivieren übernehmen.');
};

function editProvider(provider) {
  const {keys, endpoints: eps} = provider;
  const models = modelsFor(provider);
  const uses = models.flatMap(m => assigned(m).map(t => t.name));
  editor.append(row(el('h2', `Anbieter · ${provider.id}`, 'grow'), active(provider),
    remove(config.providers, provider, provider.name, [...new Set([...models.map(m => m.name), ...uses])],
      () => keys.forEach(key => updates.delete(key)))), named(provider));
  editor.append(section('Endpunkte', button('Endpunkt hinzufügen', () => {
    const ids = endpoints().map(e => e.id);
    create('Endpunkt hinzufügen', ids, ({id, api, base_url}) => {
      const ep = {id, api, base_url, auth: '', max_parallel: 1};
      eps.push(ep);
      redraw(ep);
    }, {
      idOnly: true, defaults: {id: unique(`${provider.id.slice(0, 52)}-api`, ids), api: 'openai'},
      extra: d => [choice(d, 'api', 'Protokoll', protocols), field(d, 'base_url', 'Basis-URL', {required: true, type: 'url'})]
    });
  })));
  if (!eps.length) editor.append(note('Fügen Sie einen Endpunkt hinzu, um Schlüssel und Modelle einzurichten.'));
  for (const ep of eps) {
    const refs = models.filter(m => m.endpoint === ep.id);
    const bound = () => keys.filter(k => matches(k, ep) && !eps.some(other => other !== ep && matches(k, other)));
    const auth = {'': 'Protokollstandard', bearer: 'Bearer'};
    if (typed(ep.api)) Object.assign(auth, {'x-goog-api-key': 'x-goog-api-key', 'x-api-key': 'x-api-key'});
    const url = field(ep, 'base_url', 'Basis-URL', {type: 'url', wide: true, placeholder: 'https://…'});
    editor.append(group('block',
      row(grow(ep.id), remove(eps, ep, ep.id, () => [...refs, ...bound()].map(o => o.name))),
      fields(choice(ep, 'api', 'Protokoll', protocols, {refresh: true, set: value => {
        ep.api = value;
        ep.auth = '';
      }}), choice(ep, 'auth', 'Authentifizierung', auth),
      number(ep, 'max_parallel', 'Parallele Anfragen'), url)));
  }
  const addKey = button('API-Schlüssel hinzufügen', () => {
    const origins = originChoices(provider);
    const refs = config.providers.flatMap(p => p.keys.map(k => k.ref));
    create('API-Schlüssel hinzufügen', refs, ({name, id, origin, project}) => {
      const key = {name, ref: id, project: project || unique(id, keys.map(k => k.project)), enabled: true, origin, has_secret: false};
      keys.push(key);
      updates.set(key, '');
      for (const model of models) {
        if (matches(key, endpoint(model)) && !model.key_refs.length && endpoint(model).api !== 'ollama') model.key_refs.push(id);
      }
      redrawKey(key);
    }, {
      defaults: {origin: Object.keys(origins)[0], project: keys[0]?.project || provider.id},
      extra: d => [choice(d, 'origin', 'Zugelassene Herkunft', origins),
        choice(d, 'project', 'Kontingent', {
          ...Object.fromEntries([...new Set([d.project, ...keys.map(k => k.project)])].map(p => [p, `Gleiches Projekt: ${p}`])),
          '': 'Eigenes Projekt'
        })]
    });
  });
  const missing = note('', 'warning');
  watch(() => {
    addKey.disabled = !eps.some(e => origin(e.base_url));
    missing.textContent = addKey.disabled ? 'Für einen Schlüssel ist eine gültige Basis-URL erforderlich.' :
      models.some(m => unavailable(m) === 'Aktiver API-Schlüssel fehlt') ? 'Aktiver API-Schlüssel fehlt. Schlüssel hinzufügen oder Modell deaktivieren.' : '';
  });
  editor.append(section('API-Schlüssel', addKey), missing,
    note('Schlüssel desselben Projekts teilen ein Kontingent. Wählen Sie unter „Modelle“ die verwendeten Schlüssel aus.'));
  if (!keys.length) editor.append(note('Keine Schlüssel hinterlegt. Ollama kann ohne Schlüssel arbeiten.'));
  for (const key of keys) editKey(provider, key, models);
  editor.append(section('Modelle', button('Modell hinzufügen', () => {
    create('Modell hinzufügen', config.models.map(m => m.id), ({id, name, endpoint: endpointId, model}) => {
      const ep = eps.find(e => e.id === endpointId);
      const local = ep.api === 'ollama';
      const entry = {id, name, model, enabled: true, endpoint: ep.id, key_refs: matchingRefs(ep),
        timeout: local ? 60 : 30, slow_timeout: local ? 60 : 90,
        ...(local ? {reasoning: 'none', keep_alive: '15m'} : {}),
        ...(typed(ep.api) ? {rpm: 190, tpm: 48000, rpd: 10000} : {})};
      config.models.push(entry);
      redraw(entry);
    }, {defaults: {endpoint: eps[0].id}, extra: d => [
      choice(d, 'endpoint', 'Endpunkt', endpointChoices(eps)), field(d, 'model', 'Modellkennung beim Anbieter', {required: true})
    ]});
  }, '', !eps.length)));
  if (!models.length) editor.append(note('Noch keine Modelle. Legen Sie für jede Modellkennung einen Eintrag an.'));
  for (const model of models) editModel(provider, model);
}
const endpointChoices = eps => Object.fromEntries(eps.map(e => [e.id, `${e.id} · ${protocols[e.api]}`]));
const originChoices = p => Object.fromEntries(p.endpoints.map(e => origin(e.base_url)).filter(Boolean).map(url => [url, url]));
function redrawKey(key) {
  redraw();
  focusPath(`${paths.get(key)}.value`);
}
function editKey(provider, key, models) {
  const refs = () => models.filter(m => m.key_refs.includes(key.ref)).map(m => m.name);
  const replacing = updates.has(key);
  const title = grow('');
  const hosts = originChoices(provider);
  const originField = choice(key, 'origin', 'Zugelassene Herkunft', {[key.origin]: key.origin, ...hosts},
    {disabled: !replacing, refresh: true, set: value => {
      key.origin = value;
      updates.set(key, '');
    }});
  const select = originField.querySelector('select');
  const warning = note('', 'warning');
  let signature;
  watch(() => {
    title.textContent = `${key.ref} · ${replacing ? 'Eingabe ausstehend' : key.has_secret ? 'Gespeichert' : 'Fehlt'}`;
    if (replacing && updates.get(key).trim()) title.textContent = `${key.ref} · Zum Speichern vorgemerkt`;
    const origins = originChoices(provider);
    const next = Object.keys(origins).join(' ');
    if (next !== signature) {
      signature = next;
      select.replaceChildren(...[...new Set([key.origin, ...Object.keys(origins)])].map(url => new Option(url, url)));
      select.value = key.origin;
    }
    warning.textContent = !origins[key.origin] ? 'Kein passender Endpunkt. Adresse korrigieren oder Schlüssel für die neue Herkunft ersetzen.' : '';
  });
  const block = group('block', row(title, active(key),
    remove(provider.keys, key, key.name, refs, () => updates.delete(key))),
    fields(named(key), field(key, 'project', 'Projekt-ID'), originField), warning);
  if (!replacing) block.append(button('Schlüssel ersetzen', () => { updates.set(key, ''); redrawKey(key); }));
  else {
    const secret = field(key, 'value', 'Neuer API-Schlüssel', {type: 'password', get: () => updates.get(key), set: value => updates.set(key, value)});
    block.append(secret, note('Bei einem Wechsel der Herkunft den Schlüssel erneut eingeben.'));
    if (key.has_secret) block.append(button('Ersetzen abbrechen', () => {
      updates.delete(key);
      key.origin = saved.config.providers.find(p => p.id === provider.id).keys.find(k => k.ref === key.ref).origin;
      redraw(key);
    }));
  }
  editor.append(block);
}
function editModel(provider, model) {
  const ep = endpoint(model);
  const refs = assigned(model).map(t => t.name);
  if (config.options.paid_model_id === model.id) refs.push('Bezahlmodell');
  const warning = note('', 'warning');
  watch(() => { warning.textContent = model.enabled && provider.enabled ? unavailable(model) : ''; });
  const block = group('block', row(grow(model.id), active(model), remove(config.models, model, model.name, refs)),
    fields(named(model), choice(model, 'endpoint', 'Endpunkt', endpointChoices(provider.endpoints), {
      refresh: true, set: value => {
        model.endpoint = value;
        model.key_refs = matchingRefs(endpoint(model));
      }
    }), field(model, 'model', 'Modellkennung beim Anbieter', {wide: true})), warning);
  const keys = group('row');
  for (const key of provider.keys) {
    const label = check(model, 'key_refs', key.name, {
      get: () => model.key_refs.includes(key.ref),
      set: selected => {
        if (selected) model.key_refs.push(key.ref);
        else model.key_refs = model.key_refs.filter(ref => ref !== key.ref);
      }
    });
    const text = label.childNodes[1];
    watch(() => {
      const valid = matches(key, endpoint(model));
      label.querySelector('input').disabled = !valid && !model.key_refs.includes(key.ref);
      text.textContent = key.name + (!valid ? ' (andere Herkunft)' : key.enabled ? '' : ' (deaktiviert)');
    });
    keys.append(label);
  }
  if (provider.keys.length) block.append(note('Zugeordnete Schlüssel'), keys);
  if (refs.length) block.append(note(`Verwendet von: ${refs.join(', ')}`));
  block.append(details('Erweiterte Einstellungen', note('Leere Kontingentfelder bedeuten unbegrenzt.'),
    fields(number(model, 'rpm', 'Anfragen / Minute'), number(model, 'tpm', 'Token / Minute'),
      number(model, 'rpd', 'Anfragen / Tag'), number(model, 'slow_timeout', 'Langes Zeitlimit (s)', {step: 'any'})),
    parameters(model, [ep.api])));
  editor.append(block);
}

const labels = {
  timeout: 'Zeitlimit (s)', temperature: 'Temperatur', max_temperature: 'Temperaturlimit',
  max_tokens: 'Ausgabe (Token)', max_output_tokens: 'Ausgabelimit (Token)', reasoning: 'Reasoning',
  num_ctx: 'Kontextfenster (Token)', keep_alive: 'Warmhaltezeit'
};
function applicable(key, apis) {
  if (key === 'timeout') return true;
  if (['num_ctx', 'keep_alive'].includes(key)) return apis.includes('ollama');
  return apis.some(api => !typed(api));
}
function effective(task, api, ...levels) {
  const values = {};
  for (const key of Object.keys(labels)) {
    if (!applicable(key, [api])) continue;
    values[key] = levels.map(level => level[key]).find(value => value != null);
  }
  values.timeout ??= api === 'ollama' ? 60 : 30;
  if (api === 'ollama') {
    values.keep_alive ??= '15m';
    values.reasoning ??= 'none';
    values.num_ctx ??= 'Modellstandard';
  }
  if (!typed(api)) {
    values.temperature ??= '0 (mit Werkzeugen 0,2)';
    values.max_temperature ??= 2;
    const limit = saved.plot_output_limits[task.id];
    if (limit) {
      values.max_output_tokens = Math.min(limit, values.max_output_tokens ?? (Number(values.num_ctx) || limit));
      values.max_tokens = Math.min(values.max_tokens ?? limit, values.max_output_tokens);
    }
    values.max_tokens ??= values.max_output_tokens ?? 'Anbieterstandard';
    values.max_output_tokens ??= 'nicht gesetzt';
    values.reasoning ??= 'Anbieterstandard';
  }
  return values;
}
function parameters(obj, apis, inherited) {
  const grid = fields();
  for (const [key, title] of Object.entries(labels)) {
    if (!applicable(key, apis)) continue;
    const options = {nullable: true, placeholder: 'Standard'};
    if (key.includes('temperature')) Object.assign(options, {min: 0, max: 2, step: 'any'});
    if (key === 'timeout') Object.assign(options, {min: 0, step: 'any'});
    const make = ['reasoning', 'keep_alive'].includes(key) ? field : number;
    const input = make(obj, key, title, options);
    if (inherited) {
      const hint = el('small');
      input.append(hint);
      watch(() => { hint.textContent = `Geerbt: ${inherited()[key]}`; });
    }
    grid.append(input);
  }
  return grid;
}
function compatible(task, model, position) {
  const api = endpoint(model).api;
  if (config.options.paid_model_id === model.id) return false;
  if (model.model === 'auto' && !(task.id === 'chat' && api === 'openai' && position > 0)) return false;
  if (localTasks.has(task.id)) return api === 'ollama';
  if (task.kind === 'chat') return !typed(api);
  return task.id === 'decision' || typed(api);
}
function available(task, position) {
  return config.models.filter(m => compatible(task, m, position) && !task.steps.some(s => s.model_id === m.id));
}
function editTask(task) {
  const {steps} = task;
  const heading = row(el('h2', `Aufgabe · ${task.id}`, 'grow'), active(task));
  if (!builtins.has(task.id)) heading.append(remove(config.tasks, task, task.name));
  const kind = task.kind === 'chat' ? 'Chat' : 'Decision';
  editor.append(heading, named(task), note(`Anfragetyp: ${kind}${localTasks.has(task.id) ? ' · Nur Ollama' : ''}`));
  const models = steps.map(modelFor);
  const apis = models.map(m => endpoint(m).api);
  const limit = saved.plot_output_limits[task.id];
  if (limit && apis.some(api => !typed(api))) {
    editor.append(note(`Plotvergleich: maximal ${limit} Ausgabetoken pro Chat-Antwort. Niedrigere Vorgaben bleiben wirksam.`));
  }
  editor.append(details('Vorgaben der Aufgabe',
    note('Leere Felder übernehmen den Modellwert. Schritte können diese Vorgaben ersetzen. Typisierte Fragen verwenden nur das Zeitlimit.'),
    parameters(task.params, apis)));
  editor.append(section('Reihenfolge'), note('Deaktivierte Modelle und Anbieter werden übersprungen.'));
  if (!steps.length) editor.append(note('Fügen Sie den ersten Schritt hinzu.'));
  if (task.enabled && models.every(unavailable)) editor.append(note('Kein nutzbares Modell. Anbieter, Schlüssel und Modell aktivieren oder Aufgabe deaktivieren.', 'warning'));
  steps.forEach((step, index) => editStep(task, step, index));
  const choices = available(task, steps.length);
  if (!choices.length) editor.append(note('Kein weiteres passendes Modell. Legen Sie unter „Anbieter“ ein Modell an.'));
  else {
    const draft = {model_id: choices[0].id};
    const select = choice(draft, 'model_id', 'Weiteres Modell', byId(choices));
    select.className = 'grow';
    select.querySelector('select').oninput = event => { draft.model_id = event.target.value; };
    editor.append(row(select, button('Schritt hinzufügen', () => {
      const step = {model_id: draft.model_id, params: {}, allow_queries: null};
      steps.push(step);
      redraw(step);
    })));
  }
}
function editStep(task, step, index) {
  const steps = task.steps;
  const model = modelFor(step);
  const api = endpoint(model).api;
  const move = offset => {
    const target = index + offset;
    [steps[index], steps[target]] = [steps[target], steps[index]];
    redraw(step);
  };
  const choices = byId([model, ...available(task, index)]);
  const select = choice(step, 'model_id', `Modell für Schritt ${index + 1}`, choices, {
    refresh: true, set: value => {
      step.model_id = value;
      const next = endpoint(modelFor(step)).api;
      for (const key of Object.keys(step.params)) if (!applicable(key, [next])) delete step.params[key];
    }
  });
  const actions = row(button('Nach oben', () => move(-1), '', index === 0 || (index === 1 && model.model === 'auto')),
    button('Nach unten', () => move(1), '', index === steps.length - 1 || (index === 0 && modelFor(steps[1]).model === 'auto')),
    remove(steps, step, `Schritt ${index + 1}: ${model.name}`));
  const reason = compatible(task, model, index) ? unavailable(model) : 'Für diese Aufgabe nicht zulässig';
  const count = projects(model);
  const route = document.createElement('div');
  route.className = 'block';
  route.append(select, note(`${owner(model).name} · ${model.model} · ${endpoint(model).base_url} · ${count} ${count === 1 ? 'Projekt' : 'Projekte'}`));
  if (reason) route.append(note(reason, 'warning'));
  if (task.id === 'chat') route.append(choice(step, 'allow_queries', 'Abfragen erlauben',
    {'': `Standard (${index === 0 ? 'Ja' : 'Nein'})`, yes: 'Ja', no: 'Nein'}, {
      get: () => step.allow_queries == null ? '' : step.allow_queries ? 'yes' : 'no',
      set: value => { step.allow_queries = value ? value === 'yes' : null; },
      disabled: !config.options.allow_queries
    }));
  const description = note('');
  watch(() => {
    const values = effective(task, api, step.params, task.params, model);
    description.textContent = 'Wirksam: ' + Object.entries(values).map(([key, value]) => `${labels[key]}: ${value}`).join(' · ');
  });
  route.append(details('Parameter des Schritts',
    parameters(step.params, [api], () => effective(task, api, task.params, model)), description), actions);
  editor.append(group('step block', el('span', String(index + 1), 'order'), route));
}
function editOptions() {
  const opts = config.options;
  const first = config.tasks.find(t => t.id === 'chat').steps.map(modelFor).find(m => !unavailable(m));
  const candidates = config.models.filter(m => m.id === opts.paid_model_id ||
    (endpoint(m).api === 'openai' && m.model !== 'auto' && m.model !== first?.model && !assigned(m).length && !unavailable(m)));
  editor.append(el('h2', 'Optionen'), section('Interaktiver Chat'),
    fields(check(opts, 'allow_queries', 'Abfragen erlauben'),
      number(opts, 'result_chars', 'Zeichen pro Ergebnis', {min: 500, max: 20000}),
      number(opts, 'history_messages', 'Nachrichten im Verlauf', {min: 2, max: 200}),
      choice(opts, 'preference', 'Reihenfolge', {configured: 'Wie konfiguriert', fastest: 'Schnellstes zuerst'})),
    section('Kontingente'),
    check(opts, 'independent_quotas', 'Unabhängige Kontingente für Decision-Stufen parallel nutzen'),
    choice(opts, 'paid_model_id', 'Separates Bezahlmodell', {'': 'Keines', ...byId(candidates)}, {nullable: true}),
    note('Nur bei erschöpftem Kontingent für Klassifizierung und Prüfung. Ein separates aktives OpenAI-Modell ohne Aufgabenzuordnung und ein aktiver Chat sind erforderlich.'),
    section('Ollama'),
    fields(number(opts, 'queue_timeout_seconds', 'Warteschlange (s)', {min: 0, step: 'any'}),
      number(opts, 'ready_timeout_seconds', 'Bereitschaft (s)', {min: 0, max: 120, step: 'any'}),
      number(opts, 'load_timeout_seconds', 'Modell laden (s)', {min: 0, max: 300, step: 'any'})));
}

busy(() => load(true));
