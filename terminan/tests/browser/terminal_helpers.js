// Shared by the browser tests (not a test file itself: *.cjs is the test glob).
// Serves Terminan's static modules from the source tree and opens a bottom tab
// of the terminal layout.
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '../../terminan');

function serveStatic(route, url) {
  const file = path.join(ROOT, url.pathname);
  if (!file.startsWith(path.join(ROOT, 'static') + path.sep) || !fs.existsSync(file))
    return route.fulfill({status: 404, contentType: 'text/plain', body: 'not found'});
  return route.fulfill({contentType: file.endsWith('.css') ? 'text/css' : 'text/javascript', body: fs.readFileSync(file)});
}

async function openTab(page, name) {
  await page.getByRole('tab', {name, exact: true}).click();
}

module.exports = {ROOT, serveStatic, openTab};
