# This is a sample Python script.

# Press Shift+F10 to execute it or replace it with your code.
# Press Double Shift to search everywhere for classes, files, tool windows, actions, and settings.
import os
from RocketChatBot import RocketChatBot
import dearpygui.dearpygui as dpg
import dearpygui.demo as demo
def greet(msg, user, channel_id):
    bot.send_message('hello @' + user, channel_id)



# Press the green button in the gutter to run the script.
if __name__ == '__main__':
    bot = RocketChatBot("MeasureBot", 'NxTMbsmABhKzE_Z', 'https://rc.morion.com.ru')
    bot.add_auto_answer(['good news', 'i have good news', ],
                        ['hell yeah!', 'tell me, tell me!', 'you are already good news ;)', ])
    bot.unknow_command = ['I do not know what you want me to do...', 'I\'m almost sure I\'m not programmed to do that',
                          'I have no idea how to do that so here is a hug :hugging:']
    bot.send_message("Start", channel_id='PKRF_Data')
    bot.add_dm_handler(['hey', 'hello', ], greet)



# See PyCharm help at https://www.jetbrains.com/help/pycharm/
