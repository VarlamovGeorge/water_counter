# Сервер на Raspberry Pi

Инструкция для новой установки на Debian или Raspberry Pi OS. Команды выполняются из корня репозитория. Примеры предполагают пользователя `pi`, каталог проекта `/home/pi/water_counter` и одну машину для Node-RED, Grafana и бота. Если пути отличаются, замените их во всех компонентах.

## Mosquitto

Установите пакеты на сервере.

```sh
sudo apt update
sudo apt install mosquitto mosquitto-clients sqlite3 python3-venv
```

ESP должен видеть брокер по постоянному IPv4-адресу. Укажите его в `MQTTServerIP` и в конфигурации брокера Node-RED. Скетч подключается без пароля и TLS. Для такой установки выделите изолированную сеть, ограничьте вход на TCP 1883 контроллерами и сервером. Любой клиент с доступом на запись в `/CMD` может менять показания.

В Debian проверьте `/etc/mosquitto/mosquitto.conf` и подключаемые файлы в `/etc/mosquitto/conf.d/`. Для изолированного сегмента пример итоговых параметров выглядит так. Не дублируйте директивы, которые уже определены в основном файле.

```conf
persistence true
persistence_location /var/lib/mosquitto/
listener 1883
allow_anonymous true
```

Такой слушатель доступен на всех интерфейсах. Настройте сетевые ограничения до его запуска. Не открывайте порт в интернет. После изменения конфигурации на новом сервере выполните `sudo systemctl enable mosquitto` и `sudo systemctl restart mosquitto`. Проверьте `systemctl status mosquitto`. См. [параметры Mosquitto](https://mosquitto.org/man/mosquitto-conf-5.html).

## SQLite

От имени пользователя, под которым работает Node-RED, создайте каталоги и примените [схему](../database/schema.sql).

```sh
mkdir -p /home/pi/dbs /home/pi/Documents/water_mqtt
sqlite3 /home/pi/dbs/water_counter.db < database/schema.sql
sqlite3 /home/pi/dbs/water_counter.db '.tables'
```

Должны появиться `WATER` и `SUBSCRIBERS`. Повторный запуск скрипта сохраняет существующие таблицы. Он не мигрирует отличающуюся схему.

| Поле | Содержимое |
|---|---|
| `WATER.ID` | Последовательный идентификатор измерения |
| `WATER.DATE` | Локальное время поступления с миллисекундами |
| `WATER.TYPE` | 1 для холодной воды, 2 для горячей |
| `WATER.VALUE` | Накопительное показание в литрах |
| `SUBSCRIBERS.ID` | Идентификатор чата Telegram |
| `SUBSCRIBERS.DATE` | Дата подписки |

Node-RED и боту нужны права записи в файл и каталог базы для журнала SQLite. Grafana достаточно чтения файла и доступа к каталогам по пути. Не публикуйте базу и не давайте доступ к ней всем пользователям.

**Время.** Поток прибавляет локальное смещение перед вызовом `toISOString()`. В результате буквальный суффикс `Z` обозначает локальное время, хотя обычно означает UTC. Бот читает эти отметки как местное время. Согласуйте часовые пояса сервера, Node-RED и бота. Дашборд содержит фиксированные поправки времени. При переносе сверьте границы суток с исходными строками.

## Node-RED

1. Установите [Node-RED для Raspberry Pi](https://nodered.org/docs/getting-started/raspberrypi). Запустите службу и откройте редактор на порту 1880 в доверенной сети.
2. Через Manage palette → Install установите [node-red-node-sqlite](https://flows.nodered.org/node/node-red-node-sqlite). Импортируйте [water_counter_flow.json](../node_red/water_counter_flow.json) через Import.
3. Проверьте адрес и порт конфигурации `mqtt`, файл базы для узла `Insert value` и путь файлового журнала `/home/pi/Documents/water_mqtt/water.log`. Проверьте соответствие топиков прошивке. Нажмите Deploy.
4. После первого подключения ESP выполните запрос ниже. В результате должны появиться оба значения `TYPE`. Кнопки Inject в импортированном потоке публикуют тестовые числа в рабочие топики. Не нажимайте их на реальной базе.

```sh
sqlite3 -header -column /home/pi/dbs/water_counter.db \
  'SELECT ID, DATE, TYPE, VALUE FROM WATER ORDER BY ID DESC LIMIT 10;'
```

## Grafana

1. Установите [Grafana для Debian](https://grafana.com/docs/grafana/latest/setup-grafana/installation/debian/) и [SQLite data source](https://grafana.com/grafana/plugins/frser-sqlite-datasource/). Проверьте наличие сборки для архитектуры своего сервера.
2. Добавьте источник SQLite с путём к той же базе. Выполните Save & test. Ограничьте доступ к источнику доверенными пользователями, поскольку в файле есть таблица подписчиков.
3. В [экспорте дашборда](../grafana_dashboards/sqlite_dashboard.json) привязка к SQLite задана через UID `7LhgzJRgz`. Если ваш UID другой, замените все вхождения этой строки в импортируемой копии JSON. UID самого дашборда `qJV9WJRgz` — отдельный идентификатор.
4. В Dashboards → Import загрузите подготовленный JSON. Если такой дашборд уже существует, проверьте выбор папки и UID перед перезаписью. Сравните последние значения обеих панелей со строками SQLite. Число 36 в JSON — ревизия дашборда.

## Telegram-бот

Используйте Python 3.9, как на исходной установке, либо заранее проверьте совместимость своей версии с библиотеками из [requirements.txt](../python_bot/requirements.txt). Код использует API python-telegram-bot 13.15. Для новой установки потребуется токен бота от BotFather.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r python_bot/requirements.txt
cp -n python_bot/settings.example.py python_bot/settings.py
chmod 600 python_bot/settings.py
```

В локальном `settings.py` заполните `API_KEY` и проверьте абсолютный `DB_PATH`. При переносе со старой установки используйте имена параметров из [шаблона](../python_bot/settings.example.py), включая `HEALTH_CHECK_DELAY_THRESHOLD`. Личные настройки исключены из Git.

Запустите `.venv/bin/python python_bot/bot.py`. Отправьте боту `/help`, затем `/subscribe`, `/consumption` и `/stat`. Журнал `bot.log` создаётся рядом со скриптом. Бот не ограничивает список желающих подписаться. Учитывайте это при распространении его имени.

Для запуска после перезагрузки остановите ручной экземпляр и добавьте в пользовательский `crontab -e` одну строку с абсолютными путями.

```cron
@reboot /home/pi/water_counter/.venv/bin/python /home/pi/water_counter/python_bot/bot.py
```

Cron запускает процесс один раз. При проблемах с сетью на старте проверьте [журнал и доступность Telegram](troubleshooting.md).

[К описанию проекта](../README.md) · [Протокол MQTT](mqtt.md)
