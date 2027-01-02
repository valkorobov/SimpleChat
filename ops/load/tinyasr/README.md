# Автономный пилот TinyASR на Raspberry Pi 4B

[Результаты](../REPORT.md#tinyasr-на-raspberry-pi-4b) · [Обезличенные измерения](results.json) · [Сервер](https://github.com/alesha-pro/tinyasr-server) · [Модель](https://huggingface.co/alesha-pro/TinyASR-RU-IT)

Пилот измеряет время от локального HTTP-запроса с готовым M4A до ответа с текстом. Включены чтение файла и запуск FFmpeg. Скачивание из MinIO, очередь SimpleChat и интерфейс клиента в это время не входят. Сервер работает в отдельном контейнере с отключённой сетью, без доступа к томам и ключам рабочего приложения. Python управляет измерениями, распознавание выполняет Rust.

## Подготовка на MacBook

Нужны Docker с Linux ARM64, Python из `backend/.venv`, Go версии из `backend/media-go/go.mod`, голос Milena для `say`, FFmpeg, rsync и доступ к публичным GitHub, Hugging Face и crates.io. Запускать команды из корня SimpleChat в Bash. Размещать файлы вне рабочей копии. В каталог `pilot` попадут только тестовые данные, модель и инструменты. На Pi контроллер монтирует этот каталог с меткой SELinux `:Z`.

```bash
set -euo pipefail
out=$(mktemp -d)
mkdir -p "$out"/{pilot/models,pilot/voices,data}
git clone https://github.com/alesha-pro/tinyasr-server.git "$out/source"
git -C "$out/source" checkout --detach 2e45ef69587fa4644ea64aba48ce5c7b118be7d7
docker run --rm --platform linux/arm64 -e RUSTFLAGS='-C target-cpu=generic' \
  -v "$out/source:/src" -w /src \
  rust:1.93-slim-bookworm@sha256:5b9332190bb3b9ece73b810cd1f1e9f06343b294ce184bcb067f0747d7d333ea \
  cargo build --locked --release --bin tinyasr-server
cp "$out/source/target/release/tinyasr-server" "$out/pilot/tinyasr-generic"
cp ops/load/tinyasr/{control,measure}.py "$out/pilot/"
(
  cd "$out/pilot/models"
  curl -fsSL https://huggingface.co/alesha-pro/TinyASR-RU-IT/resolve/f485418f3326d2b9c07fa233f4f529b9678b3b40/en-ru-uk.tzf.gz -o en-ru-uk.tzf.gz
  curl -fsSL https://huggingface.co/TelegramMessenger/TinyASR/resolve/688bb321efd4609a4ff1378647faba0a6ce4e48e/models/silero_vad.onnx.gz -o silero_vad.onnx.gz
  shasum -a 256 -c <<'HASHES'
958637b6342deec87e18c991a19368440772367447c94f438f2d05c27f0515cf  en-ru-uk.tzf.gz
4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13  silero_vad.onnx.gz
HASHES
)
python3 ops/load/tinyasr/fixtures.py "$out/pilot/voices"
PYTHONPATH=backend/src backend/.venv/bin/python ops/load/tinyasr/golos.py "$out/pilot/voices"
```

В пилоте исполняемый файл `tinyasr-generic` имел SHA-256 `2f84139c9c38144f42e61c57350345dde2e3a68e24ae4b6b7cc884f0f20176bc`. Параметр `RUSTFLAGS` переопределяет `target-cpu=native` из проекта. Сборка с `target-cpu=cortex-a72` завершилась с SIGILL при загрузке сжатых весов, с предварительно распакованными файлами прошла пробу. Для сравнения всех вариантов использовали одну переносимую сборку с исходными gzip-файлами.

**Данные.** [Синтезатор](fixtures.py) формирует моно AAC-LC, 24 кГц, 48 кбит/с. Пятиминутный пример повторяет минутную историю пять раз, шум добавляется с фиксированным начальным значением, названия для озвучивания записаны фонетически. [Вторая выборка](golos.py) берёт первые 12 тестовых записей каждого раздела `crowd` и `farfield` из [Golos](https://huggingface.co/datasets/SberDevices/Golos) в [формате Opus](https://huggingface.co/datasets/Sh1man/golos_opus/tree/931f5c412a8045e0b03b9e5584072f0810c41dcc). Проверяем версию в адресах Hugging Face. Чётные позиции с нуля перепаковываем в WebM/Opus, нечётные конвертируем в M4A/AAC. Обе ветки проходят через [функцию Media](../../../backend/media-go/internal/formats/voice.go). В каждом формате разные фразы. Сравнение точности форматов или устройств по этому набору невозможно.

## Запуск на Raspberry Pi

Для автономных серий на Pi нужны cgroup v2, Docker, Python 3.9+, датчики температуры и частоты, работающий проект `simplechat` и локальный образ `simplechat-backend:local` с Python 3 и FFmpeg. Используем образ как готовую среду с заменой точки входа. Программа обращается только к `127.0.0.1` внутри контейнера. Временные файлы и журнал находятся в tmpfs. Образ, модели и данные загружаются до начала измерений.

```bash
base=$(ssh raspberry-global 'mktemp -d "$HOME/sc-tinyasr-XXXXXXXX"')
rsync -rltp --exclude='*.json' "$out/pilot/" "raspberry-global:$base/pilot/"
ssh raspberry-global "cd '$base/pilot' && bash -se" <<'RUN'
set -o pipefail
python3 control.py bench --threads 2 | tee ../t2.jsonl
python3 control.py quality --threads 2 | tee ../quality.jsonl
python3 control.py bench --threads 4 | tee ../t4.jsonl
python3 control.py bench --threads 1 | tee ../t1.jsonl
python3 control.py golos --threads 2 > ../golos.jsonl
python3 control.py probe --threads 4 --beam 1 --lengths 30 30 30 > ../beam1.jsonl
RUN
rsync -rlt "raspberry-global:$base/*.jsonl" "$out/data/"
python3 ops/load/tinyasr/analyze.py "$out/data" "$out/pilot/voices" > "$out/standalone.json"
```

[Контроллер](control.py) сверяет идентификаторы, перезапуски и состояние рабочих контейнеров до и после серии и примерно каждые 20 с. Каждые 2 с проверяет температуру и наличие памяти. Условия остановки — от 75 °C, менее 512 МиБ доступной памяти, более 256 страниц подкачки в любом направлении за серию либо нарушение состояния приложения. Контроллер предполагает один тест за раз.

[Измеритель](measure.py) проверяет готовность, измеряет простой 20 с до и после работы, отправляет последовательно 5, 15, 30, 60, 30, 30 и 300 с речи. Простой после обработки показывает, сколько памяти процесс продолжает удерживать. Для 30 с считаем медиану трёх повторов. Остальные длительности представлены одним запросом на конфигурацию. CPU из `cpu.stat` включает FFmpeg и измеритель. 100% соответствует одному ядру. PSS из `smaps_rollup` относится только к серверу TinyASR, с шагом 250 мс во время запроса. Всплески при загрузке модели могут остаться вне измерений.

[Анализатор](analyze.py) удаляет текст ответов, считает расстояние Левенштейна в словах. WER — сумма ошибок, делённая на число слов в эталонах. Убираем регистр и пунктуацию, заменяем «ё» на «е», разделяем слова по дефису. Цифры остаются цифрами, расхождения в написании чисел входят в WER. В показателе `unique_clean` учтены только четыре разных чистых фразы.

## Влияние на чат

[Сценарий ABBA](contend.py) запускается отдельно после автономных измерений. Как и в [пилоте Presence](../README.md#сравнение-presence-на-raspberry-pi), подготовьте чистую копию и десять ARM64-бинарников и [образ Media для автономной сборки](../README.md#образ-media-для-автономной-сборки-arm64). Для этой части на MacBook и Pi нужен Python 3.13 с зависимостями бэкенда. Сохраните прежние значения `$base` и `$out`. Проверьте путь к интерпретатору на Pi и наличие слоёв для `--offline-arm64`. Для приложений берём ревизию из Git, для сценария — два файла из рабочей копии. Модули Go должны соответствовать этой же ревизии.

```bash
root="$base/stand"
python_pi=/home/v.korobov/projects/SimpleChat/backend/.venv/bin/python
mkdir -p "$out/stand/backend/arm64"
git archive HEAD -- backend 'ops/load/*.py' 'ops/load/*.yaml' \
  ops/file-delivery-probe.compose.yaml contracts/openapi.json client/Caddyfile |
  tar -xf - -C "$out/stand"
mkdir -p "$out/stand/ops/load/tinyasr"
cp ops/load/presence_pilot.py "$out/stand/ops/load/"
cp ops/load/tinyasr/contend.py "$out/stand/ops/load/tinyasr/"
for svc in media realtime presence session inbox profile notifications chat-write chat-read file-delivery; do
  CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go -C "backend/$svc-go" build -mod=readonly \
    -trimpath -ldflags="-s -w" -o "$out/stand/backend/arm64/$svc" "./cmd/$svc"
done
cp -R backend/.venv/lib/python3.13/site-packages/sniffio "$out/stand/backend/arm64/"
rsync -raz --exclude='__pycache__' --exclude='.env*' --exclude='*.key' --exclude='*.pem' \
  --exclude='*.p8' "$out/stand/" "raspberry-global:$root/"
status=0
backend/.venv/bin/python ops/load/tinyasr/contend.py --ssh raspberry-global \
  --root "$root" --python "$python_pi" --output-dir "$out/chat" --offline-arm64 || status=$?
printf 'Код выхода проверки чата %s\n' "$status"
python3 ops/load/tinyasr/analyze.py "$out/data" "$out/pilot/voices" \
  --chat "$out/chat/asr1.json" > "$out/results.json"
```

Генератор на MacBook создаёт 102 WSS с поддержкой статусов через SSH и тестовый Caddy. После 45 с подключения и 60 с стабилизации идут четыре окна по 60 с на одних соединениях. Каждое окно — 300 новых сообщений, 60 повторных отправок, по 60 запросов списка и истории. В A1 и A2 распознаватель выключен. В B1 и B2 после готовности сервера один поток непрерывно распознаёт один и тот же 30-секундный файл. Последнее задание завершается до следующего окна. Границы клиентского окна сопоставляем с заданиями по разнице монотонных часов. Учитываем отставание очередей и проверяем число сообщений после закрытия клиентов. Это короткая проверка конкуренции за ресурсы при непрерывной очереди.

Ненулевой код выхода требует проверки исходного отчёта. При `complete=true` и `passed=false` анализатор сохраняет все ошибки нагрузки. Порог роста p95 на 10% оцениваем отдельно для B1 относительно A1 и B2 относительно A2. Незавершённый прогон с проверенной очисткой можно записать отдельно через `--interrupted путь/к/asr1.json`. Для нового прогона нужен пустой каталог вывода.

## Сравнение ширины поиска на Golos

После завершения нагрузки на чат повторяем распознавание тех же 24 файлов на четырёх потоках. Сохраняем обе серии, чтобы отделить эффект изменения `beam` от изменения количества потоков. Для автономного теста без проверки чата опустите аргумент `--chat`.

```bash
ssh raspberry-global "cd '$base/pilot' && bash -se" <<'RUN'
python3 control.py golos --threads 4 > ../golos4.jsonl
python3 control.py golos --threads 4 --beam 1 > ../golos4beam1.jsonl
RUN
rsync -rlt "raspberry-global:$base/golos4*.jsonl" "$out/data/"
python3 ops/load/tinyasr/analyze.py "$out/data" "$out/pilot/voices" \
  --chat "$out/chat/asr1.json" > "$out/results.json"
```

После проверки результатов убедитесь, что временный проект `sc-load-*` удалён, рабочие контейнеры здоровы и нет запущенных контейнеров с томом `$base/pilot`. Удалите только созданные для прогона каталоги `$base` и `$out`. Исходные JSONL содержат текст тестовых записей. Для репозитория предназначен только результат анализатора.

## Проверка интеграции с SimpleChat

[Сводка и решение по включению](../REPORT.md#расшифровка-в-simplechat-на-raspberry-pi-4b) · [Нагрузка](integrated.json) · [Качество](quality.json)

Для повторения нужна отдельная временная копия текущего кода в `$out/stand` и `$base/stand` с ARM64-бинарниками как в разделе про совместную нагрузку. Используйте ревизию, которая включает новую миграцию и обработчики. Перенесите также все скрипты из `ops/load/tinyasr`. Оставьте `$base/pilot/voices` с синтетическими записями. На Pi тест не использует клиентскую сборку и не обращается к API рабочей установки. Для обычной установки дополнительные образы и переменные из этого раздела не нужны.

### Автономная контрольная серия

Проверяем выбор `--threads 1 --beam 1` на том же сервере и аудио, что в первом пилоте. Лимит Compose на этот замер не распространяется. В третьем файле ровно четыре разные длительности.

```bash
ssh raspberry-global "cd '$base/pilot' && bash -se" <<'RUN'
python3 control.py golos --threads 1 --beam 1 > ../golost1.jsonl
python3 control.py quality --threads 1 --beam 1 > ../qualityt1.jsonl
python3 control.py probe --threads 1 --beam 1 --lengths 5 15 30 60 > ../cleant1.jsonl
RUN
rsync -rlt "raspberry-global:$base/*t1.jsonl" "$out/data/"
python3 ops/load/tinyasr/analyze.py --worker-config "$out/data" "$out/pilot/voices" > "$out/quality.json"
```

### Полный путь запроса

Соберите ARM64-образ на MacBook. Для каждой установки используйте уникальную метку. Сверьте слои после загрузки на Pi. Два запуска нагрузочного сценария должны иметь разные выходные каталоги.

```bash
tag="sc-asr-integration-$(openssl rand -hex 6):worker"
docker build --platform linux/arm64 -t "$tag" backend/transcription-go
docker save "$tag" | gzip | ssh raspberry-global 'gzip -dc | docker load'
layers='{{json .RootFS.Layers}}'
test "$(docker image inspect --format "$layers" "$tag")" = \
  "$(ssh raspberry-global "docker image inspect --format '$layers' '$tag'")"
printf '%s\n' "$tag" > "$out/stand/backend/arm64/transcription-image"
rsync -rlt "$out/stand/backend/arm64/transcription-image" "raspberry-global:$root/backend/arm64/"
rsync -rlt ops/load/tinyasr/*.py "raspberry-global:$root/ops/load/tinyasr/"
status=0
backend/.venv/bin/python ops/load/tinyasr/integration.py --ssh raspberry-global \
  --root "$root" --python "$python_pi" --output-dir "$out/integrated" --offline-arm64 || status=$?
printf 'Код выхода проверки интеграции %s\n' "$status"
python3 ops/load/tinyasr/compare.py "$out/integrated/transcription1.json" > "$out/integrated.json"
```

[Сценарий](integration.py) использует защиту стенда и хоста из тестов Presence. Сначала измеряем простой тестового стека без исполнителя. После запуска проверяем фактическую квоту 0,75 ядра. Временный Media размещает в тестовом MinIO подготовленные M4A. Антивирус и нормализация находятся за границами этого сравнения. Go Chat Write привязывает их к 11 отдельным сообщениям. Перед нагрузкой проверяем отказ постороннему, два одновременных запроса к одному голосовому, повторную выдачу готового текста, удаление через Chat Write и исчезновение результата.

Далее измеряем 30 с простоя с прогретой моделью, подключаем 102 WSS и даём минуту на стабилизацию. Три цикла ABBA идут на тех же соединениях с нагрузкой из автономного пилота. В A модель загружена и свободна. В B с четвёртой секунды два читателя запрашивают одну новую 30-секундную запись через Caddy. Опрос идёт раз в 3 с. Проверяем одну попытку и равенство результата при повторном открытии. `wall_s` включает первоначальный GET, оба POST и время до первого GET с текстом. `job_s` включает получение файла, распознавание и фиксацию ответа. `overlap_s` — пересечение этого интервала с окном генератора с поправкой на разницу часов. Это оценка времени активного задания. Длительность самой модели проверяем отдельно по журналу исполнителя. Вне окон после закрытия WSS проверяем два запроса подряд в общей очереди, одиночный запрос, 300 с речи и ещё 30 с простоя.

[Анализатор](compare.py) сопоставляет B и A с одинаковым номером. Он отклоняет незавершённый или неубранный стенд. Код выхода запуска отражает ошибки нагрузки. Поле `pass` в сводке дополнительно проверяет задержки, пересечение и ресурсы. Сохраняйте в репозитории только сводки. После проверки очистки удалите временную метку `$tag` на обеих машинах и каталоги этого запуска.
