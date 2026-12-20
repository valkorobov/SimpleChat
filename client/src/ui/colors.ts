// Use outline for interactive boundaries. Divider is a decorative separator.
export const light = {
  canvas: '#F4F6F4', surface: '#FFFFFF', sent: '#D9EEE5', reaction: '#E8EDEB',
  text: '#192824', secondary: '#485C55', accent: '#006450', onAccent: '#FFFFFF',
  danger: '#AB2938', onDanger: '#FFFFFF', focus: '#3D53C9', outline: '#6B7E77',
  divider: '#DFE7E3', pressed: '#E1E9E5', selected: '#D0EBDF', placeholder: '#53655F',
  disabled: '#E5EAE7', onDisabled: '#56655F', backdrop: 'rgba(7,24,17,0.42)',
}

export type Palette = typeof light

export const dark: Palette = {
  canvas: '#111715', surface: '#1C2522', sent: '#203F36', reaction: '#2D3632',
  text: '#EDF6F1', secondary: '#BED0C9', accent: '#85E3C2', onAccent: '#10241D',
  danger: '#FFACB3', onDanger: '#37121A', focus: '#A6B8FF', outline: '#8C9E97',
  divider: '#35433D', pressed: '#323E39', selected: '#20463A', placeholder: '#ABC0B6',
  disabled: '#303934', onDisabled: '#B6C5BF', backdrop: 'rgba(0,0,0,0.62)',
}

export const lightHighContrast: Palette = {
  canvas: '#F8FAF9', surface: '#FFFFFF', sent: '#D5EFE3', reaction: '#E7EFEA',
  text: '#07100C', secondary: '#25372F', accent: '#004734', onAccent: '#FFFFFF',
  danger: '#830D24', onDanger: '#FFFFFF', focus: '#2436A4', outline: '#384F46',
  divider: '#667C71', pressed: '#D9E7DF', selected: '#C4E9D7', placeholder: '#31433A',
  disabled: '#E6ECE8', onDisabled: '#374A40', backdrop: 'rgba(7,24,17,0.68)',
}

export const darkHighContrast: Palette = {
  canvas: '#000000', surface: '#0C1410', sent: '#11382A', reaction: '#19241E',
  text: '#FFFFFF', secondary: '#DDEFE6', accent: '#97FAD4', onAccent: '#001C10',
  danger: '#FFC5CD', onDanger: '#230409', focus: '#D0D9FF', outline: '#BFD2C8',
  divider: '#7D9488', pressed: '#212F28', selected: '#073C2D', placeholder: '#D0E0D6',
  disabled: '#1E2723', onDisabled: '#D0DCD4', backdrop: 'rgba(0,0,0,0.74)',
}

export function paletteFor(scheme: 'light' | 'dark', highContrast: boolean) {
  if (scheme === 'dark') return highContrast ? darkHighContrast : dark
  return highContrast ? lightHighContrast : light
}
