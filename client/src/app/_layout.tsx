import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Slot } from 'expo-router'
import { useEffect, useState } from 'react'
import { SafeAreaProvider } from 'react-native-safe-area-context'
import { Gate } from '../features/offline/Gate'
import { ThemeProvider } from '../ui/theme'

function PrivateRoutes() {
  const [queries] = useState(() => new QueryClient())
  useEffect(() => () => queries.clear(), [queries])
  return <QueryClientProvider client={queries}><Slot /></QueryClientProvider>
}

export default function Root() {
  return <SafeAreaProvider><ThemeProvider><Gate><PrivateRoutes /></Gate></ThemeProvider></SafeAreaProvider>
}
