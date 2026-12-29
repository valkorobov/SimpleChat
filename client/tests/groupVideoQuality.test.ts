import { strict as assert } from 'node:assert'
import { test } from 'node:test'
import { VideoPreset } from 'livekit-client'
import {
  cameraCapture, groupPublishDefaults, limitVideoCapture, previewVideo, screenCapture,
} from '../src/features/groupCalls/videoQuality.ts'

test('both group cameras prefer UHD and allow 120 fps at smaller native resolutions', () => {
  for (const front of [true, false]) {
    const options = cameraCapture(front)
    assert.equal(options.facingMode, front ? 'user' : 'environment')
    assert.deepEqual(options.resolution, { width: 3840, height: 2160 })
    assert.deepEqual(options.frameRate, { ideal: 120, max: 120 })
  }
  assert.equal(previewVideo.width.ideal, 640)
  assert.equal(previewVideo.frameRate.ideal, 15)
  assert.equal(screenCapture.audio, false)
  assert.equal(screenCapture.resolution.frameRate, 120)
})

test('group camera and screen simulcast each fit the full 50 Mbit/s budget', () => {
  const options = groupPublishDefaults(VideoPreset)
  assert.equal(options.simulcast, true)
  for (const [top, layers] of [
    [options.videoEncoding, options.videoSimulcastLayers],
    [options.screenShareEncoding, options.screenShareSimulcastLayers],
  ] as const) {
    assert.ok(top && layers)
    assert.equal(top.maxFramerate, 120)
    assert.deepEqual(layers.map(p => [p.width, p.height, p.encoding.maxFramerate]), [
      [320, 180, 15], [640, 360, 30],
    ])
    assert.equal(layers.reduce((sum, p) => sum + p.encoding.maxBitrate, top.maxBitrate), 50_000_000)
  }
})

test('only oversize captures are constrained, according to their actual orientation', async () => {
  async function limits(width: number, height: number, frameRate: number) {
    let result: MediaTrackConstraints | undefined
    await limitVideoCapture({
      getSettings: () => ({ width, height, frameRate }),
      applyConstraints: async constraints => { result = constraints },
    } as MediaStreamTrack)
    return result
  }
  assert.equal(await limits(1920, 1080, 120), undefined)
  assert.equal(await limits(720, 1280, 60), undefined)
  assert.equal(await limits(2160, 3840, 120), undefined)
  const fps = { ideal: 120, max: 120 }
  assert.deepEqual(await limits(5120, 2880, 60), {
    width: { max: 3840 }, height: { max: 2160 }, frameRate: fps,
  })
  assert.deepEqual(await limits(2304, 4096, 90), {
    width: { max: 2160 }, height: { max: 3840 }, frameRate: fps,
  })
  assert.deepEqual((await limits(1280, 720, 240))?.frameRate, fps)
})
