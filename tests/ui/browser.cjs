// Exercise the exact login form, MFA and file chooser with a disposable Gitea.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {createHmac, randomBytes} = require('node:crypto');
const path = require('node:path');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const content = path.resolve(__dirname, '../../content/lazycat-injects');
const docker = (...args) => execFileSync('docker', args, {encoding:'utf8'}).trim();
const password = randomBytes(24).toString('hex');
const saved = new Map();

function otp(secret) {
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  const bits = [...secret].map(ch => chars.indexOf(ch).toString(2).padStart(5, '0')).join('');
  const key = Buffer.from(bits.match(/.{8}/g).map(byte => parseInt(byte, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30000)));
  const hash = createHmac('sha1', key).update(counter).digest();
  return ((hash.readUInt32BE(hash[19] & 15) & 0x7fffffff) % 1000000).toString().padStart(6, '0');
}

// The platform executes the browser inject; use the actual response's CSP nonce.
async function runInject(page, name) {
  await page.evaluate(source => {
    const script = document.createElement('script');
    script.nonce = document.querySelector('script[nonce]').nonce;
    script.text = source;
    document.head.append(script);
  }, fs.readFileSync(path.join(content, name), 'utf8'));
}

async function filePicker(page, repoUrl) {
  await page.goto(repoUrl);
  const bytes = Buffer.from('Gitea selection 微服\n');
  let written;
  await page.route('**/__lazycat_file_bridge/**', async route => {
    const req = route.request();
    assert.equal(req.headers().owner, 'team');
    if (req.method() === 'PUT') {
      written = req.postDataBuffer();
      return route.fulfill({status: 201});
    }
    return route.fulfill({status: 200, contentType: 'text/plain', body: bytes});
  });
  // A device normally provides the picker iframe and selection event.
  await page.evaluate(() => customElements.define('lzc-file-picker', class extends HTMLElement {}));
  await runInject(page, 'lzc-file-chooser-inject.js');
  await page.evaluate(() => {
    const input = document.createElement('input');
    input.type = 'file';
    input.id = 'attachment';
    document.body.append(input);
    input.click();
  });
  const chooser = page.locator('lzc-file-picker');
  const stat = {filename:'/readme.txt',basename:'readme.txt',type:'file',owner:'team',webdavUrl:'https://drive.test/files/home/readme.txt'};
  await chooser.evaluate((el, stat) => el.dispatchEvent(new CustomEvent('submit', {detail:[[stat], 'cloud']})), stat);
  await page.waitForFunction(() => document.querySelector('#attachment').files.length);
  assert.equal(await page.locator('#attachment').evaluate(el => el.files[0].text()), bytes.toString());
  await page.evaluate(text => {
    window.pendingWrite = (async () => {
      const handle = await showSaveFilePicker({suggestedName:'readme.txt'});
      const writer = await handle.createWritable();
      await writer.write(text);
      await writer.close();
    })();
  }, bytes.toString());
  await chooser.evaluate(el => el.dispatchEvent(new CustomEvent('submit', {detail:[[
    {filename:'/', owner:'team', webdavUrl:'https://drive.test/files/home/', saveName:'readme.txt'}
  ],'cloud']})));
  await page.evaluate(() => window.pendingWrite);
  assert.deepEqual(written, bytes);
  await page.locator('#attachment').evaluate(el => el.click());
  const local = page.waitForEvent('filechooser');
  await page.getByRole('dialog').getByRole('button', {name:/local|本地/i}).click();
  await (await local).setFiles({name:'native.txt', mimeType:'text/plain', buffer:bytes});
  assert.equal(await page.locator('#attachment').evaluate(el => el.files[0].name), 'native.txt');

  // Click real links returned by Gitea's tags page, including its JS.
  const archive = page.locator('a[download][href*="/archive/"][href$=".zip"], a.archive-link[href*="/archive/"][href$=".zip"]').first();
  const tar = page.locator('a[download][href*="/archive/"][href$=".tar.gz"], a.archive-link[href*="/archive/"][href$=".tar.gz"]').first();
  assert.ok(await archive.count(), 'Gitea rendered no ZIP link: ' + JSON.stringify(
    await page.locator('a[href*="/archive/"]').evaluateAll(links => links.map(a => a.getAttribute('href')))));
  const archiveURL = await archive.evaluate(el => el.href);
  const expected = await page.request.get(archiveURL);
  assert.equal(expected.status(), 200);
  const zipBytes = await expected.body();
  assert.equal(zipBytes.readUInt16LE(0), 0x4b50);
  written = undefined;
  await archive.evaluate(el => el.click());
  await chooser.evaluate(el => el.dispatchEvent(new CustomEvent('submit', {detail:[[
    {filename:'/', owner:'team', webdavUrl:'https://drive.test/files/home/', saveName:'archive.zip'}
  ],'cloud']})));
  await page.waitForFunction(() => !document.querySelector('lzc-file-picker'));
  for (let i=0; !written && i<60; i++) await new Promise(resolve => setTimeout(resolve,100));
  assert.deepEqual(written, zipBytes);
  assert.ok(await archive.evaluate(el => el.download.endsWith('.zip')));
  const localTar = page.waitForEvent('download');
  await tar.evaluate(el => el.click());
  await page.getByRole('dialog').getByRole('button', {name:/local|本地/i}).click();
  assert.match((await localTar).suggestedFilename(), /\.tar\.gz$/);

  // Only the bounded JS read is too large. The browser's fallback streams
  // the genuine archive from the same URL without writing to WebDAV.
  await page.evaluate(url => {
    const original = window.fetch;
    window.fetch = (input, init) => String(input) === url && init?.signal
      ? Promise.resolve(new Response('size fixture', {headers:{
          'Content-Length': String(33 * 1024 * 1024), 'Content-Disposition':'attachment',
        }}))
      : original(input, init);
  }, archiveURL);
  written = undefined;
  const fallback = page.waitForEvent('download');
  await archive.evaluate(el => el.click());
  await chooser.evaluate(el => el.dispatchEvent(new CustomEvent('submit', {detail:[[
    {filename:'/', owner:'team', webdavUrl:'https://drive.test/files/home/', saveName:'archive.zip'}
  ],'cloud']})));
  assert.match((await fallback).suggestedFilename(), /\.zip$/);
  assert.equal(written, undefined);
  const noFetch = page.waitForEvent('download');
  await archive.evaluate(el => {window.fetch=undefined;el.click();});
  assert.match((await noFetch).suggestedFilename(), /\.zip$/);
}

async function main() {
  const image = process.env.GITEA_UI_IMAGE || 'docker.gitea.com/gitea:28.4.0';
  const cid = docker('run', '--pull=never', '-d', '-p', '127.0.0.1::3000',
    '-e', 'GITEA__security__INSTALL_LOCK=true', '-e', 'INSTALL_LOCK=true',
    '-e', 'GITEA__server__PUBLIC_URL_DETECTION=auto',
    '-e', 'LDAP_HOST=ldap.invalid', '-e', 'LDAP_PORT=389',
    '-e', 'LDAP_BASE_DN=dc=test', '-e', 'LDAP_BIND_DN=cn=svc,dc=test',
    '-e', 'LDAP_BIND_PASS=' + randomBytes(16).toString('hex'),
    '-e', 'DOMAIN=localhost', '-e', 'SSH_DOMAIN=localhost', image);
  let browser;
  try {
    const url = 'http://' + docker('port', cid, '3000/tcp');
    for (let i = 0; i < 90; i++) {
      if (await fetch(url + '/api/healthz').then(r => r.ok).catch(() => false)) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    for (const name of ['operator', 'reader', 'secondfactor']) {
      const args = ['exec','-u','git',cid,'gitea','--config','/data/gitea/conf/app.ini','admin','user','create',
        '--username',name,'--password',password,'--email',name+'@example.test','--must-change-password=false'];
      if (name === 'operator') args.push('--admin');
      docker(...args);
    }
    browser = await chromium.launch({headless:true, executablePath:process.env.CHROME || undefined});
    const context = await browser.newContext({locale:'en-US'});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const key = 'gitea.local-login.v1';
    await page.exposeFunction('persistGet', key => saved.get(key));
    await page.exposeFunction('persistSet', (key, value) => saved.set(key, value) && null);
    await page.exposeFunction('persistDel', key => saved.delete(key));
    await page.addInitScript(() => {
      window.ctx = {safe_uid:'fixture-owner', params:{}, persist:{
        get:window.persistGet, set:window.persistSet, del:window.persistDel,
      }};
    });
    async function loginPage() {
      await context.clearCookies();
      await page.goto(url + '/user/login');
      await runInject(page, 'gitea-login.js');
    }
    async function enter(name, pass = password) {
      await page.locator('#user_name').fill(name);
      await page.locator('#password').fill(pass);
      await page.getByRole('button', {name:'Remember personal account and sign in'}).click();
    }
    await loginPage();
    await enter('reader', 'invalid');
    await page.getByRole('status').filter({hasText:'Sign-in did not complete'}).waitFor();
    assert.equal(saved.size, 0);
    await enter('operator');
    await page.locator('[data-signed-in-username="operator"]').waitFor();
    assert.equal(saved.size, 0, 'administrator password must not be saved');

    await loginPage();
    await enter('reader@example.test');
    await page.locator('[data-signed-in-username="reader"]').waitFor();
    assert.deepEqual(saved.get(key), {username:'reader', password});
    await page.evaluate(() => sessionStorage.clear());
    await loginPage();
    await page.locator('[data-signed-in-username="reader"]').waitFor();
    const create = await fetch(url+'/api/v1/user/repos', {method:'POST',
      headers:{Authorization:'Basic '+Buffer.from('reader:'+password).toString('base64'),'Content-Type':'application/json'},
      body: JSON.stringify({name:'archivedemo',auto_init:true,default_branch:'main'}),
    });
    assert.equal(create.status, 201);
    const tag = await fetch(url+'/api/v1/repos/reader/archivedemo/tags', {method:'POST',
      headers:{Authorization:'Basic '+Buffer.from('reader:'+password).toString('base64'),'Content-Type':'application/json'},
      body: JSON.stringify({tag_name:'v1.0.0',target:'main'}),
    });
    assert.equal(tag.status, 201);
    await filePicker(page, url + '/reader/archivedemo/tags');
    // A stale saved password makes at most one automatic attempt in a tab.
    saved.set(key, {username:'reader', password:'expired-fixture-password'});
    await page.evaluate(() => sessionStorage.clear());
    let posts = 0;
    const countPost = req => { if (req.method() === 'POST' && req.url() === url+'/user/login') posts++; };
    page.on('request', countPost);
    await loginPage();
    await page.getByRole('status').filter({hasText:'Sign-in did not complete'}).waitFor();
    await loginPage();
    await page.getByRole('button', {name:'Sign in with saved account'}).waitFor();
    assert.equal(posts, 1);
    page.off('request', countPost);
    // Emulate the platform marker from the native logout response inject.
    await context.clearCookies();
    await context.addCookies([{url:url+'/user/login',name:'lzc_gitea_signed_out',value:'1'}]);
    await page.evaluate(() => sessionStorage.clear());
    await page.goto(url+'/user/login');
    await runInject(page, 'gitea-login.js');
    await page.getByRole('button',{name:'Forget saved account'}).click();
    assert.equal(saved.size, 0);

    await loginPage();
    await page.locator('#user_name').fill('secondfactor');
    await page.locator('#password').fill(password);
    await page.locator('form[action="/user/login"] button[type="submit"]').click();
    await page.goto(url + '/user/settings/security/two_factor/enroll');
    const secret = await page.locator('.user-setting-content img[alt]').getAttribute('alt');
    await page.locator('#passcode').fill(otp(secret));
    await page.locator('form:has(#passcode) button[type="submit"]').click();
    await page.waitForURL('**/user/settings/security');
    await loginPage();
    await enter('secondfactor');
    await page.waitForURL('**/user/two_factor');
    assert.equal(saved.size, 0, 'a challenge cannot enroll credentials');
    assert.equal((await context.cookies()).some(c => ['gitea_remember', 'gitea_incredible'].includes(c.name)), false);
    await page.locator('input[name="passcode"]').fill(otp(secret));
    await page.locator('form:has(input[name="passcode"]) button').click();
    await page.locator('[data-signed-in-username="secondfactor"]').waitFor();
    assert.ok((await context.cookies()).some(c => ['gitea_remember', 'gitea_incredible'].includes(c.name) && c.httpOnly));
    assert.equal(saved.size, 0);
    console.log('PASS Gitea real login, admin exclusion, automatic login and stale password, explicit logout, TOTP, file import/export, repository archive cloud/local/large/no-fetch downloads');
  } finally {
    try { await browser?.close(); } finally { docker('rm', '-fv', cid); }
  }
}
main().catch(error => {console.error(error); process.exitCode=1;});
