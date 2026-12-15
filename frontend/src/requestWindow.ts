// Share a request until both the I/O and the throttle window have finished.
// An invalidation after dispatch can queue one fresh request behind it.
const WINDOW_MS = 1000

interface Entry<T> {
  result: Promise<T>
  ready: Promise<void>
  started: boolean
  stale: boolean
}

export class RequestWindow<K, T> {
  private entries = new Map<K, Entry<T>>()

  invalidate(key: K) {
    const entry = this.entries.get(key)
    if (entry) entry.stale = true
  }

  covers(key: K) {
    const entry = this.entries.get(key)
    return !!entry && !entry.stale
  }

  run(key: K, request: () => Promise<T>, onQueue?: () => void): Promise<T> {
    const previous = this.entries.get(key)
    if (previous && (!previous.started || !previous.stale)) {
      previous.stale = false
      return previous.result
    }

    onQueue?.()
    let nextStart = 0
    const result = (previous?.ready ?? Promise.resolve()).then(() => {
      entry.started = true
      nextStart = performance.now() + WINDOW_MS
      return request()
    })
    const ready = result.catch(() => { entry.stale = true }).then(() => {
      const delay = nextStart - performance.now()
      if (delay > 0) return new Promise<void>((resolve) => setTimeout(resolve, delay))
    }).then(() => {
      if (this.entries.get(key) === entry) this.entries.delete(key)
    })
    const entry: Entry<T> = { result, ready, started: false, stale: false }
    this.entries.set(key, entry)
    return result
  }
}
