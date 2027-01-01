import assert from 'node:assert/strict';
import test from 'node:test';
import { claimPlayback, clock, holdDelay, isRecording, levels, lockRecording, movement, observeRecording,
  stopPlayback, voiceAttachment } from '../src/features/voice/model.ts';
import { fileInfo, MiB } from '../src/sync/media.ts';
import { Outbox, sendBody } from '../src/sync/outbox.ts';
import type { Message } from '../src/api/chat.ts'

test('the transcript and player share the same server-backed voice eligibility', () => {
  const file = { mime: 'audio/mp4', duration: 30, voice: true, size: 2123, waveform: [1, 3] }
  const row = { kind: 'file', attachment: file } as Message
  assert.deepEqual(voiceAttachment(row), { duration: 30, waveform: [1, 3] })
  assert.equal(voiceAttachment({ ...row, deleted_at: '2027-01-01' }), undefined)
  for (const change of [{ voice: false }, { duration: 0 }, { duration: 301 }, { mime: 'audio/webm' }, { size: 0 }]) {
    assert.equal(voiceAttachment({ ...row, attachment: { ...row.attachment!, ...change } }), undefined)
  }
})

test('release tolerates jitter, previews partial slides and resolves diagonal ties towards cancellation', () => {
  assert.equal(holdDelay, 350);
  assert.equal(movement(-12, 12), 'send');
  assert.equal(movement(-79, 0), 'preview');
  assert.equal(movement(-80, 0), 'cancel');
  assert.equal(movement(0, -63), 'preview');
  assert.equal(movement(0, -64), 'lock');
  assert.equal(movement(-80, -64), 'cancel');
  assert.equal(movement(-80, -65), 'lock');
  assert.equal(movement(0, 0), 'send');
});

test('recording takes priority over playback, including pending downloads', () => {
  const events: string[] = [];
  const unsubscribe = observeRecording(() => events.push(isRecording() ? 'busy' : 'free'));
  const closeFirst = claimPlayback(() => events.push('first'));
  claimPlayback(() => events.push('second'));
  closeFirst();
  const controller = new AbortController();
  assert.ok(lockRecording(controller.signal));
  assert.equal(lockRecording(new AbortController().signal), false);
  controller.abort();
  unsubscribe();
  stopPlayback();
  assert.deepEqual(events, ['first', 'second', 'busy', 'free']);
});

test('preview waveform is bounded even for silence and uses the loudest sample per bin', () => {
  assert.deepEqual(levels([]), []);
  assert.deepEqual(levels([0, 0]), [0, 0]);
  const bars = levels([...Array(95).fill(0), .5]);
  assert.equal(bars.length, 48);
  assert.equal(bars.at(-1), 31);
  assert.equal(clock(69.95), '1:09');
  assert.equal(clock(300), '5:00');
});

test('only an explicit recording can produce a voice upload', () => {
  for (const [name, mime] of [['voice.m4a', 'audio/mp4'], ['voice.webm', 'audio/webm']] as const) {
    const file = { name, mime, size: 10 * MiB, uri: 'local' };
    assert.equal(fileInfo(file).kind, 'file');
    assert.equal(fileInfo(file, 'voice').kind, 'voice');
    assert.equal(fileInfo({ ...file, mime: 'audio/mpeg' }, 'voice').error, 'format');
    assert.equal(fileInfo({ ...file, size: file.size + 1 }, 'voice').error, 'voice');
  }
});

test('a voice reply omits the draft and is acknowledged by the compatible file representation', () => {
  const session = { accountId: 'alice', sessionId: 'phone' };
  const chat = { chatId: 'direct', membershipId: 'member' };
  const queue = new Outbox(session);
  const media = { kind: 'voice', asset_id: 'asset', name: 'voice.m4a' } as const;
  const command = { ...chat, id: 'key', replyToId: 'parent', media };
  assert.equal(queue.enqueue({ ...command, text: 'draft' }, true), null);
  const item = queue.enqueue({ ...command, text: '' }, true);
  assert.ok(item);
  assert.deepEqual(sendBody(item), { kind: 'voice', client_message_id: 'key', asset_id: 'asset', reply_to_message_id: 'parent' });
  queue.failed('key', true);
  const receipt = { chat_id: 'direct', sender_id: 'alice', client_message_id: 'key', kind: 'file' };
  assert.deepEqual(queue.reconcile({ ...session, ...chat, canSend: true }, [receipt]), []);
  assert.deepEqual(queue.list(), []);
});
