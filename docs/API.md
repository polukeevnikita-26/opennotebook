# REST API блокнотов

По умолчанию сервер доступен на `http://127.0.0.1:8765`. OpenAPI доступен в `/openapi.json`, Swagger в `/docs`. URL импорта можно передавать JSON-запросом, файлы и бэкапы передаются как `multipart/form-data` с полем `file`.

## Пример работы

```bash
BASE=http://127.0.0.1:8765
curl -fsS "$BASE/api/notebooks" -H 'Content-Type: application/json' \
  -d '{"title":"Полевые наблюдения","description":"Данные экспедиции"}'

# Подставьте id из ответа на создание блокнота.
NOTEBOOK_ID='<id>'
curl -fsS "$BASE/api/notebooks/$NOTEBOOK_ID/sources/file" -F 'file=@./observations.pdf'
curl -fsS "$BASE/api/notebooks/$NOTEBOOK_ID/sources/url" -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/aJCten0pe9A"}'

curl -fsS --get "$BASE/api/notebooks/$NOTEBOOK_ID/sources" --data-urlencode "q=наблюдения"
SOURCE_ID='<id источника>'
curl -fsS "$BASE/api/sources/$SOURCE_ID/status"
curl -fsS "$BASE/api/sources/$SOURCE_ID/content"
curl -fsS "$BASE/api/sources/$SOURCE_ID/segments?limit=100&offset=0"
curl -fsS "$BASE/api/sources/$SOURCE_ID/original" -o original.pdf
```

Первые импорты отвечают `202 Accepted`. Повтор файла с тем же SHA-256 или идентичного канонического URL в том же блокноте возвращает `200 OK` и текущий объект источника. Статус можно опрашивать через `/api/sources/{id}/status`. Задание проходит состояния `queued`, `processing`, `ready` или `failed`. `attempts` увеличивается в начале каждой обработки. Ошибки содержат `code`, `message` и `details`. Во время повторной обработки и после её ошибки доступен последний успешный результат, если он существует.

## Маршруты

| Метод | Путь | Результат |
|---|---|---|
| GET | `/api/health` | Состояние API и фонового обработчика. |
| GET / POST | `/api/notebooks` | Список или создание блокнота. |
| GET / PATCH / DELETE | `/api/notebooks/{id}` | Чтение, частичное обновление или удаление с `confirm=true`. |
| GET | `/api/notebooks/{id}/search` | Полнотекстовый поиск по сегментам с цитатами. |
| POST | `/api/notebooks/{id}/ask` | Ответ локальной модели с дословными цитатами. |
| GET | `/api/notebooks/{id}/sources` | Источники с необязательным поиском `q` по названию. |
| POST | `/api/notebooks/{id}/sources/url` | Импорт YouTube или публичной HTML-страницы. |
| POST | `/api/notebooks/{id}/sources/file` | Импорт файла. |
| GET / DELETE | `/api/sources/{id}` | Метаданные или удаление источника. |
| GET | `/api/sources/{id}/content` | `raw_content` и `normalized_content`. |
| GET | `/api/sources/{id}/segments` | Сегменты в порядке `sequence_number`, начиная с нуля. |
| GET | `/api/sources/{id}/status` | Статус, число попыток и диагностика. |
| GET | `/api/sources/{id}/original` | Скачивание оригинала файла. |
| POST | `/api/sources/{id}/reprocess` | Повторная обработка исходного файла или URL. |
| POST | `/api/sources/{id}/refresh` | Повторная загрузка публичной веб-страницы. |
| GET | `/api/notebooks/{id}/export` | Скачивание переносимого ZIP. |
| POST | `/api/notebooks/import` | Восстановление ZIP в новый блокнот. |

Списки и сегменты принимают `limit` и `offset`. По умолчанию возвращается 100 записей. `GET /api/sources/{id}` отдаёт метаданные, контент доступен по отдельному маршруту.

### Привязка сегментов

| Источник | Поля ссылки |
|---|---|
| PDF | `page_number` с единицы, координаты прямоугольника в `metadata.bbox`, строка таблицы при наличии. |
| YouTube | `timestamp_start` и `timestamp_end` в секундах, канонический URL в источнике. |
| Excel | `sheet_name`, адрес `cell_range` в нотации A1 и номер строки. |
| CSV | `cell_range` по порядку записей и фактические номера строк в `metadata`, включая многострочные поля. |
| DOCX | Порядковый номер блока, строка таблицы, уровень заголовка или списка, если применимо. |
| Web | URL источника и конечный URL после редиректа, заголовок раздела и номер извлечённого блока. |
| Markdown и TXT | Номера строк с единицы, символьные смещения от нуля в декодированном тексте. |

`normalized_content` содержит текст и структурированные таблицы. В XLSX ячейка хранит координату, тип, значение и отдельную формулу, когда она есть. В CSV у значения сохраняется исходная строка. Неприменимые поля сегментов равны `null`.

## Обновление, экспорт и удаление

```bash
curl -fsS -X PATCH "$BASE/api/notebooks/$NOTEBOOK_ID" \
  -H 'Content-Type: application/json' -d '{"title":"Отчёт экспедиции"}'
curl -fsS -X POST "$BASE/api/sources/$SOURCE_ID/reprocess"

curl -fsS "$BASE/api/notebooks/$NOTEBOOK_ID/export" -o notebook.zip
curl -fsS "$BASE/api/notebooks/import" -F 'file=@notebook.zip'

curl -fsS -X DELETE "$BASE/api/sources/$SOURCE_ID"
curl -fsS -X DELETE "$BASE/api/notebooks/$NOTEBOOK_ID?confirm=true"
```

ZIP содержит `manifest.json` со схемой `open-notebook/1`, JSON для каждого источника вместе с сегментами и оригиналы файлов по путям `originals/<первые два символа SHA-256>/<SHA-256>`. Восстановление сверяет хеши и ссылки на файлы. Оно выдаёт новые идентификаторы блокноту, источникам и сегментам. Исходные адреса цитат, данные и метаданные сохраняются. Оборванные задания ставятся в очередь в восстановленном блокноте.

Хранилище рассчитано на одного локального пользователя. Запросы на изменение со стороннего браузерного origin отклоняются. Оригиналы возвращаются как вложения. Веб-импорт принимает HTTP(S) на стандартных портах без логинов в URL, проверяет каждый публичный адрес и повторяет проверку после редиректа.

## Поиск и ответы с цитатами

`GET /api/notebooks/{id}/search?q=...` ищет в сегментах выбранного блокнота. `limit` принимает от 1 до 20, по умолчанию 8. Ответ содержит `hits` с точным фрагментом `excerpt`, начальным символьным смещением `segment_offset` и объектом `citation`. Сортировка использует SQLite FTS5 и BM25. Поиск по словам может пропустить смысловую переформулировку, если в ней нет общих слов с текстом.

`POST /api/notebooks/{id}/ask` принимает поле `question` до 500 символов и необязательное `top_k` от 1 до 8. По умолчанию рассматривает 5 фрагментов, затем ограничивает суммарный объём, передаваемый модели.

```bash
BASE=http://127.0.0.1:8765
NOTEBOOK_ID='<id>'

curl -fsS --get "$BASE/api/notebooks/$NOTEBOOK_ID/search" \
  --data-urlencode 'q=Когда рассеялся туман?'

curl -fsS "$BASE/api/notebooks/$NOTEBOOK_ID/ask" \
  -H 'Content-Type: application/json' \
  -d '{"question":"Когда рассеялся туман?"}'
```

При `status: answered` поле `answer` содержит ответ с номерами ссылок. Каждый элемент `citations` содержит `marker`, дословную `quote`, её `segment_offset` и адрес в объекте `citation`. Адрес включает ID источника и сегмента, хеш содержимого, страницу или таймкод либо лист и диапазон ячеек. Ссылка PDF указывает оригинал и номер страницы, а браузер может скачать файл как вложение. Ссылка YouTube содержит параметр времени. Для таблиц точный адрес указан в `sheet_name` и `cell_range`.

При `status: insufficient_evidence` поля `answer` и `citations` пусты. Если поиск не дал результатов, модель не вызывается. Если локальный Ollama не запущен, весов нет или генерация уже идёт, API выдаёт `503` с диагностикой. Некорректная структура ответа или ссылка на фрагмент вне контекста возвращает `502`. Если во время генерации цитируемый сегмент изменился, API выдаёт `409` и запрос можно повторить.

Системная инструкция задаётся приложением. Вопрос и извлечённый контент передаются в пользовательском сообщении как данные. Сверка подтверждает принадлежность цитаты и её точный текст. Смысловую опору каждого сгенерированного утверждения проверяют по указанным цитатам.

Локальные тесты используют контролируемый HTTP-сервер для проверки протокола Ollama. Отдельный тест `OPEN_NOTEBOOK_TEST_OLLAMA=1` проверяет настоящую модель. Поисковый индекс строится из сохранённых сегментов при миграции, обновляется при повторной обработке и восстанавливается из сегментов при импорте ZIP. Для повышения полноты на перефразированных запросах можно использовать локальный семантический индекс, сохраняя связь чанков с версиями источников и адресами цитат.
