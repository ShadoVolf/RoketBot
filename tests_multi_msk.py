"""Интеграционный тест нескольких МСК + выбора замеров + метрик (мок-БД).

Подменяет db.fetchallpsidata/specification/spc_map_table答 временными данными
и прогоняет: парсер -> compute_stats -> handlers (мок-клиент Rocket.Chat)
-> error_log_service (SQLite телеметрия).

Запуск: python -I /home/z/my-project/RoketBot/tests_multi_msk.py
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# --- мок-БД до импорта сервисов -------------------------------------------
import db as db_mod

_PSIPARAM_COLS = [
    "id", "Measure_ID", "MSK", "Spc", "N", "Position", "Date", "Status2",
    "Fr", "R", "FL", "Fs", "C0", "C1", "L1", "Q", "extr_1", "extr_2",
]


def _mkrow(measure_id, msk, n, date, fr, r, extr_1, extr_2, spc="РК450-10М-145-5",
           fl=None, status2="good"):
    return {
        "id": f"{msk}-{measure_id}-{n}", "Measure_ID": measure_id, "MSK": msk,
        "Spc": spc, "N": n, "Position": 1, "Date": date, "Status2": status2,
        "Fr": fr, "R": r, "FL": fl if fl is not None else fr, "Fs": fr,
        "C0": 3.2, "C1": 0.9, "L1": 1.1, "Q": 90000.0,
        "extr_1": extr_1, "extr_2": extr_2,
    }


_rows = [
    # МСК A: один замер
    _mkrow(101, "26-6537", "JN0001", "2025-01-10 10:00", 1000000.5, 12.3, 80.0, -40.0),
    _mkrow(101, "26-6537", "JN0002", "2025-01-10 10:00", 1000002.5, 12.4, 85.0, -38.0),
    _mkrow(101, "26-6537", "JN0003", "2025-01-10 10:00", 1000001.0, 12.5, 82.0, -39.0),
    # МСК B: два замера
    _mkrow(201, "26-6597", "JN0101", "2025-02-01 09:00", 2000000.0, 20.1, 70.0, -35.0),
    _mkrow(201, "26-6597", "JN0102", "2025-02-01 09:00", 2000001.0, 20.2, 72.0, -36.0),
    _mkrow(202, "26-6597", "JN0103", "2025-03-05 11:00", 2000010.0, 20.9, 95.0, -20.0),
    _mkrow(202, "26-6597", "JN0104", "2025-03-05 11:00", 2000012.0, 21.0, 98.0, -18.0),
    # МСК C: один замер, МСК записан с тире-вариантом «26.6601» (фолбэк)
    _mkrow(301, "26.6601", "JN0201", "2025-04-01 12:00", 3000000.0, 30.0, 75.0, -30.0),
    _mkrow(301, "26.6601", "JN0202", "2025-04-01 12:00", 3000005.0, 30.5, 77.0, -32.0),
]

_spec_rows = [{
    "Name": "РК450-10М-145-5", "Text": "РК450-10М-145-5 текст", "NameR": "РК450",
    "UseFr": 1, "MinFr": 999000, "MaxFr": 1001000,
    "UseR": 1, "MinR": 10, "MaxR": 25,
    "UseTmax": 1, "MinTmax": None, "MaxTmax": 100,
    "UseTmin": 1, "MinTmin": -55, "MaxTmin": None,
}]

_spc_map_rows = [
    {"ID": 1, "Parameter_Name": "Fr", "Use": "UseFr", "Min": "MinFr",
     "Max": "MaxFr", "Round": 2, "Order": 1, "Note": "Частота", "Note_mini": "Fr"},
    {"ID": 2, "Parameter_Name": "R", "Use": "UseR", "Min": "MinR",
     "Max": "MaxR", "Round": 2, "Order": 2, "Note": "Сопротивление", "Note_mini": "R"},
    {"ID": 3, "Parameter_Name": "Tmax", "Use": "UseTmax", "Min": "MinTmax",
     "Max": "MaxTmax", "Round": 1, "Order": 3, "Note": "Тмакс", "Note_mini": "Tmax"},
    {"ID": 4, "Parameter_Name": "Tmin", "Use": "UseTmin", "Min": "MinTmin",
     "Max": "MaxTmin", "Round": 1, "Order": 4, "Note": "Тмин", "Note_mini": "Tmin"},
]

_psidata_map_rows = [
    {"Parameter": "Fr", "Field": "Fr"},
    {"Parameter": "R", "Field": "R"},
    {"Parameter": "Tmax", "Field": "extr_1"},
    {"Parameter": "Tmin", "Field": "extr_2"},
    {"Parameter": "FL", "Field": "FL"},
]


def _mock_fetchall(sql, params=None):
    params = params or {}
    sql_l = sql.lower()
    if "from `psidata`" in sql_l and "distinct `msk`" in sql_l:
        pat = str(params.get("pat") or "%")
        found = []
        for r in _rows:
            m = str(r["MSK"])
            if pat.startswith("%") and pat.endswith("%"):
                needle = pat[1:-1].replace("_", " ").replace("%", " ")
                # упрощённый LIKE: %…% и _ как один символ
                import re as _re
                rx = _re.escape(needle).replace(r"\ ", "[^0-9A-Za-zА-Яа-яЁё]*")
                if _re.search(rx, m) and m not in found:
                    found.append(m)
        return [{"MSK": m} for m in found[: int(params.get("limit") or 20)]]
    if "from `psidata`" in sql_l:
        out = []
        for r in _rows:
            if _row_matches(r, sql_l, params):
                out.append(dict(r))
        limit = int(params.get("limit") or 2000)
        return out[:limit]
    if "from `specification`" in sql_l:
        if "namer" in sql_l:
            return [{"Name": s["Name"], "Text": s["Text"], "NameR": s["NameR"]}
                    for s in _spec_rows]
        return [dict(s) for s in _spec_rows]
    if "from `spc_map_table`" in sql_l:
        return [dict(r) for r in _spc_map_rows]
    if "from `psidata_map_table`" in sql_l:
        return [dict(r) for r in _psidata_map_rows]
    return []


def _row_matches(r, sql_l, params):
    """Условия WHERE (упрощённо): МСК / Measure_ID / Spc / N."""
    import re as _re
    if "`msk` = :msk" in sql_l and str(r["MSK"]) != str(params.get("msk")):
        return False
    if "(`msk` = :m0" in sql_l or "(`msk` = :m1" in sql_l:
        # OR-набор из нескольких МСК: (MSK = :m0 [AND Measure = :mid0]) OR ...
        hit = False
        for i in range(20):
            key = f"m{i}"
            if key in params and str(r["MSK"]) == str(params[key]):
                mid_key = f"mid{i}"
                if mid_key in params:
                    if int(r["Measure_ID"]) == int(params[mid_key]):
                        hit = True
                else:
                    hit = True
            if hit:
                break
        if not hit:
            return False
    if _re.search(r"coalesce\(`measure_id`, 0\) = :mid\b", sql_l) and \
            "mid" in params and int(r["Measure_ID"]) != int(params["mid"]):
        return False
    if "`spc` = :spc" in sql_l and str(r["Spc"]) not in (
            str(params.get("spc")), str(params.get("spc_text")),
            str(params.get("spc_raw"))):
        return False
    if "upper(trim(`n`)) in" in sql_l:
        wanted = {str(params[f"n{i}"]).upper()
                  for i in range(20) if f"n{i}" in params}
        if str(r["N"]).upper() not in wanted:
            return False
    return True


db_mod.fetchall = _mock_fetchall

# --- тесты ----------------------------------------------------------------
import chat_parser
import stats_service


def t01_parse_multi_msk():
    p = chat_parser.parse("статистика по мск 26-6537, 26-6597, 26-6601 по Tmin")
    assert p and p["intent"] == "stat", p
    pr = p["params"]
    assert pr["msks"] == ["26-6537", "26-6597", "26-6601"], pr
    assert pr["fields"] == ["Tmin"], pr
    assert pr["numbers"] is None, pr
    print("T01 ok: parse multi-MSK + Tmin")


def t02_parse_single_msk_compatibility():
    p = chat_parser.parse("статистика мск 456")
    assert p["params"]["msks"] == ["456"] and p["params"]["msk"] == "456"
    p2 = chat_parser.parse("статистика мск 26-6537 и 26-6597 по Tmin")
    assert p2["params"]["msks"] == ["26-6537", "26-6597"], p2["params"]
    print("T02 ok: single MSK + «и»")


def t03_stats_multi_msk_choice():
    """3 МСК, у 26-6597 два замера -> выбор для каждого МСК."""
    res = stats_service.compute_stats(msks=["26-6537", "26-6597", "26-6601"],
                                      fields=["Tmin"])
    assert "choose_measures_msk" in res, res
    by = res["choose_measures_msk"]
    # спрашиваем только про неоднозначные МСК (26-6597: 2 замера)
    assert "26-6597" in by and "26-6537" not in by and "26.6601" not in by, by
    # 26-6601 разрешён в «26.6601» через фолбэк
    assert res.get("msks_resolved") == {"26-6601": "26.6601"}, res.get("msks_resolved")
    print("T03 ok: choose per MSK (only ambiguous), fuzzy 26-6601 -> 26.6601")


def t04_stats_after_choice():
    """Выбрали замер 201 для 26-6597 — статистика по всем трём."""
    res = stats_service.compute_stats(
        msks=["26-6537", "26-6597", "26.6601"], fields=["Tmin"],
        measure_ids={"26-6597": 201})
    assert "error" not in res, res.get("error")
    assert len(res["sections"]) == 3, [s.get("msk") for s in res["sections"]]
    msks_in_secs = [s["msk"] for s in res["sections"]]
    assert msks_in_secs == ["26-6537", "26-6597", "26.6601"], msks_in_secs
    # у секции 26-6597 — замер 201 (2 записи), а не оба замера (4 записи)
    b = next(s for s in res["sections"] if s["msk"] == "26-6597")
    assert b["records"] == 2 and b["measure_id"] == 201, b
    # Tmin-значения по секциям
    a = next(s for s in res["sections"] if s["msk"] == "26-6537")
    assert a["stats"]["Tmin"]["n"] == 3, a["stats"]["Tmin"]
    c = next(s for s in res["sections"] if s["msk"] == "26.6601")
    assert c["stats"]["Tmin"]["min"] == -32.0, c["stats"]["Tmin"]
    msg = stats_service.format_stats_message(res)
    assert "26-6537" in msg and "26.6601" in msg and "Tmin" in msg
    print("T04 ok: stats over 3 MSK sections with chosen measure")


def t05_stats_single_msk_unchanged():
    res = stats_service.compute_stats(msk="26-6537", fields=["Tmin"])
    assert "error" not in res and len(res["sections"]) == 1, res
    assert res["sections"][0].get("msk") in (None, "", "26-6537")
    print("T05 ok: single MSK still works")


def t06_stats_default_fields_multi():
    res = stats_service.compute_stats(
        msks=["26-6537", "26-6597"], measure_ids={"26-6597": 202})
    assert "error" not in res, res.get("error")
    sec = res["sections"][0]
    assert "Fr" in sec["stats"] and "R" in sec["stats"], sec["order"]
    print("T06 ok: default F/R fields over multi-MSK")


def t07_missing_msk_error():
    res = stats_service.compute_stats(msks=["26-6537", "99-9999"])
    assert "error" in res and "99-9999" in res["error"], res
    print("T07 ok: missing MSK reported:", res["error"])


def t08_handlers_flow_and_metrics():
    """Полный флоу handlers: вопрос -> выбор -> ответ; метрики пишутся."""
    import handlers
    import error_log_service

    sent: list[tuple[str, str]] = []

    class FakeClient:
        def send_message(self, room_id, text):
            sent.append((room_id, text))
        def send_long(self, room_id, text):
            sent.append((room_id, text))
        def upload_file(self, *a, **k):
            pass

    # телеметрия — во временную SQLite
    import tempfile, os
    tmp = tempfile.mkdtemp(prefix="rb_telemetry_")
    os.environ["TELEMETRY_DB_PATH"] = os.path.join(tmp, "t.db")
    import importlib
    import config
    importlib.reload(config)
    importlib.reload(error_log_service)
    importlib.reload(stats_service)
    importlib.reload(handlers)

    h = handlers.CommandHandler(FakeClient())

    def inc(text, i=[0]):
        i[0] += 1
        from rc_client import Incoming
        return Incoming(room_id="R1", room_type="dm", room_name="",
                        user_id="u1", username="tester", text=text,
                        ts="2025-05-01T10:00:00Z", mentioned_bot=True,
                        msg_id=f"m{i[0]}")

    # 1) запрос по 3 МСК с двумя замерами у 26-6597 -> вопрос про замер
    h.handle(inc("статистика по мск 26-6537, 26-6597, 26-6601 по Tmin"))
    question = sent[-1][1]
    assert "26-6597" in question and "Укажите номер замера" in question, question
    # 2) пользователь выбирает «2» (замер 202: запись про 95.0/-20.0 и 98/-18)
    h.handle(inc("2"))
    answer = None
    for room, text in reversed(sent):
        if "Статистика" in text:
            answer = text
            break
    assert answer is not None, [t for _, t in sent]
    assert "26-6537" in answer and "26.6601" in answer, answer[:400]
    # в ответе секция 26-6597 с замером 202
    assert "замер `202`" in answer, answer[:800]

    # 3) метрики записаны
    m = error_log_service.get_engagement_metrics()
    assert m["totalRequests"] >= 2, m
    assert any(u["username"] == "tester" for u in m["topUsers"]), m
    assert m["intentBreakdown"], m["intentBreakdown"]
    print("T08 ok: handlers flow + engagement metrics:")
    print("     totalRequests =", m["totalRequests"],
          "| users =", [u["username"] for u in m["topUsers"]])
    print("     intents =", [(i["intent"], i["count"]) for i in m["intentBreakdown"]])


def t09_pdf_multi_msk():
    """pdf_render.stats_pdf по нескольким МСК (без падения)."""
    res = stats_service.compute_stats(
        msks=["26-6537", "26-6597"], measure_ids={"26-6597": 201},
        fields=["Tmin"])
    import pdf_render
    import tempfile
    out = str(BASE / "_test_stats.pdf")
    try:
        pdf_render.stats_pdf(res, out)
        assert Path(out).stat().st_size > 1000
        print("T09 ok: stats PDF for multi-MSK,", Path(out).stat().st_size, "bytes")
    finally:
        Path(out).unlink(missing_ok=True)


if __name__ == "__main__":
    for fn in (t01_parse_multi_msk, t02_parse_single_msk_compatibility,
               t03_stats_multi_msk_choice, t04_stats_after_choice,
               t05_stats_single_msk_unchanged, t06_stats_default_fields_multi,
               t07_missing_msk_error, t08_handlers_flow_and_metrics,
               t09_pdf_multi_msk):
        fn()
    print("\nALL TESTS PASSED")
