// A fast second tap must see the first tap's intent, even before its HTTP
// response arrives. Other emoji and messages remain independent.
export class ReactionQueue {
  private readonly pending = new Map<string, { add: boolean; done: Promise<void> }>()

  toggle(key: string, mine: boolean, send: (add: boolean) => Promise<void>) {
    const previous = this.pending.get(key)
    const add = !(previous?.add ?? mine)
    const done = (previous?.done ?? Promise.resolve()).catch(() => {}).then(() => send(add))
    this.pending.set(key, { add, done })
    return done.finally(() => {
      if (this.pending.get(key)?.done === done) this.pending.delete(key)
    })
  }
}
