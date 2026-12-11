// Loads framework/browser/draft-browser.js in a tiny fake DOM so tests can
// render a view from synthetic browser data and inspect the markup.
//
// Usage: node tests/browser_harness.js <browser-data.json> <hash> [<action.js>]
// Prints JSON: { hash, page, nav, sidebar, replaced, href, result }.
// Set HARNESS_PAGE=manual to load the script the way user-manual.html does:
// <body data-draft-page="manual">, no #page-root and no lifecycle legend.
// The optional action file is evaluated after the initial render, in the same
// scope as the browser script, so it can call view functions directly; its
// completion value (if any) is returned as `result`.
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const [dataPath, initialHash = '', actionPath] = process.argv.slice(2);
const data = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
const source = fs.readFileSync(path.join(__dirname, '..', 'framework', 'browser', 'draft-browser.js'), 'utf8');
const action = actionPath ? fs.readFileSync(actionPath, 'utf8') : '';

function makeElement(id) {
  return {
    id,
    innerHTML: '',
    textContent: '',
    src: '',
    hidden: false,
    value: '',
    dataset: {},
    style: {},
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    setAttribute() {},
    removeAttribute() {},
    getAttribute() { return null; },
    addEventListener() {},
    removeEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild() {},
    focus() {},
    scrollIntoView() {},
    getBoundingClientRect() { return { width: 800, height: 600, top: 0, left: 0 }; },
  };
}

// Only the ids that framework/browser/index.template.html (and the User Manual
// shell) actually ship; anything else is absent, as in a real page.
const SHELL_PAGE = process.env.HARNESS_PAGE || '';
const SHELL_IDS = [...(SHELL_PAGE ? [] : ['page-root', 'legend']), 'sidebar-content', 'draft-logo', 'catalog-name', 'browser-mode',
  'sidebar-nav', 'cmd-overlay', 'cmd-input', 'cmd-results', 'open-palette'];
const elements = new Map(SHELL_IDS.map(id => [id, makeElement(id)]));
const document = {
  readyState: 'complete',
  getElementById(id) {
    if (elements.has(id)) return elements.get(id);
    // An id rendered into a shell element's markup exists too (as an inert stub).
    const marker = `id="${id}"`;
    for (const el of SHELL_IDS.map(key => elements.get(key))) {
      if (String(el.innerHTML).includes(marker)) {
        const stub = makeElement(id);
        elements.set(id, stub);
        return stub;
      }
    }
    return null;
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement(tag) { return makeElement(tag); },
  body: Object.assign(makeElement('body'), { dataset: SHELL_PAGE ? { draftPage: SHELL_PAGE } : {} }),
  documentElement: makeElement('html'),
  activeElement: null,
};

const replaced = [];
let hash = initialHash ? (initialHash.startsWith('#') ? initialHash : `#${initialHash}`) : '';
const location = {
  get hash() { return hash; },
  set hash(value) { const v = String(value); hash = v ? (v.startsWith('#') ? v : `#${v}`) : ''; },
  href: SHELL_PAGE ? 'file:///catalog/user-manual.html' : 'file:///catalog/index.html',
  pathname: SHELL_PAGE ? '/catalog/user-manual.html' : '/catalog/index.html',
};
const history = {
  replaceState(_state, _title, url) {
    const text = String(url || '');
    const idx = text.indexOf('#');
    hash = idx >= 0 ? text.slice(idx) : '';
    replaced.push(hash);
  },
  pushState() {},
};
const window = {
  DRAFT_BROWSER_DATA: data,
  location,
  history,
  addEventListener() {},
  setTimeout: (fn) => { fn(); return 0; },
  requestAnimationFrame: (fn) => { fn(); return 0; },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  innerWidth: 1200,
  innerHeight: 800,
};

const context = vm.createContext({
  window, document, location, history, console,
  URLSearchParams, Map, Set, JSON, Math, Date, Promise,
  setTimeout: window.setTimeout, clearTimeout() {},
  requestAnimationFrame: window.requestAnimationFrame,
  fetch: () => Promise.reject(new Error('no network in harness')),
});
window.window = window;

const footer = `
;(() => {
  const __result = (function () { ${action}\n })();
  globalThis.__harnessResult = __result === undefined ? null : __result;
})();
`;
vm.runInContext(source + footer, context, { filename: 'draft-browser.js' });

process.stdout.write(JSON.stringify({
  hash,
  page: document.getElementById('page-root') ? document.getElementById('page-root').innerHTML : null,
  nav: document.getElementById('sidebar-nav').innerHTML,
  sidebar: document.getElementById('sidebar-content').innerHTML,
  replaced,
  href: location.href,
  result: context.__harnessResult,
}));
