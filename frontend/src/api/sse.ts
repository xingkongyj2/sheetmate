/**
 * GET / POST + Server-Sent Events 读取器。
 * 每收到一个 `data: {...}` 就回调一次；`data: [DONE]` 表示结束。
 */
import type { AgentEvent } from './types'
import { ApiError } from './http.ts'

export interface StreamOptions {
  /** 超过该毫秒数既未收到事件也未收到心跳时，主动判定为连接假死并抛出可重连错误。 */
  idleTimeoutMs?: number
  /** HTTP 200 事件流已建立时触发。 */
  onOpen?: () => void
  /** 收到任意流字节（包括 `: ping` 心跳）时触发。 */
  onActivity?: () => void
}

export interface StreamHandle {
  done: Promise<void>
  abort: () => void
  getLastEventId: () => string | null
  getLastActivityAt: () => number
  isOpen: () => boolean
}

function abortError(): Error {
  const err = new Error('The operation was aborted.')
  err.name = 'AbortError'
  return err
}

function readWithAbort(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  signal: AbortSignal,
): Promise<ReadableStreamReadResult<Uint8Array>> {
  if (signal.aborted) return Promise.reject(abortError())
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(abortError())
    signal.addEventListener('abort', onAbort, { once: true })
    reader.read().then(
      (result) => {
        signal.removeEventListener('abort', onAbort)
        resolve(result)
      },
      (err) => {
        signal.removeEventListener('abort', onAbort)
        reject(err)
      },
    )
  })
}

export function postStream(
  url: string,
  body: unknown,
  onEvent: (event: AgentEvent) => void,
  options?: StreamOptions,
): StreamHandle {
  return stream(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(body ?? {}),
  }, onEvent, null, options)
}

export function getStream(
  url: string,
  onEvent: (event: AgentEvent) => void,
  lastEventId?: string,
  options?: StreamOptions,
): StreamHandle {
  const headers: Record<string, string> = { Accept: 'text/event-stream' }
  if (lastEventId) headers['Last-Event-ID'] = lastEventId
  return stream(url, { method: 'GET', headers }, onEvent, lastEventId ?? null, options)
}

function stream(
  url: string,
  init: RequestInit,
  onEvent: (event: AgentEvent) => void,
  initialEventId: string | null = null,
  options: StreamOptions = {},
): StreamHandle {
  const controller = new AbortController()
  const idleTimeoutMs = options.idleTimeoutMs && options.idleTimeoutMs > 0 ? options.idleTimeoutMs : 0
  let lastEventId: string | null = initialEventId
  let lastActivityAt = Date.now()
  let opened = false
  let timedOut = false
  let idleTimer: ReturnType<typeof setTimeout> | undefined

  const clearIdleTimer = () => {
    if (idleTimer !== undefined) {
      clearTimeout(idleTimer)
      idleTimer = undefined
    }
  }

  const touchActivity = () => {
    lastActivityAt = Date.now()
    if (idleTimeoutMs > 0) {
      clearIdleTimer()
      idleTimer = setTimeout(() => {
        timedOut = true
        controller.abort()
      }, idleTimeoutMs)
    }
  }

  const dispatchChunk = (chunk: string): boolean => {
    const lines = chunk.split(/\r?\n/)
    const dataLines: string[] = []
    for (const line of lines) {
      if (line.startsWith('id:')) {
        const idValue = line.slice(3).replace(/^ /, '')
        if (idValue && !idValue.includes('\0')) lastEventId = idValue
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).replace(/^ /, ''))
      }
    }
    const payload = dataLines.join('\n')
    if (!payload) return false
    if (payload === '[DONE]') return true
    let event: AgentEvent
    try {
      event = JSON.parse(payload)
    } catch {
      return false
    }
    onEvent(event)
    return false
  }

  const done = (async () => {
    let reader: ReadableStreamDefaultReader<Uint8Array> | null = null
    touchActivity()
    try {
      const resp = await fetch(`/api${url}`, {
        ...init,
        credentials: 'include',
        signal: controller.signal,
      })
      if (timedOut) throw new ApiError('回复连接长时间无响应')
      if (!resp.ok || !resp.body) {
        let message = `请求失败（${resp.status}）`
        try {
          const data = await resp.json()
          message = data?.error?.message ?? message
        } catch {
          /* 不是 JSON */
        }
        throw new ApiError(message, resp.status)
      }
      opened = true
      touchActivity()
      options.onOpen?.()
      reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { value, done: finished } = await readWithAbort(reader, controller.signal)
        if (finished) {
          buffer += decoder.decode()
          if (buffer.trim() && dispatchChunk(buffer)) return
          throw new ApiError('回复连接已中断')
        }
        touchActivity()
        options.onActivity?.()
        buffer += decoder.decode(value, { stream: true })
        let boundary: RegExpExecArray | null
        while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
          const chunk = buffer.slice(0, boundary.index)
          buffer = buffer.slice(boundary.index + boundary[0].length)
          if (dispatchChunk(chunk)) return
        }
      }
    } catch (err) {
      if (timedOut) throw new ApiError('回复连接长时间无响应')
      throw err
    } finally {
      clearIdleTimer()
      if (reader) {
        void reader.cancel().catch(() => undefined)
        try { reader.releaseLock() } catch { /* 已释放 */ }
      }
    }
  })()
  return {
    done,
    abort: () => {
      clearIdleTimer()
      controller.abort()
    },
    getLastEventId: () => lastEventId,
    getLastActivityAt: () => lastActivityAt,
    isOpen: () => opened,
  }
}
