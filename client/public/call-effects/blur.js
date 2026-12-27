// The input and person mask must always belong to the same frame.
import { FilesetResolver, ImageSegmenter } from './runtime/vision_bundle.mjs'

const root = new URL('.', self.location.href)
const files = await FilesetResolver.forVisionTasks(root.href + 'runtime', true)
const segmenter = await ImageSegmenter.createFromOptions(files, {
  baseOptions: { modelAssetPath: root.href + 'selfie_segmenter.tflite' },
  runningMode: 'VIDEO', outputConfidenceMasks: true, outputCategoryMask: false,
})

const mask = new OffscreenCanvas(1, 1)
const result = new OffscreenCanvas(1, 1)
const matte = mask.getContext('2d')
const ctx = result.getContext('2d')
if (!matte || !ctx || !('filter' in ctx)) throw Error('Unsupported effect')

self.onmessage = ({ data: { frame, time } }) => {
  try {
    const { width, height } = frame
    if (result.width !== width || result.height !== height) {
      result.width = width
      result.height = height
    }
    segmenter.segmentForVideo(frame, time, ({ confidenceMasks }) => {
      const person = confidenceMasks[0]
      const values = person.getAsFloat32Array()
      if (mask.width !== person.width || mask.height !== person.height) {
        mask.width = person.width
        mask.height = person.height
      }
      const pixels = matte.createImageData(mask.width, mask.height)
      for (let i = 0; i < values.length; i++) {
        pixels.data[4 * i + 3] = (values[i] - .55) * 1020
      }
      matte.putImageData(pixels, 0, 0)
      ctx.globalCompositeOperation = 'copy'
      ctx.drawImage(mask, 0, 0, width, height)
      ctx.globalCompositeOperation = 'source-in'
      ctx.drawImage(frame, 0, 0)
      ctx.globalCompositeOperation = 'destination-over'
      ctx.filter = 'blur(16px)'
      ctx.drawImage(frame, -12, -12, width + 24, height + 24)
      ctx.filter = 'none'
      const output = result.transferToImageBitmap()
      self.postMessage(output, [output])
    })
  } finally { frame.close() }
}
self.postMessage('ready')
