import type { Worker } from '@playwright/test'

// Headless Chrome can return an empty notification list even when the
// provider delivered a push and Chrome accepted the display request. Keep
// the successful requests in this disposable worker, never in the test log.
export async function observeNotifications(worker: Worker) {
  await worker.evaluate(() => {
    const { registration } = self as unknown as { registration: ServiceWorkerRegistration }
    const show = registration.showNotification.bind(registration)
    const submitted: { title: string; body?: string; data?: unknown }[] = []
    Reflect.set(self, 'submitted', submitted)
    registration.showNotification = async (title, options) => {
      await show(title, options)
      submitted.push({ title, body: options?.body, data: options?.data })
    }
  })
}
