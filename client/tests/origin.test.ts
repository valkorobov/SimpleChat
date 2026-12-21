import assert from 'node:assert/strict';
import test from 'node:test';
import { iosOrigin } from '../src/platform/origin.ts';

test('local HTTPS is the iOS development default only', () => {
  assert.equal(iosOrigin(undefined, true), 'https://localhost:8443');
  assert.equal(iosOrigin(undefined, false), undefined);
});

test('explicit HTTPS origin overrides the default and has no path prefix', () => {
  for (const development of [true, false]) {
    assert.equal(iosOrigin(' https://api.chat.test:9443/ ', development), 'https://api.chat.test:9443');
    assert.equal(iosOrigin('https://api.chat.test', development), 'https://api.chat.test');
    assert.equal(iosOrigin(' HTTPS://Chat.Test:443/ ', development), 'https://chat.test');
    assert.equal(iosOrigin('https://192.168.1.4:8443', development), 'https://192.168.1.4:8443');
    assert.equal(iosOrigin('https://[::1]:8443/', development), 'https://[::1]:8443');
  }
});

test('invalid overrides never silently reroute a login', () => {
  for (const value of ['', 'http://localhost:8000', 'https://api.test/v1', 'https://login@api.test',
    'https://api.test:0', 'https://api.test:65536', 'https://api.test?x=1', 'https://api.test#',
    'https://api.test//', 'https://api.test/..', 'https://127.1', 'https://0127.0.0.1',
    'https://-test', 'https://a..test', 'https://999.1.2.3', 'https://host:pass@api.test', 'https://[:::]']) {
    assert.equal(iosOrigin(value, true), undefined);
    assert.equal(iosOrigin(value, false), undefined);
  }
});
