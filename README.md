# Open Notebook LM

Локальные исследовательские блокноты для YouTube, публичных веб-страниц, PDF, DOCX, Markdown, TXT, XLSX и CSV. Phase 2 добавляет FastAPI и SQLite. Команда YouTube из Phase 1 продолжает работать.

## Phase 3 — поиск и RAG с цитатами

В Swagger доступны `GET /api/notebooks/{id}/search` и `POST /api/notebooks/{id}/ask`. При запуске 0.3.0 миграция строит полнотекстовый индекс для существующих сегментов. Поиск работает без модели. Обновлённые и удалённые сегменты синхронизируются с индексом в той же транзакции SQLite.

Для генерации ответа используйте локальный Ollama. На Mac с Homebrew можно установить его командой `brew install ollama`. Запустите `ollama serve` в отдельном терминале, если Ollama ещё не запущен. Затем загрузите модель и запустите API.

```bash
ollama pull qwen2.5:1.5b
python -m open_notebook.api
```

По умолчанию API использует `qwen2.5:1.5b` на `127.0.0.1:11434`. Модель и порт задаются переменными `OPEN_NOTEBOOK_RAG_MODEL` и `OPEN_NOTEBOOK_OLLAMA_PORT`. API отправляет вопрос и выбранные фрагменты только на локальный порт, выполняет одну генерацию за раз и сверяет дословные цитаты с сегментами. Для запуска используется SQLite 3.35+ со встроенным FTS5. [Контракт и примеры RAG API](docs/API.md#поиск-и-ответы-с-цитатами)

```bash
# Прогон с настоящей моделью после установки Ollama и весов
OPEN_NOTEBOOK_TEST_OLLAMA=1 python -m pytest -q tests/integration/test_rag_api.py -k live_ollama
```

## Запуск Phase 2

Python 3.11+ на macOS или Linux. На Apple Silicon желательно использовать нативный ARM64 Python.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m open_notebook.api
```

API слушает только `127.0.0.1:8765`. Swagger доступен по адресу [http://127.0.0.1:8765/docs](http://127.0.0.1:8765/docs) и использует локальные ресурсы. Параметры `--port` и `--data-dir` позволяют запустить отдельный экземпляр с другой папкой данных. [Примеры REST API и описание формата бэкапа](docs/API.md)

```bash
curl -fsS http://127.0.0.1:8765/api/health
curl -fsS http://127.0.0.1:8765/api/notebooks \
  -H 'Content-Type: application/json' -d '{"title":"Полевые наблюдения"}'
```

### Обработка и хранение

- `open_notebook.sources` содержит контракт `BaseSourceExtractor`, реестр обработчиков, адаптер Phase 1 и импортеры файлов и веб-страниц. Каждый обработчик проверяет источник, извлекает структуру и нормализует контент.
- `open_notebook.models.research` определяет `Notebook`, `Source` и `ContentSegment` с адресами страниц, диапазонами ячеек и таймкодами.
- `open_notebook.services.research` управляет блокнотами и состояниями источников. Один фоновый поток обрабатывает один источник за раз. При следующем запуске незавершённые задания возвращаются в очередь. Повторная обработка сохраняет предыдущий успешный контент до атомарной записи обновления.
- `open_notebook.storage` хранит метаданные, контент и сегменты в SQLite с Alembic. Оригиналы хранятся отдельно, по SHA-256. Временные файлы лежат отдельно от оригиналов. ZIP-экспорт включает обработанные данные и исходные файлы и восстанавливается в чистое хранилище.

По умолчанию каталог данных — `~/.local/share/open-notebook`. Его можно сменить через `OPEN_NOTEBOOK_DATA_DIR`. Одновременно один сервер использует каталог данных. При штатном завершении сервер дожидается текущего задания. Повторная загрузка тех же байтов в один блокнот возвращает существующий источник. Между блокнотами один оригинал может использоваться несколькими записями. Удаление записи убирает контент и сегменты из базы, а оригинальный файл сохраняется в локальном хранилище. URL дедуплицируются в пределах блокнота после канонизации.

### Опции импорта

| Настройка | Назначение |
|---|---|
| `OPEN_NOTEBOOK_OCR=1` | Включает локальный OCR изображений в сканированных PDF. |
| `OPEN_NOTEBOOK_OCR_LANGUAGE=eng+rus` | Языки OCR. По умолчанию `eng`. |
| `TESSDATA_PREFIX` | Путь к каталогу с файлами `*.traineddata`, когда PyMuPDF не находит их сам. |
| `OPEN_NOTEBOOK_BROWSER=1` | Включает Playwright для публичных HTML-страниц, для которых обнаружено требование JavaScript. |
| `OPEN_NOTEBOOK_CHROMIUM_BIN` | Путь к установленному Chromium. По умолчанию используется Chromium из Playwright. |
| `OPEN_NOTEBOOK_WHISPER_BACKEND` | `whisper.cpp` по умолчанию или `faster-whisper` с пакетом `.[linux]`. |
| `OPEN_NOTEBOOK_WHISPER_BIN` / `OPEN_NOTEBOOK_WHISPER_MODEL` | Путь к движку и выбор модели YouTube. Установка описана в разделе Phase 1. |
| `OPEN_NOTEBOOK_MAX_UPLOAD_MIB` / `OPEN_NOTEBOOK_MAX_ARCHIVE_MIB` | Размер файла или ZIP-бэкапа. По умолчанию 32 и 128 МиБ соответственно. |

Для OCR установите Tesseract. На macOS можно выполнить `brew install tesseract tesseract-lang`. На Linux установите Tesseract и пакеты нужных языков. При выключенном или недоступном OCR в метаданных остаются номера сканированных страниц и коды предупреждений. PDF сохраняет номера страниц, оглавление и координаты распознанных блоков и таблиц. Порядок текста в сложной вёрстке, границы таблиц и обнаружение сканов зависят от структуры PDF.

Для JavaScript-импорта установите дополнительные зависимости и браузер.

```bash
python -m pip install -e '.[browser]'
python -m playwright install chromium
OPEN_NOTEBOOK_BROWSER=1 python -m open_notebook.api
```

Рендерер запускается с sandbox Chromium и загружает только ресурсы того же origin. Веб-загрузчик проверяет DNS и редиректы и подключается к проверенным публичным адресам. Ему нужны системный DNS и прямой HTTPS. Страницы, требующие входа, подписки или проверки доступа, возвращают диагностику. Исходный HTML выдаётся в JSON как данные. Формулы Excel сохраняются вместе с доступными кешированными значениями и не пересчитываются. CSV сохраняет исходные значения, точные десятичные числа строками и распознанные даты в ISO. Неоднозначные значения сохраняются как текст.

### Тесты Phase 2

```bash
# Unit-тесты и локальные интеграционные тесты
python -m pytest -q -m 'not network'

# Настоящий Chromium на контролируемых HTML и JS
OPEN_NOTEBOOK_CHROMIUM_BIN=/path/to/chromium python -m pytest -q tests/integration/test_browser_renderer.py

# Отдельные сквозные проверки публичных источников
OPEN_NOTEBOOK_NETWORK_TESTS=1 python -m pytest -q -m network
```

Локальные проверки включают миграцию SQLite, работу очереди, рестарт, OCR с установленным Tesseract, снапшот бэкапа и тесты Phase 1. В проверенной Linux-среде тест веб-импорта к `example.com` завершился ошибкой DNS в прямом загрузчике. Прокси вернул HTTP 403 на попытку HTTPS CONNECT к `example.com` и YouTube. Метаданные и расшифровка реального YouTube-видео недоступны из этой среды. OCR и Chromium проверены локально с настоящими движками. Проверки macOS M1 требуют запуска на этой платформе.

## Phase 1 — YouTube CLI

Модуль Python 3.11+ извлекает расшифровку YouTube с метаданными и таймкодами. В режиме `auto` он пробует `youtube-transcript-api`, затем субтитры `yt-dlp`, затем локальный Whisper с аудиодорожкой. Платные API и подписки для работы модуля не требуются.

## Установка

На macOS с Apple Silicon удобнее всего начать с Homebrew. Если Python 3.11 или новее уже установлен, используйте его.

```bash
brew install python@3.12 ffmpeg deno
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
```

На Linux установите Python 3.11+ с модулем `venv`, FFmpeg и [Deno 2.3+](https://docs.deno.com/runtime/getting_started/installation/) либо [Node.js 22+](https://nodejs.org/). Затем выполните команды создания виртуальной среды и установки из корня проекта. FFmpeg используется только при локальной транскрибации. Deno или Node.js нужен для полной поддержки YouTube в `yt-dlp`. Python-пакет `yt-dlp-ejs` устанавливается с проектом.

### Whisper на macOS M1

`whisper.cpp` использует Metal на Apple Silicon. Для 8 ГБ ОЗУ начните с многоязычной квантованной модели `base-q5_1`. При нехватке памяти можно загрузить `tiny-q5_1` тем же скриптом и указать её через `--model`. На Linux этот движок также работает с CPU.

```bash
brew install cmake
mkdir -p "$HOME/.local/src" "$HOME/.cache/open-notebook/models"
git clone --depth 1 --branch v1.9.6 https://github.com/ggml-org/whisper.cpp.git "$HOME/.local/src/whisper.cpp"
cmake -S "$HOME/.local/src/whisper.cpp" -B "$HOME/.local/src/whisper.cpp/build" \
  -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF
cmake --build "$HOME/.local/src/whisper.cpp/build" --parallel 2 --target whisper-cli
bash "$HOME/.local/src/whisper.cpp/models/download-ggml-model.sh" \
  base-q5_1 "$HOME/.cache/open-notebook/models"
export OPEN_NOTEBOOK_WHISPER_BIN="$HOME/.local/src/whisper.cpp/build/bin/whisper-cli"
"$OPEN_NOTEBOOK_WHISPER_BIN" --help
```

Движок ищет `whisper-cli` в `PATH` и модель в `~/.cache/open-notebook/models/ggml-base-q5_1.bin`. Другие пути задаются флагами `--whisper-bin` и `--model` или переменными `OPEN_NOTEBOOK_WHISPER_BIN` и `OPEN_NOTEBOOK_WHISPER_MODEL`. Инструкции для сборки из исходников и список моделей доступны в документации. [whisper.cpp](https://github.com/ggml-org/whisper.cpp) · [Модели GGML](https://github.com/ggml-org/whisper.cpp/tree/master/models)

### faster-whisper на Linux

```bash
python -m pip install -e '.[linux,test]'
python -m open_notebook extract "https://youtu.be/aJCten0pe9A" \
  --backend faster-whisper --model base --threads 4
```

Движок запускается отдельным процессом на CPU с вычислениями INT8. `--model` принимает имя многоязычной модели или путь к каталогу готовой модели CTranslate2. При первом запуске по имени может понадобиться доступ к Hugging Face для загрузки весов. [faster-whisper](https://github.com/SYSTRAN/faster-whisper)

Оба движка определяют язык речи и получают только незашифрованную аудиодорожку из доступного видео. FFmpeg приводит её к моно PCM 16 кГц. Временный каталог удаляется после обработки, включая ошибки и `Ctrl+C`. Движки загружают нормализованное аудио в память, поэтому расход памяти растёт с длительностью ролика.

## Запуск

```bash
# Автоматический каскад. Создаёт JSON и Markdown, JSON также печатается в stdout.
python -m open_notebook extract "https://youtu.be/aJCten0pe9A?is=3Zdm0wTwMSqaojZH"

# Только субтитры yt-dlp. Подробный журнал выводится в stderr.
python -m open_notebook extract "https://youtu.be/aJCten0pe9A" \
  --method yt-dlp --format txt --output-dir ./results --verbose --no-cache

# Принудительный запуск whisper.cpp с другой моделью.
python -m open_notebook extract "https://youtu.be/aJCten0pe9A" \
  --method whisper --model "$HOME/.cache/open-notebook/models/ggml-tiny-q5_1.bin" \
  --format json --format markdown
```

`--method` принимает `auto`, `transcript-api`, `yt-dlp` и `whisper`. В принудительном режиме запускается один метод получения текста. Метаданные во всех режимах запрашиваются через `yt-dlp`. Когда язык оригинала виден по дорожке, модуль предпочитает авторские субтитры на этом языке, затем автоматические. Если YouTube отдаёт несколько авторских дорожек без признака языка оригинала, используется порядок каталога. Машинные переводы модуль не запрашивает. Закрытые, защищённые и требующие авторизации аудиодорожки недоступны для транскрибации. [youtube-transcript-api](https://github.com/jdepoix/youtube-transcript-api) · [yt-dlp](https://github.com/yt-dlp/yt-dlp) · [Настройка JavaScript](https://github.com/yt-dlp/yt-dlp/wiki/EJS)

Флаг `--format` можно повторять. Файлы называются по ID ролика и по умолчанию сохраняются в `output/`. При выборе нескольких форматов CLI печатает первый формат в stdout. Успешные результаты с метаданными кешируются на 24 часа в `.cache` выбранной директории. `--no-cache` отключает чтение и запись кеша.

## Формат данных и диагностика

JSON содержит `video_id`, `source_url`, `title`, `channel`, `description`, `published_at`, `duration_seconds`, `language`, `extraction_method`, `transcript`, `segments`, `processing_time`, `status` и `errors`. Ссылка приводится к каноническому виду. Дата записывается как `YYYY-MM-DD`, если она доступна. `processing_time` и поля `start` и `end` сегментов измеряются в секундах. Сегменты упорядочены по началу. Перекрытия исходных субтитров сохраняются.

Возможные статусы и коды выхода CLI.

| Статус | Код выхода | Значение |
|---|---:|---|
| `success` | 0 | Получен текст с таймкодами. Массив `errors` может содержать причины предыдущих неудач или сбоя при получении метаданных. |
| `error` | 1 | Извлечение не удалось. Файлы содержат диагностику, недоступные метаданные равны `null`, расшифровка и сегменты пусты. |
| `interrupted` | 130 | Обработка прервана пользователем. |

При отказе отдельного метода его код и причина записываются в журнал. Диагностика различает блокировку облачным прокси, HTTP 403 и 429 от сервиса, ограничение IP со стороны YouTube, сетевой сбой, запрет доступа, отсутствующие субтитры, модель или зависимость. Явная ошибка выделения памяти отмечается как `out_of_memory`. Если рабочий процесс завершён сигналом SIGKILL, `process_killed` сообщает о завершении и предлагает проверить память и системный журнал.

## Использование из Python

```python
from open_notebook.services.extraction import extract_youtube

result = extract_youtube("https://youtu.be/aJCten0pe9A")
payload = result.model_dump(mode="json")
```

Для FastAPI можно использовать `ExtractionResult` как `response_model` и вызывать сервис из синхронного обработчика или фонового рабочего процесса. Сервис возвращает Pydantic-модель и не пишет файлы. Сохранение и кеш доступны через `open_notebook.storage`.

## Структура

```text
open_notebook/
├── __main__.py            # python -m open_notebook
├── cli.py                 # параметры, форматы и коды выхода
├── extractors/            # интерфейсы, YouTube, субтитры и аудио
├── transcription/         # FFmpeg, whisper.cpp и faster-whisper
├── models/                # Pydantic-схема
├── services/              # каскад и Python API
└── storage/               # JSON, Markdown, TXT и файловый кеш
tests/
├── test_extractors.py
└── test_pipeline.py
```

## Проверки

```bash
python -m pytest -q
```

Автоматизированные тесты проверяют валидацию URL, приоритет дорожек, разбор JSON3 и WebVTT, таймкоды и диагностику, работу каскада, выбор аудиоформата через `yt-dlp`, преобразование локального аудио настоящим FFmpeg, очистку временных файлов, форматы вывода и кеш. Интернет тестам не нужен. Проверки с FFmpeg пропускаются, если он отсутствует.

Для ролика `aJCten0pe9A` выполнены запрос метаданных, три принудительных метода и автоматический режим. В проверенной Linux-среде PyPI и GitHub были доступны, а облачный прокси ответил HTTP 403 на HTTPS CONNECT к `youtu.be` и `www.youtube.com`. Метаданные, субтитры и аудио получить не удалось. Файлы в `output/real-test/` содержат фактическую диагностику. Таймкоды проверены на тестовых данных. На Linux собран `whisper.cpp` v1.9.6. Формат его JSON проверен на встроенной тестовой модели без весов. Запрос к официальному источнику весов также завершился отказом прокси на этапе CONNECT, поэтому качество распознавания речи и запуск Metal на macOS в этой среде не проверены.
