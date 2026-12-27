import { maxSize, MiB } from '../../sync/media.ts'

export const media = {
  attach: 'Прикрепить файл', photos: 'Фото и видео', files: 'Файлы', cancel: 'Отмена',
  drop: 'Отпустите файл, чтобы прикрепить',
  libraryHint: 'Выбрать из медиатеки', documentsHint: 'В исходном виде до 100 МиБ',
  uploading: 'Загрузка', attached: 'Убрать вложение', retryOpen: 'Открыть снова',
  expand: 'Показать подпись', collapse: 'Свернуть подпись', zoom: 'Увеличить', zoomOut: 'Уменьшить',
  photoViewer: 'Просмотр фото', videoViewer: 'Просмотр видео', pan: 'Область фото',
  loadingPhoto: 'Загружаем фото…', loadingStickers: 'Загружаем стикеры…', downloading: 'Скачиваем файл…',
  downloadFailed: 'Не удалось скачать файл. Нажмите, чтобы повторить.',
  dismissError: 'Скрыть ошибку', percent: (amount: number) => amount + ' %',
  caption: 'Подпись', stickers: 'Стикеры', sticker: 'Стикер', video: 'Видео', photo: 'Фото', file: 'Файл',
  stickerName: (label: string) => 'Стикер ' + label, open: (name: string) => 'Открыть ' + name,
  download: (name: string) => 'Скачать ' + name, failed: 'Не удалось загрузить файл.',
  unavailable: 'Не удалось открыть файл. Повторите попытку.',
  checking: 'Проверяем файл', preparing: 'Подготовка', ready: 'Файл готов',
  retry: 'Повторить загрузку', remove: 'Отменить загрузку', choose: 'Выберите файл заново.',
  replace: 'Заменить вложение?', replaceAction: 'Заменить', one: 'Выберите один файл',
  original: 'Отправить файлом', metadata: 'В исходном файле сохранятся метаданные, включая место съёмки.',
  undecodable: 'Не удалось подготовить предпросмотр. Можно отправить оригинал файлом.',
  rejected: 'Файл не прошёл проверку. Выберите другой файл.',
  avatar: 'Изменить аватар', saveAvatar: 'Сохранить аватар', cancelAvatar: 'Отменить изменение аватара',
  noStickers: 'Нет доступных стикеров.',
}

export const validation = {
  voice: 'Голосовое сообщение превышает 10 МиБ. Запишите короче.',
  name: 'Переименуйте файл и выберите его заново.',
  format: 'Формат не подходит для просмотра.', empty: 'Нельзя отправить пустой файл.',
  photo: `Размер фото превышает ${maxSize.photo} МиБ. Выберите другое фото.`,
  video: `Размер видео превышает ${maxSize.video} МиБ. Выберите другое видео.`,
  file: `Размер файла превышает ${maxSize.file} МиБ. Выберите другой файл.`,
  avatar: `Размер аватара превышает ${maxSize.avatar} МиБ. Выберите другое фото.`,
}

export function bytes(size: number) {
  if (size < 1024) return size + ' Б'
  const [amount, suffix] = size >= MiB ? [size / MiB, ' МиБ'] : [size / 1024, ' КиБ']
  return amount.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + suffix
}

export function fileDetails(file: { size: number; duration?: number | null }) {
  const time = Math.round(file.duration ?? 0)
  return bytes(file.size) + (time ? ' · ' + Math.floor(time / 60) + ':' + String(time % 60).padStart(2, '0') : '')
}
