# M5 — hCaptcha: интерактивный челлендж (canvas и сетка)

- **Репозиторий:** `anticaptcha` (публичный)
- **Дата:** 2026-12-03
- **BASE_SHA:** `bf2032f1d93f2368449fcb1a496c8f9fa5504724` — «Fix task schema and update dependencies» (GitHub `main`)
- **Исполнитель:** `cx` (Codex). Новая веха, реализация — Codex; ревью и мутации делает постановщик.

## Где работать

- Одноразовый клон (путь — в указателе запуска), рабочая ветка `m5-hcaptcha-challenge` (уже создана, HEAD = BASE).
  Живое дерево постановщика не трогать.
- git pull в клоне не делать; push в origin запрещён, работу заберёт постановщик через `git fetch` из клона.
- Работа — новыми коммитами поверх BASE, `git add` по именам. Без `--amend`, без force.
- Эту спеку (`docs/specs/m5-hcaptcha-challenge.md`, приехала untracked) закоммитить вместе с работой.
- Тесты — только в Docker, в образе `ghcr.io/stufently/anticaptcha:1.3.7` (уже стянут, НЕ пересобирать), без сети:
  `docker run --rm -u "$(id -u):$(id -g)" --network none -e HOME=/tmp -v "$PWD":/app -w /app ghcr.io/stufently/anticaptcha:1.3.7 python -m pytest <узлы> -q -p no:cacheprovider`.
  На хост ничего не ставить. В образе есть OpenCV (`cv2` 5.0.0), numpy, PIL, Playwright + Chromium.
- Постановщик ничего untracked, кроме этой спеки, не кладёт.

## Задача и почему

`HcaptchaSolver` (`workers/solvers/hcaptcha.py`) умеет только поток чекбокса: клик, 20 с опроса токена, иначе
`RuntimeError("hCaptcha token not received within 20s (interactive challenge is not supported)")`. С датацентрового IP
hCaptcha почти всегда показывает интерактивный челлендж, и задача падает. Нужно решать челлендж: canvas-задания
(главный тип), сетку 3x3 и понятно отказываться на остальном. Контракт API не меняется: тип `hcaptcha`,
`site_key` + `page_url` (+ необязательный `render_mode`).

Ломается и чинится в этой же вехе: README:165 («интерактивный челлендж не поддерживается»), сообщение об ошибке,
пустой `setup()` (см. ниже).

## Что проверено вживую, а что предположение

Ресерч постановщика 03.12.2026: Playwright из образа 1.3.7, `render_mode="widget"`, датацентровый IP, локаль en-US;
ключ реального сайта-потребителя (в репо его не писать) и демо-ключ hCaptcha `a5f74b19-9e45-40e0-b45d-47ff91b7a6c2`.

**Проверено (DOM):**
1. После клика по чекбоксу есть два iframe: `iframe[src*="frame=checkbox"]` и `iframe[src*="frame=challenge"]`
   (title «hCaptcha challenge»). Токена нет, челлендж открыт.
2. Задание — текст `.prompt-text` в челлендж-фрейме (есть и `.challenge-prompt`, `.prompt-padding` с тем же текстом).
3. **Canvas-тип** (на ключе потребителя 16 из 16 выпадений; демо — большинство): один `<canvas>` 500x470 CSS-px, `.task`
   нет. Холст рисует всё поле, включая шапку с текстом задания. Встречены задания: «Click the 2 ARROWS pointing towards
   the shape», «Click the animal with feathers», «Which animal has feathers? Click it».
4. **Сетка** (демо, 1 раз из ~25): 9 элементов `.task` (`aria-label="Challenge Image N"`, N=1..9) внутри `.task-grid`,
   в каждом `.task-image` 120x120; рядом `.challenge-example` (образец; пример задания «Click on vehicles that travel
   where the example goes»).
5. Кнопка `.button-submit`: до ответа текст «Skip» (`aria-label="Skip Challenge, page 1 of 2"`); после клика по холсту —
   «Next» (`aria-label="Next Challenge, page 1 of 2"`); на второй странице после ответа — «Verify»
   (`aria-label="Verify Answers"`). В челлендже 2 страницы; на 2-й текст задания тот же, картинка новая.
6. Кнопка обновления — `.refresh.button` (`aria-label="Refresh Challenge."`). Обновление выдаёт новое задание
   (на ключе потребителя тип почти всегда остаётся canvas — 12 обновлений подряд).
7. После неверного Verify: через ~1 с `.display-error` («Please try again.») становится видимым — у него `aria-hidden`
   меняется `"true"`→`"false"`, `opacity` `0`→`1`; ещё через ~2 с — новое задание, кнопка снова «Skip» и
   `aria-label` «… page 1 of 2». **Элемент `.display-error` есть в DOM всегда и `offsetParent` у него не null даже
   скрытым — видимость определять ТОЛЬКО по `aria-hidden="false"`** (или opacity), не по `is_visible()`.
8. Токен читается тем же `TOKEN_JS`, что уже в `hcaptcha.py` (`input[name="h-captcha-response"]` / `hcaptcha.getResponse()`).

**Проверено (vision, проба в рабочем окружении, qwen CLI через штатный `VisionLLMClassifier._ask`):**
9. На 8 реальных скриншотах «2 ARROWS» гибрид «модель находит центры звезды и ВСЕХ стрелок → детерминированный CV
   выбирает 2 стрелки» дал **16/16** верных стрелок (эталон зафиксирован до сравнения); модель `qwen4-max` нашла
   звезду с ошибкой ≤4 px и 56/56 стрелок; 8/8 ответов. Время одного вызова 19–32 с.
   Просьба к модели сразу «верни 2 стрелки, что смотрят на фигуру» дала 5/16 — поэтому выбор делает CV, не модель.
   Текущая модель `qwen3.7-plus` точки ставит мимо объектов (0–1 из 18) — для hCaptcha нужна `qwen4-max`.
10. Задания «animal with feathers»: `qwen4-max` ставит точку внутрь нужного животного 2/2 (вызов ~9 с).
11. Шкала координат, которую модель понимает: 0..1000 по ширине/высоте всего скриншота (x слева, y сверху).
12. qwen CLI с `--max-tool-calls 5` у `qwen4-max` иногда рвёт ран (exit 55, пустой stdout): 2 из 10. С лимитом 10
    гибридный запрос ответил 8/8. **Предположение:** эффект именно лимита не изолирован.

**Проверено (код BASE):**
13. `VisionLLMClassifier` (`workers/classifiers/vision_llm.py`): `_ask(image_path, prompt, schema, parse)` перебирает
    бэкенды, схема любая (qwen — `--json-schema @file`, claude — `--json-schema`, codex — `--output-schema` через
    `codex_schema()`). Публичные методы `classify_tiles(image_bytes, instruction, grid_size)` и `read_text(image_bytes)`
    пишут картинку во временный файл в `self.temp_dir` и удаляют его в `finally`. `vision_model` — атрибут экземпляра
    (из `settings.vision_model`), используется только qwen. В `_call_qwen_cli` лимит зашит литералом
    `"--max-tool-calls", "5"`. Инструкция страницы проходит `neutralize_instruction()`; ответ модели в лог не пишется.
14. `strict_json`, `parse_indices`, `parse_text`, `TILE_SCHEMA`, `TEXT_SCHEMA` — в `workers/classifiers/vision_backends.py`.
15. Воркер (`workers/task_worker.py`, `SOLVERS`) создаёт `HcaptchaSolver()` и зовёт `await solver.setup()`; `setup()`
    у hCaptcha пустой, поэтому в воркере `vision_classifier` всегда `None` (присваивание в `unified.py` — только
    библиотечный путь). `RecaptchaV2Solver.setup` создаёт `VisionLLMClassifier()` сам — так же надо и здесь.
16. Тесты, которые уже касаются hCaptcha и должны остаться зелёными БЕЗ правок: `tests/test_m3a_contracts.py::test_W09_late_hcaptcha_token`
    (зовёт `solver._poll_token(object())` без аргументов и ждёт токен на 10-й секунде фейковых часов),
    `test_W10_checkbox_click_budget` (мокает `_poll_token`, ждёт `{"token": "token"}` и `click(timeout=10000)`),
    `tests/test_m3a_unit.py::test_U1_hcaptcha_poll_ends_at_deadline_when_page_js_hangs` (`DEADLINE_SECONDS`, `MIN_EVAL_TIMEOUT`).
17. `settings.task_timeout` по умолчанию 120 с (`app/config.py:22`) — весь solve под `asyncio.wait_for`.

**Предположения (вживую не видели):** задания на других языках (локаль браузера — `settings.browser_locale`);
drag/«area select» с рамкой и прочие типы; сетка с числом `.task` ≠ 9; что 3-я и далее страница бывает; что пороги
сегментации (ниже) подходят палитрам, которых не было в 8 скриншотах. Поэтому цикл тестируется на поддельном DOM,
а не на живой hCaptcha.

## Что сделать

### 1. `workers/classifiers/vision_backends.py` — только добавить
- `POINTS_SCHEMA`: `{"points": [{"x": int 0..1000, "y": int 0..1000}, ...]}` (`maxItems` 6), `required: ["points"]`.
  У КАЖДОГО вложенного объекта точки — `"required": ["x", "y"]` и `"additionalProperties": false`: `codex_schema()`
  добавляет его только на верхний уровень, а строгий `--output-schema` codex требует его на каждом объекте.
- `SHAPE_ARROWS_SCHEMA`: `{"shape": {"x","y"}, "arrows": [{"x","y"}, ...]}` (`maxItems` 16), оба поля required;
  вложенные объекты — так же с `required` и `additionalProperties: false`.
- `parse_points(response, max_points) -> list[tuple[int, int]]` и `parse_shape_arrows(response) -> tuple[tuple, list]`:
  через `strict_json`; каждое число — `int` (не bool, не строка) в 0..1000; лишних точек больше `max_points` → отказ
  (`ValueError`); пустой `points` → отказ; пустой `arrows` → отказ. Проза / мусор → `ValueError` (как `parse_indices`).

### 2. `workers/classifiers/vision_llm.py` — только добавить, существующее поведение не менять
- Атрибут экземпляра `max_tool_calls = 5` в `__init__`; в `_call_qwen_cli` литерал `"5"` заменить на `str(self.max_tool_calls)`
  (по умолчанию команда байт-в-байт та же).
- `async def locate_points(self, image_bytes, instruction, max_points=1) -> list[tuple[int, int]]` — промпт: найти
  объект(ы) из задания, по точке на центр объекта, ровно столько, сколько просит задание (не больше `max_points`),
  шкала 0..1000; `POINTS_SCHEMA`; инструкция через `neutralize_instruction`.
- `async def locate_shape_and_arrows(self, image_bytes) -> tuple[tuple[int, int], list[tuple[int, int]]]` — промпт:
  «в поле под шапкой одна фигура-звезда и несколько наконечников стрелок; верни центр звезды в `shape` и центры ВСЕХ
  стрелок в `arrows`, шкала 0..1000»; `SHAPE_ARROWS_SCHEMA`.
- Обе: `VisionLLMDisabledError`, если выключен; временный файл как в `classify_tiles` (удаление в `finally`);
  ответ модели не логировать (только число точек).

### 3. Новый `workers/solvers/hcaptcha_arrows.py` — детерминированный выбор стрелок
`pick_arrows(image_png: bytes, star: (x, y), arrows: list[(x, y)], k: int) -> list[(x, y)]` — координаты в пикселях
картинки; возвращает центроиды k стрелок, остриё которых смотрит на звезду точнее всего. Алгоритм (проверен на 8 реальных
скриншотах, 16/16):
1. Вокруг каждой точки стрелки вырезка радиусом 45 px; маска «светлая пастельная фигура»: HSV `V > 150` и `S < 140`;
   `MORPH_OPEN` 3x3, затем `MORPH_CLOSE` 5x5.
2. Внешние контуры площадью ≥ 150; берётся контур, внутри которого точка или ближе всего к ней (≤ 15 px), иначе стрелка
   пропускается.
3. `convexHull(returnPoints=False)` + `convexityDefects`; самый глубокий дефект — выемка; две точки оболочки, между
   которыми он лежит (`start`, `end`), — усы; **остриё — точка оболочки, наиболее удалённая от середины усов**.
   (Вариант «дальше всего от самой выемки» проверен и неверен: 6/16.)
4. Направление — центроид контура → остриё; угол до вектора центроид → звезда; сортировка по углу; одна и та же
   стрелка (центроиды ближе 10 px) не берётся дважды; первые k.
Нет дефектов / контура — стрелка пропускается. Меньше k найденных — вернуть сколько есть (решает вызывающий).

### 4. `workers/solvers/hcaptcha.py`
Помощники челленджа берут `root` — объект с `.locator()` (в бою `page.frame_locator('iframe[src*="frame=challenge"]')`,
в тестах — сама страница с поддельным DOM), как в `RecaptchaV2Solver`.
- `setup()`: `self.vision_classifier = VisionLLMClassifier()`, затем `vision_model = settings.hcaptcha_vision_model`,
  `max_tool_calls = 10`. Внешне присвоенный классификатор НЕ сохранять: `unified.py` кладёт туда `HybridClassifier`
  (`workers/classifiers/yolo.py`), у которого нет `locate_*`. Если на момент челленджа `self.vision_classifier` не
  `VisionLLMClassifier` (в т.ч. `None` — `setup()` не звали), создать и настроить его так же лениво.
- `_poll_token(self, page, timeout=None)`: `None` → `DEADLINE_SECONDS` (поведение для W09/U1 прежнее).
- `solve`: вход, SSRF-guard, widget, клик по чекбоксу — как сейчас; затем `_poll_token(page, CHECKBOX_TOKEN_TIMEOUT)`
  (`CHECKBOX_TOKEN_TIMEOUT = 6`); токен → вернуть. Иначе `_wait_challenge(page, root)`: до `FRAME_TIMEOUT_MS` ждать,
  пока в челлендж-фрейме появится непустой `.prompt-text`, и на каждом шаге проверять токен (поздний токен без
  челленджа → вернуть его; ни токена, ни задания → `RuntimeError("hCaptcha: neither token nor challenge")`). Затем
  `_solve_challenge(page, root)`.
- Константы ДОСЛОВНО: `MAX_ROUNDS = 3`, `MAX_PAGES = 5`, `MAX_REFRESHES = 3`, `OUTCOME_TIMEOUT = 10`.
- `async def _read_challenge(self, root) -> dict`: `{"prompt": <текст .prompt-text, пробелы схлопнуты>,
  "kind": "canvas" | "grid" | "unsupported", "submit": <aria-label .button-submit>}`; `grid` — ровно 9 `.task`;
  `canvas` — есть `canvas` и нет `.task`; иначе `unsupported`. Размеры элемента задаёт недоверенная страница:
  перед скриншотом холста / `.task-grid` проверить `bounding_box()`; нет box, ширина или высота ≤ 0 или > 1000 CSS-px
  → считать `unsupported` (скрин не делать). Константа ДОСЛОВНО `MAX_SHOT_SIDE = 1000`.
- Ответ на страницу:
  - **canvas, задание про стрелки** (в prompt есть слово `arrow`/`arrows`, без учёта регистра): скрин холста →
    `locate_shape_and_arrows` → перевод 0..1000 в пиксели скрина → `pick_arrows(..., k)`, где k — первое число в prompt,
    иначе 1 → клики по холсту `canvas.click(position=...)` в CSS-px (масштаб = размер box / размер скрина).
  - **canvas, иное задание**: `locate_points(shot, prompt, max_points=k)` → клики.
  - **grid**: скрин `.task-grid` → `classify_tiles(shot, prompt, "3x3")` → клик по `.task` nth(i) для валидных индексов
    (дубликаты убрать). Образец `.challenge-example` в скрин не входит — известное ограничение, записать в README.
  - **unsupported** или пустой выбор: `.refresh.button`, счётчик обновлений (на весь solve) ≤ `MAX_REFRESHES`; исчерпан —
    `RuntimeError("hCaptcha: unsupported challenge type")` (пустой выбор после исчерпания — та же ошибка).
- `async def _solve_challenge(self, page, root) -> str` — раунды `for round_no in range(MAX_ROUNDS):`; внутри до
  `MAX_PAGES` страниц: прочитать, ответить, запомнить `aria-label` кнопки, нажать `.button-submit`. Если нажатая кнопка
  была «Verify» (aria содержит `Verify`) — `_wait_outcome(page, root, OUTCOME_TIMEOUT)`; иначе — ждать смены страницы
  до `OUTCOME_TIMEOUT`. **Смена страницы** = изменился «отпечаток» задания: sha256 скриншота холста (canvas) или кортеж
  `background-image` всех `.task-image` (grid), снятый до нажатия; текст `.prompt-text` на 2-й странице тот же, по нему
  смену не определять. Во время ожидания токен → вернуть, видимая ошибка (как ниже) → `"retry"`. Без смены —
  `RuntimeError("hCaptcha: page did not change after next")`. Обновление (`.refresh.button`) страницей не считается.
  `MAX_PAGES` страниц без Verify → раунд считается проигранным (следующий раунд).
- `_wait_outcome` → `"token"` (токен на `page`), `"retry"` (`.display-error` с `aria-hidden="false"` или кнопка снова
  с `page 1 of`), `"timeout"`. `token` → вернуть; `retry` → следующий раунд; `timeout` →
  `RuntimeError("hCaptcha: no outcome after verify")`. Раунды кончились →
  `RuntimeError("hCaptcha: challenge not solved in 3 rounds")`. Токен приходит в любой момент (после Next тоже) — вернуть.
- Все вызовы страницы ограничены по времени (как `_bounded` в `recaptcha.py`). Ошибки vision (`VisionLLMDisabledError`,
  исчерпанные бэкенды) — `RuntimeError("hCaptcha: vision classifier unavailable (<тип>)")`, без текста модели.
- Логи: токен целиком не печатать (только длину); ответ модели не печатать (только число точек/индексов).
- Строку `interactive challenge is not supported` удалить отовсюду.

### 5. `app/config.py` и `config/qwen/settings.json`
- `hcaptcha_vision_model: str = "qwen4-max"` (env `ANTICAPTCHA_HCAPTCHA_VISION_MODEL`). `vision_model` по умолчанию НЕ менять
  (reCAPTCHA/SmartCaptcha остаются на прежней модели).
- В `modelProviders.openai` добавить `qwen4-max` по образцу `qwen3.8-max` (тот же `baseUrl`/`envKey`,
  `generationConfig.modalities.image: true`). Наличие модели на Token Plan проверено постановщиком (`/models`).

### 6. Тесты (без сети; Chromium образа; каждый браузерный тест — свой `asyncio.run` с закрытием в `finally`)
Имена с префиксом `test_H` — по ним AC-002 считает состав (17 уникальных H01…H17).
- `tests/test_m5_hcaptcha_arrows.py` — синтетика PIL: тёмный фон с шумом, пастельные наконечники с белой обводкой
  (треугольник с выемкой) под разными углами, звезда:
  `test_H01_picks_two_pointing_at_star` (7 стрелок, ровно 2 смотрят на звезду → обе выбраны),
  `test_H02_tip_is_opposite_the_notch` (одна стрелка, 8 направлений через 45°: угол центроид→остриё ±15°),
  `test_H03_point_off_shape_skipped` (точка на пустом фоне → не выбрана, остальные — да),
  `test_H04_fewer_than_k` (одна стрелка, k=2 → один результат).
- `tests/test_m5_vision_points.py` — парсеры и методы классификатора с подменённым `_ask`/CLI:
  `test_H05_parse_points_strict` (bool, строка, >1000, <0, лишние точки, проза — отказ; валидный — ок),
  `test_H06_parse_shape_arrows_strict`, `test_H07_locate_points_cleans_temp_file` (и при исключении),
  `test_H08_max_tool_calls_default_unchanged` (команда qwen по умолчанию содержит `--max-tool-calls 5`, при
  `max_tool_calls=10` — `10`).
- `tests/test_m5_hcaptcha_unit.py` — поддельный DOM челлендж-фрейма через `page.set_content` (`.prompt-text`, `canvas`
  или 9 `.task` в `.task-grid`, `.button-submit` с aria «Skip/Next/Verify», `.refresh.button`, `.display-error` с
  `aria-hidden`, `input[name="h-captcha-response"]`), классификатор — заглушка, JS страницы играет роль hCaptcha:
  `test_H09_canvas_two_pages_then_token` (стрелки: заглушка `locate_shape_and_arrows` + реальный `pick_arrows` на
  синтетической картинке, нарисованной в canvas; клики пришлись на нужные стрелки; Next, затем Verify → токен),
  `test_H10_wrong_answer_new_round` (после Verify `.display-error` aria-hidden=false и новая страница → второй раунд → токен),
  `test_H11_rounds_exhausted` (всегда ошибка → `RuntimeError` с `3 rounds`),
  `test_H12_grid_clicks_indices` (заглушка `classify_tiles` → `[0, 4, 4, 9]` → клики по `.task` 0 и 4),
  `test_H13_unsupported_refresh_then_error` (ни canvas, ни 9 `.task` → 3 обновления → `unsupported challenge type`),
  `test_H14_hidden_display_error_is_not_retry` (`.display-error` в DOM с aria-hidden=true и opacity 0 не считается ошибкой),
  `test_H15_setup_creates_classifier` (после `setup()` классификатор есть, `vision_model == "qwen4-max"`,
  `max_tool_calls == 10`; присвоенный заранее — не затирается),
  `test_H16_feathers_uses_locate_points` (не-стрелочное canvas-задание → `locate_points`, клик в пересчитанную точку),
  `test_H17_late_token_while_waiting_for_challenge` (`_wait_challenge`: токен появляется без челленджа → возвращён;
  холст 2000x2000 CSS-px → `unsupported`, скриншот не снят).

### 7. Документация
- README: строка `hcaptcha` в таблице — решает интерактивный челлендж (canvas: стрелки и выбор объекта, сетка 3x3)
  только с включённым vision LLM на модели `qwen4-max`; прочие типы — после 3 обновлений ошибка; образец у сетки не
  учитывается; один вызов модели ~10–35 с, поэтому `ANTICAPTCHA_TASK_TIMEOUT` по умолчанию (120) мал — рекомендовать ≥ 600.
  Значение по умолчанию `task_timeout` НЕ менять (общая настройка всех солверов; решение постановщика).
  Конкретных сайтов, ключей и адресов не упоминать.
- `docs/specs/limits.md` — новые константы hCaptcha. `CHANGELOG.md` — `## [Unreleased]`, `### Added — 2026-12-03`.

## Не трогать

- Всё, кроме: `workers/solvers/hcaptcha.py`, `workers/solvers/hcaptcha_arrows.py` (новый),
  `workers/classifiers/vision_llm.py` и `workers/classifiers/vision_backends.py` (только добавления из п. 1–2),
  `app/config.py` (одна настройка), `config/qwen/settings.json` (одна запись), три новых теста из п. 6, `README.md`,
  `CHANGELOG.md`, `docs/specs/limits.md`, эта спека (коммитится с работой).
- `workers/task_worker.py`, `workers/solvers/managed_challenge.py`, `workers/solvers/recaptcha.py`, `unified.py`, прочие
  солверы, `Dockerfile*`, `chart/`, `requirements*.txt`, `.github/` — не менять. Существующие тесты не править.
- Не менять версию (`chart/Chart.yaml`, `app/__init__.py`), не тегать, не релизить.
- Образ не пересобирать, `docker system prune` и удаление образов запрещены. Живую hCaptcha и сеть в тестах не дёргать.
- Репо публичный: никаких доменов/ключей/имён конкретного сайта-потребителя, инсталляции, хостов, IP.

## Разрешения

Docker под своим uid без сети; коммиты в клоне; запись `report.json` в корень клона.

## Критерии приёмки

Перед отчётом прогони все команды сам из корня клона. `D` в командах не используется — каждая команда самодостаточна.

- **AC-001 — полный сьют зелёный в образе без сети.** Команда:
  `bash -c 'docker run --rm -u "$(id -u):$(id -g)" --network none -e HOME=/tmp -v "$PWD":/app -w /app ghcr.io/stufently/anticaptcha:1.3.7 python -m pytest tests -q -p no:cacheprovider'`
- **AC-002 — все 17 новых тестов на месте, коллекция без ошибок.** Команда:
  `bash -c 'out=$(docker run --rm -u "$(id -u):$(id -g)" --network none -e HOME=/tmp -v "$PWD":/app -w /app ghcr.io/stufently/anticaptcha:1.3.7 python -m pytest tests/test_m5_hcaptcha_arrows.py tests/test_m5_vision_points.py tests/test_m5_hcaptcha_unit.py --collect-only -q -p no:cacheprovider) && test "$(printf "%s\n" "$out" | grep -oE "::test_H(0[1-9]|1[0-7])_" | sort -u | wc -l)" -eq 17'`
- **AC-003 — изменены только разрешённые файлы, всё закоммичено.** Команда:
  `bash -c 'test -z "$(git ls-files report.json)" && test -z "$(git status --porcelain -- . ":(exclude)report.json")" && ! git diff --name-only bf2032f1d93f2368449fcb1a496c8f9fa5504724 HEAD | grep -vxE "workers/solvers/hcaptcha(_arrows)?\.py|workers/classifiers/vision_(llm|backends)\.py|app/config\.py|config/qwen/settings\.json|tests/test_m5_(hcaptcha_arrows|vision_points|hcaptcha_unit)\.py|README\.md|CHANGELOG\.md|docs/specs/limits\.md|docs/specs/m5-hcaptcha-challenge\.md"'`
- **AC-004 — qwen4-max объявлена с картинками.** Команда:
  `bash -c 'jq -e ".modelProviders.openai | map(select(.id==\"qwen4-max\")) | length == 1 and (.[0].envKey == \"BAILIAN_TOKEN_PLAN_API_KEY\") and (.[0].generationConfig.modalities.image == true) and (.[0].baseUrl == \"https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1\")" config/qwen/settings.json'`
- **AC-005 — настройка модели hCaptcha, общая модель прежняя.** Команда:
  `bash -c 'docker run --rm -u "$(id -u):$(id -g)" --network none -e HOME=/tmp -v "$PWD":/app -w /app ghcr.io/stufently/anticaptcha:1.3.7 python -c "from app.config import settings as s; assert s.hcaptcha_vision_model == \"qwen4-max\", s.hcaptcha_vision_model; assert s.vision_model == \"qwen3.7-plus\", s.vision_model"'`
- **AC-006 — старая отговорка удалена, константы на месте.** Команда:
  `bash -c '! grep -rn --include="*.py" --include="*.md" "interactive challenge is not supported" README.md workers app && grep -qxE "MAX_ROUNDS = 3" workers/solvers/hcaptcha.py && grep -qxE "MAX_REFRESHES = 3" workers/solvers/hcaptcha.py && grep -qxE "MAX_PAGES = 5" workers/solvers/hcaptcha.py'`
- **AC-007 — в диффе (включая эту спеку) нет следов инсталляции и потребителя.** Список запрещённых шаблонов лежит
  у постановщика ВНЕ клона (в репо он попасть не должен); файл не читать в отчёт и не копировать. Команда:
  `bash -c 'test -s "$HOME/exec-clones/anticaptcha-m5-forbidden.txt" && ! git diff bf2032f1d93f2368449fcb1a496c8f9fa5504724 HEAD | grep -inEf "$HOME/exec-clones/anticaptcha-m5-forbidden.txt"'`
- **AC-008 — CHANGELOG описывает веху.** Команда:
  `bash -c 'sed -n "/^## \[Unreleased\]/,/^## \[[0-9]/p" CHANGELOG.md | grep -qi "hcaptcha"'`

## Авторевью

Не требуется: ревью (Codex + agy), живой стенд и мутации делает постановщик.

## Контракт отчёта

`report.json` в корне клона, untracked, только поле `criteria`, ровно 8 записей AC-001…AC-008, `command` — посимвольно
из спеки:

```json
{"criteria": [{"id": "AC-001", "status": "pass|fail|blocked", "command": "<команда>", "rc": 0, "note": "…"}]}
```

`blocked` — `"rc": null` и дословная ошибка в `note`. Глушители кода возврата (`|| true`, `set +e`), подмена окружения
(`--no-deps` и т.п.), `sudo`, `git push` запрещены.

## Контракт на невыполнимое

Остановись, запиши `fail`/`blocked` с объяснением и не обходи, если: существующие тесты hCaptcha (W09, W10, U1) нельзя
сохранить зелёными без их правки; поддельный DOM не даёт кликать по `canvas` с позицией или скриншотить его;
синтетические стрелки не распознаются алгоритмом п. 3 без смены порогов (пороги не подгонять под синтетику — подгони
синтетику под реальный вид: пастель + белая обводка на тёмном фоне, и опиши это); нужно менять файлы из «Не трогать».

## Стыки с соседними вехами

После M5 постановщик: ревью, мутационный прогон по `test_H*`, живой прогон на реальной hCaptcha (widget-режим,
датацентровый IP, `qwen4-max`) и релиз отдельно.
