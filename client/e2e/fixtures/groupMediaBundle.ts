import { build } from 'esbuild'

export async function groupMediaBundle() {
  const bundle = await build({
    entryPoints: ['e2e/fixtures/groupMedia.tsx'], write: false, platform: 'browser', bundle: true,
    alias: { 'react-native': 'react-native-web' }, resolveExtensions: ['.web.tsx', '.tsx', '.ts', '.js'],
    jsx: 'automatic', define: { 'process.env.NODE_ENV': '"production"', __DEV__: 'false' },
  })
  return bundle.outputFiles[0].text
}
