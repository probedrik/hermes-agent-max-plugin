# Hermes Agent → MAX Messenger

Плагин для подключения [Hermes Agent](https://github.com/NousResearch/hermes-agent) к российскому мессенджеру [MAX](https://max.ru).

## Возможности

- ✅ Приём и отправка текстовых сообщений
- ✅ Markdown: **жирный**, *курсив*, ~~зачёркнутый~~, `код`, [ссылки](url), ## заголовки
- ✅ Отправка изображений, файлов, голосовых, видео
- ✅ Inline-клавиатуры и callback-кнопки
- ✅ Групповые чаты и личные диалоги
- ✅ Авто-форматирование под лимит MAX (4000 символов)

## Быстрая установка

```bash
# 1. Скопировать плагин
cp -r hermes-max-plugin/max ~/.hermes/hermes-agent/plugins/platforms/max/

# 2. Добавить MAX_BOT_TOKEN в .env
echo "MAX_BOT_TOKEN=ВАШ_ТОКЕН" >> ~/.hermes/.env

# 3. Включить в config.yaml
cat >> ~/.hermes/config.yaml << EOF
gateway:
  platforms:
    max:
      enabled: true
EOF

# 4. Перезапустить gateway
hermes gateway restart
```

## Получение токена

1. Написать [@MaxBot](https://max.ru/maxbot) в MAX
2. Создать бота командой `/create_bot`
3. Скопировать выданный токен

## Структура API MAX

**Base URL:** `https://platform-api.max.ru`

| Метод | Endpoint | Описание |
|-------|----------|----------|
| GET | `/updates?limit=100&timeout=30&marker=N` | Long-polling сообщений |
| POST | `/messages?chat_id=X` | Отправка сообщения |
| POST | `/upload` | Загрузка файлов |
| GET | `/chats/{id}` | Информация о чате |

### Формат Update

```json
{
  "update_type": "message_created",
  "message": {
    "recipient": {"chat_id": 123, "chat_type": "dialog"},
    "body": {"mid": "...", "seq": 1, "text": "Привет"},
    "sender": {"user_id": 456, "first_name": "Михаил"},
    "timestamp": 1777638345695
  }
}
```

## Отладка

```bash
# Логи плагина (пишутся в journalctl, не в gateway.log)
journalctl --user -u hermes-gateway -f | grep "Max"

# Прямой тест API
curl -s -H "Authorization: $MAX_BOT_TOKEN" \
  "https://platform-api.max.ru/updates?limit=5&timeout=30"

# После изменения кода — очистить кеш и перезапустить
find ~/.hermes/hermes-agent/ -name "__pycache__" -type d -exec rm -rf {} +
hermes gateway restart
```

## Подводные камни

1. `plugin.yaml` обязательно должен содержать `kind: platform`
2. Без `__init__.py` с `from .adapter import register` плагин не загружается
3. Логи `logger.info()` из плагинов не пишутся в `gateway.log` — используйте `logger.warning()` и journalctl
4. Gateway не подхватывает изменения без очистки `__pycache__` + рестарта

## Лицензия

MIT — делайте что хотите. PR и улучшения приветствуются!
