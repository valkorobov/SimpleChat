import assert from 'node:assert/strict';
import test from 'node:test';
import { downloadName, fileInfo, fitPhoto, MiB, transferred } from '../src/sync/media.ts';
import { Outbox } from '../src/sync/outbox.ts';

const file = { name: 'Фото.JpG', size: MiB, mime: 'image/jpeg', uri: 'local' };

test('Files preserves photos and movies as binary documents even when they could be previewed', () => {
  for (const asset of [file, { ...file, mime: 'video/quicktime', name: 'clip.mov' }]) {
    const original = { ...asset, original: true, size: 100 * MiB };
    assert.deepEqual(fileInfo(original), { kind: 'file', name: asset.name, size: original.size, mime: 'application/octet-stream' });
    assert.equal(fileInfo({ ...original, size: original.size + 1 }).error, 'file');
  }
});

test('download suggestions are single names without control, direction or path characters', () => {
  for (const name of ['', ' ', ' .', '..']) assert.equal(downloadName(name), 'file');
  assert.equal(downloadName(' ../a\\b:c\n\u202e.md '), '.._a_b_c__.md');
  assert.equal(downloadName('Заметка 2 ✨.md'), 'Заметка 2 ✨.md');
});

test('transfer progress stays within the file size and only reaches 100 when all bytes are sent', () => {
  for (const sent of [-1, NaN, Infinity, 0]) assert.deepEqual(transferred(sent, 100), { sent: 0, percent: 0 });
  assert.deepEqual(transferred(2.8, 3), { sent: 2, percent: 66 });
  assert.deepEqual(transferred(29, 100), { sent: 29, percent: 29 });
  assert.deepEqual(transferred(999, 1000), { sent: 999, percent: 99 });
  assert.deepEqual(transferred(1001, 1000), { sent: 1000, percent: 100 });
  assert.deepEqual(transferred(500, 0), { sent: 0, percent: 0 });
});

test('photo viewer fits the entire photo after rotation, caption expansion or missing dimensions', () => {
  assert.deepEqual(fitPhoto(390, 600, 1.5), { width: 390, height: 260 });
  assert.deepEqual(fitPhoto(600, 390, 0.5), { width: 195, height: 390 });
  assert.deepEqual(fitPhoto(390, 220, 1.5), { width: 330, height: 220 });
  for (const ratio of [0, -1, NaN, Infinity]) assert.deepEqual(fitPhoto(390, 250, ratio), { width: 390, height: 250 });
});

test('media formats use inclusive byte limits and preserve originals only in file mode', () => {
  for (const [kind, name, limit] of [
    ['photo', 'iphone.heic', 20], ['video', 'clip.MOV', 100],
    ['avatar', 'photo.png', 5], ['file', 'report.pdf', 100],
  ] as const) {
    const sample = { ...file, mime: 'application/octet-stream', name, size: limit * MiB };
    const mode = kind === 'avatar' ? 'avatar' : undefined;
    assert.equal(fileInfo(sample, mode).kind, kind);
    assert.equal(fileInfo({ ...sample, size: sample.size + 1 }, mode).error, kind);
  }
  const image = { ...file, size: 100 * MiB };
  assert.equal(fileInfo(image).error, 'photo');
  assert.deepEqual(fileInfo(image, 'file'), { kind: 'file', name: file.name, size: image.size, mime: 'application/octet-stream' });
});

test('arbitrary downloads do not trust extensions or operating system MIME types', () => {
  for (const [name, mime] of [
    ['README', ''], ['.env', ''], ['файл.xyz', 'application/x-local-data'],
    ['фото.jpg.exe', 'application/octet-stream'], ['report.svg', 'image/svg+xml'],
    ['page.html', 'text/html'], ['sample.mkv', 'video/x-matroska'],
    ['folder.tar.zst', 'application/zstd'], ['unknown.constructor', 'image/png'],
    ['задачи.csv', 'text/plain; charset=UTF-8'], ['unknown', 'not a MIME type'],
    ['image.jpg', 'text/html'], ['movie.mp4', 'application/zip'],
  ]) {
    const input = { ...file, name, mime };
    const download = { kind: 'file', name, size: input.size, mime: 'application/octet-stream' };
    assert.deepEqual(fileInfo(input), download);
    assert.deepEqual(fileInfo(input, 'file'), download);
    assert.equal(fileInfo(input, 'avatar').error, 'format');
  }
});

test('reject empty files, misleading names and incompatible inline formats before PUT', () => {
  assert.equal(fileInfo({ ...file, size: 0 }).error, 'empty');
  for (const name of ['', ' ', '.', '..', 'a/b', 'a\\b', 'x\n.txt', 'x\u202egpj.exe', 'a'.repeat(256)]) {
    assert.equal(fileInfo({ ...file, name }).error, 'name');
  }
  assert.equal(fileInfo({ ...file, name: 'audio.ogg', mime: '' }, 'avatar').error, 'format');
  assert.equal(fileInfo({ ...file, mime: 'image/jpg' }, 'avatar').kind, 'avatar');
  assert.equal(fileInfo({ ...file, mime: 'text/html' }, 'photo').error, 'format');
  assert.equal(fileInfo(file, 'video').error, 'format');
});

test('media retry reuses both IDs, and a new membership cannot publish an old upload', () => {
  const owner = { sessionId: 's', accountId: 'a' };
  const queue = new Outbox(owner);
  const access = { ...owner, chatId: 'chat', membershipId: 'first', canSend: true };
  const media = { kind: 'photo', asset_id: 'photo', name: 'photo.jpg' } as const;
  const command = { ...access, id: 'key', media, text: '🌿'.repeat(1024) };
  assert.equal(queue.enqueue({ ...command, text: command.text + '!' }, true), null);
  const pending = queue.enqueue(command, true);
  assert.ok(pending);
  queue.failed(command.id, true);
  assert.deepEqual(queue.reconcile(access, []), [pending]);
  queue.failed(command.id, true);
  assert.deepEqual(queue.reconcile({ ...access, membershipId: 'second' }, []), []);
  assert.equal(queue.retry(command.id), null);
  assert.deepEqual(queue.list(), []);
  assert.ok(queue.enqueue({ ...command, text: '' }, true));
});

test('a sticker cannot carry a caption or stale mentions', () => {
  const queue = new Outbox({ sessionId: 's', accountId: 'a' });
  const command = { chatId: 'chat', membershipId: 'first', id: 'key',
    media: { kind: 'sticker', sticker_id: 'hello', label: 'Привет' } as const,
    mentions: [{ account_id: 'peer', start: 0, end: 4 }] };
  assert.equal(queue.enqueue({ ...command, text: 'draft' }, true), null);
  const sticker = queue.enqueue({ ...command, text: '' }, true);
  assert.deepEqual(sticker?.media, command.media);
  assert.equal(sticker?.mentions, undefined);
});
