import { skipToken, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { randomUUID } from 'expo-crypto';
import * as Network from 'expo-network';
import { useContext, useEffect, useMemo, useReducer, useState } from 'react';
import { AppState, Platform } from 'react-native';
import {
  changeMessage, getChats, getEvents, getHistory, getMessageContext, getPresence, markRead, openDirect, openSaved, sendMessage,
  type Chat, type ChatList, type History, type Message, type MessageAction, type MessageContext,
} from '../api/chat';
import { api, ApiError, watchEvents, type Session } from '../api/transport';
import { transcribe, voiceBytes } from '../api/media';
import { recognizeLocal, supportsLocal } from '../platform/transcription';
import { profileKey, profileQuery } from '../api/profile';
import { acceptInvite, chatCommands, createGroup, incomingInvites } from '../api/groups';
import { catchUp, prependHistory, readContext } from './catchUp';
import { currentMentions, type Draft } from './mentions';
import { draftBuffer, restorePosition } from './drafts';
import { drafts as draftStore } from '../storage/drafts';
import type { Anchor } from '../features/thread/geometry';
import type { Media } from './media';
import { mergeHistory, Outbox, type Pending } from './outbox';
import { TypingTracker } from './typing';
import { eligible, PresenceTracker } from './presence';
import { canOpenPush, type ChatHint } from './push';
import { ReactionQueue } from './reactions';
import { transcriptionMode, Transcriptions } from './transcription';
import { ReplyCache } from './replies';
import { applyRead, mergeChatList, ReadPositions } from './read';
import { strings } from './strings';
import { Live } from '../features/offline/Live';
import { cache as disk } from '../storage/cache';
import { mediaCache } from '../storage/media';
import { CACHE_TTL, type SavedHistory } from '../storage/types';
import { caughtUp, readableHistory, type LiveCache } from './offline';

function describe(error: unknown, fallback: string) {
  if (!error) return undefined;
  if (error instanceof ApiError) {
    if (error.status === 0) return strings.offline;
    if (error.code === 'stale_history') return strings.history;
    if ([403, 404, 409].includes(error.status)) return strings.access;
  }
  return fallback;
}

/** One instance lives for the authenticated session, including changes of route. */
function createSync(client: QueryClient, accountId: string, sessionId: string, render: () => void, boot?: LiveCache) {
  const owner = { accountId, sessionId };
  const prefix = ['chat', accountId, sessionId] as const;
  const personalKeys = [['security', sessionId], ['devices', sessionId], ['groups', sessionId],
    ['factors', sessionId], ['approvals', sessionId], ['public-profile', sessionId], ['service-invites', sessionId]];
  const listKey = [...prefix, 'list'];
  const historyKey = (chat?: Chat) => [...prefix, 'history', chat?.chat_id, chat?.membership_id];
  const queue = new Outbox(owner);
  const reads = new ReadPositions();
  const typing = new TypingTracker();
  const presence = new PresenceTracker(signal => getPresence(sessionId, signal));
  let callRevision = 0;
  let roomRevision = 0;
  const roomsChanged = (enabled = true) => {
    if (!enabled && !roomRevision) return;
    roomRevision = enabled ? roomRevision + 1 : 0;
    render();
  };
  let videoCalls = false;
  const callsChanged = (enabled = true) => {
    const next = enabled ? callRevision + 1 : 0;
    if (next !== callRevision) {
      callRevision = next;
      render();
    }
  };
  const hints = new Map<string, string>();
  const drafts = new Map<string, Draft>();
  const restored = new Set<string>();
  const draftErrors = new Map<string, string>();
  const submitting = new Set<string>();
  const restoring = new Map<string, Promise<void>>();
  const replies = new Map<string, ReplyCache>();
  const resolving = new Set<string>();
  let replyFocus = 0;
  const supportsReplies = () => client.getQueryData<ChatList>(listKey)?.capabilities?.replies === true;
  const historyOf = (chat: Chat) => client.getQueryData<History>(historyKey(chat));
  const verified = new Map<string, number>();
  const resetting = new Set<string>();
  const checkedAt = (chat: Chat) => historyOf(chat) && verified.get(chat.membership_id);
  const ready = (chat: Chat) => !boot || (verified.has(chat.membership_id) &&
    boot.now() < Math.min(boot.checkedAt, verified.get(chat.membership_id)!) + CACHE_TTL && !!historyOf(chat));
  // Keep the unverified copy separate from the query that drives actions,
  // media and read receipts. Only the selected route may preview it.
  type Reading = { id: string; promise: Promise<SavedHistory | undefined>; saved?: SavedHistory; anchor?: Anchor };
  let reading: Reading | undefined;
  function readLocal(chat: Chat) {
    if (!boot || historyOf(chat) || resetting.has(chat.membership_id)) return;
    if (reading?.id === chat.membership_id) return reading.promise;
    const promise: Reading['promise'] = Promise.all([disk.read(boot.owner, chat), draftStore.position(boot.owner, chat)])
      .then(([saved, anchor]) => {
        if (reading?.promise !== promise || !member(chat) || !current(controller.signal)) return saved;
        if (saved && readableHistory(saved, chat, boot.checkedAt, boot.now())) {
          restorePosition(boot.positions, chat, saved.history, accountId, anchor);
        } else reading.anchor = anchor;
        return saved;
      });
    if (selected === chat.chat_id) {
      reading = { id: chat.membership_id, promise };
      void promise.then(saved => {
        if (reading?.promise !== promise || !current(controller.signal) || !member(chat) || historyOf(chat)) return;
        reading.saved = saved;
        render();
      });
    }
    return promise;
  }
  function preview(chat: Chat) {
    if (boot && reading?.id === chat.membership_id && !historyOf(chat)) {
      return readableHistory(reading.saved, chat, boot.checkedAt, boot.now());
    }
  }
  function persist(chat: Chat, page = historyOf(chat), at?: number) {
    if (boot && page && !resetting.has(chat.membership_id) && current(controller.signal) && member(chat)) {
      void disk.saveHistory(boot.owner, chat, page, at);
    }
  }
  function cacheFor(chat: Chat) {
    let cache = replies.get(chat.membership_id);
    if (!cache) {
      cache = new ReplyCache(() => queue.list(chat.chat_id));
      replies.set(chat.membership_id, cache);
    }
    return cache;
  }
  function trimReplies(chat: Chat) {
    const cache = replies.get(chat.membership_id);
    if (!cache) return;
    const history = historyOf(chat);
    if (!history && !cache.draft && !queue.list(chat.chat_id).length) replies.delete(chat.membership_id);
    else cache.resolve(history?.items ?? []);
  }
  // Typing should update the composer without rerendering navigation and the feed.
  const emptyDraft: Draft = { text: '' };
  const draftListeners = new Set<() => void>();
  function subscribeDraft(notify: () => void) {
    draftListeners.add(notify);
    return () => { draftListeners.delete(notify); };
  }
  function updateDraft(id: string, value?: Draft) {
    if (value) drafts.set(id, value);
    else if (!drafts.delete(id)) return;
    for (const notify of draftListeners) notify();
  }
  const writes = boot && draftBuffer((chat, value) => draftStore.save(boot.owner, chat, value), (chat, ok) => {
    if (!current(controller.signal) || !member(chat)) return;
    if (ok) {
      if (!draftErrors.delete(chat.membership_id)) return;
    } else draftErrors.set(chat.membership_id, strings.draftSave);
    render();
  });
  function saveDraft(chat: Chat, immediate = false) {
    if (!writes) return;
    const id = chat.membership_id;
    restored.add(id);
    const value = drafts.get(id);
    const replyId = replies.get(id)?.draft;
    return writes.update(chat, value || replyId ? { text: value?.text ?? '', mentions: value?.mentions, replyId } : undefined,
      immediate);
  }
  function restoreDraft(chat: Chat, signal: AbortSignal) {
    const id = chat.membership_id;
    if (!boot || restored.has(id) || boot.now() >= boot.checkedAt + CACHE_TTL) return;
    const running = restoring.get(id);
    if (running) return running;
    const job = draftStore.read(boot.owner, chat).then(value => {
      if (!current(signal) || !member(chat) || restored.has(id) || boot.now() >= boot.checkedAt + CACHE_TTL) return;
      if (value === 'unavailable') {
        draftErrors.set(id, strings.draftLoad);
        return;
      }
      restored.add(id);
      draftErrors.delete(id);
      if (value) {
        writes?.restored(id);
        updateDraft(id, { text: value.text, mentions: value.mentions });
        if (value.replyId) cacheFor(chat).restoreDraft(value.replyId);
      }
    }).finally(() => { if (restoring.get(id) === job) restoring.delete(id); });
    restoring.set(id, job);
    return job;
  }
  const reactions = new ReactionQueue();
  const fetchingMore = new Set<string>();
  const errors = new Map<string, string>();
  const manual = new Set<string>();
  const memberships = new Map<string, AbortController>();
  function memberSignal(id: string) {
    let active = memberships.get(id);
    if (!active) {
      active = new AbortController();
      memberships.set(id, active);
    }
    return active.signal;
  }
  const options = { retry: false, staleTime: 0, networkMode: 'always' } as const;
  let selected: string | undefined;
  let opened: string | undefined;
  let controller = new AbortController();
  let foreground = false;
  let justOpened = false;
  let syncing = false;
  let again = false;
  let needsHistory = false;
  let reachable = true;
  let rechecking = false;
  let notice: string | undefined;
  const current = (signal: AbortSignal) => {
    const active = api.current();
    return !signal.aborted && active?.session_id === sessionId && active.profile.account_id === accountId;
  };
  const online = () => Platform.OS === 'web' ? navigator.onLine !== false : reachable;
  const canTrackRead = (chat: Chat) => !boot || (!rechecking && online() &&
    caughtUp(historyOf(chat), chat, hints.get(chat.chat_id)));
  const chats = () => client.getQueryData<ChatList>(listKey)?.items ?? [];
  const member = (chat: Chat) => chats().some(item =>
    item.chat_id === chat.chat_id && item.membership_id === chat.membership_id);
  const writable = (chat: Chat) => current(controller.signal) && ready(chat) &&
    chats().some(row => row.membership_id === chat.membership_id && !row.blocked);
  const voiceMode = () => transcriptionMode(client.getQueryData<ChatList>(listKey)?.capabilities);
  function voiceSignal(id: string, signal: AbortSignal, operation: 'server' | 'device' | 'check') {
    const chat = chats().find(row => row.membership_id === id && row.chat_id === selected);
    const mode = voiceMode();
    if (!chat || !ready(chat) || !current(controller.signal) || !foreground || !online() || !mode ||
      (operation !== 'check' && mode !== 'hybrid' && mode !== operation)) {
      throw new ApiError(409, 'stale_membership');
    }
    return AbortSignal.any([signal, memberSignal(id), controller.signal]);
  }
  const transcriptions = new Transcriptions((id, message, signal, body) =>
    transcribe(sessionId, id, message, voiceSignal(id, signal, body ? 'server' : 'check'), body), {
    mode: voiceMode, supports: supportsLocal, recognize: recognizeLocal,
    audio: (id, message, signal) => voiceBytes(sessionId, id, message, voiceSignal(id, signal, 'device')),
  });

  async function context(chat: Chat, target: string, visit?: AbortSignal): Promise<MessageContext> {
    if (!member(chat) || !current(controller.signal)) throw new ApiError(409, 'stale_membership');
    const membership = memberSignal(chat.membership_id);
    const signal = visit ? AbortSignal.any([membership, visit]) : membership;
    const cache = cacheFor(chat);
    const revision = cache.revision;
    function check() {
      if (!current(signal) || !member(chat) || revision !== cache.revision ||
        (visit && selected !== chat.chat_id)) throw new ApiError(0, 'cancelled');
    }
    const page = await readContext(chat, target, () => historyOf(chat), () => {
      check();
      return getMessageContext(sessionId, chat.chat_id, target, signal, !!visit);
    });
    check();
    cache.acceptContext(page, visit ? signal : undefined);
    if (visit) {
      signal.addEventListener('abort', () => {
        cache.close(signal);
        if (current(membership)) trimReplies(chat);
      }, { once: true });
    }
    const stored = historyOf(chat);
    const items = cache.resolve(stored?.items ?? []);
    if (stored) {
      client.setQueryData<History>(historyKey(chat), { ...stored, items });
      persist(chat);
    }
    render();
    if (!visit) return page;
    const window = page.items.map(row => cache.contextMessage(row.message_id)).filter((row): row is Message => !!row);
    if (!cache.contextMessage(target)) throw new ApiError(409, 'reply_target_deleted');
    return { ...page, items: window };
  }

  function resolveTargets(chat: Chat) {
    if (!supportsReplies()) return;
    const cache = cacheFor(chat);
    for (const id of cache.missing()) {
      const key = [chat.membership_id, cache.revision, id].join('/');
      if (resolving.has(key)) continue;
      resolving.add(key);
      // Unknown drafts stay hidden until a fresh, authorized response arrives.
      // A transient failure is retried on the next successful reconciliation.
      void context(chat, id).catch(() => {}).finally(() => resolving.delete(key));
    }
  }

  async function flushRead(chat: Chat) {
    const id = chat.membership_id;
    if (!foreground || !online() || !current(controller.signal) || !ready(chat) || !canTrackRead(chat)) return;
    const seq = reads.take(chat);
    if (!seq) return;
    const signal = memberSignal(id);
    try {
      const result = await markRead(sessionId, chat, seq, signal);
      if (!current(signal) || !member(chat)) return;
      if (result.membership_id !== id) {
        reads.forget(id);
        reload();
        return;
      }
      reads.finish(id, result.last_read_seq);
      client.setQueryData<ChatList>(listKey, page => page && ({
        ...page, items: page.items.map(row => applyRead(row, result)),
      }));
      const latest = chats().find(row => row.membership_id === id);
      if (!latest) return;
      if (latest.last_event_seq !== result.last_event_seq) reload();
      void flushRead(latest);
    } catch (error) {
      if (!current(signal) || !member(chat)) return;
      // Retry transient failures after the next successful reconciliation.
      reads.finish(id);
      if (error instanceof ApiError && [403, 404, 409, 422].includes(error.status)) {
        reads.forget(id);
        reload();
      }
    }
  }

  function applyReceipt(chat: Chat, message: Message) {
    if (message.chat_id !== chat.chat_id || !member(chat)) return;
    if (message.deleted_at) transcriptions.forget(chat, message.message_id);
    const cache = cacheFor(chat);
    cache.observe([message]);
    client.setQueryData<History>(historyKey(chat), data => {
      if (!data) return;
      const first = data.has_more && data.items[0]?.created_seq;
      const items = first && BigInt(message.created_seq) < BigInt(first)
        ? data.items : mergeHistory(data.items, [message]);
      return { ...data, items: cache.resolve(items) };
    });
    persist(chat);
    changed(chat.chat_id, message.updated_seq);
  }

  async function update(chat: Chat, messageId: string, action: MessageAction) {
    if (!current(controller.signal) || !member(chat) || !ready(chat)) throw new ApiError(409, 'stale_membership');
    const signal = memberSignal(chat.membership_id);
    try {
      const result = await changeMessage(sessionId, chat, messageId, action, signal);
      if (current(signal) && result.message_id === messageId) applyReceipt(chat, result);
    } catch (error) {
      if (current(signal) && member(chat)) {
        if (error instanceof ApiError && error.current?.message_id === messageId) applyReceipt(chat, error.current);
        requestRefresh(true);
      }
      throw error;
    }
  }

  type Transfer = {
    id: string; source: string; target?: Pick<Chat, 'kind' | 'membership_id' | 'title'>;
    state: 'sending' | 'preparing' | 'failed' | 'sent';
    error?: string; retrySave?: Pick<Message, 'message_id' | 'content_version'>;
  };
  const transfers = new Map<string, Transfer>();
  function latestTransfer(source?: string) {
    if (!source || !transfers.size) return;
    return [...transfers.values()].reverse().find(item => item.source === source &&
      (item.retrySave || item.error || item.state === 'sent' || queue.list().some(row => row.id === item.id)));
  }
  function startTransfer(transfer: Transfer) {
    for (const prior of transfers.values()) {
      if (prior.source === transfer.source && (prior.state === 'sent' || prior.error)) transfers.delete(prior.id);
    }
    if (transfer.target) {
      const { membership_id, kind, title } = transfer.target;
      transfer.target = { membership_id, kind, title };
    }
    transfers.set(transfer.id, transfer);
  }
  function progress(id: string, state: Transfer['state'], error?: string) {
    const transfer = transfers.get(id);
    if (!transfer || transfer.state === 'sent') return;
    transfers.set(id, { ...transfer, state, error });
    render();
  }

  // Sharing a call link is an explicit send. Preserve any draft in the destination.
  function sendRoomLink(target: Chat, text: string) {
    if (!foreground || !online() || !member(target) || target.hidden || target.blocked) return false;
    const item = queue.enqueue({ id: randomUUID(), text, chatId: target.chat_id,
      membershipId: target.membership_id }, ready(target));
    if (!item) return false;
    if (item.status === 'sending') void transmit(target, item);
    else {
      manual.add(item.id);
      reload();
    }
    render();
    return true;
  }

  function forward(source: Chat, row: Message, target: Chat) {
    if (!foreground || !online() || !writable(source) || source.chat_id !== selected ||
      row.deleted_at || row.chat_id !== source.chat_id || !member(target) || target.hidden || target.blocked ||
      !client.getQueryData<ChatList>(listKey)?.capabilities?.forwarding) return false;
    const item = queue.enqueue({
      id: randomUUID(), text: '', chatId: target.chat_id, membershipId: target.membership_id,
      forward: { source_chat_id: source.chat_id, source_membership_id: source.membership_id,
        source_message_id: row.message_id, source_content_version: row.content_version },
    }, ready(target));
    if (!item) return false;
    startTransfer({ id: item.id, target, source: source.membership_id, state: 'sending' });
    if (item.status === 'sending') void transmit(target, item);
    else {
      // A cold iOS destination must catch up without selecting it or advancing its read cursor.
      manual.add(item.id);
      reload();
    }
    render();
    return true;
  }

  async function transmit(chat: Chat, item: Pending) {
    const destination = memberSignal(chat.membership_id);
    const signal = item.forward
      ? AbortSignal.any([destination, memberSignal(item.forward.source_membership_id)]) : destination;
    try {
      if (item.forward) progress(item.id, 'sending');
      let message = await sendMessage(sessionId, item, signal);
      while ('status' in message) {
        if (!item.forward) throw new ApiError(502, 'invalid_response');
        progress(item.id, 'preparing');
        const delay = Math.max(500, Math.min(5000, message.retry_after_ms));
        await new Promise(resolve => setTimeout(resolve, delay));
        if (!current(signal) || !member(chat) || !queue.list().some(row => row.id === item.id)) return;
        if (!foreground || !online() || !ready(chat)) {
          queue.pausePreparation(item.id);
          manual.add(item.id);
          if (foreground && online()) reload();
          return;
        }
        progress(item.id, 'sending');
        message = await sendMessage(sessionId, item, signal);
      }
      if (!current(signal) || !member(chat)) return;
      queue.remove(item.id);
      applyReceipt(chat, message);
      if (item.forward) progress(item.id, 'sent');
    } catch (error) {
      if (!current(signal) || !member(chat)) return;
      const uncertain = error instanceof ApiError && (error.status === 0 || error.status >= 500);
      if (item.forward && !uncertain && error instanceof ApiError && [400, 403, 404, 409, 422].includes(error.status)) {
        queue.remove(item.id);
        progress(item.id, 'failed', error.code === 'forward_source_changed'
          ? 'Сообщение изменилось. Проверьте его и перешлите заново.'
          : error.code === 'forward_copy_failed' ? 'Вложение не переслано. Начните заново.'
          : error.code === 'message_not_found' ? 'Сообщение больше недоступно'
          : 'Пересылка недоступна. Выберите сообщение заново.');
      } else if (item.replyToId && error instanceof ApiError && error.status === 409 && error.code === 'reply_target_deleted') {
        queue.replyDeleted(item.id);
        cacheFor(chat).reject(item.replyToId);
      } else queue.failed(item.id, uncertain);
      if (item.forward && queue.list().some(row => row.id === item.id && row.status === 'failed')) progress(item.id, 'failed');
      if (uncertain || (error instanceof ApiError && [403, 404, 409].includes(error.status))) reload();
    }
    render();
  }

  async function refreshHistory(
    chat: Chat, requested: Set<string>, uncertain: Set<string>, signal: AbortSignal,
    accessChecks: Set<string>,
  ) {
    const queryKey = historyKey(chat);
    const activity = opened === chat.chat_id;
    if (activity) opened = undefined;
    try {
      let request: AbortSignal | undefined;
      let verifiedAt = 0;
      let reused = false;
      const membership = memberSignal(chat.membership_id);
      // Reading from disk may race a live receipt or the user leaving this group.
      // Never publish the saved rows before validating the membership and cursor.
      const saved = boot ? (await Promise.all([readLocal(chat), restoreDraft(chat, membership)]))[0] : undefined;
      if (!current(signal) || !member(chat) || membership.aborted) return;
      const anchor = reading?.id === chat.membership_id ? reading.anchor : undefined;
      const page = await client.fetchQuery({
        ...options, queryKey,
        queryFn: ({ signal }) => {
          request = signal;
          const restarting = resetting.has(chat.membership_id);
          let previous = restarting ? undefined : historyOf(chat) ?? saved?.history;
          // An old allow-list could drop authorship even at the latest cursor.
          if (previous === saved?.history && saved?.refreshHeaders) previous = undefined;
          // Previous builds dropped the voice marker from their disk cache. Fetch
          // authoritative metadata instead of inferring playability from the MIME.
          if (previous === saved?.history && previous?.items.some(row => row.kind === 'file' &&
              row.attachment?.mime === 'audio/mp4' && !row.attachment.voice)) previous = undefined;
          const replies = cacheFor(chat);
          if (boot && previous && caughtUp(previous, chat, hints.get(chat.chat_id)) &&
              !queue.list(chat.chat_id).length && boot.now() < boot.checkedAt + CACHE_TTL) {
            verifiedAt = boot.checkedAt;
            reused = true;
            return Promise.resolve({ ...previous, items: replies.resolve(previous.items) });
          }
          return catchUp(chat, {
            replies,
            cached: () => restarting ? undefined : historyOf(chat) ?? previous,
            events: async after => {
              verifiedAt = Date.now();
              const delta = await getEvents(sessionId, chat.chat_id, after, signal, activity);
              if (Array.isArray(delta?.messages)) {
                for (const row of delta.messages) {
                  if (row?.deleted_at) transcriptions.forget(chat, row.message_id);
                }
              }
              if (Array.isArray(delta?.events) && delta.events.some(event =>
                event?.kind === 'membership.changed' || event?.kind === 'chat.updated')) {
                void client.invalidateQueries({ queryKey: ['groups', sessionId, chat.membership_id] });
              }
              return delta;
            },
            publish: data => {
              if (!current(signal) || !member(chat)) return;
              previous = data;
              if (!boot || historyOf(chat)) client.setQueryData<History>(queryKey, data);
              else if (reading?.id === chat.membership_id && saved) {
                reading.saved = { history: data, checkedAt: saved.checkedAt };
                reading.promise = Promise.resolve(reading.saved);
                render();
              }
              persist(chat, data);
            },
            snapshot: () => {
              if (boot && previous && current(signal) && member(chat)) {
                resetting.add(chat.membership_id);
                if (reading?.id === chat.membership_id) reading = undefined;
                verified.delete(chat.membership_id);
                void disk.dropHistory(boot.owner, chat);
                render();
              }
              verifiedAt = Date.now();
              return getHistory(sessionId, chat.chat_id, undefined, signal, activity);
            },
          });
        },
      });
      // TanStack may resolve a cancelled fetch with the pre-request cache.
      // It cannot authorize a retry or confirm an uncertain outgoing command.
      if (!request || request.aborted || !current(signal) || !member(chat) || membership.aborted) return;
      if (boot) {
        resetting.delete(chat.membership_id);
        if (reading?.id === chat.membership_id) reading = undefined;
        const latest = chats().find(row => row.membership_id === chat.membership_id)!;
        const complete = BigInt(page.snapshot_seq) >= BigInt(latest.last_event_seq) &&
          BigInt(page.snapshot_seq) >= BigInt(hints.get(chat.chat_id) ?? '0');
        if (complete) {
          verified.set(chat.membership_id, verifiedAt);
          cacheFor(chat).confirmDraft(page.items);
          if (selected === chat.chat_id) restorePosition(boot.positions, latest, page, accountId, anchor);
        }
        // A matching disk cursor was confirmed by saveList. On a new visit
        // an in-memory copy may have outlived manual clearing or LRU eviction.
        if (!reused || (activity && !saved)) persist(chat, page, complete ? verifiedAt : undefined);
        render();
        if (!complete) return;
      }
      if (!foreground || !online()) return;
      // An event committed after the list snapshot may also change the preview and badge.
      if (page.snapshot_seq !== chat.last_event_seq) again = true;
      resolveTargets(chat);
      const waiting = queue.list(chat.chat_id);
      if (!waiting.length) return;
      // If a POST timed out during this pass, its reconciliation needs a newer snapshot.
      if (waiting.some(item => item.status === 'uncertain' && !uncertain.has(item.id))) {
        for (const item of waiting) if (requested.has(item.id)) manual.add(item.id);
        again = true;
        return;
      }
      const resend = queue.reconcile({
        ...owner, chatId: chat.chat_id, membershipId: page.membership_id,
        canSend: writable(chat), canReply: supportsReplies(),
      }, page.items);
      for (const item of waiting) {
        if (item.forward && page.items.some(row => row.sender_id === accountId && row.client_message_id === item.id)) {
          progress(item.id, 'sent');
        }
        if (!requested.has(item.id)) continue;
        const retry = queue.retry(item.id);
        if (retry) resend.push(retry);
      }
      for (const item of resend) void transmit(chat, item);
      trimReplies(chat);
      render();
    } catch (error) {
      // Recheck the list once on an access change. Never apply the new membership's
      // messages to an old cache key or retry its outbox.
      if (current(signal) && error instanceof ApiError && [403, 404, 409].includes(error.status)
        && !accessChecks.has(chat.membership_id)) {
        if (reading?.id === chat.membership_id) { reading = undefined; render(); }
        accessChecks.add(chat.membership_id);
        again = true;
      }
    }
  }

  async function syncList(signal: AbortSignal) {
    const before = chats();
    const previousMode = voiceMode();
    const checked = Date.now();
    let request: AbortSignal | undefined;
    const page = await client.fetchQuery({
      ...options, queryKey: listKey, queryFn: async ({ signal }) => {
        request = signal;
        // Only the first foreground request counts. Polls and WSS reconnects
        // must never keep an unattended session alive.
        const activity = justOpened && foreground;
        justOpened = false;
        const incoming = await getChats(sessionId, signal, activity);
        return { ...incoming, items: mergeChatList(chats(), incoming.items, before) };
      },
    });
    if (!current(signal) || request?.aborted) return;
    const rows = page.items;
    // When a foreground refresh and a push tap share one query, its initiator
    // reconciles removed memberships before either caller opens any history.
    if (!request) return rows;
    if (previousMode !== transcriptionMode(page.capabilities)) transcriptions.forget();
    if (boot) {
      rechecking = !foreground || !online();
      // Use the entire list, including inactive chats whose queries were GC'd.
      void disk.saveList(boot.owner, page, checked, new Map(hints));
      boot.confirmList(page, checked);
      for (const chat of rows) {
        const last = chat.last_message;
        if (last?.deleted_at) {
          if (reading?.id === chat.membership_id) reading = undefined;
          const history = historyOf(chat);
          const cache = replies.get(chat.membership_id);
          if (cache) {
            const items = cache.applyDeletion(last, history?.items ?? []);
            if (history) client.setQueryData<History>(historyKey(chat), { ...history, items });
          }
        }
        if (!resetting.has(chat.membership_id) && caughtUp(historyOf(chat), chat, hints.get(chat.chat_id))) {
          verified.set(chat.membership_id, checked);
        }
      }
      render();
    }
    presence.reconcile(rows);
    for (const transfer of transfers.values()) {
      if (!rows.some(row => row.membership_id === transfer.source)) transfers.delete(transfer.id);
      else if (transfer.target && transfer.state !== 'sent' && !transfer.error &&
          !rows.some(row => row.membership_id === transfer.target?.membership_id)) {
        progress(transfer.id, 'failed', 'Чат получателя больше недоступен');
      }
    }
    queue.retain(owner, rows);
    const listed = new Map(rows.map(chat => [chat.chat_id, chat.last_event_seq]));
    for (const [chatId, seq] of hints) {
      const confirmed = listed.get(chatId);
      if (!confirmed || BigInt(confirmed) >= BigInt(seq)) hints.delete(chatId);
    }
    for (const old of before) {
      if (member(old)) {
        const last = listed.get(old.chat_id);
        if (last && BigInt(last) < BigInt(old.last_event_seq)) {
          hints.delete(old.chat_id);
          reads.forget(old.membership_id);
          if (boot) {
            if (reading?.id === old.membership_id) reading = undefined;
            resetting.delete(old.membership_id);
            verified.delete(old.membership_id);
            client.removeQueries({ queryKey: historyKey(old) });
            const replyId = replies.get(old.membership_id)?.draft;
            replies.delete(old.membership_id);
            if (replyId) cacheFor(old).restoreDraft(replyId);
          }
        }
        continue;
      }
      forget(old);
    }
    for (const chat of rows) void flushRead(chat);
    return rows;
  }

  async function checkPush(hint: ChatHint, signal: AbortSignal) {
    // A snapshot requested before the tap cannot vouch for a new membership.
    await client.cancelQueries({ queryKey: listKey });
    if (!current(signal)) return false;
    const rows = await syncList(controller.signal);
    const active = chats();
    return rows && current(signal) && canOpenPush(hint, rows) && canOpenPush(hint, active)
      ? active.find(item => item.chat_id === hint.chatId && item.membership_id === hint.membershipId)
      : undefined;
  }

  async function refresh(signal: AbortSignal, includeHistory: boolean, accessChecks: Set<string>, reuseList: boolean) {
    const requested = new Set(manual);
    const uncertain = new Set(queue.list().filter(item => item.status === 'uncertain').map(item => item.id));
    manual.clear();
    const rows = reuseList && !mediaCache.needsList() ? chats() : await syncList(signal).catch(() => undefined);
    if (!current(signal)) return;
    if (!rows) {
      for (const id of requested) {
        if (transfers.has(id)) progress(id, 'failed');
        else manual.add(id);
      }
      return;
    }
    const active = rows.find(row => row.chat_id === selected);
    const targets = new Set<string>();
    if (active) {
      // A personal signal can also uncover a missed chat.changed.
      const history = client.getQueryData<History>(historyKey(active));
      if (includeHistory || history?.snapshot_seq !== active.last_event_seq || hints.has(active.chat_id)) {
        targets.add(active.chat_id);
      }
    }
    for (const item of queue.list()) {
      if (item.status === 'uncertain' || requested.has(item.id)) targets.add(item.chatId);
    }
    await Promise.all(rows.filter(chat => targets.has(chat.chat_id))
      .map(chat => refreshHistory(chat, requested, uncertain, signal, accessChecks)));
    if (!current(signal)) return;
    if (!foreground || !online()) {
      for (const item of queue.list()) {
        if (item.forward && item.status === 'offline' && requested.has(item.id)) manual.add(item.id);
      }
      return;
    }
    for (const item of queue.list()) {
      if (item.forward && (requested.has(item.id) || uncertain.has(item.id)) &&
        item.status !== 'sending' && !manual.has(item.id)) progress(item.id, 'failed');
    }
  }

  function forget(chat: Chat) {
    const id = chat.membership_id;
    transcriptions.forget(chat);
    if (reading?.id === id) reading = undefined;
    resetting.delete(id);
    verified.delete(id);
    memberships.get(id)?.abort();
    memberships.delete(id);
    client.removeQueries({ queryKey: historyKey(chat) });
    client.removeQueries({ queryKey: ['groups', sessionId, id] });
    reads.forget(id);
    replies.delete(id);
    writes?.forget(id);
    restored.delete(id);
    restoring.delete(id);
    draftErrors.delete(id);
    updateDraft(id);
    errors.delete(id);
    fetchingMore.delete(id);
  }

  // Coalesce signals arriving during a fetch without losing the one after its snapshot.
  async function drain(signal: AbortSignal, reuseList = false) {
    syncing = true;
    const accessChecks = new Set<string>();
    do {
      again = false;
      const includeHistory = needsHistory;
      needsHistory = false;
      await refresh(signal, includeHistory, accessChecks, reuseList);
      reuseList = false;
    } while (again && foreground && current(signal));
    if (!signal.aborted) syncing = false;
  }

  function changed(chatId: string, seq: string) {
    const chat = chats().find(row => row.chat_id === chatId);
    if (chat && BigInt(chat.last_event_seq) >= BigInt(seq)) {
      if (selected !== chatId) return;
      const history = client.getQueryData<History>(historyKey(chat));
      if (history && BigInt(history.snapshot_seq) >= BigInt(seq)) return;
    }
    const previous = hints.get(chatId);
    if (!previous || BigInt(seq) > BigInt(previous)) hints.set(chatId, seq);
    requestRefresh(false);
  }

  function refreshPersonal(afterSignal = false) {
    if (!foreground || !current(controller.signal)) return;
    const profile = profileQuery(sessionId);
    if (afterSignal) void client.cancelQueries({ queryKey: profile.queryKey });
    void client.fetchQuery(profile).catch(() => { /* Keep the last confirmed profile until the next sync. */ });
    for (const queryKey of personalKeys) {
      // Initial requests without cached data are otherwise reused even if they
      // started before the notification's transaction committed.
      if (afterSignal) void client.cancelQueries({ queryKey, type: 'active' });
      void client.invalidateQueries({ queryKey });
    }
  }

  function reload() {
    refreshPersonal();
    requestRefresh(true);
  }

  function requestRefresh(includeHistory: boolean) {
    if (!foreground || !current(controller.signal)) return;
    needsHistory ||= includeHistory;
    if (syncing) again = true;
    else void drain(controller.signal);
  }

  async function loadMore(chat: Chat) {
    const key = historyKey(chat);
    const history = client.getQueryData<History>(key);
    const id = chat.membership_id;
    if (!history?.has_more || !history.items.length || fetchingMore.has(id)) return;
    const cache = cacheFor(chat);
    const revision = cache.revision;
    const signal = memberSignal(id);
    fetchingMore.add(id);
    errors.delete(id);
    render();
    try {
      const page = await prependHistory(chat, () => client.getQueryData<History>(key),
        before => getHistory(sessionId, chat.chat_id, before, signal, true));
      if (!page || !current(signal) || !member(chat) || revision !== cache.revision) return;
      client.setQueryData<History>(key, stored => {
        if (!stored || stored.items[0]?.created_seq !== history.items[0].created_seq ||
          stored.snapshot_seq !== page.snapshot_seq) return stored;
        const items = stored === history ? page.items : mergeHistory(stored.items, page.items);
        return { ...page, items: cache.resolve(items) };
      });
      persist(chat);
    } catch (error) {
      if (current(signal) && member(chat)) {
        if (error instanceof ApiError && error.code === 'stale_membership') reload();
        else errors.set(id, describe(error, strings.history)!);
      }
    } finally {
      fetchingMore.delete(id);
      if (current(signal)) render();
    }
  }

  async function open(request: () => Promise<Chat>) {
    const { signal } = controller;
    const chat = await request();
    if (!current(signal)) throw new ApiError(401, 'session_changed');
    // A GET that started before the POST cannot revoke the new membership.
    await client.cancelQueries({ queryKey: listKey });
    if (!current(signal)) throw new ApiError(401, 'session_changed');
    const known = chats().find(row => row.chat_id === chat.chat_id);
    if (known && known.membership_id !== chat.membership_id) forget(known);
    if (!known || known.membership_id !== chat.membership_id || known.hidden ||
        BigInt(known.last_event_seq) < BigInt(chat.last_event_seq)) {
      const rows = [chat, ...chats().filter(row => row.chat_id !== chat.chat_id)];
      queue.retain(owner, rows);
      client.setQueryData<ChatList>(listKey, page => ({ ...page, items: rows }));
    }
    reload();
    return chat;
  }

  let openingSaved: Promise<Chat> | undefined;
  function getSaved() {
    const known = chats().find(chat => chat.kind === 'saved');
    if (known) return Promise.resolve(known);
    if (!online() || !current(controller.signal)) return Promise.reject(new ApiError(0, 'offline'));
    openingSaved ??= open(() => openSaved(sessionId)).finally(() => { openingSaved = undefined; });
    return openingSaved;
  }

  // The source ID covers first open, before an outbox command has its own ID.
  async function saveMessage(source: Chat, row: Pick<Message, 'message_id' | 'content_version'>) {
    const { message_id: id, content_version } = row;
    const membership = source.membership_id;
    if (source.kind === 'saved' || !writable(source) || source.chat_id !== selected ||
        !foreground || !online() || transfers.get(id)?.state === 'sending') return;
    const known = chats().find(chat => chat.kind === 'saved');
    const pending = known && queue.list(known.chat_id).find(item => item.forward?.source_message_id === id);
    if (pending) {
      // Restore a dismissed retry action without issuing a second command.
      if (pending.status === 'failed') {
        startTransfer({ id: pending.id, source: membership, target: known, state: 'failed' });
        render();
      }
      return;
    }
    startTransfer({ id, source: membership, state: 'sending', retrySave: { message_id: id, content_version } });
    render();
    let target: Chat;
    try {
      target = await getSaved();
    } catch {
      if (current(controller.signal)) progress(id, 'failed');
      return;
    }
    if (!current(controller.signal) || source.chat_id !== selected || !member(source)) {
      transfers.delete(id);
      return;
    }
    if (queue.list(target.chat_id).some(item => item.forward?.source_message_id === id)) {
      transfers.delete(id);
      render();
      return;
    }
    const latest = replies.get(membership)?.contextMessage(id) ??
      historyOf(source)?.items.find(item => item.message_id === id);
    if (!latest || latest.deleted_at || latest.content_version !== content_version) {
      progress(id, 'failed', 'Сообщение изменилось или больше недоступно.');
    } else if (forward(source, latest, target)) {
      transfers.delete(id);
    } else progress(id, 'failed');
  }

  function start() {
    controller = new AbortController();
    syncing = false;
    let stop: (() => void) | undefined;
    let connected = false;
    function connect() {
      if (stop || !foreground || !online()) return;
      stop = watchEvents(change => {
        if (!change) reload();
        else if (change === 'presence.changed') presence.refresh();
        else if (change === 'call.changed') callsChanged();
        else if (change === 'room.changed') roomsChanged();
        else if (change === 'user.changed') {
          refreshPersonal(true);
          requestRefresh(false);
        } else changed(change.chatId, change.lastEventSeq);
      }, (ready, supportsPresence, supportsCalls, supportsVideo, supportsRooms) => {
        presence.connected(ready && supportsPresence);
        if (ready) {
          videoCalls = supportsVideo;
          roomsChanged(supportsRooms);
          callsChanged(supportsCalls);
        }
        if (connected && !ready) reload();
        connected = ready;
      }, typing);
    }
    function disconnect() {
      typing.reset();
      stop?.();
      stop = undefined;
      connected = false;
      presence.connected(false);
    }
    function activate(active: boolean) {
      if (foreground === active) return;
      foreground = active;
      if (!controller.signal.aborted && voiceMode()) render();
      if (active) {
        justOpened = true;
        connect();
        if (boot && firstActivation) {
          refreshPersonal();
          // SessionGate already checked the complete list. A subsequent WSS
          // ready still triggers its own post-subscription reconciliation.
          justOpened = false;
          needsHistory = true;
          void drain(controller.signal, true);
        } else reload();
        firstActivation = false;
      } else {
        writes?.flushAll();
        rechecking = true;
        disconnect();
      }
    }
    let firstActivation = true;
    activate(AppState.currentState !== 'background' && AppState.currentState !== 'inactive');
    const subscription = AppState.addEventListener('change', state => activate(state === 'active'));
    const { signal } = controller;
    function networkChanged(network: Network.NetworkState) {
      if (signal.aborted) return;
      const previous = reachable;
      reachable = network.isConnected !== false && network.isInternetReachable !== false;
      if (reachable !== previous) render();
      if (!reachable) {
        rechecking = true;
        disconnect();
      }
      else if (!previous) {
        connect();
        reload();
      }
    }
    const webNetwork = () => networkChanged({ isConnected: online() });
    let networkSubscription: ReturnType<typeof Network.addNetworkStateListener> | undefined;
    if (Platform.OS === 'web') {
      window.addEventListener('online', webNetwork);
      window.addEventListener('offline', webNetwork);
      webNetwork();
    } else {
      networkSubscription = Network.addNetworkStateListener(networkChanged);
      void Network.getNetworkStateAsync().then(networkChanged).catch(() => {});
    }
    const poll = setInterval(() => {
      if (connected) {
        presence.refresh();
        reload();
      }
    }, 60_000);
    const fallback = setInterval(() => { if (!connected) reload(); }, 5000);
    const expiration = setInterval(() => {
      if (queue.expire()) {
        for (const chat of chats()) trimReplies(chat);
        notice = strings.expired;
        render();
      }
    }, 1000);
    const unsubscribe = client.getQueryCache().subscribe(event => {
      if (event.type !== 'removed') return;
      const [scope, account, session, resource, , id] = event.query.queryKey;
      if (scope !== 'chat' || account !== accountId || session !== sessionId || resource !== 'history') return;
      const chat = chats().find(item => item.membership_id === id);
      if (chat) {
        verified.delete(chat.membership_id);
        trimReplies(chat);
      }
    });
    return () => {
      writes?.flushAll();
      unsubscribe();
      controller.abort();
      for (const active of memberships.values()) active.abort();
      memberships.clear();
      activate(false);
      subscription.remove();
      networkSubscription?.remove();
      if (Platform.OS === 'web') {
        window.removeEventListener('online', webNetwork);
        window.removeEventListener('offline', webNetwork);
      }
      clearInterval(poll);
      clearInterval(fallback);
      clearInterval(expiration);
      client.removeQueries({ queryKey: prefix });
      for (const queryKey of personalKeys) client.removeQueries({ queryKey });
      client.removeQueries({ queryKey: profileKey(sessionId) });
      queue.clear();
      reads.clear();
      transcriptions.forget();
      verified.clear();
      resetting.clear();
      reading = undefined;
      hints.clear();
      drafts.clear();
      restored.clear();
      restoring.clear();
      draftErrors.clear();
      replies.clear();
      resolving.clear();
      manual.clear();
      errors.clear();
    };
  }

  function send(chat: Chat, media?: Media) {
    const id = chat.membership_id;
    const cache = cacheFor(chat);
    const replyToId = cache.draft;
    const original = drafts.get(id);
    const preserveText = media?.kind === 'sticker' || media?.kind === 'voice';
    const draft = preserveText ? { text: '' } : original ?? emptyDraft;
    const validReply = () => {
      if (!replyToId) return true;
      const target = cache.get(replyToId);
      return supportsReplies() && !!target && !('deleted_at' in target);
    };
    if (!validReply() || submitting.has(id)) return false;

    function enqueue() {
      const item = queue.enqueue({
        chatId: chat.chat_id, membershipId: id, ...draft, media, replyToId, id: randomUUID(),
      }, online());
      if (!item) {
        errors.set(id, queue.list().length >= 20 ? strings.full : strings.invalid);
        saveDraft(chat, true);
      } else {
        typing.stop(chat);
        cache.draft = undefined;
        if (!preserveText) updateDraft(id);
        errors.delete(id);
        if (item.status === 'sending') void transmit(chat, item);
      }
      render();
      return !!item;
    }

    // Keep ordinary web sends synchronous. Linked mentions require a fresh roster.
    if (!writes && (media || !draft.mentions?.length)) return enqueue();
    const signal = memberSignal(id);
    const unchanged = () => current(signal) && selected === chat.chat_id && writable(chat) &&
      drafts.get(id) === original && replies.get(id) === cache && cache.draft === replyToId && validReply();
    submitting.add(id);
    const prepare = async () => {
      if (!media && draft.mentions?.length) {
        try {
          const roster = await chatCommands(sessionId, chat).members(signal);
          if (!unchanged()) return false;
          const mentions = currentMentions(draft, roster.items);
          if (mentions.length !== draft.mentions.length) {
            updateDraft(id, { text: draft.text, mentions });
            saveDraft(chat);
            errors.set(id, strings.mentionChanged);
            render();
            return false;
          }
        } catch {
          if (unchanged()) {
            errors.set(id, strings.mentionCheck);
            render();
          }
          return false;
        }
      }
      if (!writes) return enqueue();
      const removed = await writes.consume(chat, preserveText ? original : undefined);
      if (!unchanged()) {
        // The user may have edited the field or navigated away during I/O.
        if (current(signal) && member(chat)) saveDraft(chat, true);
        return false;
      }
      if (!removed) {
        saveDraft(chat);
        draftErrors.delete(id);
        errors.set(id, strings.draftClear);
        render();
        return false;
      }
      return enqueue();
    };
    return prepare().finally(() => submitting.delete(id));
  }

  function actions(chat: Chat | undefined, messages: Message[]) {
    const id = chat?.membership_id;
    const cache = id ? replies.get(id) : undefined;
    const replyId = cache?.draft;
    return {
      messages: cache?.visible(messages) ?? messages,
      canReply: !!chat && !chat.blocked && supportsReplies(),
      replyId, reply: replyId ? cache?.get(replyId) : undefined, replyFocus,
      getReply: (key: string) => cache?.get(key),
      contextRevision: cache?.revision ?? 0,
      getContextMessage: (key: string) => cache?.contextMessage(key),
      async onContext(messageId: string, signal: AbortSignal) {
        if (!chat) throw new ApiError(409, 'stale_membership');
        return context(chat, messageId, signal);
      },
      onReply(messageId: string) {
        if (!chat || !writable(chat) || !supportsReplies() || chat.chat_id !== selected) return;
        const row = cache?.contextMessage(messageId) ??
          historyOf(chat)?.items.find(item => item.message_id === messageId);
        if (!row || !cacheFor(chat).select(row)) return;
        saveDraft(chat);
        replyFocus++;
        trimReplies(chat);
        render();
      },
      onCancelReply() {
        if (!chat || !cache?.draft) return;
        cache.draft = undefined;
        saveDraft(chat);
        trimReplies(chat);
        render();
      },
      onSendWithoutReply(key: string) {
        if (!chat || !id || !writable(chat) || !queue.list(chat.chat_id).some(item =>
          item.id === key && item.membershipId === id && item.status === 'replyDeleted')) return;
        const item = queue.withoutReply(key, randomUUID(), online());
        if (!item) return;
        errors.delete(id);
        manual.delete(key);
        trimReplies(chat);
        if (item.status === 'sending') void transmit(chat, item);
        render();
      },
      pending: chat ? queue.list(chat.chat_id) : [],
      getDraft: () => (id && drafts.get(id)) || emptyDraft,
      subscribeDraft,
      fetchingMore: !!id && fetchingMore.has(id),
      error: notice ?? (id ? draftErrors.get(id) ?? errors.get(id) : undefined),
      onRead(seq: string) {
        if (!chat || !ready(chat) || chat.chat_id !== selected || !foreground || !current(controller.signal)) return;
        const latest = chats().find(row => row.membership_id === id);
        if (latest && canTrackRead(latest) && reads.observe(latest, seq)) void flushRead(latest);
      },
      onDraft(draft: Draft) {
        if (!chat || !id || !writable(chat)) return;
        updateDraft(id, draft);
        saveDraft(chat);
      },
      onSend: (media?: Media) => chat && writable(chat) ? send(chat, media) : false,
      onRetry(key: string) {
        if (!chat || chat.blocked || !queue.list(chat.chat_id).some(item => item.id === key)) return;
        if (!online()) {
          errors.set(chat.membership_id, strings.offline);
          render();
          return;
        }
        errors.delete(chat.membership_id);
        manual.add(key);
        reload();
      },
      onDiscard(key: string) {
        queue.remove(key);
        transfers.delete(key);
        manual.delete(key);
        if (id) errors.delete(id);
        if (chat) trimReplies(chat);
        render();
      },
      async onChangeMessage(messageId: string, action: MessageAction) {
        if (!chat) throw new ApiError(409, 'stale_membership');
        if (action.kind === 'edit' && action.draft.mentions?.length) {
          const signal = memberSignal(chat.membership_id);
          const roster = await chatCommands(sessionId, chat).members(signal);
          const prior = messages.find(message => message.message_id === messageId);
          if (!current(signal) || !member(chat)) throw new ApiError(409, 'stale_membership');
          if (currentMentions(action.draft, roster.items, prior).length !== action.draft.mentions.length) {
            throw new ApiError(422, 'invalid_mentions');
          }
        }
        if (action.kind !== 'reaction') return update(chat, messageId, action);
        const key = [chat.membership_id, messageId, action.emoji].join('/');
        return reactions.toggle(key, !action.add, add => update(chat, messageId, { ...action, add }));
      },
      onLoadMore() { if (chat) void loadMore(chat); },
      onReload() {
        if (id) {
          errors.delete(id);
          void writes?.flush(id);
        }
        notice = undefined;
        render();
        reload();
      },
    };
  }

  return {
    forward, getSaved, saveMessage,
    async checkOrigin(group: Chat, target: string, signal: AbortSignal) {
      const source = selected;
      const request = AbortSignal.any([signal, memberSignal(group.membership_id)]);
      const page = await readContext(group, target, () => historyOf(group), () =>
        getMessageContext(sessionId, group.chat_id, target, request, true));
      return current(request) && selected === source && member(group) &&
        page.items.some(row => row.message_id === target && !row.deleted_at);
    },
    latestTransfer,
    dismissTransfer(id: string) { transfers.delete(id); render(); },
    retryTransfer() {
      const source = chats().find(item => item.chat_id === selected);
      const transfer = latestTransfer(source?.membership_id);
      if (!transfer || !online() || transfer.state !== 'failed' || transfer.error) return;
      if (source && transfer.retrySave) return void saveMessage(source, transfer.retrySave);
      manual.add(transfer.id);
      progress(transfer.id, 'sending');
      reload();
    },
    start, listKey, historyKey, reload, open, actions, checkPush, presence, typing, checkedAt, ready, preview, canTrackRead, online,
    transcriptions, get foreground() { return foreground; },
    get callRevision() { return callRevision; },
    get roomRevision() { return roomRevision; },
    sendRoomLink,
    get videoCalls() { return videoCalls; },
    select(id?: string) {
      if (selected === id) return;
      writes?.flushAll();
      selected = id;
      opened = id;
      reading = undefined;
      if (id) {
        const chat = chats().find(row => row.chat_id === id && !row.hidden);
        if (boot && chat) void readLocal(chat);
        if (boot && foreground && !syncing && !hints.size && boot.now() < boot.checkedAt + 30_000) {
          needsHistory = true;
          void drain(controller.signal, true);
        } else reload();
      }
    },
  };
}

export function useChat(session: Session, selectedId?: string) {
  const client = useQueryClient();
  // Keep the unresolved request ID for this authenticated session, even
  // when the user closes Settings. Never retain the server's invitation code.
  const inviteAttempt = useState<string>();
  const boot = useContext(Live);
  const [, render] = useReducer(value => value + 1, 0);
  const accountId = session.profile.account_id;
  const sessionId = session.session_id;
  const sync = useMemo(() => createSync(client, accountId, sessionId, render, boot),
    [client, accountId, sessionId, boot]);
  // The coordinator owns fetch timing. Query observers own cached snapshots and request state.
  const list = useQuery<ChatList>({ queryKey: sync.listKey, queryFn: skipToken, initialData: boot?.initial });
  const incoming = useQuery({
    queryKey: ['groups', sessionId, 'inbox'], queryFn: ({ signal }) => incomingInvites(sessionId, signal),
    retry: false, networkMode: 'always',
  });
  const chats = list.data?.items ?? [];
  const chat = chats.find(row => row.chat_id === selectedId && !row.hidden);
  const feed = useQuery<History>({ queryKey: sync.historyKey(chat), queryFn: skipToken });
  // System alerts are an identity projection. They have no chat membership or message cursor.
  const securitySelected = selectedId === 'security';
  useEffect(() => sync.select(securitySelected ? undefined : selectedId), [sync, securitySelected, selectedId]);
  useEffect(sync.start, [sync]);
  const preview = chat && sync.preview(chat);
  const historyTime = chat && (sync.checkedAt(chat) ?? preview?.checkedAt);
  useEffect(() => {
    boot?.watchHistory(historyTime, selectedId);
    return () => boot?.watchHistory();
  }, [boot, historyTime, selectedId]);
  const locked = !!chat && !sync.ready(chat);
  const target = !locked && chat && !chat.hidden && eligible(chat) ? chat : undefined;
  useEffect(() => { sync.typing.select(target); }, [sync, target]);
  const actions = sync.actions(locked ? undefined : chat, locked ? [] : feed.data?.items ?? []);
  const chatsError = describe(list.error, strings.chats);
  return {
    savedEnabled: list.data?.capabilities?.saved_messages === true || chats.some(chat => chat.kind === 'saved'),
    getSaved: sync.getSaved, saveMessage: sync.saveMessage,
    forwardingEnabled: list.data?.capabilities?.forwarding === true,
    checkOrigin: sync.checkOrigin, forward: sync.forward, transfer: sync.latestTransfer(chat?.membership_id),
    dismissTransfer: sync.dismissTransfer, retryTransfer: sync.retryTransfer,
    voiceEnabled: list.data?.capabilities?.voice_messages === true,
    transcriptionMode: transcriptionMode(list.data?.capabilities),
    transcriptions: !locked && transcriptionMode(list.data?.capabilities) ? sync.transcriptions : undefined,
    canTranscribe: sync.foreground && sync.online(),
    chats, chat, presence: sync.presence, typing: sync.typing, securitySelected, system: list.data?.system, avatar: list.data?.own_avatar_id,
    loadingChats: list.isPending, chatsError, callRevision: sync.callRevision, videoCalls: sync.videoCalls,
    roomRevision: sync.roomRevision, sendRoomLink: sync.sendRoomLink,
    reconnecting: !!boot && (!sync.online() || (list.error instanceof ApiError && list.error.status === 0)),
    online: sync.online(), inviteAttempt,
    reloadChats: sync.reload, checkPush: sync.checkPush, incoming,
    openDirect: (id: string) => sync.open(() => openDirect(sessionId, id)),
    createGroup: (title: string, description: string | null) =>
      sync.open(() => createGroup(sessionId, { title, description })),
    acceptInvite: (id: string) => sync.open(() => acceptInvite(sessionId, id)),
    thread: {
      ...actions, locked, preview, trackRead: !!chat && sync.canTrackRead(chat),
      loading: !!chat && feed.isPending && !chatsError,
      // A POST receipt can precede a missed incoming message. Wait for continuous history
      // before advancing the cursor through that receipt.
      snapshotSeq: feed.data?.snapshot_seq ?? '0',
      error: actions.error ?? describe(feed.error, strings.history) ?? chatsError,
      hasMore: feed.data?.has_more ?? false,
    },
  };
}
