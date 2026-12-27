import type { Savings } from './model.ts'

type Network = EventTarget & { type?: string; saveData?: boolean }
export function network() {
  return (navigator as Navigator & { connection?: Network }).connection
}

// effectiveType describes speed, not the physical network. A slow Wi-Fi
// connection must not be mistaken for cellular service.
export function mobileAvailable(connection = network()) {
  return !!connection?.type && !['unknown', 'none'].includes(connection.type)
}

export function saving(mode: Savings, connection = network()) {
  return mode === 'always' || (mode === 'mobile' && (connection?.type === 'cellular' || connection?.saveData === true))
}
