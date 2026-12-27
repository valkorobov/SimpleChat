import { Slot } from 'expo-router'
import { SafeAreaProvider } from 'react-native-safe-area-context'
import { Gate } from '../features/offline/Gate'
import { ThemeProvider } from '../ui/theme'

export default function Root() {
  return <SafeAreaProvider><ThemeProvider><Gate><Slot /></Gate></ThemeProvider></SafeAreaProvider>
}
