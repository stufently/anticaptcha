# Anticaptcha Service

Локальный сервис для решения CAPTCHA с использованием ML моделей. Альтернатива внешним сервисам типа anti-captcha.com и capmonster.cloud.

## Возможности

- **Image-to-text** — классические текстовые CAPTCHA через OCR (работает)
- **Cloudflare Turnstile**, **hCaptcha**, **reCAPTCHA v3** — браузерные солверы
  на Playwright; проверены на тестовых ключах провайдеров, подробности в
  разделе «Типы задач»
- **reCAPTCHA v2** — чекбокс и картиночный челлендж (кроп плиток, раунды,
  динамическая сетка); челлендж решается только с включённым vision LLM
- Режим «виджет» (`render_mode=widget`) — решает виджет провайдера даже тогда,
  когда сайт клиента закрыт от IP воркера WAF-ом

## Технологии

- **FastAPI** — REST API
- **SQLite** — база данных
- **Playwright** — автоматизация браузера
- **Yolo (Ultralytics)** — классификация изображений
- **EasyOCR** — распознавание текста

## Быстрый старт

### Через Docker (рекомендуется)

```bash
# Сборка
docker build -t anticaptcha .

# Запуск API сервера
docker run -d --name anticaptcha-api -p 8000:8000 \
  -v $(pwd)/data:/app/data \
  -e ANTICAPTCHA_ADMIN_TOKEN=your-secret-token \
  anticaptcha

# Запуск worker (в отдельном контейнере)
docker run -d -v $(pwd)/data:/app/data \
  -e ANTICAPTCHA_ADMIN_TOKEN=your-secret-token \
  anticaptcha python -m workers.task_worker
```

### Локально

```bash
# Инициализация базы данных
python init_db.py

# Запуск API
ANTICAPTCHA_ADMIN_TOKEN=your-secret-token uvicorn app.main:app --reload

# Запуск worker (в отдельном терминале)
ANTICAPTCHA_ADMIN_TOKEN=your-secret-token python run_worker.py
```

### Создание первого пользователя и API ключа

Регистрации нет: пользователей создаёт только админ. Первичный выпуск — двумя способами:

- через CLI внутри контейнера (пишет напрямую в базу, admin token не нужен);
- через HTTP API с `Authorization: Bearer <ANTICAPTCHA_ADMIN_TOKEN>` (см. ниже).

```bash
# Создать пользователя: create-user <username> <password> [--admin]
docker exec -it anticaptcha-api python -m app.cli create-user admin password123 --admin

# Выпустить API ключ: create-key <username> (ключ печатается один раз)
docker exec -it anticaptcha-api python -m app.cli create-key admin
```

### Отзыв ключей и удаление пользователя (CLI)

Сами ключи в базе не хранятся (только SHA-256), поэтому CLI их никогда не печатает:
ключ адресуется по `id` из `list-keys`.

```bash
# Ключи пользователя: id, active/revoked, дата создания
docker exec -it anticaptcha-api python -m app.cli list-keys alice

# Отозвать один ключ или все ключи пользователя (строки и история задач остаются)
docker exec -it anticaptcha-api python -m app.cli revoke-key --id 7
docker exec -it anticaptcha-api python -m app.cli revoke-key --user alice

# Удалить пользователя вместе со всеми его ключами и их задачами.
# Без --yes команда отказывается (rc=1). Если у пользователя есть задачи
# pending/processing — тоже отказ: сначала revoke-key --user, дождаться задач, повторить.
docker exec -it anticaptcha-api python -m app.cli delete-user alice --yes
```

Ошибки (нет пользователя/ключа, нет `--yes`) печатаются в stderr с кодом возврата 1.
Id удалённых пользователей и ключей повторно не выдаются (AUTOINCREMENT).

### Миграция базы данных

Если у вас уже есть база данных со старой схемой (без полей `password_salt` и `is_admin`), необходимо:

1. **Для новой базы**: просто запустите `python init_db.py` - схема создастся автоматически
2. **Для существующей базы**: выполните миграцию вручную:
   ```sql
   ALTER TABLE users ADD COLUMN password_salt VARCHAR(32);
   ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT 0;
   ```
   Или удалите старую базу и создайте новую: `rm data/anticaptcha.db && python init_db.py`

## API Documentation

После запуска откройте:
- **Swagger UI:** http://localhost:8000/docs
- **ReDoc:** http://localhost:8000/redoc

## Авторизация

Все защищённые эндпоинты принимают заголовок `Authorization: Bearer <token>`:

| Эндпоинт | Токен |
|---|---|
| `POST /api/v1/task`, `GET /api/v1/task/{task_id}` | API ключ клиента (`ac_...`); admin token здесь не принимается |
| `POST /api/v1/user` | `ANTICAPTCHA_ADMIN_TOKEN` или API ключ пользователя-админа |
| `POST /api/v1/api-key/{user_id}` | `ANTICAPTCHA_ADMIN_TOKEN` или ключ админа — для любого пользователя; ключ обычного пользователя — только для себя |

Без заголовка или с неверным форматом — `401`; не-админ на `POST /api/v1/user` — `403`.

## Создание пользователя и API ключа (админ)

```bash
# Создать пользователя (только админ)
curl -X POST http://localhost:8000/api/v1/user \
  -H "Authorization: Bearer $ANTICAPTCHA_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"username": "myuser", "password": "mypassword"}'

# Ответ: {"id": 2, "username": "myuser", "is_active": true, "created_at": "...", "api_keys": []}

# Выпустить API ключ пользователю с id=2 (ключ показывается один раз — сохраните!)
curl -X POST http://localhost:8000/api/v1/api-key/2 \
  -H "Authorization: Bearer $ANTICAPTCHA_ADMIN_TOKEN"

# Ответ: {"id": 1, "key": "ac_xxxx...", "is_active": true, "created_at": "..."}
```

## Создание задачи

```bash
# Image-to-text CAPTCHA
curl -X POST http://localhost:8000/api/v1/task \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ac_xxxx..." \
  -d '{
    "type": "image_text",
    "input_data": {
      "image": "base64_encoded_image_data"
    }
  }'

# Ответ: {"task_id": 1, "status": "pending"}
```

## Типы задач

| `type` | Что делает | Состояние |
|---|---|---|
| `image_text` | текстовая CAPTCHA по картинке (OCR) | работает |
| `turnstile` | Cloudflare Turnstile | работает: non-interactive виджеты и тестовые ключи; интерактивный виджет (ключ `3x00000000000000000000FF`) решается кликом мыши по чекбоксу |
| `hcaptcha` | hCaptcha | поток чекбокса работает (тестовый ключ `10000000-ffff-ffff-ffff-000000000001`); интерактивный челлендж (canvas: стрелки и выбор объекта, сетка 3x3, drag-задания) решается **только с включённым vision LLM** на модели `qwen4-max` (`ANTICAPTCHA_HCAPTCHA_VISION_MODEL`); drag «shapes to their matching outlines» сопоставляется геометрией без модели; прочие типы — после 8 обновлений ошибка `hCaptcha: unsupported challenge type`. Один вызов модели занимает ~10–35 с, поэтому `ANTICAPTCHA_TASK_TIMEOUT` по умолчанию (120 с) для челленджа мал — рекомендуется ≥ 600 |
| `recaptcha_v3` | reCAPTCHA v3 (invisible) | возвращает токен; score назначает Google, гарантий по нему нет |
| `recaptcha_v2` | reCAPTCHA v2 (плитки) | чекбокс работает (проверено тестовым ключом Google); картиночный челлендж решается **только с включённым vision LLM**, а на реальных сайтах с датацентрового IP успех не гарантирован |
| `yandex_smartcaptcha` | Yandex SmartCaptcha | чекбокс, слайдер и невидимый режим возвращают токен; текстовое задание решается через vision LLM (нужен ключ; до 3 раундов на задачу, дедлайн опроса 75 с), точность зависит от сложности ключа SmartCaptcha; с датацентрового IP Яндекс не принимает даже верные ответы — нужен резидентный `proxy`; силуэты не решаются |
| `cloudflare_managed` | Cloudflare managed challenge («Just a moment...») перед всем сайтом | ждёт, пока страница сама пройдёт проверку, кликов нет (интерактивный вариант кончается таймаутом). Поля: `page_url` (тот же SSRF-guard), опционально `proxy` (как у SmartCaptcha) и `timeout` (5–300 с, по умолчанию 120); `site_key` не нужен. Успех — челлендж был на странице, а теперь нет его разметки челленджа и его заголовка, и браузер отправляет на итоговый URL cookie `cf_clearance` (два опроса подряд); результат — `{"success": true, "cookies": [...], "url": "...", "user_agent": "...", "elapsed": ...}`, в `cookies` только cookies Cloudflare из списка (`cf_clearance`, `__cf_bm`, `__cflb`, `_cfuvid`, `__cfruid`, `__cfseq`, `__cfwaitingroom`, `cf_chl_*`), cookies сайта не возвращаются. `render_mode` не поддерживается. `cf_clearance` привязан к User-Agent и IP: запросы с ним — с тем же UA и того же IP (того же `proxy`) |
| `slider` | Slider CAPTCHA | универсальный солвер для слайдер CAPTCHA (AliExpress, Alibaba и др.); имитирует человеческое движение с кривой, ускорением и джиттером; до 3 попыток на задачу. Поля: `page_url` (тот же SSRF-guard), опционально `handle_selector`/`track_selector` (строка или список строк); `site_key` не нужен. Успех — на странице не осталось видимой ручки слайдера (трек может остаться) или Alibaba nc показывает «пройдено», см. ниже; результат — `{"success": true, "cookies": [...], "url": "...", "user_agent": "..."}`, см. ниже; иначе задача `failed` |

Поля `input_data` для браузерных типов:

| Поле | Обязательно | Описание |
|---|---|---|
| `site_key` | да | ключ сайта; 1–100 символов из `[A-Za-z0-9_-]`, иначе задача падает с `ValueError` |
| `page_url` | да | страница с виджетом. Проходит SSRF-guard: loopback, приватные, неразрешимые адреса и схемы кроме http/https отвергаются. Guard проверяет только сам `page_url`: редиректы, переходы и запросы загруженной страницы (режим `page`) он не видит, поэтому исходящий трафик воркера ограничивайте и на уровне сети (NetworkPolicy; в чарте — `networkPolicy.enabled: true`) |
| `render_mode` | нет | `page` (по умолчанию, если поля нет или оно `null`) или `widget` — см. ниже; `slider` и `cloudflare_managed` поле не читают |
| `action` | нет | только для `recaptcha_v3`, по умолчанию `submit` |
| `proxy` | нет | для `yandex_smartcaptcha` и `cloudflare_managed`: `scheme://[user:pass@]host:port`; `http`, `https` или `socks5` (SOCKS5 только без логина); `null` — без прокси |

Для `slider` поле `input_data` может содержать:

| Поле | Обязательно | Описание |
|---|---|---|
| `page_url` | да | страница со слайдер CAPTCHA |
| `handle_selector` | нет | CSS-селектор ручки слайдера (по умолчанию: `#nc_1_n1z`, `.nc_iconfont.btn_slide`, `[role="slider"]`, `.slider-handle`) |
| `track_selector` | нет | CSS-селектор трека слайдера (по умолчанию: `#nc_1__scale_text`, `.nc_scale`, `.slider-track`, `.slider-rail`) |

Ручка и трек — первый **видимый** элемент по списку селекторов (скрытые копии
пропускаются). Перетаскивание считается успешным, когда ни один из селекторов
ручки не находит видимого элемента, кроме ручки Alibaba nc в состоянии
«пройдено» (`.nc_scale .btn_ok`: nc оставляет ручку видимой и только меняет ей
класс `btn_slide` → `btn_ok`, текст «验证通过»; такую ручку воркер и не тянет
повторно), и так остаётся 3 секунды (ручка,
которая вернулась после проверки виджетом, — неудача попытки). Треки в этой
проверке не участвуют. После перетаскивания ручки Alibaba nc воркер ждёт ответа
nc (до 6 с, пока ручка стоит в конце трека без вердикта): ответ сервера nc
приходит через 1–3 с после отпускания.

Окно отказа nc (`.nc-container .errloading`, «验证失败，点击框体重试») успехом не
считается, хотя ручки в нём нет. Если попытки остались, воркер кликает по окну
отказа того же контейнера nc (nc на этот клик вызывает `reset()` и заново
строит слайдер), ждёт видимую ручку до 10 с и делает следующую попытку; ручка
не вернулась — задача `failed` с ошибкой «Alibaba nc rejected the slide and its
slider did not come back…». Отказ на последней (третьей) попытке — `failed`
«Slider rejected by Alibaba nc after 3 attempts».

Результат `slider` нужен, чтобы продолжить сессию, которую открыл воркер:

| Поле | Описание |
|---|---|
| `success` | всегда `true` (неудача — задача `failed`) |
| `cookies` | cookies браузера воркера в формате Playwright (`name`, `value`, `domain`, `path`, `expires`, `httpOnly`, `secure`, `sameSite`) — только для хоста итоговой страницы, его поддоменов и cookies родительского домена (`Domain=example.com` для `www.example.com`), которые браузер отправил бы этой странице; host-only cookies родительского хоста и cookies других сайтов (сторонние фреймы, промежуточные редиректы) отброшены |
| `url` | итоговый URL страницы после перетаскивания |
| `user_agent` | User-Agent браузера воркера: то же значение, что `navigator.userAgent` и HTTP-заголовок `User-Agent` страницы |

В лог воркера cookies не пишутся — только их количество.

Прокси должен иметь публичный хост и порт 1–65535. Для авторизации нужны и логин,
и пароль; спецсимволы кодируются как в URL (`p%40ss` → `p@ss`). Проверяются все
IP-адреса DNS-ответа, внутренние адреса и localhost запрещены. Браузер использует
проверенный IP вместо повторного разрешения имени и отдельный контекст прокси.
Поле `proxy` удаляется из сохранённого `input_data` после `solved`/`failed`, в том
числе при восстановлении прерванной задачи после рестарта воркера.
С момента создания задачи до её завершения пароль прокси хранится в БД открытым
текстом. После удаления поля копии страниц SQLite в WAL могут сохранять пароль
до чекпоинта, а свободные страницы — до перезаписи или очистки. Предоставляйте
сервису только одноразовые прокси или прокси с ограниченными правами и сроком
действия; учитывайте сохранение секрета в резервных копиях БД.

У Яндекса с датацентрового IP задание выдаётся всегда (45 из 45 проверенных
попыток), даже правильный ответ может не приниматься. Токен SmartCaptcha привязан
к IP решавшего — учитывайте это при выборе прокси и проверке токена на стороне
сайта. Текстовое задание решается через vision LLM; силуэты и нераспознанные
задания не решаются: задача завершается ошибкой
`SmartCaptcha: silhouette challenge is not supported yet` (или `unknown`).
Для чужих страниц с проверкой домена ключа используйте `render_mode="widget"`.
Опрос токена ограничен 60 секундами; зависший JavaScript также ограничен дедлайном.

### `render_mode`

- `page` — воркер открывает `page_url` и решает виджет на странице клиента.
- `widget` — воркер не грузит сайт клиента: навигация на `page_url`
  перехватывается внутри браузера, и вместо неё отдаётся минимальная страница с
  виджетом провайдера и вашим `site_key`. Домен в запросе к провайдеру остаётся
  прежним. Режим нужен, когда сайт закрыт от IP воркера WAF-ом (публичные
  демо-страницы отвечают датацентру `403`), а скрипты провайдера доступны.

```bash
# Cloudflare Turnstile в режиме «виджет»
curl -X POST http://localhost:8000/api/v1/task \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ac_xxxx..." \
  -d '{
    "type": "turnstile",
    "input_data": {
      "site_key": "1x00000000000000000000AA",
      "page_url": "https://example.com/",
      "render_mode": "widget"
    }
  }'

# Ответ: {"task_id": 2, "status": "pending"}
```

Дедлайны браузерных солверов: Turnstile — 30 с на токен (клик по чекбоксу на
8-й, 14-й и 20-й секунде, не больше трёх попыток), hCaptcha — 6 с на токен
после клика по чекбоксу, затем до 20 с на появление челленджа и до 3 раундов
(до 5 страниц в раунде, на смену страницы и на исход verify — по 10 с, не
больше 3 обновлений на задачу), reCAPTCHA v3 — 5 с на `api.js` самой страницы, затем
15 с на внедрение скрипта и 20 с на `grecaptcha.execute`, reCAPTCHA v2 — 6 с на
токен после клика по чекбоксу, затем до 5 раундов челленджа (на исход каждого
verify — 10 с; в динамической сетке — до 5 проходов кликов). По истечении
дедлайна задача падает с `RuntimeError`, а не висит до общего таймаута воркера.

reCAPTCHA v2: плитки челленджа классифицирует vision LLM — цепочка бэкендов
`ANTICAPTCHA_VISION_BACKENDS` (по умолчанию `qwen,claude,codex`: qwen на Alibaba
Token Plan с `BAILIAN_TOKEN_PLAN_API_KEY`; Claude Code с
`CLAUDE_CODE_OAUTH_TOKEN` и Codex с `auth.json` — только там, где их CLI
установлены, в образе их нет; подробности —
`docs/specs/2026-11-24-vision-backends.md`). Без доступного бэкенда
солвер откатывается на локальную YOLO-модель,
которая на реальных снимках Google заметно слабее. Датацентровому IP Google
почти всегда отвечает картиночным челленджем и может потребовать несколько
раундов, так что успех на реальном сайте не гарантирован и с ключом. Тестовый
ключ Google `6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI` проходит без челленджа —
именно он проверяет путь «виджет → чекбокс → токен» в e2e.

Проверка на тестовых ключах провайдеров (нужен выход к Cloudflare, hCaptcha,
Google и `example.com`):

```bash
ANTICAPTCHA_E2E=1 python -m pytest tests/test_m3a_e2e.py tests/test_m3b_e2e.py
```

## Получение результата

```bash
# Получить результат задачи
curl -X GET http://localhost:8000/api/v1/task/1 \
  -H "Authorization: Bearer ac_xxxx..."

# Ответ:
{
  "task_id": 1,
  "status": "solved",
  "result": {"text": "CAPTCHA_TEXT"},
  "error": null,
  "created_at": "2026-11-05T10:00:00",
  "solved_at": "2026-11-05T10:00:05"
}
```

## Статистика

```bash
curl http://localhost:8000/api/v1/stats

# Ответ:
{
  "total_tasks": 100,
  "solved_tasks": 95,
  "failed_tasks": 5,
  "pending_tasks": 0,
  "success_rate": 95.0,
  "average_solve_time_seconds": 2.5
}
```

## Структура проекта

```
anticaptcha/
├── app/
│   ├── api/          # REST endpoints
│   ├── models/       # SQLAlchemy модели
│   ├── schemas/      # Pydantic схемы
│   ├── utils/        # Утилиты
│   ├── main.py       # FastAPI приложение
│   ├── config.py     # Настройки
│   └── database.py   # Подключение к БД
├── workers/
│   ├── task_worker.py   # Background worker
│   └── solvers/         # Solvers для CAPTCHA
├── models/           # ML модели (gitignored)
├── tests/            # Тесты
├── data/             # База данных SQLite
├── requirements.txt
├── Dockerfile
└── README.md
```

## Конфигурация

Создайте `.env` файл на основе `.env.example`:

```bash
cp .env.example .env
```

Основные настройки:
- `ANTICAPTCHA_DATABASE_PATH` — путь к базе данных
- `ANTICAPTCHA_HEADLESS` — headless режим браузера
- `ANTICAPTCHA_BROWSER_TIMEOUT` — таймаут браузера (секунды)
- `ANTICAPTCHA_BROWSER_LOCALE` — язык браузера (по умолчанию `en-US`, тег вида
  `en-US`, `de-DE`, `ru`): `navigator.language` = `en-US`,
  `navigator.languages` = `["en-US", "en"]`, HTTP `Accept-Language` =
  `en-US,en;q=0.9`, как у Chrome с этим языком. Без него headless Chromium не
  шлёт `Accept-Language` вовсе.

Каждая страница браузера воркера отдаёт одинаковую идентичность в HTTP и в JS:
`User-Agent`, client hints (`Sec-CH-UA*`) и `Accept-Language` совпадают с
`navigator.userAgent`, `navigator.userAgentData` и `navigator.languages` (без
`HeadlessChrome`), во всех iframe (изоляция сайтов выключена, отдельных
процессов у фреймов нет) и во всплывающих окнах (`window.open`). Остаток:
первую загрузку всплывающего окна Chromium начинает раньше, чем воркер узнаёт
об окне, поэтому документ окна и его первые подресурсы уходят с верным
`User-Agent`, но с client hints самого Chromium (`"HeadlessChrome"` в
`Sec-CH-UA`) и `Accept-Language` без `,en;q=0.9`; stealth-скрипты в окна не
попадают.

## ML Модели

### Yolo для reCAPTCHA

Образ содержит `/app/models/yolov8s.pt` и `/app/models/yolov8n.pt` (скачаны при
сборке, сверены по SHA-256). Солвер берёт первый найденный в
`ANTICAPTCHA_MODELS_DIR` по приоритету `recaptcha_custom.pt` > `yolov8s.pt` >
`yolov8n.pt` (`workers/classifiers/yolo.py`) и ничего не скачивает в рантайме.
Своя модель — `docs/TRAINING_GUIDE.md`.

### EasyOCR для text CAPTCHA

Модели EasyOCR скачиваются при сборке образа в `/app/easyocr_models`; в рантайме
загрузка выключена.

## Ограничения

- **GPU опционален** — модели работают на CPU (медленнее)
- **Headless браузер** — Playwright работает без GUI
- **До 100 задач/час** — для большего масштаба нужна очередь

## Лицензия

MIT
