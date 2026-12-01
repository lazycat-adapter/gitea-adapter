const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const content = path.resolve(__dirname, '../../content/lazycat-injects');
const bridge = new Function('ctx', fs.readFileSync(path.join(content, 'file-bridge.js'), 'utf8'));

function request(method, pathname, host = 'gitea.example.test', uid = 'alice') {
  const headers = new Map([['Cookie', 'session'], ['Owner', 'shared'], ['Authorization', 'gitea-only']]);
  const result = {headers};
  bridge({
    request: {host, method, path: pathname, raw_query: 'version=1'},
    params: {appDomain: 'gitea.example.test', boxDomain: 'example.test'}, safe_uid: uid,
    headers: {del: k => headers.delete(k)},
    response: {send: status => { result.status = status; }},
    proxy: {to: (origin, opts) => { Object.assign(result, {origin, opts}); }},
  });
  return result;
}

test('WebDAV bridge forwards selected path, Owner, cookies, and query to this box', () => {
  for (const method of ['GET', 'HEAD', 'PUT']) {
    const result = request(method, '/__lazycat_file_bridge/team/file%20name.txt');
    assert.equal(result.origin, 'https://file.example.test');
    assert.equal(result.opts.path, '/files/home/team/file%20name.txt');
    assert.equal(result.opts.query, 'version=1');
    assert.equal(result.headers.get('Owner'), 'shared');
    assert.equal(result.headers.get('Cookie'), 'session');
    assert.equal(result.headers.has('Authorization'), false);
  }
});

test('bridge rejects foreign hosts, unsupported methods, invalid paths and anonymous requests', () => {
  const base = '/__lazycat_file_bridge/';
  assert.equal(request('PUT', base, 'other.example.test').status, 403);
  assert.equal(request('PUT', base, 'gitea.example.test', '').status, 403);
  assert.equal(request('DELETE', base).status, 405);
  for (const invalid of ['/', base + '%2E%2E/file', base + '%xy']) {
    assert.equal(request('GET', invalid).status, 400);
  }
});
