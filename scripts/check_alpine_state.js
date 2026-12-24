/* Alpine.data components have to declare every property they assign.

   this.x = ... on an undeclared x writes to the outermost x-data around the component, where all of them share it: two dialogs on
   one page overwrite each other's handlers, and only the last can remove its listeners. Run: node scripts/check_alpine_state.js */
const fs = require('fs'), path = require('path'), vm = require('vm');
const folder = path.join(__dirname, '..', 'static', 'js');
const problems = [];
const anything = () => new Proxy(function () {}, { get: (_, name) => (name === Symbol.toPrimitive ? () => '' : name === 'then' ? undefined : anything()), apply: () => anything(), construct: () => anything(), set: () => true });

for (const file of fs.readdirSync(folder).filter((name) => name.endsWith('.js'))) {
  const source = fs.readFileSync(path.join(folder, file), 'utf8');
  if (!source.includes('Alpine.data(')) continue;
  const found = {};
  const Alpine = { data: (name, make) => { found[name] = make; }, store: () => ({}), bind() {} };
  const run = (fn) => fn();
  const document = { addEventListener: (name, fn) => { if (name === 'alpine:init') fn(); }, documentElement: { classList: { contains: () => false }, style: {} }, querySelector: () => null, getElementById: () => null, body: { addEventListener() {} } };
  const window = { addEventListener() {}, innerWidth: 1000, innerHeight: 800, location: { pathname: '/', href: '' }, matchMedia: () => ({ matches: false }) };
  const context = { Alpine, document, window, ftPage: { alpine: run }, localStorage: { getItem: () => null, setItem() {} }, sessionStorage: { getItem: () => null, setItem() {} }, navigator: {}, console,
    setInterval() {}, setTimeout() {}, clearTimeout() {}, htmx: anything(), history: {}, URL, CustomEvent: class {}, location: window.location };
  try { vm.runInNewContext(source, context); } catch (error) { if (!Object.keys(found).length) { problems.push(`${file}: ${error.message}`); continue; } }
  for (const [name, make] of Object.entries(found)) {
    let data;
    for (const args of [[[], {}, ''], [{}, {}, {}], ['', '', '']]) { try { data = make(...args); break; } catch (error) { /* wants another kind of argument */ } }
    if (!data) { problems.push(`${file} ${name}: could not be created`); continue; }
    const own = new Set(Object.getOwnPropertyNames(data));
    const text = make.toString();
    const missing = new Set([...text.matchAll(/\bthis\.(\w+)\s*(?:=(?!=)|\+\+|--|[+-]=)/g)].map((match) => match[1]).filter((key) => !own.has(key)));
    if (missing.size) problems.push(`${file} ${name}: ${[...missing].join(', ')}`);
  }
}
if (problems.length) { console.log('Not declared:\n  ' + problems.join('\n  ')); process.exit(1); }
console.log('PASSED: every Alpine component declares the properties it assigns.');
