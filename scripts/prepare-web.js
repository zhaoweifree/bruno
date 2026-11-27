const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..');
const src = path.join(root, 'packages/bruno-app/dist');
const dest = path.join(root, 'packages/bruno-electron/web');

function rmrf(p) {
  if (fs.existsSync(p)) fs.rmSync(p, { recursive: true, force: true });
}

function walk(dir, cb) {
  for (const name of fs.readdirSync(dir)) {
    const full = path.join(dir, name);
    const st = fs.statSync(full);
    if (st.isDirectory()) walk(full, cb);
    else cb(full);
  }
}

rmrf(dest);
fs.mkdirSync(dest, { recursive: true });

fs.cpSync(src, dest, { recursive: true });

let htmlCount = 0;
let cssCount = 0;
let removedMaps = 0;

walk(dest, (file) => {
  if (file.endsWith('.html')) {
    const before = fs.readFileSync(file, 'utf8');
    const after = before.replace(/\/static/g, './static');
    if (after !== before) fs.writeFileSync(file, after);
    htmlCount++;
  } else if (file.endsWith('.css')) {
    const before = fs.readFileSync(file, 'utf8');
    const after = before.replace(/\/static\/font/g, '../../static/font');
    if (after !== before) fs.writeFileSync(file, after);
    cssCount++;
  } else if (file.endsWith('.map')) {
    fs.unlinkSync(file);
    removedMaps++;
  }
});

console.log(`web prepared: ${htmlCount} html, ${cssCount} css, ${removedMaps} sourcemaps removed`);
