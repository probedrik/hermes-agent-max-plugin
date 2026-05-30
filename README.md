# hermes-agent-max-plugin

Платформенный плагин для [Hermes Agent](https://github.com/NousResearch/hermes-agent), подключающий мессенджер [MAX](https://max.ru) (ВК Мессенджер) к AI-агенту.

Поддерживает Long-Polling, медиа-вложения, inline-кнопки, групповые чаты и автоматическое переподключение.

---

## Что умеет

### Сообщения
- Приём и отправка текстовых сообщений (личные диалоги, группы, каналы)
- Markdown: **жирный**, *курсив*, ~~зачёркнутый~~, `код`, [ссылки](url), ## заголовки
- Автоматическая обрезка длинных сообщений под лимит MAX (4000 символов)
- Цитирование (reply) при входящих и исходящих сообщениях
- Deduplication сообщений — ни одного дубля

### Вложения
- Отправка изображений (PNG/JPG)
- Отправка файлов любых типов
- Детекция и обработка: голосовые, видео, стикеры, контакты, геолокация
- Пересланные сообщения (forward)
- Upload endpoint с привязкой к chat_id

### Inline-кнопки
- Callback-кнопки через `inline_keyboard` в metadata
- Обработка нажатий → `/callback <payload>` в агент

### Группы
- Обработка событий: вход/выход участников, смена названия
- `bot_started` / `bot_removed` — логирование без суеты
- Сообщения бота игнорируются (no echo)

### Надёжность
- Long-Polling с `marker` (100 событий за раз)
- Экспоненциальный backoff при ошибках (1с → 2с → 4с → ... → 30с max)
- Автоматический reconnect после разрыва, HTTP 4xx, таймаутов
- Проверка токена при старте — не зависнет на битом ключе

---

## Установка

### 1. Скопировать плагин

```bash
cp -r max /usr/local/lib/hermes-agent/plugins/platforms/max/
```

### 2. Получить токен бота

1. Открой MAX, найди **@MaxBot**
2. Отправь `/create_bot`
3. Скопируй выданный токен

### 3. Включить в конфиге

Добавь в `~/.hermes/.env`:

```env
MAX_BOT_TOKEN=ваш_токен
```

Добавь `max` в список платформ в `config.yaml`:

```yaml
gateway:
  platforms:
    telegram:
      enabled: true
    max:
      enabled: true
```

### 4. Перезапустить и проверить

```bash
# Очистить кеш Python (обязательно при обновлении кода!)
find /usr/local/lib/hermes-agent -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null

# Рестарт gateway
hermes gateway restart

# Проверить что max подключился
journalctl --user -u hermes-gateway -f | grep "max"
```

---

## Обновление кода плагина

```bash
# 1. Скопировать свежие файлы
cp -r /path/to/plugin/max /usr/local/lib/hermes-agent/plugins/platforms/max/

# 2. Удалить кеш + рестарт
find /usr/local/lib/hermes-agent -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null
hermes gateway restart
```

---

## API MAX (который используется)

| Что | Метод | Endpoint |
|-----|-------|----------|
| Получать сообщения | `GET` | `/updates?limit=100&timeout=30&marker=N` |
| Отправить текст/кнопки | `POST` | `/messages?chat_id=ID` |
| Загрузить файл | `POST` | `/upload` |

Base URL: `https://platform-api.max.ru`

---

## Структура репозитория

```
├── max/
│   ├── __init__.py        # Точка входа, register()
│   ├── adapter.py         # Long-Poll цикл, отправка, парсинг
│   └── plugin.yaml        # kind: platform, имя, описание
└── README.md
```

---

## Подводные камни

| Проблема | Решение |
|----------|---------|
| Плагин не загрузился | Проверь `__init__.py` и `kind: platform` в `plugin.yaml` |
| Не видно логов | `logger.info()` из плагинов не попадает в `gateway.log` — смотри `journalctl` |
| Код не обновился | Обязательно удалять `__pycache__` перед рестартом |
| 401 Unauthorized | Проверь токен — он мог быть отозван или истёк |
| Бот отвечает сам себе | Проверь `bot_user_id` в config `extra` |

---

## Отладка

```bash
# Логи плагина в реальном времени
journalctl --user -u hermes-gateway -f | grep -i "max\|Max"

# Прямой тест API токена
curl -s -H "Authorization: $MAX_BOT_TOKEN" \
  "https://platform-api.max.ru/updates?limit=5&timeout=10"

# Отправить тестовое сообщение
curl -s -X POST \
  -H "Authorization: $MAX_BOT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text": "Привет от отладки!"}' \
  "https://platform-api.max.ru/messages?chat_id=ВАШ_CHAT_ID"
```

---

## Лицензия

MIT. Используй, форкай, улучшай — PR приветствуются.
