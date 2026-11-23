# Open-H3 Regenerate 2K Telegram bot

Бот принимает видео, режет его на фрагменты по 3 секунды, последовательно запускает:
1. `Draft Video` — создание refined latent.
2. `Decode Saved Latent` — декодирование в 2K.
3. FFmpeg склеивает фрагменты и отправляет итог в Telegram.

Обработка строго последовательная: одновременно выполняется только один GPU job.

## 1. Установка

```bash
cd ~/ai-telegram-bot
mkdir -p open_h3_telegram_bot
# Распакуй содержимое архива в эту папку
cd open_h3_telegram_bot

sudo dnf install -y ffmpeg
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
```

В `.env` укажи `BOT_TOKEN` и проверь `COMFY_DIR`.

## 2. Локальный Telegram Bot API Server

Для больших файлов используется локальный Bot API Server. Он должен быть отдельно установлен и запущен в режиме `--local`, например на порту 8081. В `.env` `BOT_API_BASE` должен указывать на его HTTP endpoint.

Если локальный Bot API Server ещё не настроен, можно временно поставить:
```env
BOT_API_BASE=https://api.telegram.org
```
Но у облачного Bot API есть ограничения на скачивание/отправку больших файлов.

## 3. Запуск

В одном терминале запусти ComfyUI:
```bash
cd ~/ai-telegram-bot/ComfyUI
./venv/bin/python main.py --lowvram --listen 0.0.0.0 --port 8188
```

В другом:
```bash
cd ~/ai-telegram-bot/open_h3_telegram_bot
source venv/bin/activate
python bot.py
```

## Важно

- В `Draft Video` зафиксирован `manual_prompt = "привет"` — как в твоём рабочем workflow.
- Выходной FPS — 24, как задано в Decode workflow.
- Последний фрагмент короче 3 секунд временно дополняется до 3 секунд (последний кадр + тишина), а после upscale обрезается обратно до исходной длительности.
- Все временные файлы, входные фрагменты и файлы результатов отдельных фрагментов удаляются после отправки. Итоговый файл тоже удаляется после отправки.
- В Decode workflow сначала используется точное имя latent, если его отдаёт `/object_info`; иначе используется `(newest)`. Поэтому не запускай параллельно другие задачи, сохраняющие Open-H3 latent, пока бот обрабатывает видео.
- Проверь, что все модели и custom nodes из твоих JSON workflow установлены.
- Если `SaveVideo` в твоей версии custom node сохраняет файл в нестандартное место, проверь сообщение об ошибке и путь `ComfyUI/output`.
