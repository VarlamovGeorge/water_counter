from datetime import datetime, time
from pathlib import Path
import logging
import sqlite3
import time as tm
import pytz

from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (CommandHandler, Filters, MessageHandler,
                          Updater, CallbackContext, CallbackQueryHandler)

import settings
from readings import get_water

cold_last_value = 0
hot_last_value = 0
was_sent = False
keyboard_list = [
    ['/help', '/consumption', '/stat', '/subscribe']
]
keyboard_stat_list = [
    ['Month', 'Week', 'Graph']
]

METER_NAMES = ('Холодная вода', 'Горячая вода')


def format_readings(readings):
    lines = []
    for name, reading in zip(METER_NAMES, readings):
        if reading is None:
            lines.append(f'{name} — нет показаний')
        else:
            lines.append(f'{name} — {reading.value} л ({reading.date:%d.%m.%Y %H:%M:%S})')
    return '\n'.join(lines)


def main():
    '''
    Main function.
    '''
    logging.basicConfig(
        filename=Path(__file__).resolve().with_name('bot.log'),
        encoding='utf-8',
        format='%(asctime)s - %(levelname)s - %(message)s',
        level=logging.INFO,
    )
    mybot = Updater(settings.API_KEY)
    logging.info('Bot is starting...')
    dp = mybot.dispatcher
    dp.add_handler(CommandHandler("help", talk_greet_user))
    # dp.add_handler(CommandHandler("sql", read_water_cons))
    dp.add_handler(CommandHandler("stat", get_stats))
    dp.add_handler(CommandHandler("subscribe", subscribe))
    dp.add_handler(CommandHandler('consumption', read_water_cons))
    # dp.add_handler(RegexHandler('^(Stat)$', get_stats))
    # dp.add_handler(RegexHandler('^(Month)$', get_month_stats))
    # dp.add_handler(RegexHandler('^(Week)$', get_week_stats))
    dp.add_handler(MessageHandler(Filters.regex(r'^(Month)$'), get_month_stats))
    dp.add_handler(MessageHandler(Filters.regex(r'^(Week)$'), get_week_stats))
    dp.add_handler(MessageHandler(Filters.text & ~Filters.command, talk_to_me))
    dp.add_handler(CallbackQueryHandler(set_was_sent, pattern="^(sent|)"))

    mybot.job_queue.run_repeating(check_health, interval=settings.HEALTH_CHECK_TIME_SEC)
    mybot.job_queue.run_daily(get_cons_update, time=time(hour=settings.SEND_UPDATE_HOUR, tzinfo=pytz.timezone('Europe/Moscow')))

    mybot.start_polling()
    mybot.idle()


def check_health(context: CallbackContext):
    '''
    Checks that values in database are actual.
    '''
    logging.info('Launching health check function.')
    now = datetime.now()
    readings = get_water(settings.DB_PATH, now)
    warnings = []
    for name, reading in zip(METER_NAMES, readings):
        if reading is None:
            warnings.append(f'{name} — нет показаний')
        elif (now - reading.date).total_seconds() > settings.HEALTH_CHECK_DELAY_THRESHOLD:
            warnings.append(f'{name} — нет обновлений с {reading.date:%d.%m.%Y %H:%M:%S} '
                            f'({reading.value} л)')
    answer = '\n'.join(warnings)
    if answer:
        logging.info(answer)
        subscribers_list = []
        
        connection = sqlite3.connect(settings.DB_PATH)
        cursor = connection.cursor()
        cursor.execute("SELECT ID FROM SUBSCRIBERS ORDER BY 1 ASC")
        rows = cursor.fetchall()
        for row in rows:
            subscribers_list.append(row[0])
        for client_id in subscribers_list:
            context.bot.sendMessage(chat_id=client_id, text=answer)
        
        cursor.close()
        connection.close()

    else:
        logging.info('Health check - OK!')


def get_cons_update(context: CallbackContext):
    '''
    Periodic function to get latest info about water consumption.
    '''
    logging.info('Launching getting consumption from database.')
    cur_date = datetime.now()
    global cold_last_value
    global hot_last_value
    global was_sent
    if cur_date.day in settings.SEND_UPDATE_DAYS_LIST and was_sent == False:
        cold, hot = get_water(settings.DB_PATH, cur_date)
        if cold is None or hot is None:
            logging.info('Waiting for readings from both meters.')
            return
        cold_value, hot_value = cold.value, hot.value
        if cold_value != cold_last_value or hot_value != hot_last_value:
            answer = format_readings((cold, hot))
            logging.info(answer)
            subscribers_list = []
            
            connection = sqlite3.connect(settings.DB_PATH)
            cursor = connection.cursor()
            cursor.execute("SELECT ID FROM SUBSCRIBERS ORDER BY 1 ASC")
            rows = cursor.fetchall()
            for row in rows:
                subscribers_list.append(row[0])
            for client_id in subscribers_list:
                context.bot.sendMessage(chat_id=client_id, text=answer)
                tm.sleep(0.5)
                context.bot.sendMessage(chat_id=client_id, text='Отправьте данные на сайте:\nhttps://mos.ru/services/pokazaniya-vodi-i-tepla/new/\
                                            \n\nДанные отправлены?', reply_markup=cons_send_inline_keyboard())
            
            cold_last_value = cold_value
            hot_last_value = hot_value

            cursor.close()
            connection.close()

        else:
            logging.info('Nothing changed.')
    elif cur_date.day not in settings.SEND_UPDATE_DAYS_LIST:
        was_sent = False      
        logging.info('Consumption data will be send on dates: {}.'.format(settings.SEND_UPDATE_DAYS_LIST))
    

def talk_greet_user(update: Update, context: CallbackContext):
    '''
    /help handler function.
    Greets user and provide to him breaf info about bot usage. 
    '''
    text = 'Command /help launched.'
    logging.info(text)
    # update.message.reply_text('Бот, кажется, работает...')
    my_keyboard = ReplyKeyboardMarkup(keyboard_list, resize_keyboard=True)
    update.message.reply_text('/consumption - последние данные о потреблении;\n/stat - статистика потребления за период; \
        \n/subscribe - подписаться на автоматические уведомления о потреблении воды.', reply_markup=my_keyboard)

def get_stats(update: Update, context: CallbackContext):
    '''
    /stat handler function.
    Asks user to select period for water consumption.
    '''
    text = 'Command /stat launched.'
    logging.info(text)
    my_keyboard_stat = ReplyKeyboardMarkup(keyboard_stat_list, resize_keyboard=True)
    update.message.reply_text('Выберите период', reply_markup=my_keyboard_stat)


def send_stats(update, days):
    readings = get_water(settings.DB_PATH, datetime.now(), days)
    lines = [f'Расход за {days} дней']
    for name, reading in zip(METER_NAMES, readings):
        value = f'{reading.value} л' if reading is not None else 'недостаточно данных'
        lines.append(f'{name} — {value}')
    keyboard = ReplyKeyboardMarkup(keyboard_list, resize_keyboard=True)
    update.message.reply_text('\n'.join(lines), reply_markup=keyboard)


def get_month_stats(update: Update, context: CallbackContext):
    send_stats(update, 30)


def get_week_stats(update: Update, context: CallbackContext):
    send_stats(update, 7)


def talk_to_me(update: Update, context: CallbackContext):
    '''
    Returns to user his own's message.
    '''
    user_text = update.message.text 
    # print(user_text)
    logging.info(user_text)
    update.message.reply_text(user_text)


def read_water_cons(update: Update, context: CallbackContext):
    '''
    /consumption handler function.
    Send current readings to subscribers.
    '''
    text = 'Command /consumption launched.'
    logging.info(text)
    readings = get_water(settings.DB_PATH, datetime.now())
    answer = format_readings(readings)
    logging.info(answer)
    subscribers_list = []
    connection = sqlite3.connect(settings.DB_PATH)
    cursor = connection.cursor()
    cursor.execute("SELECT ID FROM SUBSCRIBERS ORDER BY 1 ASC")
    rows = cursor.fetchall()
    for row in rows:
        subscribers_list.append(row[0])
    if update.message.chat_id not in subscribers_list:
        update.message.reply_text('Для получения показаний используйте /subscribe.')
        cursor.close()
        connection.close()
        return
    for client_id in subscribers_list:
        context.bot.sendMessage(chat_id=client_id, text=answer)
    
    cursor.close()
    connection.close()


def subscribe(update: Update, context: CallbackContext):
    '''
    /subscribe handler function.
    Adds user to subscribers list.
    '''
    text = 'Command /subscribe launched.'
    logging.info(text)
    subscribers_list = []
    connection = sqlite3.connect(settings.DB_PATH)
    cursor = connection.cursor()
    cursor.execute("SELECT ID FROM SUBSCRIBERS ORDER BY 1 ASC")
    rows = cursor.fetchall()
    for row in rows:
        subscribers_list.append(row[0])

    if update.message.chat_id not in subscribers_list:
        cursor.execute('INSERT INTO SUBSCRIBERS (ID, DATE) VALUES (?, ?)',
                       (update.message.chat_id, str(datetime.now())))
        connection.commit()
        logging.info('Добавлен новый chat_id: {}, от {}'.format(update.message.chat_id, str(datetime.now())))
        update.message.reply_text('Вы добавлены в список рассылки уведомлений о новых данных потребления воды.')
    else:
        update.message.reply_text('Вы уже в списке рассылки о новых данных потребления воды.')

    cursor.close()    
    connection.close()


def cons_send_inline_keyboard():
    inlinekeyboard = [
        [
            InlineKeyboardButton('Да', callback_data='sent|1'),
            InlineKeyboardButton('Нет', callback_data='sent|0')
        ]
    ]
    return InlineKeyboardMarkup(inlinekeyboard)


def set_was_sent(update: Update, context: CallbackContext):
    global was_sent
    update.callback_query.answer()
    callback_type, was_sent_str = update.callback_query.data.split("|")
    was_sent = bool(int(was_sent_str))
    if was_sent:
        text = 'Данные отправлены на mos.ru'
        logging.info('Variable was_sent is set to True.')
    else:
        text = 'Данные НЕ отправлены на mos.ru'
        logging.info('Variable was_sent is set to False.')
    # update.callback_query.edit_message_caption(caption=text)
    update.callback_query.edit_message_text(text=text, reply_markup=None)


if __name__ == '__main__':
    main()
