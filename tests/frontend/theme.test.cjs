const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../deploy/theme.js'), 'utf8');
const storageKey = 'goldbach-theme';

function target(properties = {}) {
  const listeners = new Map();
  return {
    ...properties,
    addEventListener(name, handler) { listeners.set(name, handler); },
    emit(name, event) { listeners.get(name)(event); },
  };
}

function mount({ lang = 'en', saved, systemDark = false, control = true, loading = false,
  legacyMedia = false } = {}) {
  const root = { lang, dataset: {} };
  const label = { textContent: '' };
  const button = target({ querySelector: () => label, setAttribute() {} });
  const meta = { content: '#f5f2e9' };
  const media = target({ matches: systemDark });
  if (legacyMedia) {
    media.addListener = media.addEventListener.bind(media, 'change');
    delete media.addEventListener;
  }
  const window = target({ matchMedia: () => media });
  const storage = new Map(saved ? [[storageKey, saved]] : []);
  const document = target({
    documentElement: root,
    readyState: loading ? 'loading' : 'complete',
    querySelectorAll: () => control ? [button] : [],
    querySelector: () => meta,
  });
  vm.runInNewContext(source, {
    document,
    localStorage: { getItem: storage.get.bind(storage), setItem: storage.set.bind(storage),
      removeItem: storage.delete.bind(storage) },
    window,
  });
  return { root, label, button, meta, media, window, storage, document };
}

test('cycles back to system mode and resumes following system changes', () => {
  const { root, label, button, media, meta, storage } = mount({ systemDark: true });
  assert.equal(label.textContent, 'System');
  assert.equal(root.dataset.theme, 'dark');

  button.emit('click');
  assert.equal(label.textContent, 'Light');
  assert.equal(meta.content, '#f5f2e9');
  media.emit('change');
  assert.equal(root.dataset.theme, 'light');

  button.emit('click');
  assert.equal(label.textContent, 'Dark');
  assert.equal(storage.get(storageKey), 'dark');

  button.emit('click');
  assert.equal(label.textContent, 'System');
  assert.equal(storage.has(storageKey), false);
  media.matches = false;
  media.emit('change');
  assert.equal(root.dataset.theme, 'light');
});

test('applies saved preferences and synchronizes changes to other tabs', () => {
  const { root, label, window, storage } = mount({ lang: 'zh-CN', saved: 'dark' });
  assert.equal(label.textContent, '深色');
  assert.equal(root.dataset.theme, 'dark');

  storage.set(storageKey, 'light');
  window.emit('storage', { key: storageKey });
  assert.equal(label.textContent, '浅色');
  assert.equal(root.dataset.theme, 'light');

  storage.clear();
  window.emit('storage', { key: null });
  assert.equal(label.textContent, '跟随系统');
});

test('follows theme changes on pages without a control', () => {
  const { root, media, window, storage } = mount({ control: false });
  media.matches = true;
  media.emit('change');
  assert.equal(root.dataset.theme, 'dark');

  storage.set(storageKey, 'light');
  window.emit('storage', { key: storageKey });
  assert.equal(root.dataset.theme, 'light');
});

test('applies saved colors in the head and binds the switch after parsing', () => {
  const { root, label, meta, document, button } = mount({ saved: 'dark', loading: true });
  assert.equal(root.dataset.theme, 'dark');
  assert.equal(meta.content, '#121b16');
  assert.equal(label.textContent, '');

  document.emit('DOMContentLoaded');
  assert.equal(label.textContent, 'Dark');
  button.emit('click');
  assert.equal(label.textContent, 'System');
  assert.equal(meta.content, '#f5f2e9');
});

test('follows system changes with the legacy media query listener', () => {
  const { root, media } = mount({ legacyMedia: true });
  media.matches = true;
  media.emit('change');
  assert.equal(root.dataset.theme, 'dark');
});
