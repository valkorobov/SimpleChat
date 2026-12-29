import type { Page } from '@playwright/test'

// A generated stream replaces the system picker, never capture the test
// runner's desktop. The SDK, tracks, server enforcement and viewers are real.
export async function installPicker(page: Page) {
  await page.evaluate(() => {
    navigator.mediaDevices.getDisplayMedia = async () => {
      const canvas = document.createElement('canvas')
      canvas.width = 480
      canvas.height = 270
      const ctx = canvas.getContext('2d')!
      let frame = 0
      const tick = () => {
        ctx.fillStyle = frame++ % 2 ? 'navy' : 'white'
        ctx.fillRect(0, 0, canvas.width, canvas.height)
      }
      window.setInterval(tick, 100)
      tick()
      return canvas.captureStream(10)
    }
  })
}
