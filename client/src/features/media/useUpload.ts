import { useEffect, useRef, useState } from 'react'
import { AppState, Platform } from 'react-native'
import type { Chat } from '../../api/chat'
import { uploads, type Ticket } from '../../api/media'
import { ApiError } from '../../api/transport'
import { chooseFile, fileAvailable, releaseFile, transfer } from '../../platform/files'
import { fileInfo, transferred, type FileSource, type LocalFile, type UploadKind, type UploadPhase } from '../../sync/media'
import { useChats } from '../chatContext'
import { media, validation } from './strings'

type Attempt = {
  controller: AbortController
  file: LocalFile
  kind: UploadKind
  ticket?: Ticket
  phase: UploadPhase
  sent: number
  issue?: string
  restart?: boolean
}

export function useUpload(chat?: Chat, avatar = false, active = true) {
  const { session, dialog } = useChats()
  const service = uploads(session.session_id, chat)
  const current = useRef<Attempt | undefined>(undefined)
  const mounted = useRef(true)
  const [attempt, setAttempt] = useState<Attempt>()
  const [error, setError] = useState('')
  const [replacement, setReplacement] = useState<LocalFile>()
  const [dragging, setDragging] = useState(false)
  const replacementRef = useRef<LocalFile | undefined>(undefined)

  function discard(published = false, keepFile = false) {
    const active = current.current
    current.current = undefined
    if (!active) return
    active.controller.abort()
    if (active.ticket && !published) void service.cancel(active.ticket.upload_id).catch(() => {})
    if (!keepFile) releaseFile(active.file)
    if (mounted.current) setAttempt(undefined)
  }

  function replace(next?: LocalFile) {
    if (replacementRef.current) releaseFile(replacementRef.current)
    replacementRef.current = next
    if (mounted.current) setReplacement(next)
  }

  async function begin(file: LocalFile, mode?: UploadKind, retry = true, resume?: Ticket) {
    const info = fileInfo(file, mode)
    if (info.error) {
      if (info.error === 'photo' && !avatar && !fileInfo(file, 'file').error) {
        discard()
        const active: Attempt = { controller: new AbortController(), file, kind: 'photo',
          phase: 'original', sent: 0, issue: validation.photo }
        current.current = active
        setAttempt(active)
        setError('')
        return
      }
      if (current.current?.file !== file) releaseFile(file)
      setError(validation[info.error])
      return
    }
    if (!resume && !fileAvailable(file)) {
      if (current.current?.file === file) discard()
      else releaseFile(file)
      setError(media.choose)
      return
    }
    discard(!!resume, current.current?.file === file)
    const active: Attempt = { controller: new AbortController(), file, kind: info.kind,
      ticket: resume, phase: resume ? 'checking' : 'preparing', sent: 0 }
    current.current = active
    setError('')
    setAttempt({ ...active })
    const signal = active.controller.signal
    function update(fields: Partial<Attempt>) {
      if (signal.aborted || current.current !== active) return
      Object.assign(active, fields)
      setAttempt({ ...active })
    }
    try {
      const ticket = resume ?? await service.start(info, signal)
      if (signal.aborted) {
        if (!resume) void service.cancel(ticket.upload_id).catch(() => {})
        return
      }
      if (!resume) {
        update({ ticket, phase: 'transfer' })
        try {
          await transfer(file, ticket.put_url, ticket.headers, signal, sent => {
            if (active.phase === 'transfer' && sent > active.sent) update({ sent: transferred(sent, file.size).sent })
          })
        } catch {
          // A lost PUT response does not imply a missing object. Ask the API first.
          if (signal.aborted) return
        }
      }
      if (signal.aborted) return
      update({ phase: 'checking' })
      let state = resume ? await service.get(ticket.upload_id, signal) : undefined
      if (signal.aborted) return
      if (!state || state.status === 'pending') state = await service.complete(ticket.upload_id, signal)
      while (state.status === 'processing' || state.status === 'pending') {
        await new Promise(resolve => setTimeout(resolve, 1200))
        if (signal.aborted) return
        state = await service.get(ticket.upload_id, signal)
      }
      if (state.status === 'ready') update({ phase: 'ready' })
      else if (state.status === 'rejected' && (active.kind === 'video' || active.kind === 'photo') &&
        ['invalid_media', 'invalid_size', 'unsupported_type'].includes(state.reason ?? '')) {
        // Keep the original local file. Switching modes starts a separate scanned upload.
        update({ phase: 'original', issue: media.undecodable })
      } else if (state.status === 'rejected') update({ phase: 'rejected', issue: media.rejected })
      else update({ phase: 'failed', restart: true, issue: media.failed })
    } catch (reason) {
      if (signal.aborted) return
      if (retry && reason instanceof ApiError && reason.code === 'upload_missing') {
        void begin(file, info.kind, false)
      } else update({ phase: 'failed', issue: media.failed,
        restart: reason instanceof ApiError && [404, 409, 410, 422].includes(reason.status) })
    }
  }

  function select(file: LocalFile) {
    if (!mounted.current || current.current?.kind === 'voice') return releaseFile(file)
    if (current.current) replace(file)
    else void begin(file, avatar ? 'avatar' : undefined)
  }

  useEffect(() => {
    mounted.current = true
    let background = AppState.currentState === 'background'
    const sub = AppState.addEventListener('change', state => {
      if (state === 'background') background = true
      if (!background || state !== 'active') return
      background = false
      const active = current.current
      if (active?.ticket && (active.phase === 'checking' || active.phase === 'transfer' || active.phase === 'ready')) {
        void begin(active.file, active.kind, true, active.ticket)
      }
    })
    return () => {
      mounted.current = false
      sub.remove()
      replace()
      discard()
    }
  }, [session.session_id, chat?.membership_id])

  useEffect(() => {
    if (Platform.OS !== 'web' || dialog || avatar || !active) return
    const inThread = (event: Event) => event.target instanceof Element && !!event.target.closest('[data-sc="chat-detail"]')
    function take(event: ClipboardEvent | DragEvent) {
      setDragging(false)
      // Pasting into the sidebar search must never start a transfer.
      if (event.type === 'paste' && event.target instanceof Element && event.target.closest('nav,[role="navigation"]')) return
      const files = 'clipboardData' in event ? event.clipboardData?.files : event.dataTransfer?.files
      if (!files?.length) return
      // Suppress browser file navigation everywhere, but only attach inside the open thread.
      event.preventDefault()
      if (event.type === 'drop' && !inThread(event)) return
      if (files.length !== 1) return setError(media.one)
      const file = files[0]
      select({ name: file.name, size: file.size, mime: file.type, file, uri: URL.createObjectURL(file) })
    }
    function over(event: DragEvent) {
      if (!event.dataTransfer?.types.includes('Files')) return
      event.preventDefault()
      const allowed = inThread(event)
      event.dataTransfer.dropEffect = allowed ? 'copy' : 'none'
      setDragging(allowed)
    }
    function leave(event: DragEvent) { if (!event.relatedTarget) setDragging(false) }
    window.addEventListener('paste', take)
    window.addEventListener('dragover', over)
    window.addEventListener('dragleave', leave)
    window.addEventListener('drop', take)
    return () => {
      setDragging(false)
      window.removeEventListener('paste', take)
      window.removeEventListener('dragover', over)
      window.removeEventListener('dragleave', leave)
      window.removeEventListener('drop', take)
    }
  }, [avatar, dialog, active, chat?.membership_id])

  return {
    attempt, error, replacement, dragging,
    voice(file: LocalFile) {
      if (!mounted.current || current.current) return releaseFile(file)
      void begin(file, 'voice')
    },
    async pick(source?: FileSource) {
      setError('')
      try {
        const file = await chooseFile(avatar, source)
        if (file) select(file)
      } catch { setError(media.choose) }
    },
    retry() {
      const active = current.current
      if (active?.phase === 'failed') void begin(active.file, active.kind, true, active.restart ? undefined : active.ticket)
    },
    original() {
      const active = current.current
      if (active && (active.kind === 'photo' || active.kind === 'video') && active.phase !== 'rejected') {
        void begin(active.file, 'file')
      }
    },
    dismissError() { setError('') },
    replace(accept: boolean) {
      if (accept && replacement) {
        replacementRef.current = undefined
        void begin(replacement, avatar ? 'avatar' : undefined)
      }
      replace()
    },
    clear(published = false) {
      replace()
      discard(published)
      setError('')
    },
  }
}
