"""Тест спецификации: тип измерения (LoadType), нагрузочная ёмкость
(Loadvalue/Cl), нормы нежелательных резонансов (Spur_F_i/Rsp_i) и
фазовых шумов (Shum*) в выводе get_spec / format_spec_message / spec_pdf.

Мок-БД подменяется до импорта сервисов (как в tests_multi_msk.py).

Запуск: python -I tests_spec_loadtype.py
"""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# --- мок-БД до импорта сервисов -------------------------------------------
import db as db_mod

_spec_rows = [
    {
        # спецификация с типом измерения, Cl и полным набором доп. норм
        "Name": "РК450-10М-145-5", "Text": "РК450-10М-145-5 текст",
        "NameR": "РК450", "Nominal": "10", "Profile": "-40...+80",
        "IntervalName": "IV",
        "LoadType": "EqReact", "Loadvalue": 12, "FL_Num": 1,
        "UseFr": 1, "MinFr": -145, "MaxFr": 145,
        # полоса 1 нежелательных резонансов: частота + ослабление + T-интервал
        "Spur_F_1_use": 1, "Spur_F_1_Min": 12450.0, "Spur_F_1_Max": 12480.0,
        "Spur_F_1_AMP_Unit": "dBc",
        "Rsp1": 1, "Rsp1min": 6, "Rsp1max": 30,
        "Rsp1tBegin": 20, "Rsp1tEnd": 70,
        # полоса 2 не задана ('no' — как SpecEditor сохраняет пустые нормы)
        "Spur_F_2_use": 0, "Spur_F_2_Min": "no", "Spur_F_2_Max": "no",
        "Spur_F_2_AMP_Unit": "",
        "Rsp2": 0, "Rsp2min": "no", "Rsp2max": "no",
        "Rsp2tBegin": "no", "Rsp2tEnd": "no",
        # полоса 3: только ослабление, без частотной полосы
        "Spur_F_3_use": 0, "Spur_F_3_Min": None, "Spur_F_3_Max": None,
        "Spur_F_3_AMP_Unit": "",
        "Rsp3": 1, "Rsp3min": 10, "Rsp3max": None,
        "Rsp3tBegin": -40, "Rsp3tEnd": 80,
        # фазовые шумы: нормы 1 и 3 заданы, остальные пусты
        "Shum": 1, "ShMin": None, "ShMax": -90, "ShOT": 100,
        "Shum1": 0, "Sh1Min": "no", "Sh1Max": "no", "Sh1OT": None,
        "Shum2": 1, "Sh2Min": -120, "Sh2Max": None, "Sh2OT": 1000,
        "Shum3": 0, "Sh3Min": None, "Sh3Max": None, "Sh3OT": None,
        "Shum4": 0, "Sh4Min": None, "Sh4Max": None, "Sh4OT": None,
    },
    {
        # «старая» спецификация без LoadType/Cl/резонансов/шумов
        "Name": "РК411-100М", "Text": "РК411-100М текст", "NameR": "РК411",
        "Nominal": "100", "Profile": "-60...+85", "IntervalName": "",
        "LoadType": "Series", "Loadvalue": 0, "FL_Num": 0,
        "UseFr": 1, "MinFr": -200, "MaxFr": 200,
    },
]

_spc_map_rows = [
    {"ID": 1, "Parameter_Name": "Fr", "Use": "UseFr", "Min": "MinFr",
     "Max": "MaxFr", "Round": 1, "Order": 1,
     "Note": "Точность настройки, ppm", "Note_mini": "F, ppm"},
]


def _mock_fetchall(sql, params=None):
    sql_l = (sql or "").lower()
    if "from `psidata`" in sql_l:
        return [{"Spc": r["Name"]} for r in _spec_rows]
    if "from `spc_map_table`" in sql_l:
        return [dict(r) for r in _spc_map_rows]
    if "from `specification`" in sql_l:
        if "namer" in sql_l:
            return [{"Name": r["Name"], "NameR": r["NameR"]} for r in _spec_rows]
        if params and params.get("name"):
            want = str(params["name"])
            rows = [r for r in _spec_rows
                    if want in (r["Name"], r["Text"])]
            return [dict(rows[0])] if rows else []
        return [dict(r) for r in _spec_rows]
    return []


db_mod.fetchall = _mock_fetchall

# --- тесты ----------------------------------------------------------------
import spec_service


def t01_load_type_canonicalization():
    """Канонизация LoadType как в Temperature_Measure.Load_Data/Make_Measure."""
    cases = {
        "Series": "SERIES", "SERIES": "SERIES",
        "EqReact": "EQREACT", "eqreact": "EQREACT",
        "Phisical": "PHYSICAL", "Physical": "PHYSICAL",
        "Saunders(FR)": "SERIES", "Saunders (FR+FL)": "EQREACT",
        "Saunders(FL)": "PHYSICAL",
        "0": "SERIES",
        "NUMERICAL": "NUMERICAL", "": "",
    }
    for raw, want in cases.items():
        got = spec_service.build_load_info({"LoadType": raw})
        assert got["load_type"] == want, (raw, got)
    print("T01 ok: LoadType canonicalization", len(cases), "variants")


def t02_load_info_cl_virtual():
    """Нагрузочная ёмкость (Cl) и «по формуле» для EQREACT с FL_Num=1."""
    info = spec_service.build_load_info(
        {"LoadType": "EqReact", "Loadvalue": 12, "FL_Num": 1})
    assert info["load_type"] == "EQREACT", info
    assert info["load_type_label"] == "EQREACT(по формуле)", info
    assert info["cl_value"] == 12.0, info
    assert info["virtual"] == 1, info
    # SERIES: ёмкость 0 = не задана, виртуального FL нет
    info = spec_service.build_load_info(
        {"LoadType": "Series", "Loadvalue": 0, "FL_Num": 0})
    assert info["load_type"] == "SERIES" and info["cl_value"] == 0.0, info
    assert info["load_type_label"] == "SERIES" and info["virtual"] == 0, info
    # Loadvalue строкой с запятой и «no» (как в колонках-нормах)
    info = spec_service.build_load_info({"LoadType": "EQREACT",
                                         "Loadvalue": "12,5"})
    assert info["cl_value"] == 12.5, info
    info = spec_service.build_load_info({"LoadType": "EQREACT",
                                         "Loadvalue": "no"})
    assert info["cl_value"] is None, info
    print("T02 ok: Cl value + EQREACT(по формуле) label")


def t03_spur_norms():
    """Нежелательные резонансы: полосы без норм не выводятся."""
    row = _spec_rows[0]
    spur = spec_service.build_spur_norms(row)
    assert [b["band"] for b in spur] == [1, 3], spur
    b1 = spur[0]
    assert b1["freq_min"] == 12450.0 and b1["freq_max"] == 12480.0, b1
    assert b1["freq_unit"] == "кГц" and b1["amp_unit"] == "dBc", b1
    assert b1["sup_min"] == 6.0 and b1["sup_max"] == 30.0, b1
    assert b1["t_begin"] == 20.0 and b1["t_end"] == 70.0, b1
    b3 = spur[1]
    assert b3["freq_min"] is None and b3["freq_max"] is None, b3
    assert b3["sup_min"] == 10.0 and b3["sup_max"] is None, b3
    assert b3["t_begin"] == -40.0 and b3["t_end"] == 80.0, b3
    # спецификация без резонансов -> пустой список
    assert spec_service.build_spur_norms(_spec_rows[1]) == []
    print("T03 ok: spur norms (bands 1+3, band 2 skipped, 'no' -> None)")


def t04_phase_noise_norms():
    """Фазовые шумы: только группы с заданными Min/Max; отстройка в Гц."""
    ph = spec_service.build_phase_noise(_spec_rows[0])
    assert [g["n"] for g in ph] == [1, 3], ph
    assert ph[0]["min"] is None and ph[0]["max"] == -90.0, ph[0]
    assert ph[0]["offset"] == 100.0, ph[0]
    assert ph[1]["min"] == -120.0 and ph[1]["max"] is None, ph[1]
    assert ph[1]["offset"] == 1000.0, ph[1]
    assert spec_service.build_phase_noise(_spec_rows[1]) == []
    print("T04 ok: phase noise norms (n=1/n=3, offset Hz)")


def t05_get_spec_and_message():
    """get_spec возвращает новые поля; format_spec_message их выводит."""
    spec = spec_service.get_spec("РК450-10М-145-5")
    assert "error" not in spec, spec
    assert spec["load_type"] == "EQREACT", spec.get("load_type")
    assert spec["load_type_label"] == "EQREACT(по формуле)", spec
    assert spec["cl_value"] == 12.0, spec.get("cl_value")
    assert spec["virtual"] == 1, spec.get("virtual")
    assert len(spec["spur_norms"]) == 2, spec["spur_norms"]
    assert len(spec["phase_noise"]) == 2, spec["phase_noise"]

    msg = spec_service.format_spec_message(spec)
    assert "Тип измерения: *EQREACT(по формуле)*" in msg, msg[:400]
    assert "Нагрузочная ёмкость: `12` пФ" in msg, msg[:400]
    assert "*Нежелательные резонансы*:" in msg, msg
    assert "Полоса 1" in msg and "Полоса 3" in msg, msg
    assert "`12450.00` … `12480.00` кГц" in msg, msg
    assert "ослабление" in msg and " дБ" in msg, msg
    assert "*Фазовые шумы*:" in msg, msg
    assert "Норма 1:" in msg and "Норма 3:" in msg, msg
    assert "@ отстройка `100` Гц" in msg, msg

    # спецификация без доп. норм: тип/ёмкость есть, блоков нет
    spec2 = spec_service.get_spec("РК411-100М")
    assert "error" not in spec2, spec2
    assert spec2["load_type"] == "SERIES" and spec2["cl_value"] == 0.0
    assert spec2["spur_norms"] == [] and spec2["phase_noise"] == []
    msg2 = spec_service.format_spec_message(spec2)
    assert "Тип измерения: *SERIES*" in msg2, msg2[:400]
    assert "Нагрузочная ёмкость" not in msg2, msg2   # Loadvalue=0 не выводим
    assert "Нежелательные резонансы" not in msg2, msg2
    assert "Фазовые шумы" not in msg2, msg2
    print("T05 ok: get_spec + chat message with/without extra blocks")


def t06_spec_pdf_blocks():
    """spec_pdf: PDF строится с блоками резонансов и фазовых шумов."""
    spec = spec_service.get_spec("РК450-10М-145-5")
    import pdf_render
    out = str(BASE / "_test_spec_loadtype.pdf")
    try:
        pdf_render.spec_pdf(spec, out)
        size = Path(out).stat().st_size
        assert size > 1000, size
        # спецификация без блоков тоже строится
        spec2 = spec_service.get_spec("РК411-100М")
        pdf_render.spec_pdf(spec2, out)
        assert Path(out).stat().st_size > 1000
        print("T06 ok: spec PDF with/without extra blocks,", size, "bytes")
    finally:
        Path(out).unlink(missing_ok=True)


if __name__ == "__main__":
    t01_load_type_canonicalization()
    t02_load_info_cl_virtual()
    t03_spur_norms()
    t04_phase_noise_norms()
    t05_get_spec_and_message()
    t06_spec_pdf_blocks()
    print("\nALL TESTS PASSED")
