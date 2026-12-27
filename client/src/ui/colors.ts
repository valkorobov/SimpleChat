// Full-screen backgrounds stay pure black/white. Only panels and messages
// step away from the canvas. Use outline for controls, divider for separators.
export const light = {
  canvas: '#FFFFFF', surface: '#F5F5F5', sent: '#E3E3E3', reaction: '#EBEBEB',
  text: '#000000', secondary: '#555555', accent: '#0052CB', onAccent: '#FFFFFF',
  danger: '#000000', onDanger: '#FFFFFF', focus: '#1D64EE', outline: '#787878',
  divider: '#DEDEDE', pressed: '#EAEAEA', selected: '#DCDCDC', placeholder: '#5A5A5A',
  disabled: '#E6E6E6', onDisabled: '#5A5A5A', backdrop: 'rgba(0,0,0,0.42)',
}

export type Palette = typeof light

export const dark: Palette = {
  canvas: '#000000', surface: '#161616', sent: '#2B2B2B', reaction: '#202020',
  text: '#FFFFFF', secondary: '#B5B5B5', accent: '#62A6FF', onAccent: '#000000',
  danger: '#FFFFFF', onDanger: '#000000', focus: '#549BFF', outline: '#858585',
  divider: '#303030', pressed: '#242424', selected: '#343434', placeholder: '#A7A7A7',
  disabled: '#292929', onDisabled: '#A7A7A7', backdrop: 'rgba(0,0,0,0.62)',
}

export const lightHighContrast: Palette = {
  ...light,
  surface: '#F3F3F3', sent: '#E0E0E0', reaction: '#E9E9E9',
  secondary: '#343434', accent: '#003891', focus: '#003891', outline: '#424242',
  divider: '#676767', pressed: '#E6E6E6', selected: '#D8D8D8', placeholder: '#3F3F3F',
  disabled: '#E3E3E3', onDisabled: '#3F3F3F', backdrop: 'rgba(0,0,0,0.68)',
}

export const darkHighContrast: Palette = {
  ...dark,
  surface: '#101010', sent: '#272727', reaction: '#1B1B1B',
  secondary: '#DEDEDE', accent: '#9BC8FF', focus: '#9BC8FF', outline: '#BEBEBE',
  divider: '#959595', pressed: '#202020', selected: '#303030', placeholder: '#C8C8C8',
  disabled: '#222222', onDisabled: '#C8C8C8', backdrop: 'rgba(0,0,0,0.74)',
}

export function paletteFor(scheme: 'light' | 'dark', highContrast: boolean) {
  if (scheme === 'dark') return highContrast ? darkHighContrast : dark
  return highContrast ? lightHighContrast : light
}
