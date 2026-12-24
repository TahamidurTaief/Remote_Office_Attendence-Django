/* Every @click, x-on, x-data, :class ... and onclick in the templates has to be JavaScript that does something with names that exist.

   Three "add" buttons on the project page did nothing for months, because $dispatch was missing: ('open-modal', {...}) is valid
   JavaScript without any effect. Run: node scripts/check_handlers.js */
const fs = require('fs'), path = require('path');
const root = path.join(__dirname, '..');
const walk = (folder, end) => fs.readdirSync(folder, { withFileTypes: true }).flatMap((item) => {
  const full = path.join(folder, item.name);
  return item.isDirectory() ? walk(full, end) : full.endsWith(end) ? [full] : [];
});
const templates = walk(path.join(root, 'templates'), '.html').map((file) => [path.relative(root, file).replace(/\\/g, '/'), fs.readFileSync(file, 'utf8')]);
const scripts = walk(path.join(root, 'static/js'), '.js').filter((file) => !file.endsWith('.min.js')).map((file) => fs.readFileSync(file, 'utf8'));

// A template as one possible page: the first branch of every {% if %}, and 0 for every value.
function page(text) {
  text = text.replace(/\{% comment %\}[\s\S]*?\{% endcomment %\}|\{#.*?#\}|<!--[\s\S]*?-->/g, '');
  let before;
  do {
    before = text;
    text = text.replace(/\{%-? *if\b[^%]*%\}((?:(?!\{%-? *(?:if\b|endif))[\s\S])*?)\{%-? *endif *-?%\}/g, (_, body) => body.split(/\{% *(?:else|elif\b[^%]*) *%\}/)[0]);
  } while (text !== before);
  return text.replace(/\{%[\s\S]*?%\}/g, '').replace(/\{\{[\s\S]*?\}\}/g, '0');
}
const attribute = /\s(@[\w.:-]+|x-on:[\w.:-]+|x-(?:data|init|show|if|text|html|effect|model(?:\.\w+)*|for|bind:[\w-]+|spread)|::?[a-z][\w-]*|on(?:click|change|input|submit|keydown|keyup|blur|focus))=("([^"]*)"|'([^']*)')/g;
const MAGIC = new Set(['$dispatch', '$el', '$refs', '$root', '$store', '$watch', '$nextTick', '$event', '$data', '$id']);
const LANGUAGE = new Set(`break case catch const continue default delete do else false finally for function if in instanceof let new null of return super switch this throw true try typeof undefined var void while async await yield class get set
  Array Boolean Date Error Event CustomEvent FormData File FileReader Blob Intl JSON Map Math Number Object Promise RegExp Set String URL URLSearchParams Infinity NaN AbortSignal AbortController ResizeObserver
  console document window location history navigator localStorage sessionStorage event alert fetch setTimeout clearTimeout setInterval clearInterval requestAnimationFrame parseInt parseFloat isNaN isFinite encodeURIComponent decodeURIComponent crypto matchMedia structuredClone
  htmx lucide Alpine Chart L google arguments`.split(/\s+/));

// Names that exist somewhere: state and methods of components, functions of pages and files.
const known = new Set();
const learn = (code) => {
  for (const match of code.matchAll(/(?:^|[{,;\s(])(?:async\s+|get\s+|set\s+|\*)?([A-Za-z_$][\w$]*)\s*(?=:|\([^()]*\)\s*\{)/g)) known.add(match[1]);
  for (const match of code.matchAll(/(?:function\s*\*?\s*|\b(?:var|let|const|class)\s+|window\.|\bthis\.)([A-Za-z_$][\w$]*)/g)) known.add(match[1]);
  for (const match of code.matchAll(/\(([^()]*)\)\s*=>|\b(\w+)\s*=>|function[^(]*\(([^()]*)\)/g)) (match[1] || match[2] || match[3] || '').split(',').forEach((name) => known.add(name.replace(/[={}.\s[\]].*$/, '').trim()));
  for (const match of code.matchAll(/\b(?:var|let|const)\s+([^;=]*,[^;]*);/g)) match[1].split(',').forEach((name) => known.add(name.replace(/=.*/, '').trim()));
  for (const match of code.matchAll(/[{,]\s*([A-Za-z_$][\w$]*)\s*(?=[,}])/g)) known.add(match[1]);  // { shorthand, names }
};
scripts.forEach(learn);
const pages = templates.map(([name, text]) => [name, text, page(text)]);
for (const [, text, plain] of pages) {
  for (const [, body] of text.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) learn(body);
  for (const [, kind, , a, b] of plain.matchAll(attribute)) {
    if (kind === 'x-data') learn(a ?? b);
    if (kind === 'x-for') (a ?? b).split(/\s(?:in|of)\s/)[0].replace(/[()]/g, '').split(',').forEach((name) => known.add(name.trim()));
  }
}

function names(code) {
  code = code.replace(/`(?:[^`\\]|\\.)*`/g, (text) => ' ' + [...text.matchAll(/\$\{([^}]*)\}/g)].map((item) => item[1]).join(' ; ') + ' ')
    .replace(/'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"/g, "''").replace(/\/(?![/*\s])(?:[^/\\\n]|\\.)+\/[gimsuy]*/g, "''");
  const local = new Set();
  for (const match of code.matchAll(/\b(?:let|const|var)\s+(?:\{([^}]*)\}|([\w$]+))|\(([^()]*)\)\s*=>|\b(\w+)\s*=>|catch\s*\((\w+)\)|function\s*\w*\(([^()]*)\)/g))
    match.slice(1).filter(Boolean).forEach((part) => part.split(',').forEach((name) => local.add(name.replace(/[=:].*/, '').trim())));
  return [...code.matchAll(/(?<![\w$.])([A-Za-z_$][\w$]*)(?![\w$])(?!\s*:(?!:))/g)].map((match) => match[1]).filter((name) => !local.has(name) && !LANGUAGE.has(name));
}
const unescape = (text) => text.replace(/&quot;/g, '"').replace(/&#39;|&#x27;/g, "'").replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');

const problems = [];
let count = 0;
for (const [name, , plain] of pages) {
  const body = plain.replace(/<script\b[\s\S]*?<\/script>/g, '');
  for (const match of body.matchAll(attribute)) {
    const kind = match[1], code = unescape(match[3] ?? match[4]).trim();
    if (kind.startsWith('::') || !code) continue;
    if (kind.startsWith(':') && name.startsWith('templates/') && /^[\w.]+$/.test(code)) continue;  // <c-x :items="items"> is a value of Django
    const say = (what) => problems.push(`${name}: ${kind}="${code.replace(/\s+/g, ' ').slice(0, 110)}" ${what}`);
    if (kind === 'x-spread') { say('is Alpine 2'); continue; }
    if (kind === 'x-for') continue;
    count++;
    const event = kind.startsWith('@') || kind.startsWith('x-on') || kind.startsWith('on');
    let parsed = false;
    for (const form of event || kind === 'x-init' ? [`return async () => { ${code} }`, `return async () => (${code}\n)`] : kind === 'x-effect' ? [`let result; return () => { result = ${code} }`, `return () => { ${code} }`] : [`return () => (${code}\n)`]) {
      try { new Function(form); parsed = true; break; } catch (error) { /* the other form */ }
    }
    if (!parsed) { say('is not JavaScript'); continue; }
    if (event && /^\(?\s*['"]/.test(code)) { say('does nothing'); continue; }
    if (kind === 'x-data') continue;
    for (const word of names(code)) {
      if (word.startsWith('$') ? !MAGIC.has(word) : !known.has(word)) say(`uses ${word}, which does not exist`);
    }
  }
}
if (problems.length) { console.log(`${problems.length} of ${count}:\n  ` + problems.join('\n  ')); process.exit(1); }
console.log(`PASSED: ${count} expressions in the templates parse and use names that exist.`);
