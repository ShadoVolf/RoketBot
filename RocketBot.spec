# -*- mode: python ; coding: utf-8 -*-
"""
RocketBot — спецификация PyInstaller.

Сборка:
    pyinstaller rocketbot.spec

Результат:
    dist/rocketbot/           — папка (рекомендуется, см. README)
    dist/rocketbot.exe      — один файл (вариант ONE FILE ниже)

Важно:
    * Файл .env должен лежать рядом с исполняемым файлом (не внутри exe).
    * Папка fonts/ с шрифтами DejaVu копируется автоматически — её можно
      не распространять отдельно, но можно переопределить через BOT_FONTS_DIR.
    * Папка reports/ создаётся автоматически при первом запуске.
"""

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Настройки сборки
# ---------------------------------------------------------------------------
APP_NAME = "rocketbot"
ENTRY_SCRIPT = "main.py"          # точка входа основного бота
# Для сборки alert_server как отдельного exe раскомментируйте:
# ENTRY_SCRIPT = "alert_server.py"

block_cipher = None

# ---------------------------------------------------------------------------
# Анализ зависимостей
# ---------------------------------------------------------------------------
a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[],
    binaries=[],
    datas=[
        # Шрифты DejaVu (кириллица для PDF) — копируем в папку fonts рядом с exe
        ("fonts", "fonts"),
        # .env.example — как шаблон для пользователя
        (".env.example", "."),
    ],
    hiddenimports=[
        # SQLAlchemy / PyMySQL
        "sqlalchemy",
        "sqlalchemy.dialects.mysql",
        "sqlalchemy.dialects.mysql.pymysql",
        "pymysql",
        "pymysql.cursors",
        "cryptography",
        "cryptography.hazmat.primitives",
        "cryptography.hazmat.primitives.asymmetric",
        "cryptography.hazmat.primitives.ciphers",
        "cryptography.hazmat.primitives.kdf",
        "cryptography.hazmat.backends",
        # reportlab (PDF)
        "reportlab",
        "reportlab.pdfgen",
        "reportlab.platypus",
        "reportlab.lib",
        "reportlab.lib.colors",
        "reportlab.lib.pagesizes",
        "reportlab.lib.styles",
        "reportlab.lib.units",
        "reportlab.pdfbase",
        "reportlab.pdfbase.ttfonts",
        # PyMuPDF (запасная отправка PDF картинками)
        "fitz",
        "fitz._fitz",
        # qrcode
        "qrcode",
        "qrcode.image",
        "qrcode.image.pil",
        "PIL",
        "PIL.Image",
        # matplotlib (график ТЧХ)
        "matplotlib",
        "matplotlib.pyplot",
        "matplotlib.backends",
        "matplotlib.backends.backend_agg",
        "matplotlib.figure",
        "numpy",
        # requests / urllib3
        "requests",
        "requests.auth",
        "requests.cookies",
        "requests.packages",
        "requests.packages.urllib3",
        "requests.packages.urllib3.util",
        "requests.packages.urllib3.contrib",
        "requests.packages.urllib3.contrib.pyopenssl",
        "urllib3",
        "urllib3.util",
        "urllib3.contrib",
        "urllib3.contrib.pyopenssl",
        "idna",
        "idna.idnadata",
        "charset_normalizer",
        "certifi",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Исключаем тяжёлые GUI-библиотеки, которые не нужны серверному боту
        "tkinter",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "wx",
        "gi",
        "dearpygui",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# ---------------------------------------------------------------------------
# PYZ-архив
# ---------------------------------------------------------------------------
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ---------------------------------------------------------------------------
# Вариант 1: ONE FOLDER (рекомендуется — быстрый старт, меньше ложных срабатываний AV)
# ---------------------------------------------------------------------------
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX часто вызывает ложные срабатывания антивирусов
    console=True,       # серверное приложение — консоль нужна для логов
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

# ---------------------------------------------------------------------------
# Вариант 2: ONE FILE (раскомментируйте, чтобы получить один rocketbot.exe)
# ---------------------------------------------------------------------------
# exe_one = EXE(
#     pyz,
#     a.scripts,
#     a.binaries,
#     a.zipfiles,
#     a.datas,
#     [],
#     name=APP_NAME,
#     debug=False,
#     bootloader_ignore_signals=False,
#     strip=False,
#     upx=False,
#     console=True,
#     disable_windowed_traceback=False,
#     argv_emulation=False,
#     target_arch=None,
#     codesign_identity=None,
#     entitlements_file=None,
# )

# ---------------------------------------------------------------------------
# Инструкция по использованию (документация в spec-файле)
# ---------------------------------------------------------------------------
USAGE = """
После сборки:

  Windows:
    dist\\rocketbot\\rocketbot.exe          — основной бот
    dist\\rocketbot\\.env.example         — переименуйте в .env и заполните
    dist\\rocketbot\\fonts\\             — шрифты DejaVu (уже внутри)
    dist\\rocketbot\\reports\\            — создастся автоматически

  Linux:
    dist/rocketbot/rocketbot                — основной бот
    (аналогично .env.example -> .env)

Для сборки alert_server как отдельного сервиса:
    1. Скопируйте rocketbot.spec -> alert_server.spec
    2. Замените ENTRY_SCRIPT на "alert_server.py"
    3. pyinstaller alert_server.spec

Проверка перед запуском:
    rocketbot.exe --check
"""
