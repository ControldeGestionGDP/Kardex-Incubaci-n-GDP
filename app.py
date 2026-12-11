"""IncubaTrack Smart Pro | Don Pollo

Streamlit + un Google Sheets para Tarapoto, Pucacaca y Loreto.
No utiliza SQL. No sobrescribe hojas antiguas: crea cuatro hojas IT5_*.

Integridad: movimientos inmutables, saldo derivado del kardex, escritura multihoja
mediante Google Sheets spreadsheets.batchUpdate (appendCells), IDs idempotentes.
Rev. 38 Excellence | Anulación integral del ciclo con trazabilidad y validación atómica.
Barrera QA y diario IT5_Registro conservados; aceptación real pendiente.
No equivale a una BD transaccional: requiere que todos los escritores usen esta revisión.
La concurrencia de la API y la recuperación deben probarse en una copia de producción.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo
import hashlib
import html
import io
import inspect
import json
import logging
import threading
import time
import hmac
import math
import os
from pathlib import Path
import unicodedata
import re
import uuid
import zipfile
import posixpath
import xml.etree.ElementTree as ET

import pandas as pd
import streamlit as st
import gspread
from google.oauth2.service_account import Credentials

TZ = ZoneInfo("America/Lima")
SHEET_ID_DEFAULT = "13nw5vYfEFnP3RjHXK7CC7124-MDKCe-iAwfycvTUeS0"
PLANTAS = {"TAR": "Tarapoto", "PUC": "Pucacaca", "LOR": "Loreto"}
TIPOS_HI = ("OK", "R", "RR")
HI_CAJA = 360
PUC_CAPACITY = 84480
PUC_MAX_INCUBATION = timedelta(hours=444)  # 18 días y 12 horas; solo Pucacaca
MACHINE_CAPACITY = "CAPACIDAD_INCUBADORA_V1"
NS = uuid.UUID("e812b4ba-3c87-4ca5-a687-507555714918")

TABLAS = {
    "plantas": ("IT4_Plantas", ["id_planta", "nombre", "activo"]),
    "almacenes": ("IT4_Almacenes", ["id_almacen", "id_planta", "nombre", "activo", "creado_en"]),
    "maquinas": ("IT4_Maquinas", ["id_maquina", "id_planta", "nombre", "activo", "creado_en"]),
    "partidas": ("IT4_Partidas", ["id_partida", "planta", "almacen", "ubicacion", "lote", "granja", "procedencia",
        "tipo_hi", "fecha_postura", "edad_repro", "fecha_ingreso", "cantidad_inicial", "documento", "responsable",
        "observacion", "origen", "id_partida_padre", "id_transferencia", "id_linea_transferencia",
        "codigo_excel", "fila_excel", "importacion_id", "creado_en", "lote_pr", "fecha_llegada_original"]),
    "movimientos": ("IT4_Movimientos", ["id_movimiento", "id_operacion", "fecha_movimiento", "planta", "almacen",
        "id_partida", "tipo", "cantidad", "variacion", "id_maquina", "id_transferencia", "documento", "responsable",
        "causa", "observacion", "importacion_id", "creado_en", "id_plan"]),
    "transferencias": ("IT4_Transferencias", ["id_transferencia", "fecha_despacho", "planta_origen", "almacen_origen",
        "planta_destino", "almacen_destino", "documento", "responsable", "transportista", "placa", "logtag", "observacion", "creado_en"]),
    "lineas": ("IT4_Transfer_Detalle", ["id_linea", "id_transferencia", "id_partida_origen", "cantidad_enviada", "creado_en"]),
    "confirmaciones": ("IT4_Transfer_Recepciones", ["id_confirmacion", "id_transferencia", "id_linea", "fecha_recepcion",
        "cantidad_conforme", "cantidad_rechazada", "cantidad_faltante", "id_partida_destino", "documento", "responsable",
        "observacion", "creado_en"]),
    "conteos": ("IT4_Conteos", ["id_conteo", "fecha_conteo", "id_partida", "saldo_sistema", "conteo_fisico",
        "diferencia", "documento", "responsable", "observacion", "creado_en"]),
    "parametros": ("IT4_Parametros", ["id_parametro", "planta", "clave", "valor", "responsable", "creado_en"]),
}


TABLAS["planes"] = ("IT5_Programacion", ["id_plan", "version", "planta", "fecha_carga", "lote", "lote_pr", "granja", "fecha_postura", "edad_repro", "cantidad", "incubadora", "fila_excel", "archivo", "responsable", "creado_en"])
LEGACY = {k: (name, [c for c in cols if c not in ("lote_pr", "fecha_llegada_original", "id_plan")]) for k, (name, cols) in TABLAS.items() if k != "planes"}
PHYSICAL = {"IT5_Partidas": TABLAS["partidas"][1], "IT5_Movimientos": TABLAS["movimientos"][1],
            "IT5_Programacion": TABLAS["planes"][1], "IT5_Registro": ["tipo_registro", "id", "planta", "datos_json"]}
DIRECT = {"partidas": "IT5_Partidas", "movimientos": "IT5_Movimientos", "planes": "IT5_Programacion"}
QUALITY_DIR = Path(r"C:\Users\humbertoatoche\OneDrive - Don Pollo La Libertad S.A.C(1)\Control de Gestión - Documentos\02_Bases de Datos\01_Producción\02_Reproductoras\2025")


def now():
    return datetime.now(TZ)


def stamp():
    return now().isoformat(timespec="seconds")


def uid(prefix):
    return f"{prefix}-{now():%y%m%d}-{uuid.uuid4().hex[:12].upper()}"


def txt(value):
    return str(value if value is not None else "").strip()


def number(value, default=0):
    """Lee conteos enteros aun si Sheets usa separadores regionales de miles."""
    try:
        s = txt(value).replace("\u00a0", "").replace(" ", "")
        if not s:
            return default
        if re.fullmatch(r"[+-]?\d{1,3}(?:[.,]\d{3})+", s):
            s = s.replace(".", "").replace(",", "")
        elif re.fullmatch(r"[+-]?\d+[.,]0+", s):
            s = re.split(r"[.,]", s)[0]
        v = float(s)
        return int(v) if v.is_integer() else default
    except (ValueError, TypeError, OverflowError):
        return default


def fmt(n):
    return f"{int(n):,}"


def parse_date(v):
    try:
        return date.fromisoformat(txt(v)[:10])
    except (ValueError, TypeError):
        return None


def parse_dt(v):
    try:
        return datetime.fromisoformat(txt(v)).replace(tzinfo=None)
    except ValueError:
        d = parse_date(v)
        return datetime.combine(d, dt_time()) if d else None


def source_id(v):
    s = txt(v).upper()
    return str(int(float(s))) if re.fullmatch(r"\d+(?:\.0+)?", s) else s


def epoch_excel(v, preserve_time=False):
    if isinstance(v, (int, float)):
        d = datetime(1899, 12, 30) + timedelta(days=float(v))
        return d.isoformat(timespec="seconds") if preserve_time and d.time() != dt_time() else d.date().isoformat()
    if isinstance(v, str):
        d = parse_dt(v)
        if d:
            return d.isoformat(timespec="seconds") if preserve_time and d.time() != dt_time() else d.date().isoformat()
        for form in ("%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(v.strip(), form).date().isoformat()
            except ValueError:
                pass
    return ""


def label_partida(r):
    return f"{r['lote']} · {r['tipo_hi']} · {r['fecha_postura'][:16]} · {fmt(r['saldo'])} HI · {r['id_partida'][-8:]}"


def fields(kind, values):
    cols = TABLAS[kind][1]
    return {c: values.get(c, "") for c in cols}


def blank():
    return {k: [] for k in TABLAS}


def excel_xlsx_rows(content, sheet_name):
    """Lee valores cacheados del Excel histórico sin macros/ejecución de fórmulas."""
    xmlns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        root = ET.fromstring(z.read("xl/workbook.xml"))
        relroot = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        targets = {x.attrib["Id"]: x.attrib["Target"] for x in relroot}
        sheet = next((x for x in root.iter(f"{{{xmlns}}}sheet") if x.get("name") == sheet_name), None)
        if sheet is None:
            raise ValueError(f"El Excel no contiene la hoja '{sheet_name}'.")
        target = targets[sheet.attrib[f"{{{relns}}}id"]]
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        if ".." in path.split("/") or path not in z.namelist():
            raise ValueError("Ruta XLSX no válida.")
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            sr = ET.fromstring(z.read("xl/sharedStrings.xml"))
            strings = ["".join(t.text or "" for t in el.iter(f"{{{xmlns}}}t")) for el in sr.findall(f"{{{xmlns}}}si")]
        out = []
        for row in ET.fromstring(z.read(path)).findall(f".//{{{xmlns}}}sheetData/{{{xmlns}}}row"):
            d = {"_fila": int(row.get("r", 0))}
            for c in row.findall(f"{{{xmlns}}}c"):
                m = re.match(r"[A-Z]+", c.get("r", ""))
                if not m:
                    continue
                v = c.find(f"{{{xmlns}}}v")
                raw = v.text if v is not None else None
                if c.get("t") == "s" and raw is not None:
                    raw = strings[int(raw)]
                elif c.get("t") == "inlineStr":
                    raw = "".join(t.text or "" for t in c.iter(f"{{{xmlns}}}t"))
                elif raw is not None and c.get("t") not in ("str", "e", "b"):
                    try:
                        raw = float(raw)
                    except ValueError:
                        pass
                d[m.group()] = raw
            out.append(d)
        return out


def import_excel_plan(blob):
    """Importa SOLO el diseño de Excel validado de Pucacaca."""
    digest = hashlib.sha256(blob).hexdigest()
    batch = "XLSX-" + digest[:18].upper()
    rr, mm = excel_xlsx_rows(blob, "Existencias"), excel_xlsx_rows(blob, "Movimientos")
    parts, moves, issues = [], [], []
    code_map = defaultdict(list)
    for r in rr:
        if not 10 <= r["_fila"] <= 439 or not source_id(r.get("B")):
            continue
        qty, kind = number(r.get("G")), txt(r.get("E")).upper()
        date_in, posture = epoch_excel(r.get("F")), epoch_excel(r.get("C"), True)
        if qty <= 0 or kind not in TIPOS_HI or not parse_date(date_in) or not parse_dt(posture):
            issues.append(f"Existencias, fila {r['_fila']}: datos mínimos no válidos")
            continue
        pid = "PART-" + uuid.uuid5(NS, digest + ":P:" + str(r["_fila"])).hex[:20].upper()
        doc = txt(r.get("I"))
        part = fields("partidas", {
            "id_partida": pid, "planta": "PUC", "almacen": "ALM-PUC", "ubicacion": txt(r.get("H")),
            "lote": source_id(r.get("B")), "granja": "", "procedencia": txt(r.get("J")),
            "tipo_hi": kind, "fecha_postura": posture, "edad_repro": number(r.get("D")),
            "fecha_ingreso": date_in, "cantidad_inicial": qty, "documento": doc,
            "responsable": txt(r.get("K")), "observacion": txt(r.get("L")), "origen": "EXCEL HISTÓRICO",
            "codigo_excel": txt(r.get("A")), "fila_excel": r["_fila"], "importacion_id": batch,
            "creado_en": stamp(),
        })
        parts.append(part)
        code_map[txt(r.get("A"))].append(pid)
        moves.append(fields("movimientos", {
            "id_movimiento": "MOV-" + uuid.uuid5(NS, digest + ":I:" + str(r["_fila"])).hex[:20].upper(),
            "id_operacion": "LEG-" + digest[:8].upper() + "-R" + str(r["_fila"]),
            "fecha_movimiento": date_in, "planta": "PUC", "almacen": "ALM-PUC", "id_partida": pid,
            "tipo": "INGRESO", "cantidad": qty, "variacion": qty, "documento": doc,
            "responsable": txt(r.get("K")), "importacion_id": batch, "creado_en": stamp(),
        }))
    type_map = {"carga": "CARGA", "transferencia": "TRANSFERENCIA_HISTORICA", "baja": "BAJA",
                "ajuste +": "AJUSTE +", "ajuste -": "AJUSTE -"}
    for m in mm:
        if not 10 <= m["_fila"] <= 1009 or not txt(m.get("B")):
            continue
        ids = code_map.get(txt(m.get("B")), [])
        kind = type_map.get(txt(m.get("C")).casefold())
        qty, moved = number(m.get("D")), epoch_excel(m.get("A"))
        if len(ids) != 1 or not kind or qty <= 0 or not parse_date(moved):
            issues.append(f"Movimientos, fila {m['_fila']}: referencia ambigua o datos no válidos")
            continue
        moves.append(fields("movimientos", {
            "id_movimiento": "MOV-" + uuid.uuid5(NS, digest + ":M:" + str(m["_fila"])).hex[:20].upper(),
            "id_operacion": "LEG-" + digest[:8].upper() + "-M" + str(m["_fila"]),
            "fecha_movimiento": moved, "planta": "PUC", "almacen": "ALM-PUC", "id_partida": ids[0],
            "tipo": kind, "cantidad": qty, "variacion": qty if kind == "AJUSTE +" else -qty,
            "id_maquina": "", "documento": txt(m.get("L")), "responsable": txt(m.get("M")),
            "causa": txt(m.get("R")), "observacion": txt(m.get("N")),
            "importacion_id": batch, "creado_en": stamp(),
        }))
    duplicates = {c: n for c, n in Counter(p["codigo_excel"] for p in parts).items() if c and n > 1}
    return {"partidas": parts, "movimientos": moves, "issues": issues, "duplicates": duplicates,
            "batch": batch, "incoming": sum(number(p["cantidad_inicial"]) for p in parts),
            "outgoing": sum(number(m["cantidad"]) for m in moves if m["tipo"] == "CARGA"),
            "balance": sum(number(m["variacion"]) for m in moves)}

def legacy_v31_plan(old_receipts, old_moves):
    """Convierte hojas HI_PUC_* a IT4_* sin crear stock nuevo en destino por traslados antiguos."""
    digest = hashlib.sha256(("|".join(x.get("id_recepcion", "") for x in old_receipts)
                             + "|".join(x.get("id_movimiento", "") for x in old_moves)).encode()).hexdigest()
    import_id = "V31-" + digest[:18].upper()
    entries, movements, issues, old_ids = [], [], [], {}
    for old in old_receipts:
        key = txt(old.get("id_recepcion"))
        qty = number(old.get("cantidad_hi"))
        f = txt(old.get("fecha_ingreso"))
        posture = txt(old.get("fecha_postura"))
        if not key or key in old_ids or qty <= 0 or not parse_date(f) or not parse_dt(posture):
            issues.append(f"Recepción {key or '(vacía)'}: ID duplicado o datos inválidos")
            continue
        if txt(old.get("tipo_hi")).upper() not in TIPOS_HI:
            issues.append(f"Recepción {key}: tipo HI no reconocido")
            continue
        pid = "PART-" + uuid.uuid5(NS, "V31:" + key).hex[:20].upper()
        old_ids[key] = pid
        part = fields("partidas", {"id_partida": pid, "planta": "PUC", "almacen": "ALM-PUC",
            "ubicacion": old.get("ubicacion", ""), "lote": source_id(old.get("lote")),
            "granja": "", "procedencia": old.get("origen", ""),
            "tipo_hi": txt(old.get("tipo_hi")).upper(), "fecha_postura": posture,
            "edad_repro": number(old.get("edad_repro")), "fecha_ingreso": f,
            "cantidad_inicial": qty, "documento": old.get("guia_recepcion", ""),
            "responsable": old.get("responsable", ""), "observacion": old.get("observacion", ""),
            "origen": "MIGRACIÓN V3.1", "codigo_excel": old.get("codigo_excel", ""),
            "fila_excel": old.get("fila_excel", ""), "importacion_id": import_id,
            "creado_en": old.get("creado_en") or stamp()})
        entries.append(part)
        movements.append(fields("movimientos", {
            "id_movimiento": "MOV-" + uuid.uuid5(NS, "V31:ING:" + key).hex[:20].upper(),
            "id_operacion": "MIG-" + key, "fecha_movimiento": f,
            "planta": "PUC", "almacen": "ALM-PUC", "id_partida": pid,
            "tipo": "INGRESO", "cantidad": qty, "variacion": qty,
            "documento": part["documento"], "responsable": part["responsable"],
            "importacion_id": import_id, "creado_en": stamp(),
        }))
    for old in old_moves:
        key = txt(old.get("id_recepcion"))
        pid = old_ids.get(key)
        kind = txt(old.get("tipo")).upper()
        if kind == "TRANSFERENCIA":
            kind = "TRANSFERENCIA_HISTORICA"
        qty, dt = number(old.get("cantidad_hi")), txt(old.get("fecha_movimiento"))
        if not pid or kind not in ("CARGA", "TRANSFERENCIA_HISTORICA", "BAJA", "AJUSTE +", "AJUSTE -") or qty <= 0 or not parse_date(dt):
            issues.append(f"Movimiento {old.get('id_movimiento', '')}: partida o campos inválidos")
            continue
        oid = txt(old.get("id_movimiento"))
        if not oid:
            issues.append("Movimiento sin ID original; no se importará automáticamente")
            continue
        movements.append(fields("movimientos", {
            "id_movimiento": "MOV-" + uuid.uuid5(NS, "V31:EV:" + oid).hex[:20].upper(),
            "id_operacion": "MIG-" + (txt(old.get("id_operacion")) or oid),
            "fecha_movimiento": dt[:10], "planta": "PUC", "almacen": "ALM-PUC",
            "id_partida": pid, "tipo": kind, "cantidad": qty,
            "variacion": qty if kind == "AJUSTE +" else -qty,
            "id_maquina": old.get("incubadora", ""), "documento": old.get("documento", ""),
            "responsable": old.get("responsable", ""), "causa": old.get("causa", ""),
            "observacion": old.get("observacion", ""),
            "importacion_id": import_id, "creado_en": old.get("creado_en") or stamp(),
        }))
    test_data = blank()
    test_data["partidas"], test_data["movimientos"] = entries, movements
    if any(x["saldo"] < 0 for x in inventory(test_data, now().date())):
        issues.append("Saldos negativos encontrados al conciliar versión 3.1")
    return {"partidas": entries, "movimientos": movements, "issues": issues,
            "incoming": sum(number(x["cantidad_inicial"]) for x in entries),
            "balance": sum(number(x["variacion"]) for x in movements),
            "importacion_id": import_id}


def read_legacy_v31():
    """Lee las dos hojas antiguas en una única solicitud de lectura."""
    book = workbook()
    existing = {s.title for s in book.worksheets()}
    names = ("HI_PUC_Recepciones", "HI_PUC_Movimientos")
    if not all(n in existing for n in names):
        return None
    result = []
    for values in batch_values(names, book=book):
        if not values:
            result.append([])
            continue
        heads = values[0]
        result.append([dict(zip(heads,row + [""]*(len(heads)-len(row)))) for row in values[1:]
                       if any(txt(v) for v in row)])
    return legacy_v31_plan(*result)


# --------- Google Sheets: cuatro hojas IT5_ separadas de datos anteriores ---------
@st.cache_resource(show_spinner=False)
def workbook():
    try:
        cfg = dict(st.secrets["gcp_service_account"])
        book_id = txt(st.secrets.get("SPREADSHEET_ID") or SHEET_ID_DEFAULT)
        cred = Credentials.from_service_account_info(cfg, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        return gspread.authorize(cred).open_by_key(book_id)
    except KeyError as exc:
        raise RuntimeError("Falta [gcp_service_account] en Secrets de Streamlit.") from exc
    except Exception as exc:
        raise RuntimeError(f"No se pudo abrir Google Sheets: {exc}") from exc


def batch_values(names, *, book=None, first_two=False):
    """Consulta muchas pestañas en UNA lectura (Sheets values.batchGet).

    El orden de valueRanges coincide con el de ranges, incluso si una hoja está vacía.
    """
    book = book if book is not None else workbook()
    ranges = [f"'{name}'!A1:Z2" if first_two else f"'{name}'" for name in names]
    response = book.values_batch_get(ranges, params={"valueRenderOption": "FORMATTED_VALUE"})
    value_ranges = response.get("valueRanges", [])
    if len(value_ranges) != len(names):
        raise RuntimeError("Google Sheets devolvió una respuesta incompleta. No se usarán datos parciales.")
    return [entry.get("values", []) for entry in value_ranges]


def puc_inc_number(value):
    """Identifica la numeración operativa de Pucacaca (1 a 24)."""
    match = re.fullmatch(r"(?:(?:PUC(?:ACACA)?[\s_-]*)?(?:INC(?:UBADORA)?[\s_-]*)?)?(\d{1,2})", norm(source_id(value)))
    n = int(match.group(1)) if match else 0
    return n if 1 <= n <= 24 else None


def puc_machine_number(machine):
    if machine.get("id_planta") != "PUC":
        return None
    numbers = {n for n in (puc_inc_number(machine.get("id_maquina")),
                           puc_inc_number(machine.get("nombre"))) if n is not None}
    return next(iter(numbers)) if len(numbers) == 1 else None


def puc_catalog_seed(machines):
    """Alta única de máquinas faltantes, sin renombrar ni reactivar registros existentes."""
    local = [m for m in machines if m.get("id_planta") == "PUC"]
    mapped = [puc_machine_number(m) for m in local]
    ids = {norm(m.get("id_maquina")) for m in machines}
    missing = [n for n in range(1, 25) if n not in mapped]
    # Si hay códigos locales ambiguos o colisiones entre plantas, no asumir identidad física.
    if missing and (None in mapped or len(set(mapped)) != len(mapped) or
                    any(f"PUC-INC-{n:02d}" in ids for n in missing)):
        return [], True
    rows = [fields("maquinas", {"id_maquina": f"PUC-INC-{n:02d}", "id_planta": "PUC",
                                "nombre": f"INC-{n:02d}", "activo": "SI", "creado_en": stamp()})
            for n in missing]
    return rows, False


def machine_matches(value, machine):
    if norm(value) in (norm(machine.get("nombre")), norm(machine.get("id_maquina"))):
        return True
    n = puc_inc_number(value)
    return n is not None and n == puc_machine_number(machine)


@st.cache_resource(show_spinner=False)
def setup():
    book = workbook()
    sheets = {w.title:w for w in book.worksheets()}
    for name, headers in PHYSICAL.items():
        if name not in sheets:
            w = book.add_worksheet(title=name, rows=300, cols=len(headers))
            w.append_row(headers, value_input_option="RAW")
            sheets[name] = w
    names = list(PHYSICAL)
    for name, values in zip(names, batch_values(names, book=book, first_two=True)):
        if not values or values[0] != PHYSICAL[name]:
            raise RuntimeError(f"Encabezados incompatibles: {name}. No se modificaron datos.")
    # La creación inicial de hojas es administrativa. La semilla se calcula de nuevo
    # después de adquirir la barrera, también si dos procesos arrancan a la vez.
    data=read_sheets_raw(book)
    if catalog_seed_rows(data) and not qa_pending(data):
        with smart_write_lock():
            try: qa_guarded_write({},book,sheets,builder=catalog_seed_rows)
            except BusyWrite: pass  # Otro proceso está inicializando el catálogo.
    return sheets


def catalog_seed_rows(data):
    seed={}
    if not data['plantas']:
        seed['plantas']=[fields('plantas',dict(id_planta=p,nombre=n,activo='SI')) for p,n in PLANTAS.items()]
    if not data['almacenes']:
        seed['almacenes']=[fields('almacenes',dict(id_almacen=f'ALM-{p}',id_planta=p,nombre='Almacén principal',activo='SI',creado_en=stamp())) for p in PLANTAS]
    new_machines,_=puc_catalog_seed(data['maquinas'])
    if new_machines: seed['maquinas']=new_machines
    return seed


def cell_value(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"numberValue": v}
    if isinstance(v, float):
        return {"numberValue": v}
    # stringValue: evita que IDs/documentos que comienzan con '=' se ejecuten como fórmulas
    return {"stringValue": txt(v)}


@st.cache_resource(show_spinner=False)
def smart_write_lock():
    return threading.RLock()


REVERSAL_KIND = 'REVERSIÓN CARGA'
REVERSAL_PREFIX = 'REVERSA:'


def effective_loads(data, cutoff=None):
    """Cargas vigentes; las reversas conservan la fecha efectiva original."""
    moves = [m for m in data['movimientos'] if cutoff is None or
             (parse_date(m.get('fecha_movimiento')) is not None and parse_date(m['fecha_movimiento']) <= cutoff)]
    reversed_ids = {txt(m.get('causa'))[len(REVERSAL_PREFIX):] for m in moves
                    if m['tipo'] == REVERSAL_KIND and txt(m.get('causa')).startswith(REVERSAL_PREFIX)}
    return [m for m in moves if m['tipo'] == 'CARGA' and m['id_movimiento'] not in reversed_ids]


MACHINE_EVENT = 'CICLO_INCUBADORA_V1'
CYCLE_CANCEL = 'ANULACION_CARGA'


PUC_FORECAST = 'PUC_PREVISION_CICLO_V1'
PUC_SANITARY = 'SANITARIO'
PUC_EXISTING = 'OCUPACION_EXISTENTE'


def puc_forecast(data, mid, state):
    """Última previsión explícita del ciclo actual; nunca modifica disponibilidad."""
    if state.get('status')!='Ocupada' or state.get('legacy_sanitary'): return {}
    target=state.get('origin_cycle',state.get('cycle'))
    result={}
    for r in data.get('parametros',[]):
        if r.get('clave')!=PUC_FORECAST or r.get('planta')!='PUC': continue
        e=json.loads(r['valor'])
        if e.get('machine')==mid and e.get('cycle')==target:
            result={**e,'id':r['id_parametro']}
    return result


def puc_clock(value):
    value=txt(value)
    if not value: return None
    try:
        if not re.fullmatch(r'\d{2}:\d{2}',value): return None
        return dt_time.fromisoformat(value)
    except ValueError: return None


def puc_cycle_limit(state, forecast=None):
    """Fecha/hora límite exacta si se conoce el inicio; si no, rango de referencia."""
    forecast=forecast or {}; day=state.get('day') or parse_date(forecast.get('start_date'))
    if not day or state.get('legacy_sanitary'): return None
    start_time=puc_clock(forecast.get('start_time'))
    start=datetime.combine(day,start_time or dt_time.min)
    low=start+PUC_MAX_INCUBATION
    high=low if start_time is not None else datetime.combine(day,dt_time.max)+PUC_MAX_INCUBATION
    return low,high


def puc_forecast_warning(state, forecast):
    limit=puc_cycle_limit(state,forecast)
    finish=parse_date(forecast.get('finish')); hour=puc_clock(forecast.get('finish_time'))
    if not limit or not finish: return ''
    low,high=limit
    planned=datetime.combine(finish,hour or dt_time.min)
    if planned>high: return 'Previsión supera los 18 días y 12 horas. Coordina con Nacedoras.'
    if hour is None and finish>=low.date() or planned>low: return 'Verifica la hora de transferencia respecto al límite de 18,5 días.'
    return ''


def puc_ready_estimate(data, mid, state):
    if state['status']=='Disponible': return now().date()
    if state.get('legacy_sanitary'): return None
    # Solo previsión explícita: el límite biológico no acredita disponibilidad de nacedoras.
    return parse_date(puc_forecast(data,mid,state).get('finish'))


def puc_forecast_row(mid,state,finish,operator,previous='',start_time='',finish_time='',start_date=None):
    return fields('parametros',dict(id_parametro=uid('PREV'),planta='PUC',clave=PUC_FORECAST,
        valor=json.dumps(dict(machine=mid,cycle=state['cycle'],finish=finish.isoformat() if finish else '',start_date=start_date.isoformat() if start_date else '',start_time=txt(start_time),finish_time=txt(finish_time),previous=previous)),responsable=operator,creado_en=stamp()))


def puc_validate_forecasts(data, groups):
    rows=[r for r in groups.get('parametros',[]) if r.get('clave')==PUC_FORECAST]
    if not rows: return
    states=machine_states(data); seen=set()
    for r in rows:
        e=json.loads(r['valor']); mid=e.get('machine'); state=states.get(mid,{})
        if r.get('planta')!='PUC' or mid in seen or not txt(r.get('responsable')) or not any(m['id_maquina']==mid for m in active_machines(data,'PUC')) or state.get('status')!='Ocupada' or state.get('legacy_sanitary') or e.get('cycle')!=state.get('cycle'):
            raise ValueError('La previsión solo aplica a un ciclo ocupado vigente de Pucacaca.')
        if e.get('previous','')!=puc_forecast(data,mid,state).get('id',''): raise ValueError('La previsión cambió. Actualiza antes de guardar.')
        finish=parse_date(e.get('finish')); entered=parse_date(e.get('start_date')); start=state.get('day') or entered; sh=puc_clock(e.get('start_time')); fh=puc_clock(e.get('finish_time'))
        if e.get('start_date') and (not entered or entered>now().date() or (state.get('day') and entered!=state['day'])): raise ValueError('Fecha de inicio inválida o distinta del registro original.')
        if (e.get('finish') and (not finish or (start and finish<start))) or (e.get('start_time') and (sh is None or not start)) or (e.get('finish_time') and (fh is None or not finish)):
            raise ValueError('Fecha u hora inválida. Usa HH:MM (24 horas); la hora es opcional.')
        if start and sh is not None and datetime.combine(start,sh)>now().replace(tzinfo=None): raise ValueError('El inicio no puede ser futuro.')
        if start and finish and sh is not None and fh is not None and datetime.combine(finish,fh)<datetime.combine(start,sh): raise ValueError('La transferencia prevista no puede preceder al inicio.')
        seen.add(mid)


def puc_existing_event(mid,day,operator,reason,expected=''):
    # Sin fecha conocida, bloquear físicamente sin inventar inicio ni movimientos.
    r=machine_event_row('PUC',mid,PUC_EXISTING,day or now().date(),operator,doc=reason,expected=expected)
    if day is None:
        e=json.loads(r['valor']); e['day']=''; r['valor']=json.dumps(e)
    return r


# PUC_SANITARY se conserva únicamente para interpretar eventos históricos de Rev.31.
# No se permite crear nuevos eventos de ese tipo.


def machine_states(data):
    """Estado actual por código real. Eventos explícitos prevalecen sobre el historial legado."""
    states = {m['id_maquina']: dict(status='Disponible', day=None, cycle='', doc='', operator='')
              for m in data['maquinas']}
    # Antes de incorporar el control de ciclos no había registros de liberación.
    # Por seguridad la última carga registrada deja la máquina ocupada hasta confirmación física.
    legacy = sorted((m for m in data['movimientos'] if m['tipo']=='CARGA' and norm(m.get('causa'))!='CORRECCION DE CARGA'), key=lambda m: (txt(m.get('fecha_movimiento')), txt(m.get('creado_en'))))
    for m in legacy:
        mid = m.get('id_maquina')
        if mid in states:
            states[mid] = dict(status='Ocupada', day=parse_date(m.get('fecha_movimiento')), cycle=m['id_movimiento'],
                               doc=txt(m.get('documento')), operator=txt(m.get('responsable')))
    for row in data.get('parametros', []):
        if row.get('clave') != MACHINE_EVENT: continue
        event = json.loads(row['valor'])
        mid = event['machine']
        if mid not in states: continue
        action=event['action']
        previous=states[mid]
        status='Ocupada' if action in ('CARGA',PUC_EXISTING,PUC_SANITARY) else 'Disponible'
        states[mid] = dict(status=status, day=parse_date(event['day']), cycle=row['id_parametro'],
                            doc=event.get('doc',''), operator=row.get('responsable',''))
        if action==PUC_SANITARY:
            states[mid].update(legacy_sanitary=True)  # No habilitar sin confirmación física.
    return states


def available_machines(data, plant):
    states = machine_states(data)
    return [m for m in active_machines(data, plant) if states[m['id_maquina']]['status']=='Disponible']


def machine_event_row(plant, mid, action, day, operator, doc='', expected='', operations=()):
    return fields('parametros', dict(id_parametro=uid('INC'), planta=plant, clave=MACHINE_EVENT,
        valor=json.dumps(dict(machine=mid, action=action, day=day.isoformat(), doc=doc, expected=expected, operations=list(operations)),ensure_ascii=False),
        responsable=operator, creado_en=stamp()))


def machine_new_loads(moves):
    # Una corrección contable no equivale a un nuevo ciclo físico.
    reversed_ops = {m['id_operacion'] for m in moves if m['tipo']==REVERSAL_KIND}
    return [m for m in moves if m['tipo']=='CARGA' and m['id_operacion'] not in reversed_ops]


def validate_machine_lifecycle(data, groups):
    states=machine_states(data)
    incoming=defaultdict(list)
    for m in machine_new_loads(groups.get('movimientos',[])):
        incoming[m['id_maquina']].append(m)
    for mid, rows in incoming.items():
        state=states.get(mid)
        if not state or state['status']!='Disponible':
            raise ValueError(f'Incubadora {mid} ocupada o no disponible. Libérala únicamente después de finalizar físicamente el ciclo.')
        context={(r['planta'],txt(r['fecha_movimiento'])[:10],norm(r['documento'])) for r in rows}
        if len(context)!=1: raise ValueError('Una incubadora solo admite una carga por operación, fecha y documento.')
        day=parse_date(rows[0]['fecha_movimiento'])
        if not day or day>now().date() or (state['day'] and day<state['day']):
            raise ValueError(f'Fecha de carga inválida o anterior a la última liberación de {mid}.')
    seen=set()
    for r in groups.get('parametros',[]):
        if r.get('clave')!=MACHINE_EVENT: continue
        e=json.loads(r['valor']); mid=e['machine']; state=states.get(mid)
        if mid in seen: raise ValueError('Ciclo de incubadora duplicado.')
        seen.add(mid)
        action=e['action']; plant=r['planta']; day=parse_date(e.get('day'))
        if not state or mid in incoming or not txt(r.get('responsable')) or not any(m['id_maquina']==mid for m in active_machines(data,plant)):
            raise ValueError('Incubadora activa y responsable obligatorios; revisa la operación.')
        if action==PUC_EXISTING:
            if plant!='PUC' or state['status']!='Disponible' or state['cycle']!=e.get('expected','') or (e.get('day') and (not day or day>now().date() or (state.get('day') and day<state['day']))) or not txt(e.get('doc')):
                raise ValueError('Ocupación existente inválida. Solo una máquina disponible de Pucacaca, con fecha y sustento.')
        elif action==PUC_SANITARY:
            raise ValueError('El flujo de Pucacaca ya no utiliza este evento. Confirma la disponibilidad física.')
        elif action==CYCLE_CANCEL:
            validate_cycle_cancel(data,groups,r,e,state)
        elif action=='LIBERACION':
            if state['status']!='Ocupada' or state['cycle']!=e.get('expected'):
                raise ValueError(f'El estado de {mid} cambió. Actualiza antes de liberar.')
            if day!=now().date() or (state['day'] and day<state['day']): raise ValueError('La liberación debe confirmarse en la fecha actual.')


        else:
            raise ValueError('Evento de incubadora no permitido como operación independiente.')


def add_machine_events(data, groups):
    # Llamar solo tras validar, en la misma sección crítica y escritura de Sheets.
    result_groups={k:list(v) for k,v in groups.items()}
    by_machine=defaultdict(list)
    for m in machine_new_loads(groups.get('movimientos',[])): by_machine[m['id_maquina']].append(m)
    for mid, rows in by_machine.items():
        m=rows[0]
        result_groups.setdefault('parametros',[]).append(machine_event_row(m['planta'],mid,'CARGA',parse_date(m['fecha_movimiento']),m['responsable'],m['documento'],operations=sorted({r['id_operacion'] for r in rows})))
    return result_groups


def correction_allowed(data, original):
    day = parse_date(original.get('fecha_movimiento'))
    if not day or day > now().date():
        raise ValueError('Fecha original inválida.')
    if any(m['tipo'] == REVERSAL_KIND and m.get('causa') == REVERSAL_PREFIX + original['id_movimiento'] for m in data['movimientos']):
        raise ValueError('Esta carga ya fue corregida o revertida.')
    # Una foto física posterior podría haber absorbido el error; no restituir HI a ciegas.
    original_index=next(i for i,m in enumerate(data['movimientos']) if m['id_movimiento']==original['id_movimiento'])
    for i,m in enumerate(data['movimientos']):
        movement_day=parse_date(m.get('fecha_movimiento')) or date.min
        if m['planta'] == original['planta'] and m['almacen'] == original['almacen'] and (movement_day>day or (movement_day==day and i>original_index)):
            if 'CONCILIACION' in norm(m.get('causa')) or norm(m.get('causa')) == 'APERTURA DE INVENTARIO':
                raise ValueError('Existe una conciliación o apertura en esa fecha o posterior. Revisa con Control de Gestión antes de corregir.')
    parts = {p['id_partida']:p for p in data['partidas']}
    for c in data['conteos']:
        part = parts.get(c.get('id_partida'), {})
        if part.get('planta') == original['planta'] and part.get('almacen') == original['almacen'] and (parse_date(c.get('fecha_conteo')) or date.min) >= day:
            raise ValueError('Existe un conteo físico en esa fecha o posterior. Revisa con Control de Gestión antes de corregir.')


def correction_rows(data, movement_id, qty, doc, operator, reason):
    """Reversión íntegra de una línea y reemplazo opcional en una escritura atómica."""
    old = next((m for m in effective_loads(data) if m['id_movimiento'] == movement_id), None)
    if old is None: raise ValueError('La carga ya no está vigente. Actualiza el Kardex.')
    correction_allowed(data, old)
    if not all(txt(x) for x in (doc,operator,reason)) or norm(doc) == norm(old['documento']):
        raise ValueError('Indica responsable, motivo y un documento de corrección distinto del original.')
    if not isinstance(qty,int) or qty < 0 or qty == number(old['cantidad']):
        raise ValueError('Indica una cantidad corregida diferente (0 para revertir).')
    if number(old['cantidad']) <= 0 or number(old['variacion']) != -number(old['cantidad']):
        raise ValueError('Carga original inconsistente. Revisa Auditoría.')
    p = next((p for p in data['partidas'] if p['id_partida'] == old['id_partida']), None)
    if not p: raise ValueError('No se encontró la partida original.')
    op=stable('CORR',movement_id)
    day=parse_date(old['fecha_movimiento'])
    rev=make_mov(op,p,REVERSAL_KIND,number(old['cantidad']),day,doc,operator,machine=old['id_maquina'],cause=REVERSAL_PREFIX+movement_id,obs=reason,mid=stable('MOV',op,'REV'))
    rev['variacion']=number(old['cantidad']); rev['id_plan']=old.get('id_plan','')
    moves=[rev]
    if qty:
        new=make_mov(op,p,'CARGA',qty,day,doc,operator,machine=old['id_maquina'],cause='Corrección de carga',obs=f'{movement_id} · {reason}',mid=stable('MOV',op,'NEW'))
        new['id_plan']=old.get('id_plan',''); moves.append(new)
    smart_validate_write(data,{'movimientos':moves})
    return moves


def cycle_cancel_lines(data,plant,mid,cycle):
    """Solo el ciclo activo con operaciones explícitas; nunca inferir por fecha u orden."""
    state=machine_states(data).get(mid,{})
    if state.get('status')!='Ocupada' or state.get('cycle')!=cycle:
        raise ValueError('El ciclo cambió o ya no está ocupado. Actualiza la pantalla.')
    if not any(m['id_maquina']==mid for m in active_machines(data,plant)):
        raise ValueError('La incubadora no pertenece a la planta activa.')
    events=[r for r in data['parametros'] if r.get('clave')==MACHINE_EVENT and r.get('id_parametro')==cycle and r.get('planta')==plant]
    if len(events)!=1: raise ValueError('No existe una referencia explícita al ciclo. Usa la corrección individual con Control de Gestión.')
    e=json.loads(events[0]['valor']); ops=e.get('operations')
    if e.get('action')!='CARGA' or e.get('machine')!=mid or not isinstance(ops,list) or not ops or any(not isinstance(x,str) or not x for x in ops) or len(set(ops))!=len(ops):
        raise ValueError('Este ciclo no tiene una carga identificable. No es posible anularlo automáticamente.')
    ops=set(ops)
    loads=[m for m in data['movimientos'] if m['tipo']=='CARGA']
    by_id={m['id_movimiento']:m for m in loads}
    if len(by_id)!=len(loads): raise ValueError('Hay movimientos duplicados. Revisa Auditoría.')
    roots=[m for m in loads if m['id_operacion'] in ops and m.get('id_maquina')==mid]
    if {m['id_operacion'] for m in roots}!=ops or any(m['planta']!=plant or parse_date(m['fecha_movimiento'])!=state.get('day') or norm(m['documento'])!=norm(e.get('doc')) or norm(m.get('causa'))=='CORRECCION DE CARGA' for m in roots):
        raise ValueError('Las referencias originales del ciclo son inconsistentes. Revisa Auditoría.')
    for r in data['parametros']:
        if r.get('clave')!=MACHINE_EVENT or r.get('id_parametro')==cycle: continue
        other=json.loads(r['valor'])
        if other.get('action')=='CARGA' and other.get('machine')==mid and ops.intersection(other.get('operations') or []):
            raise ValueError('Las operaciones están asociadas a más de un ciclo. Revisa Auditoría.')
    # Seguir las correcciones por ID de movimiento, incluso si fueron parciales.
    related={m['id_movimiento'] for m in roots}
    reversals=defaultdict(list)
    for m in data['movimientos']:
        if m['tipo']==REVERSAL_KIND and txt(m.get('causa')).startswith(REVERSAL_PREFIX):
            reversals[txt(m['causa'])[len(REVERSAL_PREFIX):]].append(m)
    by_op=defaultdict(list)
    for m in loads: by_op[m['id_operacion']].append(m)
    todo=list(related)
    while todo:
        original=by_id[todo.pop()]; revs=reversals.get(original['id_movimiento'],[])
        if len(revs)>1: raise ValueError('Hay reversiones duplicadas. Revisa Auditoría.')
        if not revs: continue
        rev=revs[0]
        if any(txt(rev.get(k))!=txt(original.get(k)) for k in ('planta','almacen','id_partida','fecha_movimiento','id_maquina','id_plan')) or number(rev['cantidad'])!=number(original['cantidad']) or number(rev['variacion'])!=number(original['cantidad']):
            raise ValueError('Existe una reversión histórica inconsistente. Revisa Auditoría.')
        replacements=by_op.get(rev['id_operacion'],[])
        if len(replacements)>1: raise ValueError('Corrección histórica ambigua. Revisa Auditoría.')
        for m in replacements:
            if m['id_movimiento'] in related or norm(m.get('causa'))!='CORRECCION DE CARGA' or any(txt(m.get(k))!=txt(original.get(k)) for k in ('planta','almacen','id_partida','fecha_movimiento','id_maquina','id_plan')):
                raise ValueError('La cadena de correcciones no es verificable.')
            related.add(m['id_movimiento']); todo.append(m['id_movimiento'])
    # Rechazar movimientos del mismo ciclo que no se puedan relacionar con certeza.
    for m in loads:
        if m.get('id_maquina')==mid and m.get('planta')==plant and parse_date(m['fecha_movimiento'])==state.get('day') and norm(m['documento'])==norm(e.get('doc')) and m['id_movimiento'] not in related:
            raise ValueError('Hay otras cargas con la misma orden y fecha. Revisa Auditoría.')
    lines=sorted((by_id[k] for k in related if not reversals.get(k)),key=lambda m:m['id_movimiento'])
    for m in lines:
        if number(m['cantidad'])<=0 or number(m['variacion'])!=-number(m['cantidad']): raise ValueError('Cantidad de carga inconsistente.')
        correction_allowed(data,m)
    return lines


def cycle_cancel_document(cycle):
    return stable('ANUL',cycle)


def validate_cycle_cancel(data,groups,row,event,state):
    if event.get('expected')!=state.get('cycle') or parse_date(event.get('day'))!=now().date() or not txt(event.get('reason')) or event.get('physical_free') is not True or event.get('doc')!=cycle_cancel_document(state['cycle']):
        raise ValueError('Anulación inválida: requiere ciclo vigente, sustento y confirmación física.')
    if any(k not in ('movimientos','parametros') and rs for k,rs in groups.items()) or len(groups.get('parametros',[]))!=1:
        raise ValueError('La anulación debe guardarse como una operación independiente.')
    lines=cycle_cancel_lines(data,row['planta'],event['machine'],state['cycle'])
    ids=[m['id_movimiento'] for m in lines]
    moves=groups.get('movimientos',[])
    refs=[txt(m.get('causa'))[len(REVERSAL_PREFIX):] for m in moves if m.get('tipo')==REVERSAL_KIND and txt(m.get('causa')).startswith(REVERSAL_PREFIX)]
    if event.get('reversed')!=ids or sorted(refs)!=ids or len(moves)!=len(ids) or any(m.get('documento')!=event['doc'] or m.get('observacion')!=event['reason'] or m.get('responsable')!=row.get('responsable') for m in moves):
        raise ValueError('La carga cambió o la reversión no está completa. Actualiza y revisa nuevamente.')


def cycle_cancel_groups(data,plant,mid,cycle,operator,reason,expected_ids):
    if not txt(operator) or not txt(reason): raise ValueError('Indica el responsable y el motivo de anulación.')
    lines=cycle_cancel_lines(data,plant,mid,cycle)
    ids=[m['id_movimiento'] for m in lines]
    if list(expected_ids)!=ids: raise ValueError('Las partidas del ciclo cambiaron. Actualiza antes de anular.')
    doc=cycle_cancel_document(cycle); moves=[]; parts={p['id_partida']:p for p in data['partidas']}
    for old in lines:
        p=parts.get(old['id_partida'])
        if not p or p['planta']!=plant or p['almacen']!=old['almacen']: raise ValueError('No se pudo verificar la partida original.')
        op=stable('CORR',old['id_movimiento'])
        rev=make_mov(op,p,REVERSAL_KIND,number(old['cantidad']),parse_date(old['fecha_movimiento']),doc,operator,machine=mid,cause=REVERSAL_PREFIX+old['id_movimiento'],obs=txt(reason),mid=stable('MOV',op,'REV'))
        rev['variacion']=number(old['cantidad']); rev['id_plan']=old.get('id_plan',''); moves.append(rev)
    row=machine_event_row(plant,mid,CYCLE_CANCEL,now().date(),operator,doc=doc,expected=cycle)
    e=json.loads(row['valor']); e.update(reason=txt(reason),physical_free=True,reversed=ids); row['valor']=json.dumps(e,ensure_ascii=False)
    groups={'movimientos':moves,'parametros':[row]}
    smart_validate_write(data,groups)
    return groups


def receipt_fingerprint(p):
    return (txt(p.get('planta')), txt(p.get('almacen')), source_id(p.get('lote')),
            txt(p.get('tipo_hi')), parse_date(p.get('fecha_ingreso')),
            parse_dt(p.get('fecha_postura')), txt(p.get('documento')).strip().casefold(),
            number(p.get('cantidad_inicial')))


def validate_receipt_duplicates(data, new_parts):
    if not any(p.get('origen')=='EXTERNO' for p in new_parts): return
    existing={receipt_fingerprint(p) for p in data['partidas']}
    for p in new_parts:
        if p.get('origen')!='EXTERNO': continue
        key=receipt_fingerprint(p)
        if key in existing:
            raise ValueError('Ya existe una recepción idéntica. Revisa lote, postura, cantidad, fecha y guía antes de repetirla.')
        existing.add(key)


AGE_EVENT = 'EDAD_PARTIDA_V1'
CYCLE_DURATION = 'DURACION_INCUBACION_V1'


def apply_age_events(data):
    """Proyección de metadatos; no modifica los registros originales ni los movimientos."""
    parts={p['id_partida']:dict(p) for p in data['partidas']}
    for part in parts.values():
        ext=external_reference(part.get('lote'))
        if ext:
            part['granja']=part['procedencia']=SAN_FERNANDO
            if not txt(part.get('lote_pr')): part['lote_pr']=ext[0]
    for row in data.get('parametros',[]):
        if row.get('clave') != AGE_EVENT: continue
        e=json.loads(row['valor']); part=parts.get(e['partida'])
        if part is None or part['planta']!=row['planta'] or not 0<number(e.get('edad'))<=100:
            raise RuntimeError('Registro inconsistente de edad de reproductora.')
        part['edad_repro']=number(e['edad'])
    return {**data,'partidas':list(parts.values())}


def age_event(part, age, operator, reason):
    return fields('parametros',dict(id_parametro=uid('EDAD'),planta=part['planta'],clave=AGE_EVENT,
        valor=json.dumps(dict(partida=part['id_partida'],anterior=number(part.get('edad_repro')),edad=int(age),sustento=txt(reason)),ensure_ascii=False),
        responsable=txt(operator),creado_en=stamp()))


def cycle_duration(data, plant):
    days=0
    for row in data.get('parametros',[]):
        if row.get('clave')==CYCLE_DURATION and row.get('planta')==plant:
            days=number(row.get('valor'))
    return days if 1<=days<=60 else None


def cycle_estimate(data,plant,state,day=None):
    duration=cycle_duration(data,plant); start=state.get('day'); day=day or now().date()
    if state.get('status')!='Ocupada' or not duration or not start or start>day: return None
    elapsed=(day-start).days
    return dict(duration=duration,elapsed=elapsed,remaining=max(0,duration-elapsed),estimated=start+timedelta(days=duration),progress=min(1.0,elapsed/duration))


def machine_capacity(data, plant, mid):
    # Capacidad confirmada por Incubación para las máquinas de Pucacaca.
    if plant == 'PUC': return PUC_CAPACITY
    cap = 0
    for row in data.get('parametros', []):
        if row.get('clave') == MACHINE_CAPACITY and row.get('planta') == plant:
            e = json.loads(row['valor'])
            if e.get('machine') == mid: cap = number(e.get('hi'))
    return cap if cap > 0 else None


def validate_machine_capacity(data, groups):
    moves = groups.get('movimientos', [])
    incoming = defaultdict(int)
    for m in machine_new_loads(moves):
        incoming[(m['planta'],m['id_maquina'])] += number(m['cantidad'])
    for (plant,mid),qty in incoming.items():
        cap = machine_capacity(data,plant,mid)
        if cap is not None and qty > cap:
            raise ValueError(f'{mid}: capacidad máxima {fmt(cap)} HI. Reduce {fmt(qty-cap)} HI para continuar.')
    # Las correcciones positivas también deben respetar el ciclo original (incluso liberado).
    reversals = [m for m in moves if m['tipo']==REVERSAL_KIND]
    if not reversals: return
    all_moves = data['movimientos']
    originals = {m['id_movimiento']:m for m in all_moves if m['tipo']=='CARGA'}
    parents = {m['id_operacion']:txt(m.get('causa'))[len(REVERSAL_PREFIX):] for m in all_moves if m['tipo']==REVERSAL_KIND and txt(m.get('causa')).startswith(REVERSAL_PREFIX)}
    def root(m):
        visited=set()
        while m['id_operacion'] in parents:
            prev=parents[m['id_operacion']]
            if prev in visited or prev not in originals: return None
            visited.add(prev); m=originals[prev]
        return m['id_operacion']
    cycles={}
    for r in data['parametros']:
        if r.get('clave')!=MACHINE_EVENT: continue
        e=json.loads(r['valor'])
        if e.get('action')=='CARGA':
            ops=frozenset(e.get('operations') or [])
            for op in ops: cycles[(e['machine'],op)]=ops
    effective=effective_loads(data)
    changes=defaultdict(int)
    for rev in reversals:
        old=originals.get(txt(rev.get('causa'))[len(REVERSAL_PREFIX):])
        if not old: continue # El validador existente rechaza referencias inválidas.
        mid=old['id_maquina']; plant=old['planta']; cap=machine_capacity(data,plant,mid)
        if cap is None: continue
        replacement=sum(number(m['cantidad']) for m in moves if m['tipo']=='CARGA' and m['id_operacion']==rev['id_operacion'])
        delta=replacement-number(old['cantidad'])
        if delta<=0: continue
        ops=cycles.get((mid,root(old)))
        if not ops: raise ValueError('No se puede verificar la capacidad del ciclo histórico. Revisa con Control de Gestión antes de aumentar la carga.')
        changes[(plant,mid,ops)]+=delta
    for (plant,mid,ops),delta in changes.items():
        current=sum(number(m['cantidad']) for m in effective if m.get('id_maquina')==mid and root(m) in ops)
        cap=machine_capacity(data,plant,mid)
        if current+delta>cap: raise ValueError(f'La corrección supera la capacidad de {mid} ({fmt(cap)} HI).')


def validate_refined_parameters(data,groups):
    parts={p['id_partida']:p for p in data['partidas']}; seen=set()
    for row in groups.get('parametros',[]):
        kind=row.get('clave')
        if kind == MACHINE_CAPACITY:
            e=json.loads(row['valor']); plant=row.get('planta'); mid=e.get('machine')
            if plant not in PLANTAS or plant=='PUC' or not txt(row.get('responsable')) or not any(m['id_maquina']==mid for m in active_machines(data,plant)) or not 0<=number(e.get('hi'),-1)<=10000000:
                raise ValueError('Capacidad, máquina activa y responsable válidos obligatorios.')
            continue
        if kind not in (AGE_EVENT,CYCLE_DURATION): continue
        if row.get('planta') not in PLANTAS or not txt(row.get('responsable')):
            raise ValueError('Planta y responsable obligatorios.')
        if kind==AGE_EVENT:
            e=json.loads(row['valor']); p=parts.get(e.get('partida'))
            if not p or p['planta']!=row['planta'] or p['id_partida'] in seen or 0<number(p.get('edad_repro'))<=100 or number(e.get('anterior'))!=number(p.get('edad_repro')):
                raise ValueError('La partida ya tiene edad o cambió. Actualiza antes de completar.')
            if not 1<=number(e.get('edad'))<=100 or not txt(e.get('sustento')): raise ValueError('Edad válida y sustento obligatorio.')
            seen.add(p['id_partida'])
        else:
            if not 0<=number(row.get('valor'),-1)<=60: raise ValueError('Duración inválida. Usa 0 para no estimar.')


def smart_validate_write(data, groups):
    validate_refined_parameters(data,groups)
    puc_validate_forecasts(data,groups)
    # Revalidar en la sección crítica todas las salidas de inventario, incluso manuales.
    incoming_plans=groups.get('planes',[])
    if incoming_plans:
        targets={(p['planta'],p['fecha_carga']) for p in incoming_plans}
        existing_ids={p['id_plan'] for p in data['planes']}
        if any(p['id_plan'] in existing_ids for p in incoming_plans):
            raise ValueError('Esta programación ya está registrada. Actualiza antes de continuar.')
        done=executed(data)
        if any(done[p['id_plan']] for p in data['planes'] if (p['planta'],p['fecha_carga']) in targets):
            raise ValueError('La programación ya tiene cargas ejecutadas. No se reemplazará.')
    moves=groups.get('movimientos',[])
    existing={m['id_movimiento'] for m in data['movimientos']}
    ids=[m['id_movimiento'] for m in moves]
    if len(ids)!=len(set(ids)) or existing.intersection(ids):
        raise ValueError('Hay movimientos ya registrados. Actualiza y revisa el Kardex.')
    # Validar IDs de las demás tablas y recepciones de transferencias, bajo el mismo bloqueo.
    for kind, rows in groups.items():
        key=TABLAS[kind][1][0]; new_ids=[txt(r.get(key)) for r in rows]
        if any(not k for k in new_ids) or len(new_ids)!=len(set(new_ids)) or set(new_ids)&{txt(r.get(key)) for r in data[kind]}:
            raise ValueError('Hay registros repetidos o ya guardados. Actualiza los datos.')
    if groups.get('confirmaciones'):
        pending={r['id_linea']:r['pendiente'] for r in pending_transfer_lines(data)}
        for r in groups['confirmaciones']:
            key=r['id_linea']; qty=sum(number(r.get(k)) for k in ('cantidad_conforme','cantidad_rechazada','cantidad_faltante'))
            if qty<=0 or qty>pending.get(key,0): raise ValueError('La cantidad pendiente de recepción cambió. Actualiza los datos.')
            pending[key]-=qty
    validate_receipt_duplicates(data, groups.get('partidas',[]))
    validate_receipt_lines(data, groups.get('partidas',[]))
    for p in groups.get('partidas',[]):
        if p.get('origen')=='EXTERNO' and not any(w['id_almacen']==p['almacen'] for w in plant_warehouses(data,p['planta'])):
            raise ValueError('El almacén de la recepción ya no está activo.')
    for p in groups.get('partidas',[]):
        if p.get('origen')=='APERTURA STOCK' and any(x['planta']==p['planta'] and x['almacen']==p['almacen'] for x in data['partidas']):
            raise ValueError('El almacén ya tiene apertura o historial. Actualiza y utiliza conciliación.')
    validate_machine_lifecycle(data, groups)
    validate_machine_capacity(data, groups)
    if not moves: return
    active={m['id_movimiento']:m for m in effective_loads(data)}
    reversed_now=set()
    for m in moves:
        if m['tipo']!=REVERSAL_KIND: continue
        ref=txt(m.get('causa'))
        old=active.get(ref[len(REVERSAL_PREFIX):]) if ref.startswith(REVERSAL_PREFIX) else None
        if not old or old['id_movimiento'] in reversed_now: raise ValueError('Reversión duplicada o carga original no vigente.')
        correction_allowed(data,old)
        if any(txt(m.get(k))!=txt(old.get(k)) for k in ('planta','almacen','id_partida','fecha_movimiento','id_maquina','id_plan')) or number(m['cantidad'])!=number(old['cantidad']) or number(m['variacion'])!=number(old['cantidad']) or number(old['variacion'])!=-number(old['cantidad']) or number(old['cantidad'])<=0:
            raise ValueError('La reversión no coincide con la carga original.')
        if not all(txt(m.get(k)) for k in ('documento','responsable','observacion')): raise ValueError('Reversión sin sustento.')
        reversed_now.add(old['id_movimiento'])
    fresh={**data,'partidas':data['partidas']+groups.get('partidas',[])}
    validate_deltas(fresh,moves)
    plans={p['id_plan']:p for p in latest_plans(data)}
    active_before=[m for k,m in active.items() if k not in reversed_now]
    done=defaultdict(int)
    for m in active_before:
        if m.get('id_plan'): done[m['id_plan']]+=number(m['cantidad'])
    previous={(m.get('id_plan'),norm(m.get('documento')),txt(m.get('fecha_movimiento'))[:10]) for m in data['movimientos'] if m['tipo']=='CARGA' and m.get('id_plan')}
    def manual_key(m):
        return (m['planta'],m['almacen'],m['id_maquina'],txt(m['fecha_movimiento'])[:10],norm(m['documento']),m['id_partida'])
    manual_previous={manual_key(m) for m in data['movimientos'] if m['tipo']=='CARGA' and not m.get('id_plan')}
    requested=defaultdict(int)
    for m in moves:
        if m['tipo']!='CARGA': continue
        if number(m['cantidad'])<=0 or number(m['variacion'])!=-number(m['cantidad']): raise ValueError('Cantidad de carga inválida.')
        mach=next((x for x in active_machines(data,m['planta']) if x['id_maquina']==m['id_maquina']),None)
        if not mach: raise ValueError('La incubadora ya no está activa. Actualiza los datos.')
        pid=m.get('id_plan')
        if pid:
            plan=plans.get(pid)
            if not plan or plan['planta']!=m['planta'] or (plan['incubadora'] and not machine_matches(plan['incubadora'],mach)):
                raise ValueError('La programación o incubadora cambió. Actualiza antes de confirmar.')
            if (pid,norm(m.get('documento')),txt(m.get('fecha_movimiento'))[:10]) in previous:
                raise ValueError('Esta orden y fecha ya se registraron para una línea seleccionada.')
            requested[pid]+=number(m['cantidad'])
            if requested[pid]+done[pid]>number(plan['cantidad']):
                raise ValueError('La cantidad pendiente cambió. Actualiza antes de confirmar.')
        else:
            key=manual_key(m)
            if key in manual_previous: raise ValueError('Ya existe una carga manual con esta orden, fecha, incubadora y partida. Revisa el Kardex.')
            manual_previous.add(key)


# Rev. 30: journal durable, en la misma IT5_Registro, sin hojas nuevas.
QA_JOURNAL='QA_WRITE_V1'
QA_GUARD='incubatrack_write_guard_v1'
QA_RECOVERY_MINUTES=10


class UncertainWrite(RuntimeError):
    pass


class BusyWrite(ValueError):
    pass


def qa_events(data):
    events={}
    for r in data['parametros']:
        if r.get('clave')!=QA_JOURNAL: continue
        try:
            e=json.loads(r['valor']); ref=e['ref']; stage=e['stage']
            if stage not in ('OPEN','COMMIT','CANCEL') or not re.fullmatch(r'itqa_[a-f0-9]{32}',ref): raise ValueError()
            if r['id_parametro']!=ref+'_'+stage: raise ValueError()
            bucket=events.setdefault(ref,{})
            if stage in bucket: raise ValueError()
            bucket[stage]=e
        except (KeyError,ValueError,TypeError) as exc:
            raise RuntimeError('Registro inconsistente en el diario de escrituras.') from exc
    for ref,bucket in events.items():
        if 'OPEN' not in bucket or ('COMMIT' in bucket and 'CANCEL' in bucket):
            raise RuntimeError('Registro inconsistente en el diario de escrituras.')
    if sum('COMMIT' not in b and 'CANCEL' not in b for b in events.values())>1:
        raise RuntimeError('Registro inconsistente: más de una escritura abierta.')
    return events


def qa_pending(data):
    return next((b['OPEN'] for b in qa_events(data).values() if 'COMMIT' not in b and 'CANCEL' not in b),None)


def qa_state(data,ref):
    e=qa_events(data).get(ref,{})
    return 'COMMIT' if 'COMMIT' in e else 'CANCEL' if 'CANCEL' in e else 'OPEN' if 'OPEN' in e else 'UNKNOWN'


def qa_row(journal,stage,reason=''):
    ref=journal['ref']; event={**journal,'stage':stage,'event_at':stamp()}
    if reason: event['reason']=reason
    return fields('parametros',dict(id_parametro=ref+'_'+stage,planta='',clave=QA_JOURNAL,
        valor=json.dumps(event,ensure_ascii=False,separators=(',',':')),responsable=journal.get('operator','Sistema'),creado_en=stamp()))


def qa_new_journal(groups):
    rows=[r for rs in groups.values() for r in rs]
    operators=sorted({txt(r.get('responsable')) for r in rows if txt(r.get('responsable'))})
    plants=sorted({txt(r.get('planta') or r.get('id_planta') or r.get('planta_origen')) for r in rows if txt(r.get('planta') or r.get('id_planta') or r.get('planta_origen'))})
    return dict(ref='itqa_'+uuid.uuid4().hex,created=stamp(),operator=', '.join(operators)[:200] or 'Sistema',
        plants=plants,kinds={k:len(v) for k,v in groups.items() if v},
        documents=sorted({txt(r.get('documento') or r.get('archivo')) for r in rows if txt(r.get('documento') or r.get('archivo'))})[:12])


def qa_begin(book,sheet_map,journal):
    # ID fijo para excluir otros escritores; ID irrepetible para invalidar una
    # escritura antigua después de cerrar su ciclo. Ambos apuntan a A1 existente.
    area=dict(sheetId=sheet_map['IT5_Registro'].id,startRowIndex=0,endRowIndex=1,startColumnIndex=0,endColumnIndex=1)
    ref=journal['ref']
    requests=[{'addNamedRange':{'namedRange':dict(namedRangeId=i,name=i,range=area)}} for i in (QA_GUARD,ref)]
    _batch_write_unlocked({'parametros':[qa_row(journal,'OPEN')]},book,sheet_map,before=requests)


def qa_finish(book,sheet_map,journal,stage,groups=None,reason=''):
    if stage not in ('COMMIT','CANCEL'): raise ValueError('Cierre de operación inválido.')
    # Los movimientos, la marca final y el retiro de la barrera se envían en UN batch.
    # Una petición antigua lleva su propio ID y no debe poder cerrar una barrera nueva.
    payload={k:list(v) for k,v in (groups or {}).items()}
    payload.setdefault('parametros',[]).append(qa_row(journal,stage,reason))
    requests=[{'deleteNamedRange':{'namedRangeId':i}} for i in (journal['ref'],QA_GUARD)]
    _batch_write_unlocked(payload,book,sheet_map,before=requests)


def qa_mark_local(journal,stage):
    st.session_state['qa_uncertain30']={'journal':journal,'stage':stage}


def qa_read(book):
    return apply_age_events(read_sheets_raw(book))


def qa_journal_read(book):
    # Solo la hoja de registro para preflight; no sustituye la lectura completa bajo barrera.
    values=batch_values(['IT5_Registro'],book=book)[0]
    if not values or values[0]!=PHYSICAL['IT5_Registro']:
        raise RuntimeError('Encabezados incompatibles: IT5_Registro.')
    data={'parametros':[]}
    for raw in values[1:]:
        row=(raw+['']*4)[:4]
        if row[0]!='parametros': continue
        payload=json.loads(row[3])
        if not isinstance(payload,dict) or txt(payload.get('id_parametro'))!=txt(row[1]):
            raise RuntimeError('Registro inconsistente en IT5_Registro.')
        if payload.get('clave')==QA_JOURNAL: data['parametros'].append(payload)
    return data


def qa_guarded_write(groups,book,sheet_map,precondition=None,builder=None):
    # No hay reintentos automáticos de la escritura. La lectura después de adquirir
    # la barrera evita validar con un saldo anterior al último escritor.
    journal=qa_new_journal(groups); ref=journal['ref']
    if qa_pending(qa_journal_read(book)):
        raise BusyWrite('Hay otra operación en curso o pendiente de verificar. Actualiza los datos antes de continuar.')
    try:
        qa_begin(book,sheet_map,journal)
    except Exception as exc:
        try: fresh=qa_read(book); state=qa_state(fresh,ref); pending=qa_pending(fresh)
        except Exception: state='UNKNOWN'; pending=None
        if state=='UNKNOWN' and pending and pending['ref']!=ref:
            raise BusyWrite('Otro operador está guardando. Actualiza los datos y revisa tu carga.') from exc
        # Si se perdió la respuesta de adquisición, NO enviar movimientos.
        qa_mark_local(journal,'BEGIN')
        raise UncertainWrite('No se confirmó el inicio de la operación. No se enviaron los movimientos.') from exc
    try:
        data=qa_read(book)
        if qa_state(data,ref)!='OPEN' or qa_pending(data)['ref']!=ref:
            raise ValueError('La barrera de escritura cambió. Actualiza los datos.')
        if builder is not None: groups=builder(data)
        if precondition: precondition(data)
        smart_validate_write(data,groups)
        payload=add_machine_events(data,groups)
    except Exception as validation:
        # Aún no se enviaron movimientos: cierre seguro, incluso si cambió el stock.
        try: qa_finish(book,sheet_map,journal,'CANCEL',reason='Validación previa no superada')
        except Exception as exc:
            qa_mark_local(journal,'CANCEL')
            raise UncertainWrite('No se pudo cerrar la validación. Verifica la operación.') from exc
        raise validation
    try:
        qa_finish(book,sheet_map,journal,'COMMIT',payload)
    except Exception as exc:
        try: state=qa_state(qa_read(book),ref)
        except Exception: state='UNKNOWN'
        if state=='COMMIT': return
        qa_mark_local(journal,'COMMIT')
        raise UncertainWrite('No se pudo confirmar el guardado. Verifica la operación antes de volver a registrar.') from exc


# Rev. 36: autenticación local configurable en Secrets; no se guardan claves en Sheets.
AUTH_ROLES = {'administrador':'Administrador','control':'Control de Gestión',
              'planeamiento':'Planeamiento','incubacion':'Incubación'}
AUTH_KEY = 'auth36_identity'
AUTH_IDLE_SECONDS = 1800
AUTH_ITERATIONS = 600000


def auth36_config():
    # Ausencia de configuración conserva el despliegue anterior (modo transición).
    # Si existe una sección, nunca se degrada silenciosamente por un error de configuración.
    cfg = st.secrets.get('incubatrack_auth', None)
    if cfg is None: return None
    if cfg.get('enabled') is not True:
        raise ValueError('Configuración de acceso incompleta. Revisa incubatrack_auth en Secrets.')
    users = {}
    for login, raw in cfg.get('users', {}).items():
        login = txt(login).lower()
        role, plant, name = (txt(raw.get(k)) for k in ('role','plant','name'))
        password_hash = txt(raw.get('password_hash'))
        if (not re.fullmatch(r'[a-z0-9._@-]{1,100}',login) or login in users or role not in AUTH_ROLES
                or plant not in ('REG',*PLANTAS) or not name or len(name)>150
                or not re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{64}',password_hash)
                or (role=='administrador' and plant!='REG')):
            raise ValueError('Configuración de usuarios inválida. Revisa Secrets.')
        if raw.get('active',True) is not True: continue
        users[login] = dict(login=login,role=role,plant=plant,name=name,password_hash=password_hash)
    if not any(u['role']=='administrador' for u in users.values()):
        raise ValueError('Configura al menos un administrador regional activo.')
    return users


def auth36_fingerprint(user):
    return hashlib.sha256(json.dumps(user,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def auth36_verify(password, encoded):
    if not isinstance(password,str) or len(password)>1024: return False
    try:
        salt, expected = encoded.split(':')
        actual = hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),AUTH_ITERATIONS)
        return hmac.compare_digest(actual,bytes.fromhex(expected))
    except (ValueError,TypeError): return False


@st.cache_resource(show_spinner=False)
def auth36_attempts():
    return threading.Lock(), {}


def auth36_login(users, login, password):
    login = txt(login).lower(); user = users.get(login)
    key = login if user else '__unknown__'
    lock, attempts = auth36_attempts()
    with lock:
        tick = time.monotonic(); count, until, last = attempts.get(key,(0,0,0))
        if tick < until: return None
        if tick-last>600: count=0
        # Serializa comprobaciones de contraseña en este proceso; el límite no es distribuido.
        encoded = user['password_hash'] if user else '0'*32+':'+'0'*64
        valid = auth36_verify(password,encoded) and user is not None
        if not valid:
            count+=1; attempts[key]=(count,tick+30 if count>=5 else 0,tick); return None
        attempts.pop(key,None)
    return dict(login=login, fingerprint=auth36_fingerprint(user), last=time.monotonic())


def auth36_user(*, touch=False):
    users = auth36_config()
    if users is None: return None
    state = st.session_state.get(AUTH_KEY) or {}
    user = users.get(state.get('login'))
    if (not user or state.get('fingerprint')!=auth36_fingerprint(user)
            or time.monotonic()-state.get('last',-1e9)>AUTH_IDLE_SECONDS):
        raise PermissionError('Sesión vencida o acceso no autorizado.')
    if touch: state['last']=time.monotonic()
    return {k:v for k,v in user.items() if k!='password_hash'}


def auth36_logout():
    for key in list(st.session_state.keys()): del st.session_state[key]


def auth36_gate():
    try: users=auth36_config()
    except Exception:
        st.error('No se pudo validar la configuración de acceso. Solicita revisión al administrador.'); return False
    if users is None: return True
    try: auth36_user(touch=True); return True
    except PermissionError:
        if AUTH_KEY in st.session_state: auth36_logout()
    header('IncubaTrack','SMART PRO · EXCELLENCE · Acceso autorizado')
    with st.form('auth36_login_form',clear_on_submit=True):
        login=st.text_input('Usuario'); password=st.text_input('Contraseña',type='password')
        submit=st.form_submit_button('Ingresar',type='primary',use_container_width=True)
    if submit:
        identity=auth36_login(users,login,password)
        if identity:
            st.session_state[AUTH_KEY]=identity; st.rerun()
        else: st.error('No se pudo ingresar. Verifica tus datos o vuelve a intentarlo en unos segundos.')
    return False


def auth36_view(data):
    if practice_active(): return data
    user=auth36_user()
    if not user or user['plant']=='REG': return data
    plant=user['plant']; view={**data}
    for kind in ('plantas','almacenes','maquinas'):
        view[kind]=[r for r in data[kind] if r.get('id_planta')==plant]
    for kind in ('partidas','movimientos','planes','parametros'):
        view[kind]=[r for r in data[kind] if r.get('planta')==plant]
    # El perfil de una sola planta no opera transferencias entre plantas. Se evita
    # mostrar información de contrapartes fuera de su ámbito; regional las gestiona.
    view['transferencias']=[]; view['lineas']=[]; view['confirmaciones']=[]
    ids={r['id_partida'] for r in view['partidas']}
    view['conteos']=[r for r in data['conteos'] if r.get('id_partida') in ids]
    return view


def auth36_allowed(*roles):
    if practice_active(): return True
    user=auth36_user()
    return not user or user['role'] in roles


def auth36_label(user):
    return f"{user['name']} [{user['login']}]"


def auth36_groups(groups):
    user=auth36_user()
    if not user: return groups
    # La identidad registrada procede de la sesión, no del texto de un formulario.
    out={k:[dict(r) for r in rs] for k,rs in groups.items()}
    for rows in out.values():
        for r in rows:
            if 'responsable' in r: r['responsable']=auth36_label(user)
    return out


def auth36_authorize(data,groups):
    user=auth36_user()
    if not user: return
    role, plant=user['role'],user['plant']
    kinds={k for k,rows in groups.items() if rows}
    if not kinds: return
    if role=='control': raise ValueError('Tu perfil es de consulta y auditoría; no permite modificar registros.')
    if role=='planeamiento' and kinds-{'planes'}: raise ValueError('Planeamiento solo puede guardar programación.')
    if role=='incubacion':
        if kinds-{'partidas','movimientos','transferencias','lineas','confirmaciones','conteos','parametros'}:
            raise ValueError('Esta operación requiere autorización de Administración.')
        for r in groups.get('parametros',[]):
            if r.get('clave') not in (MACHINE_EVENT,PUC_FORECAST) or (r.get('clave')==MACHINE_EVENT and json.loads(r['valor']).get('action')==CYCLE_CANCEL):
                raise ValueError('La configuración o corrección requiere Administración.')
        for r in groups.get('movimientos',[]):
            if r.get('tipo')==REVERSAL_KIND or norm(r.get('causa'))=='CORRECCION DE CARGA':
                raise ValueError('Las correcciones de carga requieren Administración.')
    if plant=='REG': return
    if kinds & {'transferencias','lineas','confirmaciones'}:
        raise ValueError('Las transferencias entre plantas requieren un operador regional autorizado.')
    parts={r['id_partida']:r for r in data['partidas']}
    parts.update({r['id_partida']:r for r in groups.get('partidas',[])})
    for kind,rows in groups.items():
        for r in rows:
            actual=r.get('planta') or r.get('id_planta')
            if kind=='conteos': actual=parts.get(r.get('id_partida'),{}).get('planta')
            if actual!=plant: raise ValueError('No tienes permiso para registrar operaciones en esta planta.')
            if kind=='movimientos' and parts.get(r.get('id_partida'),{}).get('planta')!=plant:
                raise ValueError('La partida no pertenece a tu planta autorizada.')


def perf36_record(label, started):
    elapsed=round((time.perf_counter()-started)*1000,1)
    log=st.session_state.setdefault('perf36_log',[])
    log.append((label,elapsed)); del log[:-30]


def batch_write(groups,book=None,sheet_map=None,*,precondition=None):
    if practice_active():
        data=practice_data()
        if precondition: precondition(data)
        smart_validate_write(data,groups)
        return _batch_write_unlocked(add_machine_events(data,groups),book=book,sheet_map=sheet_map)
    with smart_write_lock():
        if st.session_state.get('qa_uncertain30'):
            raise UncertainWrite('Existe una operación pendiente de verificación.')
        book=book if book is not None else workbook()
        sheet_map=sheet_map if sheet_map is not None else setup()
        groups=auth36_groups(groups)
        user=auth36_user()
        if user and user['role']=='control': raise ValueError('Tu perfil es de consulta y auditoría; no permite modificar registros.')
        if user and user['role']=='planeamiento' and any(k!='planes' and v for k,v in groups.items()):
            raise ValueError('Planeamiento solo puede guardar programación.')
        def secured(current):
            auth36_authorize(current,groups)
            if precondition: precondition(current)
        started=time.perf_counter()
        try: return qa_guarded_write(groups,book,sheet_map,secured)
        finally: perf36_record('Guardado (validación y API)',started)


def _batch_write_unlocked(groups, book=None, sheet_map=None, *, before=()):
    if practice_active():
        if book is not None or sheet_map is not None or before:
            raise RuntimeError("El modo práctica no admite conexiones de escritura reales.")
        practice_write(groups)
        return
    book = book if book is not None else workbook()
    sheet_map = sheet_map if sheet_map is not None else setup()
    physical_rows = defaultdict(list)
    for kind, rows in groups.items():
        for row in rows:
            if kind in DIRECT:
                name = DIRECT[kind]
                vals = [row.get(c, "") for c in PHYSICAL[name]]
            else:
                name = "IT5_Registro"
                key = TABLAS[kind][1][0]
                vals = [kind, row.get(key,""), row.get("planta") or row.get("id_planta") or row.get("planta_origen") or "", json.dumps(row, ensure_ascii=False, separators=(",",":"))]
            physical_rows[name].append({"values":[{"userEnteredValue":cell_value(v)} for v in vals]})
    requests = list(before)+[{"appendCells":{"sheetId":sheet_map[name].id,"rows":rows,"fields":"userEnteredValue"}} for name,rows in physical_rows.items()]
    if requests:
        try:
            with st.spinner("Guardando cambios en Google Sheets…"):
                book.batch_update({"requests":requests})
        finally:
            # Incluso si se pierde la respuesta, la escritura pudo haber llegado.
            read_sheets.clear()


@st.cache_data(ttl=90, show_spinner=False)
def read_sheets():
    return read_sheets_raw(workbook())


def read_sheets_raw(book):
    data = blank()
    names = list(PHYSICAL)
    reverse = {v:k for k,v in DIRECT.items()}
    for name, values in zip(names, batch_values(names,book=book)):
        cols = PHYSICAL[name]
        if not values or values[0] != cols:
            raise RuntimeError(f"Lectura incompleta o encabezados inesperados: {name}")
        for row in values[1:]:
            if not any(txt(v) for v in row): continue
            row = (row + [""]*len(cols))[:len(cols)]
            if name in reverse:
                data[reverse[name]].append(dict(zip(cols,row)))
            else:
                kind = row[0]
                if kind not in TABLAS or kind in DIRECT:
                    raise RuntimeError(f"Tipo de registro desconocido: {kind}")
                payload = json.loads(row[3])
                if not isinstance(payload,dict) or txt(payload.get(TABLAS[kind][1][0])) != txt(row[1]):
                    raise RuntimeError("Registro inconsistente en IT5_Registro")
                data[kind].append(fields(kind,payload))
    data["_read_at"] = stamp()
    return data


def read_fresh():
    if practice_active():
        return practice_data()
    read_sheets.clear()
    return auth36_view(apply_age_events(read_sheets()))


def require_unique(data, key, field, value):
    if any(txt(r.get(field)) == txt(value) for r in data[key]):
        raise ValueError(f"Operación {value} ya registrada. Actualiza la pantalla.")


def pending_id(k, prefix="OP"):
    key = "token_" + k
    if key not in st.session_state:
        st.session_state[key] = uid(prefix)
    return st.session_state[key]


def reset_id(k):
    st.session_state.pop("token_" + k, None)
    st.session_state["editor_version"] = st.session_state.get("editor_version", 0) + 1
    if not practice_active():
        read_sheets.clear()


def result(msg, next_view=None, report=None):
    if practice_active():
        msg = "Práctica: " + msg
        st.session_state["practice_last_action"] = msg
        next_view = None
    st.session_state["notice"] = msg
    if next_view:
        st.session_state["next_view53"] = next_view
    if report:
        st.session_state["notice_report53"] = report
    # Una autorización anterior no debe quedar activa en la siguiente operación.
    st.session_state["confirm_epoch"] = st.session_state.get("confirm_epoch", 0) + 1
    st.rerun()


def context_key(prefix, *context):
    return prefix + "_" + hashlib.sha256(repr(context).encode()).hexdigest()[:16]


def confirm_key(prefix, *context):
    return context_key(prefix, st.session_state.get("confirm_epoch", 0), *context)


def friendly_error(exc, *, reading=False):
    """No exponer secretos, rutas de equipo o respuestas internas de la API."""
    if isinstance(exc,UncertainWrite):
        st.warning('Guardado pendiente de verificar. No repitas la operación. Usa Verificar operación en la pantalla.')
        st.rerun()
        return
    if isinstance(exc,BusyWrite):
        read_sheets.clear()
        st.warning(str(exc))
        return
    message = str(exc)
    lower = message.lower()
    if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
        st.error(message, icon="⚠️")
        return
    if isinstance(exc, (zipfile.BadZipFile, ET.ParseError)):
        st.error("No pudimos leer el Excel. Abre el archivo en Excel, guárdalo como .xlsx y vuelve a subirlo.", icon="⚠️")
        return
    logging.getLogger("incubatrack").warning("Fallo de operación: %s", type(exc).__name__)
    if "429" in lower or "quota exceeded" in lower or "resource_exhausted" in lower:
        msg = "Google Sheets está temporalmente saturado. Espera un minuto y usa Actualizar datos."
    elif any(x in lower for x in ("403", "401", "permission", "credential", "secrets", "spreadsheetnotfound", "404")):
        msg = "No se pudo acceder a Google Sheets. Solicita a Control de Gestión revisar los permisos y la configuración."
    elif "encabezados" in lower or "registro inconsistente" in lower or "tipo de registro desconocido" in lower:
        msg = "La estructura de la base no coincide con la esperada. No continúes hasta que Control de Gestión la revise."
    else:
        msg = "No pudimos completar la operación. Actualiza los datos y verifica el estado antes de continuar."
    st.error(msg, icon="⚠️")
    if not reading:
        st.warning("Si estabas guardando, verifica el Kardex o la programación antes de repetir la operación. La respuesta de guardado podría no haber llegado.")



# ------------------ Kardex e inventarios, independientes de la UI ------------------
def inventory(data, cutoff=None):
    cutoff = cutoff or now().date()
    variance = defaultdict(int)
    for m in data["movimientos"]:
        d = parse_date(m.get("fecha_movimiento"))
        if d and d <= cutoff:
            variance[txt(m.get("id_partida"))] += number(m.get("variacion"))
    out = []
    for r in data["partidas"]:
        d = parse_date(r.get("fecha_ingreso"))
        if d is None or d > cutoff:
            continue
        a = dict(r)
        a["saldo"] = variance.get(txt(r.get("id_partida")), 0)
        a["cantidad_inicial"] = number(r.get("cantidad_inicial"))
        a["edad_repro"] = number(r.get("edad_repro"))
        a["dias_postura"] = storage_days(r.get("fecha_postura"), cutoff)
        out.append(a)
    return out


# Política regional de almacenamiento: días calendario desde la postura.
STORAGE_GOAL = 7
STORAGE_ACCEPTABLE = 9
STORAGE_INTERMEDIATE = 12
STORAGE_LEGEND = "Óptimo: 0–7 días · Aceptable: 8–9 · Intermedio: 10–12 · Crítico: desde 13 días."


def storage_days(posture, cutoff):
    fp = parse_date(posture)
    day = cutoff if isinstance(cutoff, date) else parse_date(cutoff)
    if isinstance(day, datetime): day = day.date()
    if not fp or not day or fp > day: return None
    return (day - fp).days


def storage_level(days):
    if days is None or days < 0: return "Sin datos"
    if days <= STORAGE_GOAL: return "Óptimo"
    if days <= STORAGE_ACCEPTABLE: return "Aceptable"
    if days <= STORAGE_INTERMEDIATE: return "Intermedio"
    return "Crítico"


def status(r, data):
    if r["saldo"] <= 0:
        return "Sin saldo" if r["saldo"] == 0 else "Saldo negativo"
    return storage_level(r["dias_postura"])


def storage_alert_totals(inv):
    totals = defaultdict(int)
    for r in inv:
        if r["saldo"] > 0:
            totals[storage_level(r.get("dias_postura"))] += r["saldo"]
    return totals


def storage_alerts(inv, *, totals=None, include_age=True):
    totals = storage_alert_totals(inv) if totals is None else totals
    if include_age and totals["Crítico"]:
        st.error(f'{fmt(totals["Crítico"])} HI en estado crítico (13 días o más). Priorizar y coordinar su evaluación con Incubación.')
    if include_age and totals["Intermedio"]:
        st.warning(f'{fmt(totals["Intermedio"])} HI en estado intermedio (10–12 días). Priorizar su programación.')
    if totals["Sin datos"]:
        st.warning(f'{fmt(totals["Sin datos"])} HI sin fecha de postura válida. Revisa los registros.')


def home_storage_cards(totals):
    """Alertas integradas en la misma cuadrícula del inicio, sin nueva sección."""
    specs = (
        ("Crítico", "critical", "13 días o más", "Priorizar y coordinar evaluación con Incubación.", '<path d="M10.3 4.5 2.8 18a1.7 1.7 0 0 0 1.5 2.5h15.4a1.7 1.7 0 0 0 1.5-2.5L13.7 4.5a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 3.5h.01"/>'),
        ("Intermedio", "intermediate", "10–12 días", "Priorizar su programación.", '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    )
    cards = []
    active = sum(bool(totals.get(level, 0)) for level, *_ in specs)
    for level, tone, age, action, path in specs:
        qty = totals.get(level, 0)
        if not qty:
            continue
        single = " storage-single" if active == 1 else ""
        cards.append(
            f'<div class="storage-card storage-{tone}{single}">'
            f'<span class="storage-symbol"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{path}</svg></span>'
            f'<div class="storage-copy"><div class="storage-label"><strong>{level}</strong><span>{age}</span></div>'
            f'<div class="storage-action">{html.escape(action)}</div></div>'
            f'<div class="storage-amount"><strong>{html.escape(fmt(qty))}</strong><span>HI</span></div></div>'
        )
    return cards


def storage_load_notice(posture, day):
    days = storage_days(posture, day)
    level = storage_level(days)
    if level in ("Intermedio", "Crítico"):
        st.warning(f'Almacenamiento al cargar: {days} días · {level}. Verifica la condición del lote con Incubación. El aviso no bloquea el registro.')
    return level


def asof_options(data, plant, wh, cutoff, kind=None):
    items = [r for r in inventory(data, cutoff) if r["planta"] == plant and r["almacen"] == wh and r["saldo"] > 0]
    if kind and kind != "Todos":
        items = [r for r in items if r["tipo_hi"] == kind]
    return sorted(items, key=lambda r: (r["fecha_postura"], r["lote"]))


def validate_deltas(data, new_rows):
    """Valida stock al corte y posterior; también rechaza cronología negativa."""
    current = {r["id_partida"]: r for r in data["partidas"]}
    moves = defaultdict(list)
    for m in data["movimientos"] + new_rows:
        moves[txt(m.get("id_partida"))].append(m)
    for rid in {txt(r["id_partida"]) for r in new_rows}:
        part = current.get(rid)
        if part is None:
            raise ValueError("Partida inexistente o no confirmada.")
        base = parse_date(part.get("fecha_ingreso"))
        by_day = defaultdict(int)
        for m in moves[rid]:
            day = parse_date(m.get("fecha_movimiento"))
            if not day or not base or day < base:
                raise ValueError("Un movimiento no puede preceder a la recepción de la partida.")
            by_day[day] += number(m.get("variacion"))
        running = 0
        for day in sorted(by_day):
            running += by_day[day]
            if running < 0:
                raise ValueError(f"El saldo de la partida {rid[-8:]} sería negativo al {day}.")


def mobile_device():
    """Detecta teléfonos/tabletas por el navegador, sin persistir sus datos.
    Si Streamlit no expone cabeceras, conserva la interfaz nativa adaptable.
    """
    try:
        headers = st.context.headers
        ua = txt(headers.get("User-Agent", ""))
        hint = txt(headers.get("Sec-CH-UA-Mobile", ""))
        return hint == "?1" or bool(re.search(r"Android|iPhone|iPad|iPod|Mobile|IEMobile", ua, re.I))
    except (AttributeError, RuntimeError, TypeError):
        return False


def mobile_chosen_lines(opts, plant, wh, code):
    """Entrada táctil alternativa a la cuadrícula editable; devuelve las mismas líneas."""
    lookup = {r["id_partida"]: r for r in opts}
    context = (plant, wh, tuple((r["id_partida"], r["saldo"]) for r in opts),
               st.session_state.get("editor_version", 0))
    selected = st.multiselect("Selecciona las partidas a utilizar", list(lookup),
        format_func=lambda rid: label_partida(lookup[rid]),
        key=confirm_key(f"touch_parts_{code}", *context))
    lines = []
    for rid in selected:
        r = lookup[rid]
        with st.container(border=True):
            st.markdown(f"**Lote {html.escape(txt(r['lote']))}** · {html.escape(txt(r['tipo_hi']))}")
            st.caption(f"Postura: {r['fecha_postura'][:16]} · Disponible: {fmt(r['saldo'])} HI")
            if r.get("ubicacion"):
                st.caption("Ubicación: " + txt(r['ubicacion']))
            qty = st.number_input("Cantidad a utilizar (HI)", min_value=0,
                max_value=int(r['saldo']), value=0, step=1,
                key=confirm_key(f"touch_qty_{code}", *context, rid))
            if qty > 0:
                lines.append({"id_partida": rid, "cantidad": int(qty), "disponible": r['saldo']})
    return lines


def chosen_lines(data, plant, wh, code):
    opts = asof_options(data, plant, wh, now().date())
    if not opts:
        st.info("No hay partidas con existencias disponibles en este almacén.")
        return []
    if mobile_device():
        return mobile_chosen_lines(opts, plant, wh, code)
    table = pd.DataFrame([{"Partida ID": r["id_partida"], "Lote": r["lote"], "Clase": r["tipo_hi"],
                           "Postura": r["fecha_postura"][:16], "Ubicación": r["ubicacion"],
                           "Disponible": r["saldo"], "A utilizar": 0} for r in opts])
    edited = st.data_editor(table, hide_index=True, use_container_width=True,
        key=confirm_key(f"editor_{code}", plant, wh, [(r["id_partida"],r["saldo"]) for r in opts], st.session_state.get("editor_version",0)), height=min(500, 90 + len(opts) * 34),
        disabled=["Partida ID", "Lote", "Clase", "Postura", "Ubicación", "Disponible"],
        column_config={"Partida ID": None,
                       "A utilizar": st.column_config.NumberColumn(min_value=0, step=1),
                       "Disponible": st.column_config.NumberColumn(format="%d")})
    return [{"id_partida": txt(row["Partida ID"]), "cantidad": number(row["A utilizar"]),
             "disponible": number(row["Disponible"])}
            for _, row in edited.iterrows() if number(row["A utilizar"]) > 0]



def display_date_short(v):
    d = parse_date(v)
    return d.strftime('%d/%m/%Y') if d else txt(v)[:10]


# Smart Loading: el borrador es independiente de los widgets y de los filtros.
def loading_options(data, plant, wh, fecha):
    rows=asof_options(data,plant,wh,fecha)
    return sorted(rows,key=lambda r:(storage_days(r.get('fecha_postura'),fecha) is None,
        -(storage_days(r.get('fecha_postura'),fecha) or 0),txt(r['lote']),txt(r['id_partida'])))


def loading_filter(rows, query, state, fecha):
    q=norm(query)
    return [r for r in rows if (not q or q in norm(r['lote']) or q in norm(r.get('granja')))
        and (state=='Todos' or storage_level(storage_days(r.get('fecha_postura'),fecha))==state)]


def loading_draft(ctx):
    # Separar explícitamente por planta, almacén, máquina, fecha y operación.
    epoch=st.session_state.get('confirm_epoch',0)
    if st.session_state.get('loading_epoch')!=epoch:
        st.session_state['loading_epoch']=epoch
        st.session_state['loading_drafts']={}
    return st.session_state.setdefault('loading_drafts',{}).setdefault(ctx,{})


def loading_limit(draft,rid,stock,capacity=None):
    other=sum(max(0,int(v)) for k,v in draft.items() if k!=rid)
    return max(0,min(int(stock),int(capacity)-other)) if capacity else max(0,int(stock))


def loading_set(ctx,rid,qty,widget=None,stock=None,capacity=None):
    draft=loading_draft(ctx); old=int(draft.get(rid,0)); qty=max(0,int(qty))
    if stock is not None:
        allowed=loading_limit(draft,rid,stock,capacity)
        # Conservar un borrador que quedó inválido por un cambio externo; solo
        # permitir reducirlo, nunca ampliarlo por encima del límite.
        if qty>allowed and qty>=old:
            if widget: st.session_state[widget]=old
            return False
    draft[rid]=qty
    if widget: st.session_state[widget]=qty
    return True


def loading_remove(ctx,rid,widget=None):
    loading_draft(ctx).pop(rid,None)
    if widget: st.session_state.pop(widget,None)


def loading_clear(ctx):
    for rid in list(loading_draft(ctx)):
        loading_remove(ctx,rid)


def loading_qty_changed(ctx,rid,key,stock=None,capacity=None):
    loading_set(ctx,rid,st.session_state[key],key,stock,capacity)


def loading_context(plant, wh, fecha, mid):
    return context_key('loading_context',plant,wh,fecha.isoformat(),mid,st.session_state.get('confirm_epoch',0))


def loading_set_page(key, page):
    st.session_state[key]=page


def loading_fill(entry, cap):
    st.session_state[entry]=int(cap)


def loading_add_quantity(ctx, rid, entry, cap, capacity=None):
    qty=number(st.session_state.get(entry))
    draft=loading_draft(ctx)
    if 0<qty<=loading_limit(draft,rid,cap,capacity) and rid not in draft:
        loading_set(ctx,rid,qty,stock=cap,capacity=capacity)


def loading_add_all(ctx,rid,cap,capacity=None):
    draft=loading_draft(ctx); qty=loading_limit(draft,rid,cap,capacity)
    if qty>0 and rid not in draft: loading_set(ctx,rid,qty,stock=cap,capacity=capacity)


def loading_review_mode(ctx, review):
    st.session_state[context_key('one_review_mode',ctx)]=bool(review)


def loading_summary(draft,lookup,fecha):
    total=sum(int(q) for q in draft.values() if q>0)
    ages=defaultdict(int); day_sum=day_volume=age_sum=age_volume=0
    for rid,q in draft.items():
        if q<=0: continue
        r=lookup.get(rid,{})
        days=storage_days(r.get('fecha_postura'),fecha)
        age=number(r.get('edad_repro'))
        ages[storage_level(days)]+=q
        if days is not None: day_sum+=q*days; day_volume+=q
        if age>0: age_sum+=q*age; age_volume+=q
    return dict(total=total,cajas=total/HI_CAJA,days=day_sum/day_volume if day_volume else None,
        age=age_sum/age_volume if age_volume else None,day_volume=day_volume,age_volume=age_volume,levels=ages)


def loading_lines(draft,lookup,fecha=None):
    lines=[]; issues=[]
    for rid,q in draft.items():
        r=lookup.get(rid)
        if not r: issues.append('Una partida seleccionada ya no tiene saldo a la fecha de carga. Retírala.'); continue
        if fecha is not None and storage_days(r.get('fecha_postura'),fecha) is None:
            issues.append(f"Lote {r['lote']}: fecha de postura inválida para este corte. Revisa la partida."); continue
        if q<=0 or q>number(r['saldo']):
            issues.append(f"Lote {r['lote']} · {display_date_short(r['fecha_postura'])}: indica entre 1 y {fmt(r['saldo'])} HI.")
            continue
        lines.append({'id_partida':rid,'cantidad':int(q),'disponible':number(r['saldo'])})
    return lines,issues


def loading_row(r,fecha,duplicate=False):
    esc=lambda x:html.escape(txt(x))
    days=storage_days(r.get('fecha_postura'),fecha); level=storage_level(days)
    tone={'Óptimo':'#094780','Aceptable':'#487da5','Intermedio':'#a75b0b','Crítico':'#b42332','Sin datos':'#667788'}[level]
    age=number(r.get('edad_repro'))
    # Solo mostrar datos de recepción adicionales cuando ayudan a distinguir partidas.
    extra=''
    if duplicate or r.get('tipo_hi') not in ('OK',''):
        extra='<small class="sl-detail">'+esc(' · '.join(x for x in (txt(r.get('tipo_hi')),display_date_short(r.get('fecha_ingreso')),txt(r.get('documento')),txt(r.get('id_partida'))[-8:] if duplicate else '') if x))+'</small>'
    return (f'<div class="sl-row"><div class="sl-lot"><b>{esc(r["lote"])}</b><small>{esc(r.get("granja") or "Sin identificar")}</small>{extra}</div>'
        f'<div><span class="sl-mobile-label">F. postura</span>{esc(display_date_short(r.get("fecha_postura")))}</div>'
        f'<div><span class="sl-mobile-label">Edad repro.</span>{age if age>0 else "—"}</div>'
        f'<div><span class="sl-mobile-label">Días alm.</span><b style="color:{tone}">{days if days is not None else "—"}</b><small style="color:{tone}">{level}</small></div>'
        f'<div class="sl-stock"><span class="sl-mobile-label">Disponible HI</span><b>{fmt(r["saldo"])}</b><small>{r["saldo"]/HI_CAJA:,.2f} cajas</small></div></div>')


def loading_inventory_card16(r, fecha, duplicate=False):
    """Read-only content in one independent HTML block, no native widget inside it."""
    esc=lambda x:html.escape(txt(x))
    days=storage_days(r.get('fecha_postura'),fecha)
    level=storage_level(days)
    tone={'Óptimo':'#094780','Aceptable':'#487da5','Intermedio':'#a75b0b','Crítico':'#b42332','Sin datos':'#667788'}[level]
    age=number(r.get('edad_repro'))
    extra=''
    if duplicate or r.get('tipo_hi') not in ('OK',''):
        details=' · '.join(x for x in (txt(r.get('tipo_hi')),display_date_short(r.get('fecha_ingreso')),txt(r.get('documento')),txt(r.get('id_partida'))[-8:] if duplicate else '') if x)
        extra=f'<div class="sl16-extra">{esc(details)}</div>'
    if r.get('unified_plan'):
        extra=f'<div class="sl16-extra">Programado pendiente: {fmt(r["plan_pending"])} HI · {esc(r.get("plan_date"))}</div>'
    return (f'<div class="sl16-info-shell"><div class="sl16-info">'
        f'<div class="sl16-lot"><span>Lote / Granja</span><b>{esc(r["lote"])}</b><small>{esc(r.get("granja") or "Sin identificar")}</small></div>'
        f'<div><span>F. postura</span><b>{esc(display_date_short(r.get("fecha_postura")))}</b></div>'
        f'<div><span>Edad repro.</span><b>{str(age)+" sem." if age>0 else "—"}</b></div>'
        f'<div><span>Días alm.</span><b style="color:{tone}">{days if days is not None else "—"}</b><small style="color:{tone}">{level}</small></div>'
        f'<div class="sl16-stock"><span>Disponible HI</span><b>{fmt(r["saldo"])}</b><small>{r["saldo"]/HI_CAJA:,.2f} cajas</small></div>'
        f'</div>{extra}</div>')


def capacity_markup(total,cap,compact=False):
    if not cap: return '<div class="ex-cap-note">Capacidad pendiente de configurar</div>'
    pct=100*total/cap; over=total>cap
    label=f'Exceso: {fmt(total-cap)} HI' if over else f'{fmt(cap-total)} HI restantes'
    if compact: label=f'{fmt(cap)} HI máx.' if not over else label
    return f'<div class="ex-cap {"ex-over" if over else ""}"><div class="ex-cap-head"><span>{"Capacidad utilizada" if not compact else "Capacidad"}</span><b>{pct:.1f}%</b></div><div class="ex-cap-track" role="progressbar" aria-label="Capacidad utilizada" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{min(100,pct):.1f}"><i style="width:{min(100,pct):.2f}%"></i></div><small>{html.escape(label)}</small></div>'


def loading_summary_markup(summary,plant_stock,valid,capacity=None):
    total=summary['total']; days=summary['days']; age=summary['age']
    avg=lambda n:f'{n:.1f}' if n is not None else '—'
    dnote=f'{summary["day_volume"]/total:.0%} con postura válida' if total and summary['day_volume']<total else ''
    anote=f'{summary["age_volume"]/total:.0%} con edad válida' if total and summary['age_volume']<total else ''
    colors={'Óptimo':'#094780','Aceptable':'#80a9cd','Intermedio':'#ed701b','Crítico':'#b42332','Sin datos':'#94a3b8'}
    bars=''.join(f'<i style="width:{q/total*100:.6f}%;background:{colors[k]}"></i>' for k,q in summary['levels'].items() if total and q)
    note=' · '.join(f'{k}: {fmt(summary["levels"][k])}' for k in colors if summary['levels'].get(k))
    composition=(f'<div class="sl-composition"><div class="sl-track" aria-label="Composición por antigüedad">{bars}</div><small>{html.escape(note)} HI</small></div>' if bars else '')
    return (f'<div class="sl-summary"><small>Total de la carga</small><strong>{fmt(total)} <em>HI</em></strong>'
        f'<div class="sl-summary-grid"><div><small>Cajas equivalentes</small><b>{summary["cajas"]:,.2f}</b></div>'
        f'<div><small>Días alm. ponderados</small><b>{avg(days)}</b><small>{dnote}</small></div>'
        f'<div><small>Edad repro. ponderada</small><b>{avg(age)} sem.</b><small>{anote}</small></div>'
        f'<div><small>Saldo de planta al corte*</small><b>{fmt(plant_stock-total) if valid else "—"}</b></div></div></div>'
        +capacity_markup(total,capacity)+composition+'<div class="sl-foot">* Saldo simulado después de cargar; no es una reserva.</div>')


def manual_load_lines(data, plant, wh, fecha, mid, plan_day=None):
    ctx=unified_context(plant,wh,fecha,mid,plan_day)
    draft=loading_draft(ctx)
    opts=unified_options(data,plant,wh,fecha,mid,plan_day)
    lookup={r['id_partida']:r for r in opts}
    capacity=machine_capacity(data,plant,mid)
    duplicates=Counter((txt(r['lote']),txt(r['fecha_postura'])[:10]) for r in opts)
    summary=loading_summary(draft,lookup,fecha)
    if capacity:
        st.markdown(capacity_markup(summary['total'],capacity),unsafe_allow_html=True)
    mobile=mobile_device()
    review=mobile and bool(st.session_state.get(context_key('one_review_mode',ctx)))
    if mobile:
        for k in (context_key('loading_search',plant,wh),context_key('loading_filter',plant,wh)):
            if k in st.session_state: st.session_state[k]=st.session_state[k]
        if review:
            st.button('← Volver al inventario',key=context_key('one_back',ctx),on_click=loading_review_mode,args=(ctx,False),use_container_width=True)
        if not review and draft:
            # Barra nativa: el botón cambia de pantalla sin escribir datos.
            keyed='key' in inspect.signature(st.container).parameters
            with st.container(**({'key':'one_review_bar'} if keyed else {})):
                st.markdown(f'<div class="one-review-copy"><small>{len(draft)} partidas en preparación</small><b>{fmt(summary["total"])} HI · {summary["cajas"]:,.2f} cajas</b></div>',unsafe_allow_html=True)
                st.button('Revisar carga →',key=context_key('one_review',ctx),type='primary',on_click=loading_review_mode,args=(ctx,True),use_container_width=True)
        left=right=st.container()
    else:
        left,right=st.columns([1.65,1],gap='medium')
    if not review:
        with left:
            st.markdown(f'<div class="sl-heading"><span class="sl-icon">{home_icon56("stock")}</span><div><b>Inventario disponible</b><small>Más antiguos primero · {len(opts)} partidas al corte</small></div></div>',unsafe_allow_html=True)
            if capacity and not draft:
                if st.button('Sugerir carga',key=context_key('ex_suggest',ctx),type='primary',use_container_width=True,help='Prepara una propuesta sin reservar ni descontar huevos.'):
                    with st.spinner('Preparando partidas compatibles…'):
                        proposal=suggested_loading(data,plant,wh,fecha,mid,plan_day,opts)
                    if proposal:
                        apply_suggested_loading(ctx,proposal,lookup)
                        if mobile: loading_review_mode(ctx,True)
                        st.rerun()
                    else: st.caption('No hay partidas aptas para sugerir. Puedes seleccionarlas manualmente.')
                st.caption('La sugerencia respeta el plan, la capacidad y el stock. Excluye HI críticos y clases distintas de OK.')
            search_col,filter_col=st.columns([1.5,1],gap='small')
            q=search_col.text_input('Buscar lote o granja',placeholder='Ej. 239',key=context_key('loading_search',plant,wh))
            state=filter_col.selectbox('Antigüedad',['Todos','Óptimo','Aceptable','Intermedio','Crítico','Sin datos'],key=context_key('loading_filter',plant,wh))
            visible=opts
            if plan_day:
                source=ui_choice('Origen de huevos',['Programados','Otros disponibles'],key=context_key('unified_source',ctx),show_label=False)
                visible=[r for r in opts if bool(r.get('unified_plan'))==(source=='Programados')]
            rows=loading_filter(visible,q,state,fecha)
            if not rows: st.info('No hay partidas con saldo que coincidan con los filtros a esta fecha.')
            else:
                page_size=7
                pages=(len(rows)+page_size-1)//page_size
                page_key=context_key('loading_page',ctx,q,state,pages)
                page=max(1,min(pages,number(st.session_state.get(page_key),1)))
                if pages>1:
                    with st.container(**({'key':'one_pager'} if 'key' in inspect.signature(st.container).parameters else {})):
                        prev,info,next_=st.columns([1,3,1],gap='small')
                        prev.button('‹',key=context_key('one_prev',page_key),disabled=page==1,on_click=loading_set_page,args=(page_key,page-1),use_container_width=True,help='Página anterior')
                        info.markdown(f'<div class="one-page-label"><b>{(page-1)*page_size+1}–{min(page*page_size,len(rows))} de {len(rows)}</b><small>Página {page} / {pages}</small></div>',unsafe_allow_html=True)
                        next_.button('›',key=context_key('one_next',page_key),disabled=page==pages,on_click=loading_set_page,args=(page_key,page+1),use_container_width=True,help='Página siguiente')
                keyed_inventory='key' in inspect.signature(st.container).parameters
                with st.container(**({'key':'loading_inventory16'} if keyed_inventory else {})):
                    for r in rows[(page-1)*page_size:page*page_size]:
                        rid=r['id_partida']; chosen=rid in draft; cap=int(r['saldo'])
                        row_key=context_key('loading_row16',ctx,rid)
                        with st.container(border=True,**({'key':row_key} if keyed_inventory else {})):
                            # Separate native blocks. The data block always precedes the action row.
                            st.markdown(loading_inventory_card16(r,fecha,duplicates[(txt(r['lote']),txt(r['fecha_postura'])[:10])]>1),unsafe_allow_html=True)
                            if chosen:
                                selected_col,remove_col=st.columns([3,1],gap='small')
                                selected_col.markdown(f'<div class="sl16-added">✓ <b>{fmt(draft[rid])} HI</b> en preparación</div>',unsafe_allow_html=True)
                                remove_col.button('Retirar',key=context_key('loading_list_remove15',ctx,rid),on_click=loading_remove,args=(ctx,rid),use_container_width=True,help='Retirar esta partida del borrador')
                            elif cap<=0:
                                st.caption('Sin saldo compatible para esta línea. Revisa existencias.')
                            elif not loading_limit(draft,rid,cap,capacity):
                                st.caption('Capacidad completa. Reduce una cantidad para agregar más HI.')
                            else:
                                limit=loading_limit(draft,rid,cap,capacity)
                                entry=context_key('loading_pick_qty',ctx,rid,limit)
                                cols_kw={'gap':'small'}
                                if 'vertical_alignment' in inspect.signature(st.columns).parameters:
                                    cols_kw['vertical_alignment']='bottom'
                                qty_col,add_col,all_col=st.columns([2.4,1.2,.8],**cols_kw)
                                qty=qty_col.number_input('HI a agregar',min_value=0,max_value=limit,value=0,step=1,key=entry,label_visibility='visible',help=f'Máximo para esta carga: {fmt(limit)} HI')
                                add_col.button('Agregar',key=context_key('loading_add',ctx,rid),disabled=qty<=0,type='primary',
                                    on_click=loading_add_quantity,args=(ctx,rid,entry,cap,capacity),use_container_width=True)
                                all_col.button('Todo',key=context_key('loading_add_all',ctx,rid),on_click=loading_add_all,args=(ctx,rid,cap,capacity),disabled=not limit,use_container_width=True,help='Agregar el saldo disponible hasta la capacidad restante')
                st.caption('Escribe la cantidad o pulsa Todo para agregar directamente (hasta la capacidad restante).')
    if mobile and not review:
        if draft: st.markdown('<div class="one-review-space" aria-hidden="true"></div>',unsafe_allow_html=True)
        return []
    with right:
        st.markdown(f'<div class="sl-heading"><span class="sl-icon">{home_icon56("confirm")}</span><div><b>Carga en preparación</b><small>{html.escape(mid)} · {len(draft)} partidas</small></div></div>',unsafe_allow_html=True)
        if not draft: st.info('Agrega partidas desde el inventario para preparar la carga.')
        else:
            st.button('Vaciar selección',key=context_key('loading_clear',ctx),on_click=loading_clear,args=(ctx,),use_container_width=True)
            for rid,old_qty in list(draft.items()):
                r=lookup.get(rid)
                cap=number(r['saldo']) if r else 0
                allowed=loading_limit(draft,rid,cap,capacity)
                upper=max(allowed,int(old_qty))
                widget=context_key('loading_qty30',ctx,rid,upper)
                with st.container(border=True):
                    if r is None:
                        st.warning('Partida sin saldo disponible a este corte. Retírala antes de confirmar.')
                        st.button('Retirar partida',key=context_key('loading_remove',ctx,rid),on_click=loading_remove,args=(ctx,rid,widget),use_container_width=True)
                        continue
                    st.markdown(loading_row(r,fecha,duplicates[(txt(r['lote']),txt(r['fecha_postura'])[:10])]>1).replace('sl-row','sl-row sl-cart-row',1),unsafe_allow_html=True)
                    if widget not in st.session_state: st.session_state[widget]=int(old_qty)
                    # Si el saldo disminuye, conservar la cantidad ingresada y bloquear la carga.
                    qty=st.number_input('HI a cargar',min_value=0,max_value=upper,step=1,key=widget,on_change=loading_qty_changed,args=(ctx,rid,widget,cap,capacity),disabled=upper==0)
                    if qty>allowed: st.error(f'Reduce esta partida a {fmt(allowed)} HI como máximo para respetar el saldo y la capacidad.')
                    actions=st.columns(2,gap='small')
                    actions[0].button('Usar todo',key=context_key('loading_all',ctx,rid),on_click=loading_set,args=(ctx,rid,allowed,widget,cap,capacity),disabled=allowed==0,use_container_width=True)
                    actions[1].button('Retirar',key=context_key('loading_remove',ctx,rid),on_click=loading_remove,args=(ctx,rid,widget),use_container_width=True)
                    st.caption(f'{qty/HI_CAJA:,.2f} cajas · Saldo de partida: {fmt(cap-qty)} HI')
        lines,issues=loading_lines(draft,lookup,fecha)
        summary=loading_summary(draft,lookup,fecha)
        stock=sum(r['saldo'] for r in inventory(data,fecha) if r['planta']==plant)
        if lines and not issues:
            try:
                preview_moves=unified_moves(data,lines,plant,wh,fecha,mid,plan_day,'PREVIEW-UNIFIED','Previsualización',preview_options=opts)
            except ValueError as exc: issues.append(str(exc))
        st.markdown(loading_summary_markup(summary,stock,not issues,capacity),unsafe_allow_html=True)
        if plan_day and draft:
            planned=sum(q for rid,q in draft.items() if rid.startswith('PLAN:') and q>0)
            st.caption(f'Según programación: {fmt(planned)} HI · Adicionales: {fmt(summary["total"]-planned)} HI')
        if issues:
            for issue in dict.fromkeys(issues): st.warning(issue)
        elif lines:
            st.caption('Cantidades dentro del saldo al corte. Se revalidará antes de guardar.')
            risk=unified_plan_risk(data,preview_moves,plant,fecha)
            if risk: st.warning(f'Esta carga podría generar {fmt(risk)} HI de faltante adicional para otras líneas pendientes. Revisa Planeamiento; no es una reserva.')
        if summary['levels'].get('Crítico') or summary['levels'].get('Intermedio'):
            st.caption('Atención: la carga incluye HI de 10 días o más. Coordina su evaluación; no bloquea el registro.')
        return [] if issues else lines


def validate_lines(lines):
    if not lines:
        raise ValueError("Selecciona al menos una cantidad mayor a cero.")
    if any(x["cantidad"] <= 0 or x["cantidad"] > x["disponible"] for x in lines):
        raise ValueError("Hay cantidades que exceden el saldo disponible.")
    if len({x["id_partida"] for x in lines}) != len(lines):
        raise ValueError("No se permite repetir una partida en la misma operación.")


def make_mov(op, part, kind, qty, d, doc, operator, machine="", transfer="", cause="", obs="", mid=""):
    return fields("movimientos", {"id_movimiento": mid or uid("MOV"), "id_operacion": op,
       "fecha_movimiento": d.isoformat() if isinstance(d, date) else d,
       "planta": part["planta"], "almacen": part["almacen"], "id_partida": part["id_partida"],
       "tipo": kind, "cantidad": qty, "variacion": qty if kind in ("INGRESO", "AJUSTE +") else -qty,
       "id_maquina": machine, "id_transferencia": transfer, "documento": doc, "responsable": operator,
       "causa": cause, "observacion": obs, "creado_en": stamp()})


def commit_consumption(kind, code, lines, plant, wh, date_op, document, operator, machine="", dest="", cause="", obs=""):
    validate_lines(lines)
    if not txt(document) or not txt(operator):
        raise ValueError("El documento y el responsable son obligatorios.")
    if date_op > now().date():
        raise ValueError("No es posible registrar operaciones con fecha futura.")
    data = read_fresh()
    operation = pending_id(code)
    require_unique(data, "movimientos", "id_operacion", operation)
    lookup = {r["id_partida"]: r for r in data["partidas"]}
    rows = []
    for item in lines:
        p = lookup.get(item["id_partida"])
        if not p or p["planta"] != plant or p["almacen"] != wh:
            raise ValueError("Una partida ya no pertenece a este almacén.")
        rows.append(make_mov(operation, p, kind, item["cantidad"], date_op, document, operator,
                             machine=machine, cause=cause, obs=obs))
    validate_deltas(data, rows)
    batch_write({"movimientos": rows})
    reset_id(code)
    if kind=='CARGA':
        st.session_state['inc_cycle_plant']=plant
        st.session_state[context_key('inc_selected',plant)]=machine
        st.session_state[context_key('inc_filter',plant)]='Todas'
        result(f'Carga registrada: {fmt(sum(x["cantidad"] for x in lines))} HI · {machine}. Stock actualizado; incubadora ocupada.', ('Confirmar','Incubadoras'), (plant,date_op))
    else:
        result(f"{kind}: {fmt(sum(x['cantidad'] for x in lines))} HI registrados en {PLANTAS[plant]}.")


# -------------------- Estilos, navegación y componentes --------------------
st.set_page_config(page_title="IncubaTrack | Don Pollo", page_icon="🥚", layout="wide", initial_sidebar_state="auto")
st.markdown("""
<style>
:root {
 --dp-blue:#094780; --dp-orange:#ed701b; --dp-bg:#fff; --dp-white:#fff;
 --dp-ink:#094780; --dp-muted:rgba(9,71,128,.77); --dp-line:rgba(9,71,128,.15);
 --dp-soft:rgba(9,71,128,.055); --dp-radius:14px;
}
[data-testid="stAppViewContainer"], [data-testid="stMain"], [data-testid="stApp"] {background:#fff;color:var(--dp-ink);color-scheme:light;}
[data-testid="stHeader"] {background:#fff;}
/* Streamlit Cloud has a fixed toolbar. Reserve space below it. */
[data-testid="stMain"] .block-container, [data-testid="stMainBlockContainer"] {max-width:1400px;padding:5.25rem clamp(1.35rem,3.2vw,3.3rem) 2rem!important;}
[data-testid="stMain"] [data-testid="stVerticalBlock"] {gap:1.05rem;}
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] {min-height:calc(100dvh - 7.25rem);}
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] > [data-testid="stElementContainer"]:has(.institutional-footer) {margin-top:auto;}
[data-testid="stSidebar"] {background:#fff;border-right:1px solid var(--dp-line);color:var(--dp-ink);color-scheme:light;}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {padding-top:1.4rem!important;padding-bottom:1.5rem;}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {gap:.64rem;}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p {color:var(--dp-ink);font-size:.84rem;}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {color:var(--dp-muted);}
[data-testid="stSidebar"] [data-baseweb="select"] > div, [data-testid="stSidebar"] input {background:#fff;color:var(--dp-ink);}
[data-testid="stSidebar"] [data-baseweb="select"] span {color:var(--dp-ink);}
[data-testid="stSidebar"] details {background:#fff;border-color:var(--dp-line);color:var(--dp-blue);}
[data-testid="stSidebar"] summary svg {color:var(--dp-blue);}
[data-testid="stSidebar"] .stButton button {min-height:2.65rem;background:#fff;color:var(--dp-blue);border:1px solid transparent;border-radius:9px;padding:.54rem .85rem;font-weight:550;box-shadow:none;}
[data-testid="stSidebar"] .stButton button p {font-size:.89rem;font-weight:550;color:inherit;}
[data-testid="stSidebar"] .stButton button:hover {background:var(--dp-soft);color:var(--dp-blue);border-color:var(--dp-line);}
[data-testid="stSidebar"] .stButton button:is([kind="primary"],[data-testid="stBaseButton-primary"]) {background:var(--dp-soft);color:var(--dp-blue);border:1px solid var(--dp-line);box-shadow:inset 3px 0 0 var(--dp-orange);}
[data-testid="stSidebar"] .stButton button:is([kind="primary"],[data-testid="stBaseButton-primary"]) p {font-weight:680;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button {justify-content:flex-start!important;text-align:left!important;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button > div {justify-content:flex-start!important;text-align:left!important;}
[data-testid="stSidebar"] hr {border-color:var(--dp-line);margin:.8rem 0;}
.brand {display:flex;align-items:center;gap:12px;padding:4px 0 16px;min-height:62px;}
.brand-mark {width:43px;height:43px;border-radius:12px;background:var(--dp-soft);border:1px solid var(--dp-line);display:grid;place-items:center;flex:none;}
.brand-mark svg {width:29px;height:29px;}
.brand-name {font-size:1.3rem;letter-spacing:-.035em;font-weight:740;color:var(--dp-blue);line-height:1.15;}
.brand-sub {font-size:.63rem;letter-spacing:.075em;color:var(--dp-muted);margin-top:5px;font-weight:650;}
.side-label {display:block;position:static;min-height:24px;padding:5px 0 4px;margin:0;line-height:1.35;font-size:.69rem;font-weight:700;letter-spacing:.105em;color:var(--dp-blue);}
.top-context {display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:8px 0 16px;border-bottom:1px solid var(--dp-line);margin:0 0 10px;min-height:36px;}
.top-context .context-name {color:var(--dp-blue);font-size:.77rem;font-weight:700;letter-spacing:.035em;}
.top-context .context-sync {font-size:.75rem;color:var(--dp-muted);display:flex;align-items:center;gap:7px;}
.sync-dot {width:7px;height:7px;border-radius:50%;background:var(--dp-orange);display:inline-block;flex:none;}
.hero {position:relative;padding:6px 0 8px;margin:0;}
.hero h1 {margin:0!important;padding:0!important;color:var(--dp-blue);font-size:clamp(1.7rem,2.6vw,2.3rem);font-weight:740;letter-spacing:-.042em;line-height:1.2;}
.hero p {margin:9px 0 0!important;color:var(--dp-muted);font-size:.92rem;line-height:1.5;}
[data-testid="stMetric"] {position:relative;overflow:hidden;background:#fff;border:1px solid var(--dp-line);border-radius:var(--dp-radius);padding:20px 22px 17px;min-height:115px;box-shadow:0 5px 18px rgba(9,71,128,.055);}
[data-testid="stMetric"]:before {content:"";position:absolute;top:0;left:0;right:0;height:3px;background:var(--dp-blue);}
[data-testid="stMetric"]:has([data-testid="stMetricLabel"] [title="Cargado del día"]):before {background:var(--dp-orange);}
[data-testid="stMetricLabel"] p {color:var(--dp-muted);font-size:.86rem;font-weight:600;}
[data-testid="stMetricValue"] {color:var(--dp-blue);font-weight:720;letter-spacing:-.045em;font-variant-numeric:tabular-nums;}
[data-testid="stMetricValue"] > div {font-size:clamp(1.85rem,2.7vw,2.5rem);}
.stButton button,.stFormSubmitButton button,.stDownloadButton button {border-radius:9px;min-height:2.65rem;font-weight:620;transition:background .14s,border-color .14s,box-shadow .14s;}
[data-testid="stMain"] button:is([kind="primary"],[data-testid="stBaseButton-primary"]) {background:var(--dp-blue);border:1px solid var(--dp-blue);color:white;box-shadow:0 3px 9px rgba(9,71,128,.12);}
[data-testid="stMain"] button:is([kind="primary"],[data-testid="stBaseButton-primary"]):hover:not(:disabled) {background:var(--dp-blue);border-color:var(--dp-blue);color:white;box-shadow:0 4px 14px rgba(9,71,128,.24);}
[data-testid="stMain"] button:is([kind="primary"],[data-testid="stBaseButton-primary"]):disabled {background:var(--dp-soft);color:var(--dp-muted);border-color:var(--dp-line);box-shadow:none;}
[data-testid="stMain"] button:is([kind="secondary"],[data-testid="stBaseButton-secondary"]), [data-testid="stMain"] [data-testid="stDownloadButton"] button {background:#fff;border-color:rgba(9,71,128,.25);color:var(--dp-blue);}
[data-testid="stMain"] button:is([kind="secondary"],[data-testid="stBaseButton-secondary"]):hover:not(:disabled), [data-testid="stMain"] [data-testid="stDownloadButton"] button:hover {background:var(--dp-soft);border-color:var(--dp-blue);}
[data-testid="stMain"] button:disabled {opacity:.7;cursor:not-allowed;}
button:focus-visible, input:focus-visible, [role="combobox"]:focus-visible {outline:2px solid var(--dp-blue)!important;outline-offset:2px;}
[data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] {gap:6px;flex-wrap:wrap;}
[data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label {background:#fff;border:1px solid var(--dp-line);border-radius:9px;padding:8px 13px;min-height:40px;}
[data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label:has(input:checked) {background:var(--dp-soft);border-color:var(--dp-blue);}
[data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label:has(input:checked) p {color:var(--dp-blue);font-weight:650;}
[data-testid="stRadio"] [role="radiogroup"] label:has(input:checked)>div:first-child {background-color:var(--dp-blue);border-color:var(--dp-blue);}
[data-testid="stCheckbox"] label:has(input:checked)>div:first-child {background-color:var(--dp-blue);border-color:var(--dp-blue);}
[data-testid="stMain"] [data-baseweb="input"], [data-testid="stMain"] [data-baseweb="select"] > div, [data-testid="stSidebar"] [data-baseweb="input"], [data-testid="stSidebar"] [data-baseweb="select"] > div, [data-testid="stMain"] [data-baseweb="textarea"], [data-testid="stDateInput"] input, [data-testid="stNumberInput"] input {background:#fff;border-color:var(--dp-line);border-radius:9px;color:var(--dp-blue);}
[data-testid="stDataFrame"] {border:1px solid var(--dp-line);border-radius:11px;overflow:hidden;}
[data-testid="stFileUploaderDropzone"] {background:#fff;border:1px dashed rgba(9,71,128,.4);border-radius:12px;padding:18px;min-height:90px;}
[data-testid="stMain"] h2,[data-testid="stMain"] h3 {color:var(--dp-blue);letter-spacing:-.025em;font-weight:680;}
[data-testid="stMain"] h2 {font-size:1.38rem;}
[data-testid="stMain"] h3 {font-size:1.18rem;}
[data-testid="stMain"] [data-testid="stWidgetLabel"] p {font-weight:600;color:var(--dp-blue);font-size:.85rem;}
[data-testid="stMain"] [data-testid="stCaptionContainer"] {color:var(--dp-muted);}
[data-testid="stMain"] [data-baseweb="tab-list"] {gap:12px;flex-wrap:wrap;}
[data-testid="stMain"] [data-baseweb="tab"] {font-weight:600;color:var(--dp-muted);}
[data-testid="stMain"] [data-baseweb="tab"][aria-selected="true"] {color:var(--dp-blue);}
[data-testid="stMain"] [data-baseweb="tab-highlight"] {background:var(--dp-orange);height:2px;}
[data-testid="stAlert"] {border-radius:10px;}
[data-testid="stExpander"] details {border-radius:10px;border-color:var(--dp-line);background:#fff;}
.empty-state {border:1px solid var(--dp-line);border-radius:var(--dp-radius);background:#fff;padding:22px 24px;display:flex;align-items:center;gap:16px;text-align:left;margin:8px 0;}
.empty-icon {width:40px;height:40px;border-radius:11px;background:var(--dp-soft);display:grid;place-items:center;color:var(--dp-blue);font-size:1.25rem;flex:none;}
.empty-state strong {color:var(--dp-blue);font-size:.95rem;font-weight:680;}
.empty-state p {color:var(--dp-muted);font-size:.85rem;margin:5px 0 0;line-height:1.5;}
.report-total {display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;background:#fff;color:var(--dp-blue);border:1px solid var(--dp-line);border-left:3px solid var(--dp-orange);border-radius:10px;padding:15px 18px;font-variant-numeric:tabular-nums;}
.report-total span {font-size:.76rem;letter-spacing:.08em;font-weight:650;color:var(--dp-muted);}
.report-total strong {color:var(--dp-blue);}
.workflow-label {font-size:.73rem;color:var(--dp-muted);letter-spacing:.08em;font-weight:650;text-transform:uppercase;margin:8px 0 2px;}
.flow-step{display:flex;align-items:center;gap:12px;margin:6px 0 2px;padding:12px 0;border-top:1px solid var(--dp-line);}
.flow-step>span{display:grid;place-items:center;background:var(--dp-soft);color:var(--dp-blue);width:34px;height:34px;border-radius:9px;font-size:.8rem;font-weight:680;flex:none;}
.flow-step strong{display:block;color:var(--dp-blue);font-size:.95rem;line-height:1.25;}
.flow-step small{display:block;color:var(--dp-muted);font-size:.82rem;margin-top:3px;}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]>div, [data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"][style*="border"], [data-testid="stMain"] [data-testid="stVerticalBlock"][style*="border"] {border-radius:var(--dp-radius);border-color:var(--dp-line);background:#fff;}
.quick-action {display:flex;align-items:center;gap:12px;margin:5px 0 10px;min-height:57px;}
.quick-action .qa-icon {width:43px;height:43px;display:grid;place-items:center;flex:none;border-radius:11px;background:var(--dp-soft);color:var(--dp-blue);}
.quick-action .qa-icon svg {width:23px;height:23px;}
.quick-action.qa-confirm .qa-icon {color:var(--dp-orange);background:rgba(237,112,27,.09);}
.quick-action .qa-title {color:var(--dp-blue);font-size:1rem;font-weight:680;line-height:1.35;}
.quick-action .qa-caption {color:var(--dp-muted);font-size:.81rem;line-height:1.45;margin-top:4px;}
.institutional-footer {text-align:center;border-top:1px solid var(--dp-line);padding:22px 8px 4px;margin-top:22px;color:var(--dp-blue);font-size:.81rem;line-height:1.5;}
.institutional-footer::before {content:"";display:block;width:28px;height:3px;background:var(--dp-orange);border-radius:3px;margin:0 auto 11px;}
.institutional-footer strong {font-weight:650;}
.institutional-footer small {display:block;margin-top:5px;font-size:.72rem;color:var(--dp-muted);}
@media(max-width:900px){[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"]{padding:5.1rem 1.2rem 1.5rem!important}.hero h1{font-size:1.75rem}[data-testid="stMetric"]{min-height:100px;padding:15px}.report-total{padding:12px}.top-context{gap:8px}.empty-state{padding:17px}.institutional-footer{margin-top:12px}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}

/* Studio UI: white canvas, two corporate accents, native Streamlit actions. */
[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"]{padding-top:5.75rem!important;max-width:1530px;}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"]{padding-top:2.2rem!important;}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.72rem;}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"]:has(.side-label){min-height:24px;overflow:visible;}
[data-testid="stSidebar"] [data-testid="stElementContainer"]:has(.side-label){min-height:24px;flex-shrink:0;}
.brand{padding:4px 0 15px;min-height:65px;}
.brand-mark{background:var(--dp-blue);border:none;width:44px;height:44px;box-shadow:0 5px 13px rgba(9,71,128,.15);}
.brand-name{font-size:1.32rem;}
.side-label{font-size:.68rem;line-height:1.5;padding:4px 0 5px;letter-spacing:.09em;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button{min-height:44px;justify-content:flex-start!important;padding:.55rem .85rem;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button>div{justify-content:flex-start!important;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button p{text-align:left;}
[data-testid="stSidebar"] .stButton button:is([kind="primary"],[data-testid="stBaseButton-primary"]){background:rgba(9,71,128,.075);border-color:transparent;box-shadow:inset 3px 0 var(--dp-orange);}
.top-context{padding:10px 0 15px;margin:0 0 6px;}
.hero h1{font-weight:720;font-size:clamp(1.65rem,2.6vw,2.25rem);}
.home-heading{padding:4px 0 6px;}
.home-heading .eyebrow{font-size:.69rem;font-weight:700;letter-spacing:.11em;color:var(--dp-blue);display:flex;align-items:center;gap:8px;margin-bottom:9px;}
.home-heading .eyebrow:before{content:"";width:19px;height:3px;background:var(--dp-orange);border-radius:8px;}
.home-heading h1{color:var(--dp-blue);font-size:clamp(1.75rem,2.7vw,2.35rem);line-height:1.17;letter-spacing:-.045em;font-weight:740;margin:0!important;padding:0!important;}
.home-heading p{font-size:.91rem;color:var(--dp-muted);margin:9px 0 0!important;}
.kpi-tile{position:relative;isolation:isolate;overflow:hidden;min-height:147px;box-sizing:border-box;background:#fff;border:1px solid var(--dp-line);border-radius:16px;padding:19px 20px 17px;box-shadow:0 5px 18px rgba(9,71,128,.055);transition:transform .18s ease,box-shadow .18s ease;}
.kpi-tile:hover{transform:translateY(-2px);box-shadow:0 8px 24px rgba(9,71,128,.10);}
.kpi-tile:after{content:"";position:absolute;z-index:-1;width:145px;height:145px;border:22px solid rgba(9,71,128,.045);border-radius:50%;right:-71px;bottom:-84px;pointer-events:none;}
.kpi-tile.kpi-main{background:var(--dp-blue);border-color:var(--dp-blue);color:#fff;box-shadow:0 8px 20px rgba(9,71,128,.16);}
.kpi-main:after{border-color:rgba(255,255,255,.09);width:170px;height:170px;right:-75px;bottom:-94px;}
.kpi-top{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:11px;}
.kpi-label{color:var(--dp-blue);font-size:.84rem;font-weight:650;line-height:1.3;}
.kpi-symbol{display:grid;place-items:center;flex:none;width:36px;height:36px;border-radius:10px;background:rgba(9,71,128,.07);color:var(--dp-blue);}
.kpi-symbol svg{width:21px;height:21px;}
.kpi-main .kpi-symbol{background:rgba(255,255,255,.13);color:white;}
.kpi-accent .kpi-symbol{background:rgba(237,112,27,.11);color:var(--dp-orange);}
.kpi-accent{border-top:3px solid var(--dp-orange);padding-top:17px;}
.kpi-value{font-size:clamp(1.65rem,2.6vw,2.5rem);font-weight:740;line-height:1.12;letter-spacing:-.045em;font-variant-numeric:tabular-nums;color:var(--dp-blue);overflow-wrap:anywhere;}
.kpi-note{font-size:.75rem;color:var(--dp-muted);margin-top:8px;line-height:1.35;}
.kpi-main .kpi-label,.kpi-main .kpi-value,.kpi-main .kpi-note{color:#fff;}
.kpi-main .kpi-note{opacity:.85;}
.section-line{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:10px 0 0;}
.section-line h2{margin:0!important;padding:0!important;font-size:1.19rem!important;}
.section-line span{color:var(--dp-muted);font-size:.75rem;}
.quick-action{min-height:76px;align-items:flex-start;margin:2px 0 9px;}
.quick-action .qa-icon{width:44px;height:44px;border-radius:12px;}
.quick-action .qa-title{font-size:1rem;}
.quick-action .qa-caption{font-size:.81rem;}
[data-testid="stMain"] [class*="st-key-home_action_"]{border-radius:16px!important;border-color:var(--dp-line)!important;background:white!important;box-shadow:0 4px 15px rgba(9,71,128,.045);}
[data-testid="stMain"] [class*="st-key-home_action_"] button{min-height:43px;}
[data-testid="stMain"] [class*="st-key-home_action_confirm"] button:not(:disabled){border-color:rgba(237,112,27,.65);}
.activity-panel{display:flex;align-items:center;gap:16px;flex-wrap:wrap;background:#fff;border:1px solid var(--dp-line);border-radius:15px;padding:18px 20px;}
.activity-panel .activity-icon{flex:none;display:grid;place-items:center;width:42px;height:42px;color:var(--dp-blue);background:var(--dp-soft);border-radius:12px;}
.activity-panel .activity-icon svg{width:23px;height:23px;}
.activity-copy{flex:1;min-width:180px;}
.activity-copy strong{display:block;color:var(--dp-blue);font-size:.94rem;}
.activity-copy small{display:block;color:var(--dp-muted);font-size:.79rem;margin-top:5px;line-height:1.45;}
.activity-value{font-weight:700;color:var(--dp-blue);font-size:1.35rem;letter-spacing:-.035em;}
.activity-track{height:7px;background:rgba(9,71,128,.08);border-radius:20px;overflow:hidden;margin-top:9px;}
.activity-track>div{height:100%;border-radius:20px;background:var(--dp-orange);}
.institutional-footer{padding:22px 8px 7px;margin-top:25px;text-align:center;font-size:.82rem;}
.institutional-footer small{font-size:.73rem;}
@media(max-width:900px){[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"]{padding-top:5.5rem!important;}.kpi-tile{padding:15px;min-height:133px}.kpi-accent{padding-top:13px}.kpi-value{font-size:1.9rem}.quick-action{min-height:65px}.section-line{flex-wrap:wrap}.activity-panel{padding:15px;gap:12px;}}
@media(max-width:600px){.kpi-tile{min-height:118px}.activity-copy{min-width:125px}.top-context{padding-bottom:11px}.home-heading h1{font-size:1.65rem}}

[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has([class*="st-key-home_action_"]), [data-testid="stMain"] [data-testid="stVerticalBlock"][style*="border"]:has([class*="st-key-home_action_"]){border-radius:16px!important;background:#fff!important;box-shadow:0 4px 15px rgba(9,71,128,.045);}
[data-testid="stMain"] [class*="st-key-home_action_"]{border:none!important;box-shadow:none!important;background:transparent!important;}

/* Enterprise 6.0: calm white surface, consistent hierarchy and focus. */
:root{--dp-line:rgba(9,71,128,.13);--dp-soft:rgba(9,71,128,.045);--dp-muted:rgba(9,71,128,.82);}
[data-testid="stAppViewContainer"],[data-testid="stMain"],[data-testid="stSidebar"],[data-testid="stHeader"]{background:#fff!important;}
[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"]{padding-top:6rem!important;max-width:1500px;}
[data-testid="stMain"] [data-testid="stVerticalBlock"]{gap:1.1rem;}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"]{padding-top:2.5rem!important;}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.6rem;}
[data-testid="stSidebar"] [data-testid="stElementContainer"]:has(.side-label){min-height:31px!important;margin-bottom:2px;}
.side-label{padding:7px 0 6px;line-height:1.45;min-height:29px;}
.brand{min-height:74px;padding-bottom:18px;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button{min-height:43px;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button:is([kind="primary"],[data-testid="stBaseButton-primary"]){background:#094780!important;color:white!important;box-shadow:inset 3px 0 #ed701b;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button:is([kind="primary"],[data-testid="stBaseButton-primary"]) *{color:white!important;}
[data-testid="stSidebar"] [class*="st-key-nav54_"] button:focus-visible{outline-offset:3px;}
.home-heading{padding:8px 0 12px;}
.kpi-tile{min-height:148px;padding:18px 20px;border-radius:15px;}
.kpi-top{margin-bottom:11px;}.kpi-symbol{width:39px;height:39px;}.kpi-value{letter-spacing:-.045em;}
.kpi-tile:not(.kpi-main){box-shadow:0 3px 12px rgba(9,71,128,.065);}
.kpi-main{background:linear-gradient(120deg,#094780 0%,#094780 78%,#0c528d 100%)!important;}
.kpi-accent{border-top:3px solid #ed701b;}
.activity-panel{padding:19px 20px;min-height:176px;box-sizing:border-box;}
.activity-track{height:8px;}.activity-value{font-size:1.6rem;}
.region-panel{border:1px solid var(--dp-line);border-radius:15px;padding:19px 20px;min-height:176px;box-sizing:border-box;box-shadow:0 3px 12px rgba(9,71,128,.04);}
.region-panel h3{margin:0!important;padding:0!important;font-size:1rem!important;}
.region-panel .region-caption{font-size:.74rem;color:var(--dp-muted);margin:5px 0 12px;}
.region-row{display:grid;grid-template-columns:minmax(70px,1fr) minmax(42px,1.7fr) minmax(66px,auto);gap:12px;align-items:center;margin:12px 0;font-size:.8rem;}
.region-row strong{text-align:right;font-variant-numeric:tabular-nums;font-weight:650;}
.region-track{height:7px;border-radius:10px;background:var(--dp-soft);overflow:hidden;}
.region-track>span{display:block;height:100%;background:var(--dp-blue);border-radius:10px;}
.region-track>span.negative{background:var(--dp-orange);}
.import-steps{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:14px 16px;border:1px solid var(--dp-line);border-radius:13px;margin:3px 0 8px;}
.import-step{display:flex;align-items:center;gap:8px;color:var(--dp-muted);font-size:.83rem;font-weight:550;}
.import-step i{font-style:normal;width:27px;height:27px;border-radius:50%;display:grid;place-items:center;background:var(--dp-soft);color:var(--dp-blue);font-weight:650;}
.import-step.current{color:var(--dp-blue);font-weight:700;}.import-step.current i{background:var(--dp-blue);color:white;}
.import-step.done i{background:rgba(237,112,27,.13);color:var(--dp-blue);}
.import-connector{height:1px;min-width:12px;flex:1;background:var(--dp-line);}
.file-intro{display:flex;align-items:center;gap:13px;padding:15px 18px 5px;}
.file-intro .qa-icon{background:var(--dp-soft);width:42px;height:42px;border-radius:10px;display:grid;place-items:center;flex:none;}
.file-intro svg{width:23px;height:23px;}.file-intro strong{display:block;font-size:.95rem;}.file-intro small{display:block;color:var(--dp-muted);margin-top:4px;}
[data-testid="stFileUploaderDropzone"]{min-height:105px;border:1px dashed rgba(9,71,128,.38);border-radius:13px;padding:20px;background:#fff;}
[data-testid="stFileUploaderDropzone"]:hover{border-color:#094780;background:rgba(9,71,128,.025);}
[data-testid="stFileUploaderDropzone"] button{border:1px solid #094780;color:#094780;border-radius:9px;}
[data-testid="stToast"]{background:#fff!important;color:#094780!important;border:1px solid var(--dp-line);border-left:4px solid #ed701b;border-radius:12px;box-shadow:0 8px 24px rgba(9,71,128,.13);}
.receipt-note{padding:13px 15px;border-left:3px solid #ed701b;border-radius:10px;background:var(--dp-soft);font-size:.86rem;line-height:1.5;color:#094780;}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.quick-action){transition:box-shadow .16s,border-color .16s;}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.quick-action):hover{box-shadow:0 6px 20px rgba(9,71,128,.075);}
.institutional-footer{padding-top:21px;margin-top:24px;}
@media(max-width:900px){[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"]{padding-top:5.75rem!important;}.region-row{gap:8px;}.kpi-tile{min-height:132px;padding:15px;}}
@media(max-width:600px){.import-steps{gap:6px;padding:12px 9px;}.import-step{font-size:.75rem;gap:5px;}.import-step i{width:23px;height:23px;}.import-connector{min-width:6px;}.region-panel{padding:15px;}.activity-panel{padding:15px;}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important;}.kpi-tile:hover{transform:none;}}


/* 6.1 — dashboard grid: a common spacing scale, aligned rows and equal-height cards. */
.home-dashboard {--home-gap:20px; --home-pad:22px; container-type:inline-size; width:100%;}
.home-grid {display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:var(--home-gap);align-items:stretch;width:100%;}
.home-grid > .kpi-tile {grid-column:span 2;display:flex;flex-direction:column;min-width:0;min-height:166px;height:100%;padding:var(--home-pad);border-radius:15px;border-top-width:1px;}
.home-grid > .kpi-accent {border-top:1px solid var(--dp-line);}
.home-grid > .kpi-accent::before {content:"";position:absolute;inset:0 0 auto;height:3px;background:var(--dp-orange);pointer-events:none;}
.home-grid .kpi-top {min-height:40px;margin-bottom:12px;}
.home-grid .kpi-value {line-height:1.12; margin:0 0 8px;}
.home-grid .kpi-note {margin-top:auto;line-height:1.4;}
.home-grid > .activity-panel,.home-grid > .region-panel {grid-column:span 3;height:100%;min-height:192px;min-width:0;padding:var(--home-pad);border-radius:15px;box-shadow:0 3px 12px rgba(9,71,128,.04);}
.home-grid .activity-panel {display:flex;flex-direction:column;align-items:stretch;justify-content:flex-start;gap:15px;flex-wrap:nowrap;}
.home-grid .activity-head {display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:42px;}
.home-grid .activity-head .activity-icon {width:38px;height:38px;}
.home-grid .activity-title {flex:1;min-width:0;font-size:1rem;font-weight:680;line-height:1.35;color:var(--dp-blue);}
.home-grid .activity-copy {min-width:0;flex:1;display:flex;flex-direction:column;justify-content:center;}
.home-grid .activity-copy small {margin:0;line-height:1.45;}
.home-grid .activity-value {flex:none;font-size:1.45rem;}
.home-grid .activity-track {margin-top:12px;}
.home-grid .region-panel {display:flex;flex-direction:column;}
.panel-section-head{display:flex;align-items:flex-start;gap:12px;min-height:40px;}
.panel-section-icon{width:38px;height:38px;border-radius:12px;background:var(--dp-soft);display:grid;place-items:center;flex:none;color:var(--dp-blue);}
.panel-section-icon svg{width:21px;height:21px;}
.panel-section-copy{min-width:0;flex:1 1 0;}
.panel-section-copy h3{line-height:1.35;min-height:24px;margin:0!important;}
.panel-section-copy .region-caption{margin:3px 0 0;}
.home-grid .region-panel h3 {line-height:1.35;min-height:24px;}
.home-grid .region-panel .region-caption {margin:4px 0 12px;}
.home-grid .region-rows {display:flex;flex-direction:column;justify-content:space-between;flex:1;gap:12px;margin-top:10px;}
.home-grid .region-row {margin:0;grid-template-columns:minmax(65px,1fr) minmax(24px,1.6fr) minmax(54px,auto);gap:10px;}
.home-dashboard .kpi-tile:hover {transform:none;box-shadow:0 6px 18px rgba(9,71,128,.09);}
.home-actions-title {margin:7px 0 0;min-height:28px;}
.home-actions-title h2 {line-height:1.45;}
/* Match the HTML grid to Streamlit's native, clickable action cards. */
[data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"] {container-type:inline-size;}
[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) {gap:20px!important;align-items:stretch!important;flex-wrap:wrap!important;}
[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) > [data-testid="stColumn"] {flex:1 1 0!important;width:0!important;min-width:0!important;display:flex;flex-direction:column;}
[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) > [data-testid="stVerticalBlock"] {height:100%;gap:0;}
[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlockBorderWrapper"]:has(.quick-action) {height:100%;border:1px solid var(--dp-line)!important;border-radius:15px!important;background:white!important;}
[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [class*="st-key-home_card61_"] {height:100%;border-radius:15px!important;background:white!important;}
[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlock"]:has(> [data-testid="stElementContainer"] .quick-action) {height:100%;display:flex;flex-direction:column;gap:14px;}
[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stElementContainer"]:has([class*="st-key-home_action_"]),[data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stElementContainer"]:has(.stButton) {margin-top:auto;}
[data-testid="stMain"] .quick-action {min-height:76px;margin:0;align-items:flex-start;}
[data-testid="stMain"] .quick-action .qa-caption {line-height:1.45;}
[data-testid="stMain"] [class*="st-key-home_action_"] button {min-height:44px;width:100%;}
@container (max-width:650px) {
 .home-grid {grid-template-columns:minmax(0,1fr);gap:14px;}
 .home-grid > .kpi-tile,.home-grid > .activity-panel,.home-grid > .region-panel {grid-column:1;min-height:0;padding:18px;}
 .home-grid .activity-panel,.home-grid .region-panel {min-height:150px;}
}
@container (max-width:650px){
 [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) {gap:14px!important;}
 [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) > [data-testid="stColumn"] {flex:1 1 100%!important;width:100%!important;}
}


/* Compatibilidad móvil: no altera la presentación de escritorio. */
@media (max-width: 900px) {
  [data-testid="stMain"] .block-container,
  [data-testid="stMainBlockContainer"] {
    padding: max(4.65rem, calc(env(safe-area-inset-top, 0px) + 3.8rem)) max(16px, env(safe-area-inset-right, 0px)) max(28px, env(safe-area-inset-bottom, 0px)) max(16px, env(safe-area-inset-left, 0px)) !important;
    width: 100%; box-sizing: border-box; min-width: 0;
  }
  [data-testid="stMain"] [data-testid="stVerticalBlock"],
  [data-testid="stMain"] [data-testid="stElementContainer"],
  [data-testid="stMain"] [data-testid="stColumn"] {min-width:0;max-width:100%;}
  [data-testid="stMain"] [data-testid="stHorizontalBlock"] {flex-wrap:wrap!important;gap:14px!important;}
  [data-testid="stMain"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"],
  [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) > [data-testid="stColumn"] {width:100%!important;flex:1 1 100%!important;min-width:0!important;}
  [data-testid="stMain"] [data-testid="stColumn"] > [data-testid="stVerticalBlock"] {height:auto;}
  [data-testid="stSidebar"] {max-width:calc(100vw - 32px)!important;}
  [data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {padding-bottom:calc(1.5rem + env(safe-area-inset-bottom, 0px));}
  [data-testid="stSidebar"] button, [data-testid="stMain"] button {min-height:44px;}
  [data-testid="stMain"] .stButton button,
  [data-testid="stMain"] .stFormSubmitButton button,
  [data-testid="stMain"] .stDownloadButton button {width:100%;white-space:normal;line-height:1.35;padding:.65rem .85rem;}
  [data-testid="stMain"] [data-testid="stButton"],
  [data-testid="stMain"] [data-testid="stDownloadButton"],
  [data-testid="stMain"] [data-testid="stFormSubmitButton"] {width:100%;max-width:100%;}
  [data-testid="stMain"] input, [data-testid="stMain"] textarea,
  [data-testid="stSidebar"] input, [data-testid="stSidebar"] textarea,
  [data-baseweb="select"] input {font-size:16px!important;}
  [data-testid="stMain"] [data-baseweb="select"] > div,
  [data-testid="stMain"] [data-baseweb="input"],
  [data-testid="stSidebar"] [data-baseweb="select"] > div,
  [data-testid="stSidebar"] [data-baseweb="input"] {min-height:44px;}
  [data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label,
  [data-testid="stMain"] [data-testid="stCheckbox"] label {min-height:44px;white-space:normal;}
  [data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] {gap:8px;}
  [data-testid="stMain"] [data-baseweb="tab-list"] {flex-wrap:nowrap!important;overflow-x:auto;gap:4px;max-width:100%;}
  [data-testid="stMain"] [data-baseweb="tab"] {flex:0 0 auto;min-height:44px;white-space:nowrap;}
  [data-testid="stMain"] [data-testid="stFileUploaderDropzone"] {display:flex;flex-direction:column;align-items:stretch;gap:12px;padding:15px;min-width:0;}
  [data-testid="stFileUploaderDropzone"] button {width:100%;min-height:44px;}
  [data-testid="stFileUploaderDropzoneInstructions"] {min-width:0;overflow-wrap:anywhere;}
  [data-testid="stFileUploaderFileName"] {white-space:normal;overflow-wrap:anywhere;}
  [data-testid="stMain"] [data-testid="stDataFrame"],
  [data-testid="stMain"] [data-testid="stDataEditor"] {max-width:100%;min-width:0;}
  [data-testid="stMain"] [data-testid="stAlert"] {overflow-wrap:anywhere;}
  .top-context {padding:6px 0 12px;gap:5px;margin-bottom:0;}
  .top-context .context-sync {font-size:.71rem;}
  .home-heading {padding:4px 0 6px;}
  .home-heading h1,.hero h1 {font-size:clamp(1.6rem,5.5vw,2rem);overflow-wrap:anywhere;}
  .home-grid {grid-template-columns:minmax(0,1fr);gap:14px;}
  .home-grid > .kpi-tile,.home-grid > .activity-panel,.home-grid > .region-panel {grid-column:1;min-width:0;min-height:0;height:auto;padding:18px;}
  .home-grid .kpi-top {min-height:36px;margin-bottom:9px;}
  .home-grid .activity-panel,.home-grid .region-panel {min-height:150px;}
  .home-grid .activity-head {gap:9px;}
  .home-grid .activity-title {overflow-wrap:anywhere;}
  .home-grid .region-row {grid-template-columns:minmax(64px,1fr) minmax(18px,1.5fr) minmax(54px,auto);gap:8px;}
  [data-testid="stMain"] .quick-action {min-height:0;}
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlock"]:has(> [data-testid="stElementContainer"] .quick-action) {height:auto;gap:12px;}
  .section-line {gap:4px;}
  .report-total {gap:8px;padding:12px;}
  .empty-state {align-items:flex-start;gap:12px;padding:15px;}
  .empty-state > div:last-child,.file-intro > div,.quick-action > div {min-width:0;overflow-wrap:anywhere;}
  .file-intro {padding:10px 0 4px;}
  .import-steps {flex-wrap:nowrap;gap:5px;padding:12px 8px;}
  .import-step {flex-direction:column;gap:4px;font-size:.74rem;white-space:nowrap;}
  .import-connector {min-width:4px;align-self:flex-start;margin-top:13px;}
  .institutional-footer {font-size:.75rem;padding:17px 0 7px;overflow-wrap:anywhere;}
}
@media (max-width: 360px) {
  [data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"] {padding-left:12px!important;padding-right:12px!important;}
  .home-grid > .kpi-tile,.home-grid > .activity-panel,.home-grid > .region-panel {padding:14px;}
  .home-grid .activity-value {font-size:1.2rem;}
  .import-step {font-size:.69rem;}
}
@media (hover: none) and (pointer: coarse) {
  .kpi-tile:hover {transform:none;}
}
/* Reporte táctil: las mismas seis columnas, con scroll propio y encabezado fijo. */
.touch-report {max-width:100%;overflow:auto;max-height:65dvh;border:1px solid var(--dp-line);border-radius:11px;overscroll-behavior-inline:contain;}
.touch-report table {border-collapse:separate;border-spacing:0;width:100%;min-width:610px;font-size:.86rem;font-variant-numeric:tabular-nums;}
.touch-report th,.touch-report td {padding:12px 10px;white-space:nowrap;border-bottom:1px solid var(--dp-line);text-align:right;background:#fff;color:var(--dp-blue);}
.touch-report th {position:sticky;top:0;z-index:2;background:#094780;color:#fff;font-weight:650;}
.touch-report td:first-child,.touch-report th:first-child {position:sticky;left:0;text-align:left;box-shadow:1px 0 0 var(--dp-line);}
.touch-report td:first-child {z-index:1;}
.touch-report th:first-child {z-index:3;}


/* Mobile refinement: natural document flow, independent of Streamlit wrapper version. */
@media (max-width: 900px) {
  [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .quick-action) {
    gap:20px!important; align-items:flex-start!important;
  }
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action),
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) > [data-testid="stVerticalBlock"],
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlockBorderWrapper"]:has(.quick-action),
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [class*="st-key-home_card61_"],
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlock"]:has(.quick-action) {
    height:auto!important; min-height:0!important; max-height:none!important; flex-shrink:0!important;
  }
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) [data-testid="stVerticalBlock"]:has(> :is([data-testid="stElementContainer"], .element-container) .quick-action) {
    display:flex!important; flex-direction:column!important; justify-content:flex-start!important; gap:16px!important;
  }
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) :is([data-testid="stElementContainer"], .element-container, [data-testid="stMarkdown"], [data-testid="stMarkdownContainer"]):has(.quick-action) {
    height:auto!important; min-height:0!important; max-height:none!important; flex:0 0 auto!important; overflow:visible!important; margin:0!important;
  }
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) :is([data-testid="stElementContainer"], .element-container):has(:is(.stButton,[data-testid="stButton"],[class*="st-key-home_action_"])),
  [data-testid="stMain"] [data-testid="stColumn"]:has(.quick-action) :is([data-testid="stButton"], [class*="st-key-home_action_"]) {
    margin-top:0!important; margin-bottom:0!important; height:auto!important; flex:0 0 auto!important; position:relative!important; inset:auto!important;
  }
  [data-testid="stMain"] .quick-action {
    display:flex!important; height:auto!important; min-height:0!important; align-items:flex-start;
    margin:0!important; padding:0 0 14px!important; gap:12px; box-sizing:border-box;
  }
  [data-testid="stMain"] .quick-action > div {flex:1 1 0; min-width:0;}
  [data-testid="stMain"] .quick-action .qa-title {line-height:1.4;}
  [data-testid="stMain"] .quick-action .qa-caption {line-height:1.55; margin-top:6px; overflow-wrap:break-word;}
  [data-testid="stMain"] [class*="st-key-home_action_"] button {min-height:48px!important; padding:12px 14px!important; height:auto!important;}
  [data-testid="stMain"] .home-actions-title {min-height:0; margin:12px 0 5px; gap:8px;}
  [data-testid="stMain"] .section-line h2 {line-height:1.4;}
  /* Other operational pages: avoid clipping long labels and touch controls. */
  [data-testid="stMain"] [data-testid="stWidgetLabel"] {height:auto!important; min-height:0; white-space:normal;}
  [data-testid="stMain"] [data-testid="stWidgetLabel"] p,
  [data-testid="stMain"] [data-testid="stCaptionContainer"],
  [data-testid="stMain"] [data-testid="stAlert"] p,
  [data-testid="stMain"] [data-testid="stCheckbox"] label p {overflow-wrap:anywhere; white-space:normal; line-height:1.5;}
  [data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label {max-width:100%; min-width:0;}
  [data-testid="stMain"] [data-testid="stRadio"] [role="radiogroup"] label p {white-space:normal; overflow-wrap:anywhere;}
  [data-testid="stMain"] [data-testid="stForm"] {min-width:0; max-width:100%;}
  [data-testid="stMain"] [data-testid="stExpander"] summary {min-height:44px; white-space:normal;}
  [data-testid="stMain"] [data-testid="stFileUploader"] {min-width:0; max-width:100%;}
  [data-testid="stMain"] [data-testid="stFileUploaderDropzoneInstructions"] {max-width:100%; white-space:normal;}
  [data-testid="stMain"] [data-baseweb="tab-list"], .touch-report { -webkit-overflow-scrolling:touch; }
  .touch-report {width:100%; max-height:65vh; max-height:65dvh;}
  [data-testid="stToast"] {max-width:calc(100vw - 32px)!important; white-space:normal; overflow-wrap:anywhere;}
  [data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {overflow-wrap:anywhere;}
  .receipt-note,.report-total {overflow-wrap:anywhere; min-width:0;}
  .institutional-footer {padding-bottom:max(12px,env(safe-area-inset-bottom,0px));}
}

/* Manual: styles scoped to the optional guide, no global layout changes. */
.live-guide-kicker {color:var(--dp-blue);font-size:.73rem;letter-spacing:.085em;font-weight:700;border-left:3px solid var(--dp-orange);padding-left:9px;line-height:1.5;}
[data-testid="stMain"] [class*="st-key-live_guide_panel"] {border-color:var(--dp-line);background:#fff;}
@media(max-width:767px){[class*="st-key-live_guide_panel"] button{min-height:48px;white-space:normal;} .live-guide-kicker{overflow-wrap:anywhere;}}

/* Alertas de Inicio: misma cuadrícula, sin encabezado ni sección adicional. */
.home-grid > .storage-card {grid-column:span 3;min-width:0;box-sizing:border-box;display:flex;align-items:center;gap:14px;padding:16px 19px;border:1px solid var(--dp-line);border-left:3px solid var(--storage-tone);border-radius:15px;background:#fff;box-shadow:0 3px 12px rgba(9,71,128,.04);}
.home-grid > .storage-card.storage-single {grid-column:1 / -1;}
.storage-critical {--storage-tone:#b42332;--storage-tint:#fdf0f1;}
.storage-intermediate {--storage-tone:#946200;--storage-tint:#fff5d9;}
.storage-symbol {width:42px;height:42px;flex:0 0 42px;display:grid;place-items:center;color:var(--storage-tone);background:var(--storage-tint);border-radius:11px;}
.storage-symbol svg {width:23px;height:23px;}
.storage-copy {min-width:0;flex:1 1 0;}
.storage-label {display:flex;align-items:baseline;flex-wrap:wrap;gap:3px 9px;line-height:1.4;}
.storage-label strong {color:var(--storage-tone);font-size:.92rem;font-weight:700;}
.storage-label span {color:var(--dp-muted);font-size:.76rem;}
.storage-action {font-size:.79rem;color:var(--dp-muted);line-height:1.45;margin-top:5px;overflow-wrap:anywhere;}
.storage-amount {display:flex;align-items:baseline;justify-content:flex-end;flex-wrap:wrap;gap:4px 6px;flex:0 0 auto;max-width:42%;text-align:right;color:var(--dp-blue);font-variant-numeric:tabular-nums;}
.storage-amount strong {font-size:clamp(1.1rem,2vw,1.65rem);font-weight:740;letter-spacing:-.035em;line-height:1.2;overflow-wrap:anywhere;}
.storage-amount span {font-size:.72rem;font-weight:650;color:var(--dp-muted);}
@container (max-width:650px) {
 .home-grid > .storage-card,.home-grid > .storage-card.storage-single {grid-column:1;padding:14px;gap:10px;}
 .storage-symbol {width:36px;height:36px;flex-basis:36px;}
 .storage-symbol svg {width:20px;height:20px;}
 .storage-amount strong {font-size:1.18rem;}
}
@media (max-width:900px) {
 .home-grid > .storage-card,.home-grid > .storage-card.storage-single {grid-column:1;padding:14px;gap:10px;}
 .storage-symbol {width:36px;height:36px;flex-basis:36px;}
 .storage-symbol svg {width:20px;height:20px;}
 .storage-amount strong {font-size:1.18rem;}
}
@media (max-width:360px) {
 .home-grid > .storage-card,.home-grid > .storage-card.storage-single {display:grid;grid-template-columns:36px minmax(0,1fr);gap:8px 10px;}
 .storage-amount {grid-column:2;justify-content:flex-start;text-align:left;max-width:100%;}
}

/* Rev. 7 — compactar exclusivamente el espacio superior en escritorio.
   Conservar la reserva para la cabecera nativa y los estilos móviles. */
@media (min-width:901px) {
 [data-testid="stMain"] .block-container,[data-testid="stMainBlockContainer"] {
   padding-top:3.5rem!important;
 }
 [data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
   padding-top:1.1rem!important;
 }
 .top-context {padding:4px 0 10px;margin-bottom:6px;}
}

/* Smart Edition: distribución dentro del panel existente. */
.smart-region .region-rows{flex:0!important;gap:9px!important;}
.smart-age{border-top:1px solid var(--dp-line);margin-top:14px;padding-top:12px;display:grid;gap:7px;font-size:.77rem;color:var(--dp-blue);min-width:0;}
.smart-age-head{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;}
.smart-age-title{display:flex;align-items:center;gap:10px;min-width:0;}
.smart-age-title .panel-section-icon{width:36px;height:36px;border-radius:11px;}
.smart-age-title .panel-section-icon svg{width:20px;height:20px;}
.smart-age-track{height:8px;display:flex;border-radius:6px;overflow:hidden;background:var(--dp-soft);}
.smart-age-track>span{height:100%;display:block;}
.smart-age-row{display:grid;grid-template-columns:minmax(0,1fr) auto 46px;align-items:center;gap:8px;font-variant-numeric:tabular-nums;}
.smart-age-row>span{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;}
.smart-age-row i{width:8px;height:8px;border-radius:50%;flex:none;}
.smart-age-row small,.smart-age-head small{color:var(--dp-muted);font-size:.72rem;}
.smart-age-row>small{text-align:right;}
@media(max-width:900px){.smart-age-row{gap:5px;grid-template-columns:minmax(0,1fr) auto 39px;}.smart-age{padding-top:10px;}.smart-age-row>span{gap:4px;}}
.smart-weighted,.smart-projection{display:grid;gap:7px;padding:10px 0;border-top:1px solid var(--dp-line);color:var(--dp-blue);min-width:0;}
.smart-weighted{border-top:0;padding:2px 0 6px;}
.smart-weighted>div,.smart-projection>div{display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap;}
.smart-weighted strong,.smart-projection strong{font-size:1.35rem;font-weight:720;letter-spacing:-.035em;font-variant-numeric:tabular-nums;}
.smart-weighted small,.smart-projection small{color:var(--dp-muted);font-size:.76rem;line-height:1.4;}
.smart-projection b{font-size:.83rem;}.smart-projection .smart-pro-alert{color:#946200;font-weight:650;}
/* Smart Pro manual load */
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(input[aria-label="HI a cargar"]) {border-color:rgba(9,71,128,.16)!important;box-shadow:0 2px 10px rgba(9,71,128,.04);}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(input[aria-label="HI a cargar"]) [data-testid="stCaptionContainer"] {color:var(--dp-muted);}
/* Smart Loading — exclusivamente la preparación manual. */
.sl-heading{display:flex;align-items:center;gap:12px;padding:3px 0 8px;color:var(--dp-blue);min-width:0;}
.sl-heading b{font-size:1.04rem;line-height:1.3;display:block;}.sl-heading small{display:block;color:var(--dp-muted);font-size:.77rem;margin-top:4px;}
.sl-icon{width:40px;height:40px;border-radius:11px;background:var(--dp-soft);display:grid;place-items:center;flex:none;}.sl-icon svg{width:22px;height:22px;}
.sl-row,.sl-table-head{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1.12fr) minmax(0,.65fr) minmax(0,.95fr) minmax(0,1.12fr);align-items:center;gap:9px;color:var(--dp-blue);min-width:0;}
.sl-table-head,.sl-action-head{font-size:.71rem;font-weight:650;color:var(--dp-muted);padding:5px 0;line-height:1.3;}.sl-action-head{text-align:center;}
.sl-row{font-size:.79rem;line-height:1.4;}.sl-row>div{min-width:0;overflow-wrap:anywhere;}.sl-row b{font-weight:690;}.sl-row small{display:block;color:var(--dp-muted);font-size:.69rem;line-height:1.35;margin-top:3px;}.sl-stock{text-align:right;font-variant-numeric:tabular-nums;}.sl-row .sl-detail{font-size:.65rem;}.sl-mobile-label{display:none;}
.sl-cart-row{grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,.65fr);gap:8px;}.sl-cart-row .sl-lot{grid-column:1/-1;}.sl-cart-row .sl-stock{grid-column:1/-1;text-align:left;border-top:1px solid var(--dp-line);padding-top:6px;}.sl-cart-row .sl-mobile-label{display:block;font-size:.68rem;color:var(--dp-muted);margin-bottom:3px;}
.sl-summary{background:#094780;color:white;border-radius:14px;padding:19px;min-width:0;}.sl-summary>small{font-size:.8rem;display:block;}.sl-summary>strong{font-size:clamp(1.7rem,3vw,2.25rem);display:block;line-height:1.2;margin:6px 0 15px;letter-spacing:-.035em;overflow-wrap:anywhere;}.sl-summary em{font-style:normal;font-size:.9rem;}.sl-summary-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:13px;border-top:1px solid #ffffff35;padding-top:12px;}.sl-summary-grid small{display:block;font-size:.71rem;line-height:1.4;color:#fff;}.sl-summary-grid b{display:block;font-size:1rem;margin:3px 0;overflow-wrap:anywhere;}.sl-composition{padding:10px 0;color:var(--dp-blue);}.sl-track{display:flex;height:8px;border-radius:5px;background:var(--dp-soft);overflow:hidden;margin-bottom:6px;}.sl-track i{display:block;height:100%;}.sl-composition small,.sl-foot{font-size:.72rem;color:var(--dp-muted);line-height:1.4;}.sl-mobile-total{display:none;}
[data-testid="stMain"] [class*="st-key-loading_add_"] button{min-height:44px;white-space:normal;padding:7px 8px;font-size:.79rem;}
@container(max-width:900px){.sl-table-head,.sl-action-head{display:none;}.sl-row:not(.sl-cart-row){grid-template-columns:repeat(2,minmax(0,1fr));gap:9px;}.sl-row:not(.sl-cart-row) .sl-lot{grid-column:1/-1;}.sl-row:not(.sl-cart-row) .sl-stock{text-align:left;}.sl-mobile-label{display:block;font-size:.68rem;color:var(--dp-muted);margin-bottom:3px;}}
@media(max-width:900px){.sl-table-head,.sl-action-head{display:none;}.sl-row:not(.sl-cart-row){grid-template-columns:repeat(2,minmax(0,1fr));gap:9px;}.sl-row:not(.sl-cart-row) .sl-lot{grid-column:1/-1;}.sl-row .sl-stock{text-align:left;}.sl-mobile-label{display:block;font-size:.7rem;color:var(--dp-muted);margin-bottom:3px;}.sl-mobile-total{display:flex;flex-wrap:wrap;justify-content:space-between;gap:5px 10px;padding:12px;border-radius:11px;border:1px solid var(--dp-line);border-left:3px solid var(--dp-orange);color:var(--dp-blue);font-size:.82rem;}.sl-summary{padding:16px;}.sl-summary-grid{gap:10px;}.sl-cart-row{grid-template-columns:repeat(2,minmax(0,1fr));}}

/* Smart Incubation — panel visual, independiente del resto del aplicativo. */
.inc-kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;}
.inc-kpis .kpi-tile{min-width:0;min-height:126px;padding:16px;display:flex;flex-direction:column;}
.inc-kpis .kpi-note{margin-top:auto;}.inc-kpis .kpi-value{font-size:clamp(1.6rem,3vw,2.3rem);}
.inc-occupancy{border:1px solid var(--dp-line);border-radius:13px;padding:15px 18px;color:var(--dp-blue);}
.inc-occupancy>div:first-child{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:10px;font-size:.87rem;}.inc-occupancy strong{font-size:1.1rem;}
.inc-track{height:8px;background:var(--dp-soft);border-radius:8px;overflow:hidden;}.inc-track i{display:block;background:var(--dp-orange);height:100%;border-radius:8px;}
.inc-machine-tile{display:flex;flex-direction:column;align-items:center;gap:8px;min-width:0;text-align:center;color:var(--dp-blue);padding:5px 0 0;position:relative;}
.inc-machine-tile svg{display:block;width:66px;height:78px;flex:none;}.inc-machine-tile b{font-size:.82rem;line-height:1.4;overflow-wrap:anywhere;}.inc-machine-tile small{display:flex;align-items:center;justify-content:center;gap:5px;flex-wrap:wrap;font-size:.71rem;line-height:1.35;min-height:2em;}.inc-machine-tile small i{width:7px;height:7px;border-radius:50%;background:currentColor;flex:none;}
.inc-selection-line{display:flex;align-items:center;justify-content:center;min-height:24px;width:100%;min-width:0;box-sizing:border-box;}
.inc-selection-label{display:inline-flex;align-items:center;justify-content:center;gap:4px;max-width:100%;box-sizing:border-box;background:#094780;color:white;font-size:.7rem;font-weight:700;line-height:1.35;padding:4px 7px;border-radius:7px;overflow-wrap:anywhere;}
[data-testid="stMain"] .inc-machine-tile.inc-selected{background:#e5effa!important;border-radius:9px;padding:5px 4px 4px;box-sizing:border-box;}
.inc-machine-tile:not(.inc-selected){padding:5px 4px 4px;box-sizing:border-box;}

.inc-free{color:var(--dp-blue);}.inc-busy{color:#a75b0b;}.inc-machine-tile b{color:var(--dp-blue);}
.inc-machine-tile.inc-selected b{font-weight:760;}.inc-machine-tile.inc-selected svg{filter:drop-shadow(0 4px 8px rgba(9,71,128,.10));}
[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile){gap:12px!important;align-items:stretch!important;flex-wrap:wrap!important;}
[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile)>[data-testid="stColumn"]{flex:1 1 calc((100% - 60px)/6)!important;width:calc((100% - 60px)/6)!important;min-width:0!important;max-width:calc((100% - 60px)/6)!important;}
[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile)>[data-testid="stColumn"]:not(:has(.inc-machine-tile)){display:none!important;}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.inc-machine-tile){height:100%;border-radius:13px;border-color:var(--dp-line);box-shadow:0 2px 9px rgba(9,71,128,.035);transition:border-color .18s ease, box-shadow .18s ease, background .18s ease, transform .18s ease;}
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.inc-machine-tile.inc-busy){background:#fff8f2;border-color:#ed701b45;}
/* Keyed native containers (current Streamlit) and legacy bordered wrappers. */
[data-testid="stMain"] [class*="st-key-inc_card_selected_"],
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.inc-machine-tile.inc-selected){background:#e5effa!important;border:2px solid #094780!important;border-radius:13px!important;box-shadow:0 3px 12px rgba(9,71,128,.10)!important;box-sizing:border-box;}
[data-testid="stMain"] [class*="st-key-inc_card_selected_"] button,
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.inc-machine-tile.inc-selected) button{background:#094780!important;color:white!important;border-color:#094780!important;font-weight:700!important;}
[data-testid="stMain"] [class*="st-key-inc_card_selected_"] button p,
[data-testid="stMain"] [data-testid="stVerticalBlockBorderWrapper"]:has(.inc-machine-tile.inc-selected) button p{color:white!important;}
[data-testid="stMain"] [class*="st-key-inc_card_busy_"]{background:#fff8f2!important;border-radius:13px!important;}

[data-testid="stMain"] [class*="st-key-inc_tile_"] button{min-height:44px;font-size:.72rem;padding:6px;white-space:normal;}
.inc-detail{display:flex;align-items:center;gap:16px;color:var(--dp-blue);}.inc-detail-icon{width:62px;flex:none;}.inc-detail-icon svg{width:100%;display:block;}.inc-detail small{color:var(--dp-muted);font-size:.69rem;letter-spacing:.04em;}.inc-detail h3{padding:3px 0!important;margin:0!important;font-size:1.24rem!important;}.inc-detail b{font-size:.84rem;}
.inc-detail-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;}.inc-detail-grid>div{border:1px solid var(--dp-line);border-radius:10px;padding:12px;min-width:0;}.inc-detail-grid small{display:block;font-size:.73rem;color:var(--dp-muted);margin-bottom:4px;}.inc-detail-grid strong{font-size:1rem;color:var(--dp-blue);overflow-wrap:anywhere;}
.inc-history-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 10px;padding:10px 0;border-bottom:1px solid var(--dp-line);color:var(--dp-blue);font-size:.8rem;}.inc-history-row small{grid-column:1/-1;color:var(--dp-muted);overflow-wrap:anywhere;}
.home-inc-note{display:block;font-size:.7rem;color:var(--dp-blue);line-height:1.4;margin-top:5px;font-weight:650;}
@container(max-width:1100px){[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile)>[data-testid="stColumn"]{flex:1 1 calc((100% - 24px)/3)!important;width:calc((100% - 24px)/3)!important;max-width:calc((100% - 24px)/3)!important;}.inc-detail-grid{grid-template-columns:repeat(2,minmax(0,1fr));}}
@container(max-width:600px){[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile)>[data-testid="stColumn"]{flex:1 1 calc((100% - 12px)/2)!important;width:calc((100% - 12px)/2)!important;max-width:calc((100% - 12px)/2)!important;}.inc-kpis{gap:8px;}.inc-kpis .kpi-tile{padding:10px;min-height:112px;}.inc-kpis .kpi-label{font-size:.72rem;}.inc-kpis .kpi-symbol{display:none;}.inc-kpis .kpi-note{font-size:.65rem;}.inc-kpis .kpi-top{min-height:0;}.inc-detail-grid{grid-template-columns:repeat(2,minmax(0,1fr));}}
@media(max-width:900px){[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile){gap:12px!important;}[data-testid="stMain"] [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .inc-machine-tile)>[data-testid="stColumn"]{flex:1 1 calc((100% - 12px)/2)!important;width:calc((100% - 12px)/2)!important;max-width:calc((100% - 12px)/2)!important;}.inc-machine-tile svg{width:54px;height:66px;}.inc-detail-grid{grid-template-columns:repeat(2,minmax(0,1fr));}}
@media(max-width:380px){.inc-kpis{grid-template-columns:1fr;}.inc-kpis .kpi-tile{min-height:0;}.inc-machine-tile b{font-size:.74rem;}}

/* One Click: controles compactos y revisión móvil sin alterar las otras vistas. */
.one-page-label{text-align:center;color:var(--dp-blue);line-height:1.3;padding:5px 0;}.one-page-label b,.one-page-label small{display:block;}.one-page-label b{font-size:.82rem;}.one-page-label small{font-size:.7rem;color:var(--dp-muted);margin-top:3px;}
[data-testid="stMain"] [class*="st-key-one_prev_"] button,[data-testid="stMain"] [class*="st-key-one_next_"] button{font-size:1.4rem;min-height:44px;padding:0;}
[data-testid="stMain"] [class*="st-key-loading_add_all_"] button{border:0!important;background:transparent!important;box-shadow:none!important;color:var(--dp-blue)!important;min-height:32px;font-size:.75rem;text-decoration:underline;padding:3px 6px;}
.one-review-copy{color:var(--dp-blue);line-height:1.35;}.one-review-copy small,.one-review-copy b{display:block;}.one-review-copy b{font-size:1rem;}.one-review-copy small{font-size:.72rem;}.one-review-space{height:calc(132px + env(safe-area-inset-bottom,0px));}
[data-testid="stDialog"]:has(.inc-detail) [role="dialog"]{max-width:min(600px,calc(100vw - 24px));color:var(--dp-blue);background:#fff;}
[data-testid="stDialog"]:has(.inc-detail) [data-testid="stBaseButton-primary"]{background:#094780;color:#fff;border-color:#094780;min-height:44px;}
@media(max-width:900px){
 [data-testid="stMain"] .st-key-one_review_bar{position:fixed!important;bottom:max(10px,env(safe-area-inset-bottom,0px));left:12px;right:12px;width:auto!important;max-width:none!important;z-index:90;background:#fff;padding:11px 13px;border:1px solid var(--dp-line);border-radius:13px;box-shadow:0 5px 24px rgba(9,71,128,.19);}
 [data-testid="stMain"] .st-key-one_review_bar [data-testid="stVerticalBlock"]{gap:6px!important;}
 [data-testid="stMain"] .st-key-one_review_bar button{min-height:44px;}
 [data-testid="stMain"] .st-key-one_pager [data-testid="stHorizontalBlock"]{flex-wrap:nowrap!important;gap:8px!important;}
 [data-testid="stMain"] .st-key-one_pager [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 0!important;width:0!important;}
 [data-testid="stMain"] .st-key-one_pager [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:nth-child(2){flex:3 1 0!important;}
 [data-testid="stDialog"] .inc-detail-grid{grid-template-columns:repeat(2,minmax(0,1fr));}
}

/* One Click — Rev. 15: lista operativa, controles nativos y adaptación al ancho real. */
.sl-machine-context{color:var(--dp-blue);padding:5px 0;display:grid;gap:7px;}.sl-machine-context small{font-size:.78rem;}.sl-machine-context b{font-size:1.12rem;letter-spacing:-.02em;}
[data-testid="stMain"] .st-key-one_load_tabs15{max-width:460px;}
[data-testid="stMain"] .st-key-one_load_tabs15 [data-testid="stHorizontalBlock"]{flex-wrap:nowrap!important;gap:8px!important;}
[data-testid="stMain"] .st-key-one_load_tabs15 [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 0!important;width:0!important;min-width:0!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [class*="st-key-loading_add_all_"] button{border:1px solid rgba(9,71,128,.25)!important;border-radius:9px;background:white!important;min-height:40px!important;text-decoration:none!important;color:var(--dp-blue)!important;}
/* Rev.16: data and native controls have independent heights; no grid on Streamlit blocks. */
.st-key-loading_inventory16{min-width:0;}
[data-testid="stMain"] .st-key-loading_inventory16 [data-testid="stVerticalBlock"]{gap:8px!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"]{min-width:0;max-width:100%;border-radius:11px!important;border-color:var(--dp-line)!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stVerticalBlock"]{gap:6px!important;min-height:0;}
/* Do not impose explicit heights or CSS grid on the native row or its widgets. */
[data-testid="stMain"] [class*="st-key-loading_row16_"] :is([data-testid="stElementContainer"],.element-container,[data-testid="stMarkdown"],[data-testid="stMarkdownContainer"]):has(.sl16-info-shell){height:auto!important;min-height:0!important;max-height:none!important;flex:0 0 auto!important;overflow:visible!important;position:relative!important;margin:0!important;}
.sl16-info-shell{container-type:inline-size;display:block;width:100%;box-sizing:border-box;min-width:0;padding:2px 0 8px;border-bottom:1px solid var(--dp-line);}
.sl16-info{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1.05fr) minmax(0,.85fr) minmax(0,.85fr) minmax(0,1.1fr);gap:8px 10px;align-items:start;color:var(--dp-blue);font-size:.81rem;line-height:1.35;}
.sl16-info>div{min-width:0;overflow-wrap:anywhere;}
.sl16-info span{display:block;font-size:.67rem;line-height:1.3;color:var(--dp-muted);margin-bottom:4px;font-weight:550;}
.sl16-info b{display:block;font-weight:680;line-height:1.35;}
.sl16-info small{display:block;color:var(--dp-muted);font-size:.72rem;margin-top:3px;line-height:1.35;}
.sl16-stock{text-align:right;font-variant-numeric:tabular-nums;}
.sl16-extra{font-size:.65rem;color:var(--dp-muted);line-height:1.4;margin-top:5px;overflow-wrap:anywhere;}
.sl16-added{font-size:.8rem;color:var(--dp-blue);line-height:1.4;background:var(--dp-soft);border-radius:8px;padding:9px;}
/* Flex only for the separate actions row. At a narrow width, controls wrap in normal flow. */
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]{display:flex!important;align-items:flex-end!important;flex-wrap:wrap!important;gap:8px!important;height:auto!important;min-height:0!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{width:auto!important;max-width:100%!important;min-width:0!important;height:auto!important;flex:1 1 70px!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:first-child{flex:2.4 1 135px!important;min-width:min(135px,100%)!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:last-child{flex:.8 1 52px!important;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stNumberInput"] input{min-width:0;font-size:.85rem;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stNumberInput"] [data-testid="stWidgetLabel"] p{font-size:.72rem;margin:0;line-height:1.3;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stButton"] button{min-height:40px!important;padding:7px 6px!important;font-size:.78rem;white-space:normal;line-height:1.3;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stButton"] button p{font-size:.78rem;line-height:1.3;}
[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stNumberInput"] button{min-width:26px!important;padding:0!important;}
@container(max-width:480px){.sl16-info{grid-template-columns:repeat(3,minmax(0,1fr));gap:8px 10px;}.sl16-lot{grid-column:span 2;}.sl16-stock{text-align:left;}}
@container(max-width:240px){.sl16-info{grid-template-columns:repeat(2,minmax(0,1fr));}.sl16-lot{grid-column:1/-1;}.sl16-stock{text-align:left;}}
@media(max-width:900px){[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stButton"] button{min-height:44px!important;}[data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stNumberInput"] input{font-size:16px!important;}}
@media(max-width:380px){
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]{gap:6px!important;}
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 66px!important;}
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:first-child{flex:2 1 118px!important;min-width:min(118px,100%)!important;}
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:last-child{flex:.8 1 46px!important;}
}


/* Rev.18 — sistema de diseño compartido: navegación, botones y estados.
   No aplica alturas ni posicionamiento a tarjetas, filas de carga o formularios. */
.ui-nav-label{font-size:.85rem;font-weight:600;color:var(--dp-blue);line-height:1.4;margin:0 0 4px;}
[data-testid="stMain"] [class*="st-key-ui_nav_"]:is([data-testid="stVerticalBlock"], [data-testid="stVerticalBlockBorderWrapper"]){min-width:0;}
[data-testid="stMain"] [class*="st-key-ui_nav_2_"]:is([data-testid="stVerticalBlock"], [data-testid="stVerticalBlockBorderWrapper"]){max-width:460px;}
[data-testid="stMain"] [class*="st-key-ui_nav_3_"]:is([data-testid="stVerticalBlock"], [data-testid="stVerticalBlockBorderWrapper"]){max-width:690px;}
[data-testid="stMain"] [class*="st-key-ui_nav_4_"]:is([data-testid="stVerticalBlock"], [data-testid="stVerticalBlockBorderWrapper"]){max-width:920px;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stHorizontalBlock"]{display:flex!important;flex-wrap:wrap!important;gap:8px!important;align-items:stretch!important;min-width:0;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 108px!important;min-width:min(108px,100%)!important;max-width:100%!important;width:auto!important;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stColumn"]>[data-testid="stVerticalBlock"]{height:100%;gap:0;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stButton"] button{min-height:44px;width:100%;border-radius:9px;font-size:.85rem;line-height:1.35;white-space:normal;overflow-wrap:anywhere;padding:8px 12px;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] button p{font-size:inherit;line-height:inherit;white-space:normal;overflow-wrap:anywhere;color:inherit;}
/* Botones de acción, formularios y diálogos (incluye los identificadores FormSubmit). */
:is([data-testid="stMain"],[data-testid="stDialog"]) button:is([kind="primary"],[data-testid="stBaseButton-primary"],[kind="primaryFormSubmit"],[data-testid="stBaseButton-primaryFormSubmit"]):not(:disabled){background:var(--dp-blue)!important;color:#fff!important;border:1px solid var(--dp-blue)!important;box-shadow:0 3px 9px rgba(9,71,128,.12);}
:is([data-testid="stMain"],[data-testid="stDialog"]) button:is([kind="primary"],[data-testid="stBaseButton-primary"],[kind="primaryFormSubmit"],[data-testid="stBaseButton-primaryFormSubmit"]):not(:disabled) :is(p,span){color:inherit!important;}
:is([data-testid="stMain"],[data-testid="stDialog"]) button:is([kind="secondary"],[data-testid="stBaseButton-secondary"],[kind="secondaryFormSubmit"],[data-testid="stBaseButton-secondaryFormSubmit"]):not(:disabled){background:#fff;color:var(--dp-blue);border:1px solid rgba(9,71,128,.25);}
:is([data-testid="stMain"],[data-testid="stDialog"]) button:is([kind="secondary"],[data-testid="stBaseButton-secondary"],[kind="secondaryFormSubmit"],[data-testid="stBaseButton-secondaryFormSubmit"]):hover:not(:disabled){background:var(--dp-soft);border-color:var(--dp-blue);}
:is([data-testid="stMain"],[data-testid="stDialog"]) :is(.stButton,.stFormSubmitButton,.stDownloadButton,[data-testid="stButton"],[data-testid="stFormSubmitButton"],[data-testid="stDownloadButton"]) button:disabled{background:#f6f6f6!important;border:1px solid var(--dp-line)!important;color:#667f97!important;box-shadow:none!important;opacity:1!important;cursor:not-allowed;}
/* Las pestañas nativas conservan su comportamiento y formularios; comparten el mismo aspecto. */
[data-testid="stMain"] [data-baseweb="tab-list"]{display:flex!important;gap:8px!important;flex-wrap:wrap!important;align-items:stretch;max-width:100%;overflow:visible!important;padding:2px 1px 8px;}
[data-testid="stMain"] [data-baseweb="tab-list"] button[role="tab"]{flex:1 1 108px;max-width:223px;min-width:min(108px,100%);height:auto;min-height:44px;border:1px solid rgba(9,71,128,.25)!important;border-radius:9px!important;background:#fff!important;color:var(--dp-blue)!important;justify-content:center;white-space:normal;text-align:center;padding:8px 12px;font-size:.85rem;font-weight:620;line-height:1.35;}
[data-testid="stMain"] [data-baseweb="tab-list"] button[role="tab"][aria-selected="true"]{background:var(--dp-blue)!important;border-color:var(--dp-blue)!important;color:#fff!important;box-shadow:0 3px 9px rgba(9,71,128,.12);}
[data-testid="stMain"] [data-baseweb="tab-list"] button[role="tab"] :is(p,span){color:inherit!important;font-size:inherit;white-space:normal;line-height:inherit;}
[data-testid="stMain"] [data-baseweb="tab-list"] button[role="tab"]:hover:not([aria-selected="true"]){background:var(--dp-soft)!important;border-color:var(--dp-blue)!important;}
[data-testid="stMain"] :is([data-baseweb="tab-highlight"],[data-baseweb="tab-border"]){display:none!important;}
[data-testid="stMain"] [class*="st-key-home_action_confirm"] button:not(:disabled){border-color:rgba(9,71,128,.25);}
[data-testid="stCheckbox"] label:has(input:checked)>div:first-child{background-color:var(--dp-blue)!important;border-color:var(--dp-blue)!important;}
@media(max-width:900px){[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 108px!important;width:auto!important;min-width:min(108px,100%)!important;max-width:100%!important;}
[data-testid="stMain"] [class*="st-key-ui_nav_"] [data-testid="stButton"] button,[data-testid="stMain"] [data-baseweb="tab-list"] button[role="tab"]{min-height:46px;padding:8px 10px;}}


/* Cuatro opciones: 2 x 2 en espacios estrechos, sin una opción huérfana. */
[data-testid="stMain"] [class*="st-key-ui_nav_"]:is([data-testid="stVerticalBlock"],[data-testid="stVerticalBlockBorderWrapper"]){container-type:inline-size;}
@container(max-width:460px){
 [data-testid="stMain"] [class*="st-key-ui_nav_4_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 calc((100% - 8px)/2)!important;min-width:0!important;max-width:calc((100% - 8px)/2)!important;}
 [data-testid="stMain"] [class*="st-key-ui_nav_3_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 0!important;min-width:0!important;max-width:100%!important;}
 [data-testid="stMain"] [class*="st-key-ui_nav_3_"] [data-testid="stButton"] button{min-height:52px;padding:6px;}
}

/* Smart Flow: resumen de recepción y datos compactos por máquina. */
.flow-receipt-summary{background:var(--dp-blue);color:#fff;border-radius:13px;padding:15px 18px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px 24px;}
.flow-receipt-summary small{display:block;font-size:.77rem;color:#fff;line-height:1.4;}
.flow-receipt-summary strong{display:block;font-size:1.4rem;font-weight:740;line-height:1.3;font-variant-numeric:tabular-nums;}
.inc-flow-meta{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;min-height:40px;width:100%;color:var(--dp-blue);font-size:.71rem;line-height:1.35;overflow-wrap:anywhere;}
.inc-flow-meta strong{font-size:.82rem;font-weight:700;}.inc-busy .inc-flow-meta span{color:#a75b0b;}
@media(max-width:480px){.flow-receipt-summary{padding:13px;gap:10px;}.flow-receipt-summary strong{font-size:1.16rem;}}
.refined-cycle-track{width:100%;height:5px;border-radius:6px;background:#ed701b20;overflow:hidden;}.refined-cycle-track i{display:block;height:100%;background:#ed701b;border-radius:6px;}.inc-machine-tile .inc-flow-meta{height:auto!important;min-height:60px;}.inc-machine-tile .inc-flow-meta span{overflow-wrap:anywhere;}
/* Excellence: reusable content, intrinsic heights and compact capacity indicators. */
[data-testid="stMain"] [class*="st-key-inc_card_"]{height:100%;box-sizing:border-box;}
[data-testid="stMain"] [class*="st-key-inc_card_"] [data-testid="stVerticalBlock"]:has(.inc-machine-tile){height:100%;gap:8px!important;}
[data-testid="stMain"] [class*="st-key-inc_card_"] [class*="st-key-inc_tile_"]{margin-top:auto;}

.ex-cap{border:1px solid #d9e4ef;border-radius:12px;background:#fff;padding:12px 14px;display:grid;gap:7px;color:#094780;min-width:0;box-sizing:border-box;}
.ex-cap-head{display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:.78rem;font-weight:600;flex-wrap:wrap;}.ex-cap-head b{font-variant-numeric:tabular-nums;}
.ex-cap-track{height:7px;border-radius:999px;background:#eaf0f5;overflow:hidden;}.ex-cap-track i{display:block;height:100%;background:#ed701b;border-radius:999px;}.ex-cap small,.ex-cap-note{font-size:.73rem;color:#094780;line-height:1.35;overflow-wrap:anywhere;}.ex-cap-note{padding:8px 0;}.ex-over{border-color:#b42332;}.ex-over .ex-cap-track i{background:#b42332;}.ex-over small,.ex-over .ex-cap-head{color:#b42332;}
.inc-machine-tile .ex-cap{padding:5px 0;border:0;background:transparent;border-radius:0;width:100%;gap:4px;}.inc-machine-tile .ex-cap-head{font-size:.68rem;}.inc-machine-tile .ex-cap small{font-size:.66rem;text-align:center;}.inc-machine-tile .ex-cap-track{height:5px;}.inc-machine-tile .inc-flow-meta{min-height:114px;justify-content:flex-start;}.inc-machine-tile .ex-cap small{min-height:0;}.ex-cycle-line{display:grid;gap:4px;width:100%;min-height:26px;}.ex-cycle-line span{font-size:.66rem;line-height:1.25;}.inc-machine-tile .ex-machine-status{min-height:20px;}.inc-machine-tile .inc-flow-meta .ex-cap span{color:#094780;}
.ex-home-lines{display:grid;gap:0;margin-top:8px;}.ex-home-lines>div{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid #e4ebf3;font-size:.82rem;flex-wrap:wrap;}.ex-home-lines>div:last-child{border:0;}.ex-home-lines b{font-variant-numeric:tabular-nums;}
.ex-timeline{display:grid;gap:0;border:1px solid #d9e4ef;border-radius:14px;padding:6px 16px;background:#fff;}.ex-event{display:grid;grid-template-columns:12px minmax(0,1fr) auto;align-items:start;gap:12px;position:relative;padding:14px 0;color:#094780;}.ex-event:not(:last-child):after{content:"";position:absolute;left:5px;top:27px;bottom:-14px;border-left:1px solid #d9e4ef;}.ex-event>i{width:10px;height:10px;background:#094780;border-radius:50%;margin-top:6px;z-index:1;}.ex-event.ex-out>i{background:#ed701b;}.ex-event b,.ex-event strong{font-size:.88rem;}.ex-event small{display:block;font-size:.72rem;color:#496b8c;overflow-wrap:anywhere;}.ex-event-value{text-align:right;}.ex-event.ex-out strong{color:#a75b0b;}
@media(max-width:420px){.ex-event{grid-template-columns:10px minmax(0,1fr);gap:6px 9px;}.ex-event-value{grid-column:2;text-align:left;}.ex-timeline{padding:5px 10px;}.ex-event:not(:last-child):after{left:4px;}}
/* Rev.31: Operational Intelligence, mismos tokens corporativos. */
.oi-panel{border:1px solid #d9e4ef;background:white;border-radius:14px;padding:14px 16px;margin:8px 0;color:#094780;min-width:0;}
.oi-title{font-size:.88rem;font-weight:700;margin-bottom:8px;}.oi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:10px;}.oi-grid>div{background:#f6f6f6;border-radius:9px;padding:10px 12px;min-width:0;display:grid;gap:4px;}.oi-grid small{font-size:.72rem;color:#496b8c;overflow-wrap:anywhere;}.oi-grid b{font-size:1.12rem;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}.inc-machine-tile.inc-sanitary{background:#fff8f2;}.inc-sanitary .ex-machine-status{color:#a75b0b;}.inc-sanitary .ex-machine-status i{background:#ed701b;}
@media(max-width:600px){.oi-panel{padding:11px;}.oi-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;}.oi-grid>div{padding:9px;}.oi-grid b{font-size:1rem;}}
/* Rev.32: indicadores visibles y controles nativos, sin iframe ni widgets ficticios. */
.oi-limit{font-size:1.22rem;font-weight:750;color:#094780;margin:4px 0;}.oi-panel>small{color:#496b8c;font-size:.75rem;display:block;margin-top:9px;}.oi-bars{display:grid;gap:9px;margin-top:12px;}.oi-bar-row{display:grid;grid-template-columns:minmax(95px,1fr) minmax(40px,1.2fr) auto;align-items:center;gap:10px;font-size:.76rem;}.oi-track{height:8px;border-radius:999px;background:#e5edf5;overflow:hidden;min-width:0;}.oi-track>i{display:block;height:100%;background:#094780;border-radius:999px;}.oi-track>i.oi-orange{background:#ed701b;}.oi-age-head,.oi-age-row{display:grid;grid-template-columns:minmax(82px,1fr) minmax(48px,.65fr) minmax(28px,1fr) minmax(48px,.65fr);align-items:center;gap:9px;padding:8px 0;border-bottom:1px solid #edf1f5;font-size:.75rem;}.oi-age-head{color:#496b8c;font-size:.68rem;margin-top:12px;}.oi-age-row>span{display:flex;align-items:center;gap:5px;min-width:0;}.oi-age-row>span>i{width:8px;height:8px;border-radius:50%;flex:none;}.oi-age-row>b,.oi-age-head>span:last-child{text-align:right;font-variant-numeric:tabular-nums;}.oi-load-context{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;border:1px solid #d9e4ef;border-left:4px solid #ed701b;background:#fff;border-radius:12px;padding:12px 14px;color:#094780;}.oi-load-context>div{display:grid;gap:5px;min-width:0;}.oi-load-context small{font-size:.72rem;color:#496b8c;}.oi-load-context b{font-size:1rem;overflow-wrap:anywhere;}.oi-sim .oi-grid>div:first-child{background:#094780;color:white;}.oi-sim .oi-grid>div:first-child small{color:white;}
@media(max-width:600px){.oi-age-head,.oi-age-row{gap:5px;font-size:.69rem;grid-template-columns:minmax(65px,1fr) minmax(40px,.7fr) minmax(22px,.65fr) minmax(40px,.7fr);}.oi-age-head{font-size:.63rem;}.oi-bar-row{grid-template-columns:minmax(68px,1fr) minmax(25px,.6fr) auto;gap:6px;font-size:.68rem;}.oi-load-context{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;padding:10px;}.oi-load-context>div:first-child{grid-column:1/-1;}.oi-grid{grid-template-columns:repeat(2,minmax(0,1fr));}.oi-limit{font-size:1rem;}}
/* Rev.34: rangos de antigüedad visibles junto a cada clasificación. */
.oi-age-label{display:flex;flex-direction:column;gap:2px;min-width:0;line-height:1.25;overflow-wrap:anywhere;}.oi-age-label strong{font-weight:650;}.oi-age-label small{font-size:.68rem;color:#496b8c;}
@media(max-width:600px){.oi-age-label small{font-size:.62rem;}.oi-age-label{gap:1px;}}
/* Rev.33: agenda consolidada en la tarjeta operativa de Inicio. */
.home-grid .activity-panel.home-pending{gap:12px;}
.home-pending .activity-copy{flex:0;justify-content:flex-start;}
.home-pending-list{display:grid;gap:8px;min-width:0;}
.home-pending-row{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:10px;background:#f6f6f6;border-radius:10px;padding:11px 12px;min-width:0;color:#094780;}
.home-pending-row>div{display:grid;gap:3px;min-width:0;}.home-pending-row small{font-size:.72rem;color:#496b8c;overflow-wrap:anywhere;}.home-pending-row b{font-size:.94rem;font-variant-numeric:tabular-nums;white-space:nowrap;}.home-pending-row strong{font-size:.86rem;overflow-wrap:anywhere;}.home-pending-row.is-overdue{border-left:3px solid #ed701b;}.home-pending-row.is-overdue small{color:#9a530e;}
.home-pending-meta{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:.81rem;color:#094780;padding:10px 0;border-top:1px solid #e4ebf3;}.home-pending-meta b{font-variant-numeric:tabular-nums;}.home-pending-note{font-size:.73rem;color:#496b8c;line-height:1.4;}.home-pending-progress{display:grid;gap:5px;}.home-pending-progress .activity-track{margin-top:3px;}.home-pending-progress small{font-size:.75rem;color:#496b8c;}
@media(max-width:420px){.home-pending-row{padding:9px;gap:6px;}.home-pending-row b{font-size:.85rem;}.home-pending-row strong{font-size:.8rem;}}
/* Rev.35: componentes de consulta, sin afectar el flujo de escritura. */
[data-testid="stMain"] [data-testid="stCaptionContainer"] p,[data-testid="stMain"] [data-testid="stCaptionContainer"] {color:#496b8c!important;line-height:1.45;}
.home-grid .home-pending .activity-copy{justify-content:flex-start;flex:0;}
.qa35-coverage .oi-grid b{font-variant-numeric:tabular-nums;}
@media(max-width:600px){[data-testid="stMain"] [data-testid="stSelectbox"] [role="combobox"],[data-testid="stMain"] [data-testid="stDateInput"] input{font-size:16px!important;}}
.qa35-coverage .oi-track{margin:12px 0 8px;}
.qa35-calendar-scroll{overflow-x:auto;max-width:100%;min-width:0;padding-bottom:5px;}
.qa35-calendar-row{display:grid;grid-template-columns:minmax(108px,1.6fr) repeat(7,minmax(34px,1fr));gap:4px;align-items:center;min-width:390px;margin:4px 0;font-size:.75rem;}
.qa35-calendar-row>b{font-size:.75rem;white-space:nowrap;}.qa35-calendar-head{text-align:center;color:#496b8c;}.qa35-calendar-head>span:first-child{text-align:left;}
.qa35-cell{text-align:center;border-radius:5px;padding:5px 2px;font-weight:650;}.qa35-free{background:#e8eff6;color:#094780;}.qa35-busy{background:#fce8db;color:#91440a;}.qa35-forecast{background:#ffdbbf;color:#91440a;}.qa35-conditional{background:#e7f0f7;color:#094780;border:1px dashed #6994ba;}.qa35-unknown{background:#f1f2f4;color:#596779;}
.qa35-legend{font-size:.72rem;line-height:1.5;color:#496b8c;margin:9px 0;}.qa35-calendar>small,.qa35-coverage>small{color:#496b8c;font-size:.75rem;line-height:1.4;display:block;}
@media(max-width:480px){.qa35-calendar{padding:10px;}.qa35-calendar-row{min-width:380px;gap:3px;}.qa35-coverage .oi-grid{grid-template-columns:repeat(2,minmax(0,1fr));}.qa35-coverage .oi-grid b{overflow-wrap:anywhere;}}
/* Rev.30 QA: espacio para la barra inferior y controles táctiles. */
@media(max-width:900px){
 [data-testid="stMain"] .st-key-one_review_bar{left:max(12px,env(safe-area-inset-left,0px));right:max(12px,env(safe-area-inset-right,0px));box-sizing:border-box;}
 [data-testid="stMain"] .st-key-one_review_bar button{min-height:44px!important;}
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stButton"] button{min-height:44px!important;}
 [data-testid="stMain"] [class*="st-key-loading_row16_"] [data-testid="stNumberInput"] input{font-size:16px!important;}
}

</style>""", unsafe_allow_html=True)


def empty_state(title, detail):
    st.markdown(f'<div class="empty-state"><div class="empty-icon" aria-hidden="true">—</div><div><strong>{html.escape(title)}</strong><p>{html.escape(detail)}</p></div></div>',unsafe_allow_html=True)


def context_bar(data, scope):
    raw=txt(data.get('_read_at'))
    read_time=parse_dt(raw)
    label=read_time.strftime('%d/%m · %H:%M:%S') if read_time else 'sin hora disponible'
    st.markdown(f'<div class="top-context"><span class="context-name">Incubación / {html.escape(PLANTAS.get(scope,"Todas las plantas"))}</span><span class="context-sync"><i class="sync-dot" aria-hidden="true"></i>Última lectura: {label} · Lima</span></div>',unsafe_allow_html=True)


def header(title, subtitle):
    st.markdown(f'<div class="hero"><h1>{html.escape(title)}</h1><p>{html.escape(subtitle)}</p></div>', unsafe_allow_html=True)


def frame(rows, height=430):
    d = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(rows)
    if d.empty:
        st.info("Sin registros para los filtros seleccionados.")
    else:
        st.dataframe(d, use_container_width=True, hide_index=True, height=height)


def csv_download(label, rows, filename):
    if practice_active():
        label = label + " (práctica)"
        filename = "DEMO_" + filename
    if isinstance(rows, pd.DataFrame):
        d = rows
    else:
        d = pd.DataFrame(rows)
    st.download_button(label, d.to_csv(index=False, sep=";").encode("utf-8-sig"),
                       file_name=filename, mime="text/csv", use_container_width=True,
                       **({"on_click":"ignore"} if "on_click" in inspect.signature(st.download_button).parameters and isinstance(inspect.signature(st.download_button).parameters["on_click"].default,str) else {}))


def plant_warehouses(data, plant):
    return [x for x in data["almacenes"] if x["id_planta"] == plant and x.get("activo") == "SI"]


def active_machines(data, plant):
    return [x for x in data["maquinas"] if x["id_planta"] == plant and x.get("activo") == "SI"]


def operation_scope(data, side_plant, key):
    plant = side_plant if side_plant != "REG" else st.selectbox("Planta operativa", list(PLANTAS),
                 format_func=lambda x: PLANTAS[x], key=f"pl_{key}")
    warehouses = plant_warehouses(data, plant)
    if not warehouses:
        st.error("No hay almacenes activos para esta planta. Configúralos en Catálogos.")
        st.stop()
    if len(warehouses) == 1:
        return plant, warehouses[0]["id_almacen"]
    ware = st.selectbox("Almacén", [w["id_almacen"] for w in warehouses],
         format_func=lambda i: next(w["nombre"] for w in warehouses if w["id_almacen"] == i), key=f"wh_{key}")
    return plant, ware


def filtered_inventory(data, cutoff, side_plant):
    values = inventory(data, cutoff)
    return [r for r in values if side_plant == "REG" or r["planta"] == side_plant]


def stock_view_rows(data, cutoff, scope):
    out = []
    for r in filtered_inventory(data, cutoff, scope):
        out.append({"Planta": PLANTAS.get(r["planta"], r["planta"]), "Almacén": r["almacen"],
           "Ubicación": r["ubicacion"], "Lote": r["lote"], "Lote PR":r.get("lote_pr",""), "Granja":r.get("granja",""), "Clase": r["tipo_hi"],
           "Postura": r["fecha_postura"][:16], "Edad repro": r["edad_repro"],
           "Recepción": r.get("fecha_llegada_original") or r["fecha_ingreso"], "HI ingresados": r["cantidad_inicial"],
           "Saldo HI": r["saldo"], "Cajas completas": max(r["saldo"], 0)//HI_CAJA,
           "Días postura": r["dias_postura"], "Estado": status(r, data), "Documento": r["documento"],
           "Partida ID": r["id_partida"]})
    return pd.DataFrame(out)


def show_dashboard(data, scope):
    header("Centro de control", "Existencias y actividad de Tarapoto, Pucacaca y Loreto en una única vista.")
    cutoff = st.date_input("Fecha de corte", value=now().date(), max_value=now().date(), key="dash_cutoff")
    inv = filtered_inventory(data, cutoff, scope)
    ids = {r["id_partida"] for r in inv}
    moves = [m for m in data["movimientos"] if m["id_partida"] in ids and
             parse_date(m.get("fecha_movimiento")) and parse_date(m["fecha_movimiento"]) <= cutoff]
    incoming = sum(number(m["cantidad"]) for m in moves if m["tipo"] == "INGRESO")
    load = sum(number(m["cantidad"]) for m in effective_loads(data,cutoff) if m["id_partida"] in ids)
    tr_out = sum(number(m["cantidad"]) for m in moves if m["tipo"] == "TRANSFERENCIA_SALIDA")
    available = sum(r["saldo"] for r in inv)
    pending = pending_transfer_lines(data, cutoff, scope)
    a,b,c,d,e = st.columns(5)
    a.metric("Saldo disponible", fmt(available))
    b.metric("Ingresos registrados", fmt(incoming))
    c.metric("Cargados a máquinas", fmt(load))
    d.metric("Enviados a otras plantas", fmt(tr_out))
    e.metric("En tránsito al destino", fmt(sum(x["pendiente"] for x in pending)))
    st.caption("Las aperturas de stock no son recepciones históricas. Los indicadores de movimientos son acumulados hasta el corte. El tránsito no forma parte del saldo disponible de ninguna planta.")
    lft, rgt = st.columns([1.1, .9], gap="large")
    with lft:
        st.subheader("Disponibilidad por planta")
        by = pd.DataFrame([{"Planta": PLANTAS[p], "Saldo HI": sum(r["saldo"] for r in inv if r["planta"] == p)} for p in PLANTAS])
        st.bar_chart(by.set_index("Planta"), height=300)
    with rgt:
        st.subheader("Distribución por clase")
        by = pd.DataFrame([{"Clase": c, "HI": sum(r["saldo"] for r in inv if r["tipo_hi"] == c)} for c in TIPOS_HI])
        st.bar_chart(by.set_index("Clase"), height=300)
    st.subheader("Alertas operativas")
    alerts = [r for r in inv if r["saldo"] > 0 and status(r,data) in ("Intermedio", "Crítico")]
    a,b,c = st.columns(3)
    a.metric("HI por priorizar", fmt(sum(r["saldo"] for r in alerts)))
    b.metric("Partidas activas", fmt(sum(r["saldo"] > 0 for r in inv)))
    c.metric("Partidas con saldo negativo", fmt(sum(r["saldo"] < 0 for r in inv)))
    if pending:
        st.warning(f"Existen {len(pending)} líneas de transferencia con recepción pendiente. Revisa Traslados.")
    if any(r["saldo"] < 0 for r in inv):
        st.error("Se encontraron saldos negativos históricos. Revisar Auditoría antes de operar.")
    frame([{"Planta": PLANTAS[r["planta"]], "Lote": r["lote"], "Clase": r["tipo_hi"],
        "Postura": r["fecha_postura"][:16], "Saldo HI": r["saldo"], "Estado": status(r,data)} for r in alerts[:35]], 280)
    st.caption(STORAGE_LEGEND)


def show_inventory(data, scope):
    header("Existencias por almacén", "Saldos calculados desde el kardex; cada recepción mantiene su identidad y fecha/hora de postura.")
    cutoff = st.date_input("Fecha de corte", value=now().date(), max_value=now().date(), key="inv_cutoff")
    tab = stock_view_rows(data, cutoff, scope)
    if tab.empty:
        st.info("Aún no hay existencias para el corte seleccionado.")
        return
    a,b,c = st.columns(3)
    plant_opts = sorted(tab["Planta"].unique().tolist())
    plants = a.multiselect("Plantas", plant_opts, default=plant_opts)
    classes = b.multiselect("Clases", list(TIPOS_HI), default=list(TIPOS_HI))
    search = c.text_input("Buscar lote, guía o ID", placeholder="Ej. 237, SF RP01, guía...")
    show = tab[tab["Planta"].isin(plants) & tab["Clase"].isin(classes)].copy()
    if search:
        mask = show[["Lote", "Documento", "Partida ID"]].fillna("").astype(str).apply(
           lambda col: col.str.contains(re.escape(search), case=False), axis=0).any(axis=1)
        show = show[mask]
    v1,v2,v3 = st.columns(3)
    v1.metric("Saldo filtrado", fmt(show["Saldo HI"].sum()))
    v2.metric("Cajas completas", fmt(max(0,show["Saldo HI"].sum())//HI_CAJA))
    v3.metric("Recepciones con saldo", fmt((show["Saldo HI"]>0).sum()))
    frame(show.sort_values(["Postura", "Planta"], ascending=[True,True]), 540)
    csv_download("Exportar existencias (CSV)", show, "incubatrack_existencias.csv")
    st.caption(STORAGE_LEGEND)


def receipt_reference_options(data, index, lot):
    """Identidades explícitas: no deducir el año PR de la fecha de postura."""
    year,base,_=lot_parts(lot)
    if not base: return []
    external=external_reference(lot)
    if external: return [external]
    found=set()
    for pr,farm in index.get(base,[]):
        y,b,_=lot_parts(pr)
        if y and b==base and (not year or y==year) and txt(farm):
            found.add((f'{y}-{b}',txt(farm)))
    # El historial es una alternativa cuando el maestro no está disponible.
    if not found:
        for r in data['partidas']+data['planes']:
            y,b,_=lot_parts(r.get('lote_pr'))
            farm=txt(r.get('granja'))
            if y and b==base and (not year or y==year) and farm:
                found.add((f'{y}-{b}',farm))
    return sorted(found)


def receipt_age_reference(data, pr, farm, posture):
    """Usar solo edad verificable para la misma identidad y fecha de postura."""
    if not pr or not farm: return None
    ages={number(r.get('edad_repro')) for r in data['partidas']+data['planes']
          if norm(r.get('lote_pr'))==norm(pr) and norm(r.get('granja'))==norm(farm)
          and parse_date(r.get('fecha_postura'))==posture and 0<number(r.get('edad_repro'))<=100}
    return next(iter(ages)) if len(ages)==1 else None


def receipt_lot_display(lot):
    year,base,suffix=lot_parts(lot)
    if external_lot(lot): return f'{year}-{base}' if year else base
    return ' '.join(filter(None,(base,suffix))) if base else source_id(lot)


def receipt_business_key(p):
    # La misma línea de guía no se registra otra vez cambiando únicamente la cantidad.
    return (txt(p.get('planta')),txt(p.get('almacen')),receipt_lot_display(p.get('lote')),
            txt(p.get('tipo_hi')),parse_date(p.get('fecha_ingreso')),parse_dt(p.get('fecha_postura')),
            norm(p.get('documento')))


def validate_receipt_lines(data, parts):
    if not any(p.get('origen')=='EXTERNO' for p in parts): return
    previous={receipt_business_key(p) for p in data['partidas'] if p.get('origen')=='EXTERNO'}
    for p in parts:
        if p.get('origen')!='EXTERNO': continue
        key=receipt_business_key(p)
        if key in previous:
            raise ValueError('Esta línea de guía ya existe (lote, postura, clase y recepción). Revisa el historial; no repitas el ingreso cambiando la cantidad.')
        previous.add(key)


def receipt_groups(data, draft, plant, wh, fecha, doc, operator, token):
    if not draft or not txt(doc) or not txt(operator):
        raise ValueError('Agrega al menos una partida y completa guía y responsable.')
    if not isinstance(fecha,date) or fecha>now().date(): raise ValueError('Fecha de recepción inválida.')
    if not any(w['id_almacen']==wh for w in plant_warehouses(data,plant)):
        raise ValueError('El almacén ya no está activo en esta planta.')
    parts,moves=[],[]
    for r in draft:
        ext=external_reference(r.get('lote'))
        if ext:
            old_year,_,_=lot_parts(r.get('pr'))
            ext_year,ext_base,_=lot_parts(r.get('lote'))
            r={**r,'pr':f'{old_year}-{ext_base}' if old_year and not ext_year else ext[0],'granja':SAN_FERNANDO}
        fp=parse_dt(r.get('postura')); qty=number(r.get('cantidad'),-1); age=number(r.get('edad'),-1)
        if not txt(r.get('lote')) or not fp or fp.date()>fecha or qty<=0 or not 0<=age<=100 or r.get('clase') not in TIPOS_HI:
            raise ValueError('Revisa lote, postura, cantidad, edad y clase de cada partida.')
        pid=stable('PART','RECEPCION',token,r['id'])
        part=fields('partidas',dict(id_partida=pid,planta=plant,almacen=wh,lote=receipt_lot_display(r['lote']),
            lote_pr=r.get('pr',''),granja=r.get('granja',''),procedencia=r.get('granja',''),tipo_hi=r['clase'],
            fecha_postura=fp.isoformat(timespec='seconds'),edad_repro=age or '',fecha_ingreso=fecha.isoformat(),
            cantidad_inicial=qty,documento=txt(doc),responsable=txt(operator),ubicacion=r.get('ubicacion',''),
            observacion=r.get('nota',''),origen='EXTERNO',creado_en=stamp()))
        parts.append(part)
        moves.append(make_mov(token,part,'INGRESO',qty,fecha,txt(doc),txt(operator),obs=r.get('nota',''),mid=stable('MOV',pid)))
    validate_receipt_duplicates(data,parts)
    validate_receipt_lines(data,parts)
    return {'partidas':parts,'movimientos':moves}


def receipt_remove_line(key,rid):
    st.session_state[key]=[r for r in st.session_state.get(key,[]) if r['id']!=rid]


def receipt_edit_quantity(draft,rid,qty):
    if not isinstance(qty,int) or qty<=0: raise ValueError('La cantidad debe ser un entero positivo.')
    if not any(r['id']==rid for r in draft): raise ValueError('La partida ya no está en el borrador.')
    return [{**r,'cantidad':qty} if r['id']==rid else r for r in draft]


def show_receipts(data, scope):
    st.subheader('Registrar recepción de HI')
    st.caption('Una guía puede contener varios lotes. Agrega las partidas y registra la recepción una sola vez. Las transferencias se confirman en su propio módulo.')
    plant,wh=operation_scope(data,scope,'rec')
    draft_key=context_key('flow_receipt_draft',plant,wh)
    epoch=st.session_state.get('confirm_epoch',0)
    key=lambda name:context_key('flow_rec_'+name,plant,wh,epoch)
    draft=st.session_state.setdefault(draft_key,[])
    seed=st.session_state.get(draft_key+'_seed',{})
    edit_key=draft_key+'_edit'
    header_key=draft_key+'_header'
    previous=st.session_state.get(header_key,{}) if draft else {}
    a,b=st.columns(2,gap='small')
    fecha=a.date_input('Fecha de recepción *',value=previous.get('fecha',now().date()),max_value=now().date(),format='DD/MM/YYYY',key=key('date'))
    doc=b.text_input('Guía / documento *',value=previous.get('doc',''),key=key('doc'),placeholder='Número de guía')
    st.session_state[header_key]={'fecha':fecha,'doc':doc}
    operator=operation_operator(key('operator'))
    index=quality_widget('flow_rec_master',quiet=True)
    generation=st.session_state.get(key('line_version'),0)
    lk=lambda name,*ctx:context_key('flow_rec_line_'+name,plant,wh,epoch,generation,*ctx)
    with st.container(border=True):
        st.markdown('**Agregar partida**')
        a,b,c=st.columns(3,gap='small')
        lote=a.text_input('Lote de reproductoras *',value=seed.get('lot',''),key=lk('lot'),placeholder='Ej. 239 o 2026-239')
        fp=b.date_input('Fecha de postura *',value=fecha,max_value=fecha,format='DD/MM/YYYY',key=lk('posture',fecha))
        qty=c.number_input('Cantidad HI *',min_value=0,value=0,step=1,key=lk('qty'))
        options=receipt_reference_options(data,index,lote)
        pr=''; suggested_farm=''
        if len(options)==1:
            pr,suggested_farm=options[0]
            st.caption(f'Referencia identificada: {pr} · {suggested_farm}')
        elif options:
            choice=st.selectbox('Confirma el lote PR y la granja',[None,*options],format_func=lambda x:'Selecciona una referencia' if x is None else f'{x[0]} · {x[1]}',key=lk('identity',lote,tuple(options)))
            if choice: pr,suggested_farm=choice
        else:
            year,base,_=lot_parts(lote)
            if year and base: pr=f'{year}-{base}'
        a,b=st.columns(2,gap='small')
        farm=a.text_input('Granja / proveedor',value=suggested_farm or (seed.get('farm','') if norm(seed.get('lot'))==norm(lote) else ''),key=lk('farm',lote,pr,suggested_farm),disabled=bool(external_lot(lote)))
        suggested_age=receipt_age_reference(data,pr,farm,fp)
        age=b.number_input('Edad reproductora (semanas)',min_value=0,max_value=100,value=suggested_age or 0,step=1,key=lk('age',lote,pr,farm,fp,suggested_age))
        st.caption(('Edad sugerida por registros de la misma fecha de postura.' if suggested_age else 'Edad sin referencia verificable: ingrésala si la conoces; 0 significa sin dato.')+f' · {qty/HI_CAJA:,.2f} cajas equivalentes')
        with st.expander('Más datos de la partida (opcional)'):
            a,b,c=st.columns(3,gap='small')
            clase=a.selectbox('Clase HI',TIPOS_HI,key=lk('class'))
            hp=b.time_input('Hora de postura',value=dt_time(0,0),step=1800,key=lk('hour'))
            ubicacion=c.text_input('Ubicación / cámara',key=lk('location'))
            note=st.text_area('Observaciones sanitarias y de recepción',key=lk('note'),height=75)
        if st.button('Agregar partida',type='primary',use_container_width=True,key=lk('add'),disabled=not txt(lote) or qty<=0 or (bool(options) and not pr)):
            new=dict(id=uid('LINEA'),lote=receipt_lot_display(lote),pr=pr,granja=txt(farm),postura=datetime.combine(fp,hp).isoformat(timespec='seconds'),cantidad=int(qty),edad=int(age),clase=clase,ubicacion=ubicacion,nota=note)
            duplicate=any((receipt_lot_display(r['lote']),r['postura'],r['clase'])==(new['lote'],new['postura'],new['clase']) for r in draft)
            if duplicate: st.warning('Esta partida ya está en la recepción. Edita su cantidad desde la recepción en preparación.')
            else:
                st.session_state[draft_key]=[*draft,new]
                st.session_state[draft_key+'_seed']={'lot':pr+' '+lot_parts(lote)[2] if pr and lot_parts(lote)[2] else pr or lote,'farm':txt(farm)}
                st.session_state[key('line_version')]=generation+1
                st.rerun()
    if draft:
        total=sum(r['cantidad'] for r in draft)
        st.markdown('**Recepción en preparación**')
        for r in draft:
            with st.container(border=True):
                a,b,c=st.columns([4,1.25,1.25],gap='small')
                with a:
                    st.markdown(f"**Lote {html.escape(r['lote'])} · {fmt(r['cantidad'])} HI**")
                    st.caption(f"{display_date_short(r['postura'])} · {r['granja'] or 'Granja sin dato'} · {str(r['edad'])+' sem.' if r['edad'] else 'Edad sin dato'} · {r['cantidad']/HI_CAJA:,.2f} cajas · {r['clase']}")
                b.button('Editar',key=key('edit_'+r['id']),on_click=set_ui_choice,args=(edit_key,r['id']),use_container_width=True)
                c.button('Retirar',key=key('remove_'+r['id']),on_click=receipt_remove_line,args=(draft_key,r['id']),use_container_width=True)
                if st.session_state.get(edit_key)==r['id']:
                    x,y,z=st.columns([2,1,1],gap='small')
                    q=x.number_input('Cantidad corregida (HI)',min_value=1,value=int(r['cantidad']),step=1,key=key('edit_qty_'+r['id']))
                    if y.button('Guardar',type='primary',key=key('edit_save_'+r['id']),use_container_width=True):
                        st.session_state[draft_key]=receipt_edit_quantity(draft,r['id'],int(q)); st.session_state.pop(edit_key,None); st.rerun()
                    z.button('Cancelar',key=key('edit_cancel_'+r['id']),on_click=set_ui_choice,args=(edit_key,None),use_container_width=True)
        st.markdown(f'<div class="flow-receipt-summary"><div><small>Total de recepción · {len(draft)} partidas</small><strong>{fmt(total)} HI</strong></div><div><small>Cajas equivalentes</small><strong>{total/HI_CAJA:,.2f}</strong></div></div>',unsafe_allow_html=True)
        missing=sum(not r['edad'] or not r['granja'] for r in draft)
        if missing: st.caption(f'{missing} partidas con edad o granja pendiente. Se conservarán como datos sin identificar.')
        ready=False
        try:
            if st.session_state.get(edit_key) in {r['id'] for r in draft}:
                st.caption('Guarda o cancela la edición de la partida antes de registrar.')
            elif txt(doc) and txt(operator):
                receipt_groups(data,draft,plant,wh,fecha,doc,operator,'PREVIEW')
                ready=True
            else: st.caption('Completa la guía y el responsable para registrar la recepción.')
        except ValueError as exc: st.warning(str(exc))
        confirmed=st.checkbox('Confirmo que todas las partidas corresponden a una recepción real.',key=confirm_key('flow_rec_confirm',plant,wh,fecha,doc,operator,draft),disabled=not ready)
        if st.button('Registrar recepción',type='primary',use_container_width=True,key=key('save'),disabled=not ready or not confirmed):
            try:
                if not confirmed: raise ValueError('Confirma la recepción antes de guardar.')
                token=pending_id('flow_rec_'+draft_key,'REC')
                groups=receipt_groups(data,draft,plant,wh,fecha,doc,operator,token)
                batch_write(groups)
                st.session_state.pop(draft_key,None)
                st.session_state.pop(header_key,None)
                st.session_state.pop(draft_key+'_seed',None)
                st.session_state.pop(edit_key,None)
                reset_id('flow_rec_'+draft_key)
                st.session_state['flow_receipt_success']=(plant,fecha,fmt(total),len(draft),txt(doc))
                result(f'Recepción registrada: {fmt(total)} HI · {len(draft)} partidas · {PLANTAS[plant]}.')
            except Exception as exc: friendly_error(exc)
    rec=sorted((r for r in data['partidas'] if r.get('origen')=='EXTERNO' and r['planta']==plant and r['almacen']==wh),key=lambda r:(r['fecha_ingreso'],r.get('creado_en','')),reverse=True)
    with st.expander('Recepciones recientes'):
        frame([{'Fecha':display_date_short(r['fecha_ingreso']),'Lote':r['lote'],'Granja':r['granja'],'Cantidad HI':number(r['cantidad_inicial']),'Guía':r['documento'],'Responsable':r['responsable']} for r in rec[:50]],310)



def unified_context(plant,wh,fecha,mid,plan_day=None):
    return context_key('unified_loading',plant,wh,fecha.isoformat(),mid,plan_day or '',st.session_state.get('confirm_epoch',0))


def unified_pending(data,plant,day):
    done=executed(data)
    return [p for p in latest_plans(data,plant) if p['fecha_carga']==day and number(p['cantidad'])>done[p['id_plan']]]


def unified_options(data,plant,wh,fecha,mid,plan_day=None):
    physical=loading_options(data,plant,wh,fecha)
    if not plan_day: return physical
    machine=next((m for m in active_machines(data,plant) if m['id_maquina']==mid),None)
    done=executed(data)
    pending=[p for p in latest_plans(data,plant) if p["fecha_carga"]==plan_day and number(p["cantidad"])>done[p["id_plan"]]]
    rows=[]
    for p in pending:
        if not machine or (p.get('incubadora') and not machine_matches(p['incubadora'],machine)): continue
        matches=[r for r in physical if plan_matches(r,p)]
        remain=number(p['cantidad'])-done[p['id_plan']]
        cap=min(remain,plan_compatible_qty26(physical,p))
        farms={txt(r.get('granja')) for r in matches if txt(r.get('granja'))}
        farm=txt(p.get('granja')) or (next(iter(farms)) if len(farms)==1 else '')
        rows.append(dict(p,id_partida='PLAN:'+p['id_plan'],saldo=max(0,cap),granja=farm,tipo_hi='OK',
            unified_plan=True,plan_pending=remain,plan_date=display_date_short(plan_day)))
    # No permitir que una línea pendiente de esta jornada se registre como adicional.
    extras=[r for r in physical if not any(plan_matches(r,p) for p in pending)]
    rows.sort(key=lambda r:(storage_days(r.get('fecha_postura'),fecha) is None,-(storage_days(r.get('fecha_postura'),fecha) or 0),txt(r['lote']),txt(r['id_partida'])))
    return rows+extras


def unified_moves(data,lines,plant,wh,actual,mid,plan_day,doc,operator,obs='', *, preview_options=None):
    if not lines: raise ValueError('Selecciona al menos una partida.')
    validate_lines(lines)
    cap=machine_capacity(data,plant,mid)
    total=sum(number(r['cantidad']) for r in lines)
    if cap is not None and total>cap: raise ValueError(f'{mid}: capacidad máxima {fmt(cap)} HI. Reduce {fmt(total-cap)} HI.')
    if not txt(doc) or not txt(operator) or actual>now().date(): raise ValueError('Fecha real, orden y responsable obligatorios.')
    if mid not in {m['id_maquina'] for m in available_machines(data,plant)}: raise ValueError('La incubadora ya no está disponible.')
    if wh not in {w['id_almacen'] for w in plant_warehouses(data,plant)}: raise ValueError('El almacén ya no está disponible.')
    options={r['id_partida']:r for r in (preview_options if preview_options is not None else unified_options(data,plant,wh,actual,mid,plan_day))}
    moves=[]
    requests=[]
    for line in lines:
        rid=line['id_partida']; qty=number(line['cantidad']); r=options.get(rid)
        if not r or qty<=0 or qty>number(r['saldo']): raise ValueError('El saldo o la programación cambió. Revisa las partidas seleccionadas.')
        if storage_days(r.get('fecha_postura'),actual) is None: raise ValueError('Fecha de postura incompatible con la carga.')
        if r.get('unified_plan'):
            requests.append(dict(id_plan=r['id_plan'],machine=mid,qty=qty,lote=r['lote']))
    if requests:
        moves=bulk_execution_rows(data,requests,plant,wh,actual,doc,operator)
    op=stable('UNIFIED',plant,wh,mid,actual.isoformat(),norm(doc))
    for line in lines:
        rid=line['id_partida']; r=options[rid]
        if r.get('unified_plan'): continue
        qty=number(line['cantidad'])
        moves.append(make_mov(op,r,'CARGA',qty,actual,doc,operator,machine=mid,obs=obs,mid=stable('MOV',op,rid)))
    # Validación conjunta: incluso si dos líneas del plan consumen la misma partida.
    smart_validate_write(data,{'movimientos':moves})
    return moves


def unified_plan_risk(data,moves,plant,actual):
    done=executed(data)
    plans=[p for p in latest_plans(data,plant) if number(p['cantidad'])>done[p['id_plan']]]
    if not plans: return 0
    # El stock vigente se comparte entre jornadas vencidas y futuras.
    before=sum(r['Faltante simulado'] for r in allocate_preview(data,plans,available_at=now().date()))
    after=sum(r['Faltante simulado'] for r in allocate_preview({**data,'movimientos':data['movimientos']+moves},plans,available_at=now().date()))
    return max(0,after-before)


def suggested_loading(data,plant,wh,actual,mid,plan_day,options=None):
    """Borrador conservador: no sugiere críticos, clase no OK, ni extras de un plan.
    La disponibilidad se valida conjuntamente y nunca se escribe ni reserva stock.
    """
    cap=machine_capacity(data,plant,mid)
    if not cap: return {}
    options=options if options is not None else unified_options(data,plant,wh,actual,mid,plan_day)
    done=executed(data)
    protected=[p for p in latest_plans(data,plant) if number(p['cantidad'])>done[p['id_plan']]]
    candidates=[]
    for r in options:
        days=storage_days(r.get('fecha_postura'),actual)
        if days is None or days>STORAGE_INTERMEDIATE or number(r.get('saldo'))<=0: continue
        if plan_day:
            if not r.get('unified_plan'): continue
            # plan_matches y el asignador solo permiten existencias OK.
        elif r.get('tipo_hi')!='OK' or any(plan_matches(r,p) for p in protected): continue
        candidates.append(r)
    candidates.sort(key=lambda r:(-(storage_days(r['fecha_postura'],actual) or 0),txt(r['lote']),r['id_partida']))
    draft={}
    lookup={r['id_partida']:r for r in options}
    for r in candidates:
        remaining=cap-sum(draft.values())
        if remaining<=0: break
        hi=min(remaining,number(r['saldo'])); lo=0
        # Verificar la combinación completa para evitar consumir un mismo saldo dos veces.
        first=True
        while lo<hi:
            q=hi if first else (lo+hi+1)//2
            first=False
            tentative={**draft,r['id_partida']:q}
            lines=[dict(id_partida=rid,cantidad=n,disponible=lookup[rid]['saldo']) for rid,n in tentative.items()]
            try:
                moves=unified_moves(data,lines,plant,wh,actual,mid,plan_day,'SUGERENCIA-PREVIA','Previsualización',preview_options=options)
                if unified_plan_risk(data,moves,plant,actual): raise ValueError('Riesgo para otras jornadas')
            except ValueError: hi=q-1
            else: lo=q
        if lo: draft[r['id_partida']]=lo
    return draft


def apply_suggested_loading(ctx,proposal,lookup):
    if loading_draft(ctx): return
    for rid,qty in proposal.items():
        cap=number(lookup[rid]['saldo'])
        loading_set(ctx,rid,qty,stock=cap)


def unified_commit(data,lines,plant,wh,actual,mid,plan_day,doc,operator,obs):
    moves=unified_moves(data,lines,plant,wh,actual,mid,plan_day,doc,operator,obs)
    def signature(rows):
        return sorted((r['id_movimiento'],r['id_partida'],number(r['cantidad']),r.get('id_plan','')) for r in rows)
    def recheck(fresh):
        if signature(unified_moves(fresh,lines,plant,wh,actual,mid,plan_day,doc,operator,obs))!=signature(moves):
            raise ValueError('Cambió la distribución del stock. Actualiza y revisa la carga.')
    batch_write({'movimientos':moves},precondition=recheck)
    st.session_state['inc_return_plant12']=plant
    st.session_state['inc_cycle_plant']=plant
    st.session_state[context_key('inc_selected',plant)]=mid
    st.session_state[context_key('inc_filter',plant)]='Todas'
    # Regresar al panel con la jornada utilizada, también en modo práctica.
    plan26_open_machines(plant,plan_day)
    result(f'Carga registrada: {fmt(sum(number(r["cantidad"]) for r in moves))} HI · {mid}. Stock actualizado; incubadora ocupada.',None,(plant,actual.isoformat()))

# Rev. 37: respaldo explícito de una carga en preparación, no una operación de inventario.
# No se persiste en el servidor ni se confunde con la recuperación del diario QA.
DRAFT37_SCHEMA = 'incubatrack-carga-v1'
DRAFT37_MAX_BYTES = 128 * 1024


def draft37_context(plant, wh, actual, mid, plan_day, doc, owner, practice):
    return dict(plant=plant, warehouse=wh, machine=mid, day=actual.isoformat(),
                plan=plan_day or '', document=txt(doc), owner=owner, practice=bool(practice))


def draft37_encode(context, draft):
    if not context['document'] or not context['owner']:
        raise ValueError('Completa la orden y el responsable antes de respaldar la carga.')
    rows=[{'id':rid,'hi':qty} for rid,qty in draft.items() if type(qty) is int and qty>0]
    if not rows: raise ValueError('No hay cantidades para respaldar.')
    blob=json.dumps(dict(schema=DRAFT37_SCHEMA, context=context, lines=rows),ensure_ascii=False).encode('utf-8')
    if len(blob)>DRAFT37_MAX_BYTES: raise ValueError('El borrador supera el tamaño permitido.')
    return blob


def draft37_restore(blob, context, data, actual):
    # Archivo no confiable: solo números e identificadores, sin ejecutar nada.
    if not isinstance(blob,bytes) or not 0<len(blob)<=DRAFT37_MAX_BYTES:
        raise ValueError('El archivo de borrador no tiene un tamaño válido.')
    try: obj=json.loads(blob)
    except (ValueError,UnicodeError,RecursionError) as exc:
        raise ValueError('No se reconoce el archivo de borrador.') from exc
    if not isinstance(obj,dict) or obj.get('schema')!=DRAFT37_SCHEMA or obj.get('context')!=context:
        raise ValueError('El borrador no coincide con esta máquina, almacén, fecha, jornada, orden, responsable o ambiente de trabajo.')
    rows=obj.get('lines')
    if not isinstance(rows,list) or not 0<len(rows)<=500:
        raise ValueError('El borrador no contiene partidas válidas.')
    draft={}
    for r in rows:
        if not isinstance(r,dict): raise ValueError('Partida inválida en el borrador.')
        rid,qty=r.get('id'),r.get('hi')
        if not isinstance(rid,str) or not 0<len(rid)<=200 or rid in draft or type(qty) is not int or not 0<qty<=10000000:
            raise ValueError('El borrador contiene partidas repetidas o cantidades inválidas.')
        draft[rid]=qty
    plant,wh,mid,plan_day=(context[k] for k in ('plant','warehouse','machine','plan'))
    lookup={r['id_partida']:r for r in unified_options(data,plant,wh,actual,mid,plan_day or None)}
    lines=[dict(id_partida=rid,cantidad=qty,disponible=number(lookup.get(rid,{}).get('saldo'))) for rid,qty in draft.items()]
    unified_moves(data,lines,plant,wh,actual,mid,plan_day or None,context['document'],context['owner'])
    return draft


def show_draft37(data, plant, wh, actual, mid, plan_day, doc):
    user=None if practice_active() else auth36_user()
    owner=auth36_label(user) if user else txt(st.session_state.get('operador'))
    context=draft37_context(plant,wh,actual,mid,plan_day,doc,owner,practice_active())
    ctx=unified_context(plant,wh,actual,mid,plan_day)
    draft=loading_draft(ctx)
    with st.expander('Respaldo y recuperación de esta carga (opcional)'):
        st.caption('Descarga la selección antes de cerrar el navegador. Para recuperarla, elige la misma máquina, fecha, jornada, almacén y orden. No guarda ni reserva huevos.')
        if not context['document'] or not owner:
            st.caption('Completa la orden y el responsable en el contexto de trabajo.'); return
        if any(q>0 for q in draft.values()):
            try:
                blob=draft37_encode(context,draft)
                st.download_button('Guardar borrador de carga',blob,file_name=f'incubatrack_borrador_{actual:%Y%m%d}.json',mime='application/json',key=context_key('draft37_download',ctx),use_container_width=True)
            except ValueError as exc: st.warning(str(exc))
            st.caption('Para recuperar otro borrador, vacía primero la selección actual.')
            return
        upload=st.file_uploader('Recuperar borrador JSON',type=['json'],key=context_key('draft37_upload',ctx))
        if upload is not None and st.button('Validar y recuperar selección',key=context_key('draft37_restore',ctx),use_container_width=True):
            try:
                if not auth36_allowed('administrador','incubacion'): raise ValueError('Tu perfil no puede registrar cargas.')
                fresh=read_fresh()
                recovered=draft37_restore(upload.getvalue(),context,fresh,actual)
                draft.clear(); draft.update(recovered)
                # Sin restaurar autorizaciones anteriores ni valores de widgets obsoletos.
                cap=machine_capacity(fresh,plant,mid)
                lookup={r['id_partida']:r for r in unified_options(fresh,plant,wh,actual,mid,plan_day)}
                for rid,qty in recovered.items():
                    upper=max(qty,loading_limit(draft,rid,number(lookup[rid]['saldo']),cap))
                    st.session_state.pop(context_key('loading_qty30',ctx,rid,upper),None)
                st.session_state[context_key('one_review_mode',ctx)]=True
                nonce=context_key('draft37_approval',ctx)
                st.session_state[nonce]=st.session_state.get(nonce,0)+1
                st.session_state['notice']='Borrador recuperado y revalidado. Revisa antes de confirmar; no se registraron movimientos.'
                st.rerun()
            except Exception as exc: friendly_error(exc,reading=True)


def show_loads(data, scope):
    if not auth36_allowed('administrador','incubacion'):
        st.info('Tu perfil permite consultar cargas, pero no registrar su ejecución.'); return
    header("Nueva carga", "Selecciona los huevos y confirma la carga real de la incubadora.")
    route=st.session_state.get('one_manual_route15')
    if isinstance(route,(tuple,list)) and len(route)==2:
        if scope not in ('REG',route[0]):
            st.info('Cambiaste de planta. Vuelve a incubadoras para elegir una máquina de esta planta.')
            return
        # La planta de una carga abierta desde una incubadora no cambia por un rerun.
        plant, wh = operation_scope(data, route[0], "load")
    else:
        plant, wh = operation_scope(data, scope, "load")
    configured = active_machines(data, plant)
    mach = available_machines(data, plant)
    if not configured:
        st.warning("Antes de registrar una carga, configura las incubadoras reales de esta planta en Catálogos.")
        return
    st.caption(f'{len(mach)} de {len(configured)} incubadoras disponibles')
    if not mach:
        st.warning('No hay incubadoras disponibles. Libera una máquina cuando termine su ciclo físico.')
        st.button('Consultar incubadoras',on_click=go_page,args=('Confirmar','Incubadoras'),key='manual_inc_status')
        return
    a,b,c = st.columns(3)
    machine_ids = [m["id_maquina"] for m in mach]
    machine_key = context_key('loading_machine_choice', plant)
    requested = st.session_state.pop('inc_open_load', None)
    if isinstance(route,(tuple,list)) and len(route)==2 and route[0]==plant:
        mid=route[1]
        if mid not in machine_ids:
            st.warning('La incubadora seleccionada ya no está disponible. Vuelve al panel para elegir otra.')
            return
        a.markdown(f'<div class="sl-machine-context"><small>Incubadora seleccionada</small><b>{html.escape(mid)}</b></div>',unsafe_allow_html=True)
    else:
        if requested and requested[0] == plant:
            st.session_state[machine_key] = requested[1] if requested[1] in machine_ids else None
        if machine_key not in st.session_state or st.session_state[machine_key] not in machine_ids:
            st.session_state[machine_key] = None
        mid = a.selectbox("Incubadora *", machine_ids, index=None,
            key=machine_key, placeholder='Selecciona una incubadora',
            format_func=lambda id_: next((f'{m["nombre"]} · {id_}' if m["nombre"]!=id_ else id_) for m in mach if m["id_maquina"] == id_))
        if mid is None:
            st.caption('Selecciona una incubadora disponible para preparar la carga.'); return
    capacity=machine_capacity(data,plant,mid)
    if capacity: a.caption(f'Capacidad: {fmt(capacity)} HI · {capacity/HI_CAJA:,.2f} cajas')
    epoch=st.session_state.get('confirm_epoch',0)
    requested_day=st.session_state.get('unified_requested_day')
    formkey=context_key('unified_form',plant,wh,mid,requested_day,epoch)
    fecha = b.date_input("Fecha de carga", value=now().date(), max_value=now().date(), format="DD/MM/YYYY", key=formkey+'_date')
    doc = c.text_input("Orden / documento de carga *", key=formkey+'_doc')
    if not fecha: return
    done=executed(data)
    days=sorted({p['fecha_carga'] for p in latest_plans(data,plant) if number(p['cantidad'])>done[p['id_plan']]})
    plan_day=None
    if requested_day and requested_day not in days:
        st.caption('La jornada de origen ya no tiene pendientes. Puedes elegir otra jornada o una carga adicional.')
    if days:
        default=requested_day if requested_day in days else fecha.isoformat() if fecha.isoformat() in days else next((d for d in days if d<fecha.isoformat()),None)
        choices=[None]+days
        plan_day=st.selectbox('Programación vinculada',choices,index=choices.index(default),format_func=lambda d:plan_day_label(d) if d else 'Sin programación (carga adicional)',key=formkey+'_plan')
    if plan_day:
        remaining=sum(max(0,number(p['cantidad'])-done[p['id_plan']]) for p in unified_pending(data,plant,plan_day))
        st.markdown(f'<div class="oi-load-context"><div><small>PROGRAMACIÓN VINCULADA</small><b>{html.escape(display_date_short(plan_day))}</b></div><div><small>Pendiente de jornada</small><b>{fmt(remaining)} HI</b></div><div><small>Capacidad de máquina</small><b>{fmt(capacity)+" HI" if capacity else "Por configurar"}</b></div></div>',unsafe_allow_html=True)
    elif days:
        st.caption('Si la carga corresponde a Planeamiento, selecciona su jornada antes de confirmar.')
    show_draft37(data,plant,wh,fecha,mid,plan_day,doc)
    st.caption('Elige los huevos y revisa la carga antes de confirmar.')
    lines = manual_load_lines(data, plant, wh, fecha, mid,plan_day)
    if mobile_device() and not st.session_state.get(context_key('one_review_mode',unified_context(plant,wh,fecha,mid,plan_day))): return
    st.divider()
    operator=operation_operator(formkey+'_resp')
    with st.expander('Observaciones (opcional)'):
        notes=st.text_area('Observaciones de carga',key=formkey+'_notes')
    ready=False
    if lines and doc.strip() and operator.strip():
        try:
            unified_moves(data,lines,plant,wh,fecha,mid,plan_day,doc,operator,notes)
            ready=True
        except ValueError as exc: st.warning(str(exc))
    elif lines and (not doc.strip() or not operator.strip()):
        st.caption('Completa la orden y el responsable para habilitar la confirmación.')
    if ready: st.caption(f'Lista para confirmar · {mid} · {fmt(sum(x["cantidad"] for x in lines))} HI. La incubadora quedará ocupada.')
    confirm_text='Confirmo la incubadora, la orden y las cantidades realmente cargadas'
    if plan_day and plan_day!=fecha.isoformat() and any(r['id_partida'].startswith('PLAN:') for r in lines):
        confirm_text=f'Confirmo que la carga programada para el {display_date_short(plan_day)} se realizó físicamente el {display_date_short(fecha)}, en la máquina y cantidades indicadas.'
    confirm=st.checkbox(confirm_text,key=confirm_key('load_ok',plant,wh,mid,fecha,plan_day,doc,operator,lines,st.session_state.get(context_key('draft37_approval',unified_context(plant,wh,fecha,mid,plan_day)),0)),disabled=not ready)
    if st.button('Confirmar carga de HI',type='primary',key='loading_save',disabled=not ready or not confirm,use_container_width=True):
        try:
            unified_commit(data,lines,plant,wh,fecha,mid,plan_day,doc,operator,notes)
        except Exception as exc: friendly_error(exc)
    with st.expander("Últimas cargas"):
        ms = [m for m in effective_loads(data) if m["planta"] == plant]
        parts={p['id_partida']:p for p in data['partidas']}
        frame([{"Fecha":display_date_short(m["fecha_movimiento"]),"Máquina":m["id_maquina"] or "Pendiente (histórico)",
            "Lote":parts.get(m['id_partida'],{}).get('lote','—'),"HI":number(m["cantidad"]),"Orden":m["documento"],"Responsable":m["responsable"]} for m in ms[-80:][::-1]], 300)


def pending_transfer_lines(data, cutoff=None, scope="REG"):
    cutoff = cutoff or now().date()
    heads = {t["id_transferencia"]:t for t in data["transferencias"] if parse_date(t["fecha_despacho"]) and parse_date(t["fecha_despacho"]) <= cutoff}
    received = defaultdict(int)
    for r in data["confirmaciones"]:
        dt = parse_date(r.get("fecha_recepcion"))
        if dt and dt <= cutoff:
            received[r["id_linea"]] += number(r["cantidad_conforme"])+number(r["cantidad_rechazada"])+number(r["cantidad_faltante"])
    rows = []
    for line in data["lineas"]:
        h = heads.get(line["id_transferencia"])
        if h is None or scope not in ("REG", h["planta_origen"], h["planta_destino"]):
            continue
        sent = number(line["cantidad_enviada"])
        pend = sent - received[line["id_linea"]]
        if pend > 0:
            rows.append({**line, **h, "pendiente":pend, "recibido_total":received[line["id_linea"]]})
    return rows


def show_transfers(data, scope):
    user=None if practice_active() else auth36_user()
    if user and user['plant']!='REG':
        st.info('Las transferencias entre plantas se gestionan con un perfil regional autorizado.'); return
    header("Transferencias entre plantas", "Despacho → tránsito → confirmación en destino. Solo los huevos conformes ingresan al inventario receptor.")
    tab1,tab2,tab3 = st.tabs(["Despachar", "Confirmar llegada", "Seguimiento"])
    with tab1:
        plant, wh = operation_scope(data, scope, "send")
        destinations = [p for p in PLANTAS if p != plant]
        c1,c2 = st.columns(2)
        dest = c1.selectbox("Planta destino *", destinations, format_func=lambda c:PLANTAS[c], key="dest_plant")
        dest_whs = plant_warehouses(data,dest)
        if not dest_whs:
            st.error("La planta destino debe tener un almacén activo.")
        else:
            dest_wh = c2.selectbox("Almacén destino *", [x["id_almacen"] for x in dest_whs],
                         format_func=lambda i:next(w["nombre"] for w in dest_whs if w["id_almacen"]==i))
            a,b = st.columns(2)
            fecha = a.date_input("Fecha despacho",now().date(), max_value=now().date(), key="send_date")
            doc = b.text_input("Guía de remisión / documento *", key="send_doc")
            a,b,c = st.columns(3)
            carrier = a.text_input("Transportista", key="send_carrier")
            plate = b.text_input("Placa", key="send_plate")
            logtag = c.text_input("ID LogTag", key="send_logtag")
            st.markdown("**Detalle de huevos a transferir:**")
            lines = chosen_lines(data, plant, wh, "send")
            total = sum(x["cantidad"] for x in lines)
            a,b = st.columns([3,1])
            operator = a.text_input("Responsable de despacho *", value=st.session_state.get("operador", ""), key="send_resp")
            b.metric("HI a enviar",fmt(total))
            note = st.text_area("Observaciones del transporte",key="send_note")
            confirm = st.checkbox("Confirmo el destino, guía y cantidades despachadas",key=confirm_key("send_ok",plant,wh,dest,dest_wh,fecha,doc,operator,lines))
            if st.button("Registrar salida a tránsito",type="primary", disabled=total<=0 or not confirm or not doc.strip() or not operator.strip(), use_container_width=True):
                try:
                    if not (doc.strip() and operator.strip() and confirm):
                        raise ValueError("Documento, responsable y confirmación son obligatorios.")
                    validate_lines(lines)
                    fresh = read_fresh()
                    txid = pending_id("send","TR")
                    require_unique(fresh,"transferencias","id_transferencia",txid)
                    lookup = {p["id_partida"]:p for p in fresh["partidas"]}
                    moves, detail = [], []
                    for x in lines:
                        p = lookup.get(x["id_partida"])
                        if not p or p["planta"] != plant or p["almacen"] != wh:
                            raise ValueError("Hay partidas de otro almacén.")
                        moves.append(make_mov(txid,p,"TRANSFERENCIA_SALIDA",x["cantidad"],fecha,doc,operator,transfer=txid,obs=note))
                        detail.append(fields("lineas",{"id_linea":uid("LIN"),"id_transferencia":txid,
                             "id_partida_origen":p["id_partida"],"cantidad_enviada":x["cantidad"],"creado_en":stamp()}))
                    validate_deltas(fresh,moves)
                    head = fields("transferencias",{"id_transferencia":txid,"fecha_despacho":fecha.isoformat(),
                       "planta_origen":plant,"almacen_origen":wh,"planta_destino":dest,"almacen_destino":dest_wh,
                       "documento":doc,"responsable":operator,"transportista":carrier,"placa":plate,
                       "logtag":logtag,"observacion":note,"creado_en":stamp()})
                    batch_write({"transferencias":[head],"lineas":detail,"movimientos":moves})
                    reset_id("send")
                    result(f"Transferencia {txid}: {fmt(total)} HI despachados hacia {PLANTAS[dest]}.")
                except Exception as exc:
                    friendly_error(exc)
    with tab2:
        pending = pending_transfer_lines(data,scope=scope)
        if not pending:
            st.success("No existen transferencias pendientes en el ámbito seleccionado.")
        else:
            txs = sorted({x["id_transferencia"] for x in pending})
            descriptions = {x["id_transferencia"]: f"{x['id_transferencia']} · {PLANTAS[x['planta_origen']]} → {PLANTAS[x['planta_destino']]}" for x in pending}
            transfer_id = st.selectbox("Transferencia en tránsito",txs,format_func=lambda x:descriptions[x],key="arrival_tx")
            lines = [x for x in pending if x["id_transferencia"]==transfer_id]
            choice = st.selectbox("Partida enviada",[x["id_linea"] for x in lines],
                format_func=lambda id_:f"{id_[-8:]} · pendiente {fmt(next(l['pendiente'] for l in lines if l['id_linea']==id_))} HI")
            line = next(x for x in lines if x["id_linea"]==choice)
            p0 = next((p for p in data["partidas"] if p["id_partida"]==line["id_partida_origen"]),None)
            if p0 is None:
                st.error("La partida de origen no existe; requiere revisión de auditoría.")
            else:
                st.info(f"Origen: {PLANTAS[line['planta_origen']]} · Destino: {PLANTAS[line['planta_destino']]} · "
                        f"Lote: {p0['lote']} / {p0['tipo_hi']} · Pendiente: {fmt(line['pendiente'])} HI")
                with st.form(confirm_key("arrival_form",choice,line["pendiente"])):
                    a,b,c = st.columns(3)
                    ok = a.number_input("HI conformes",min_value=0, max_value=int(line["pendiente"]),step=1)
                    reject = b.number_input("HI rechazados",min_value=0,max_value=int(line["pendiente"]),step=1)
                    missing = c.number_input("HI faltantes",min_value=0,max_value=int(line["pendiente"]),step=1)
                    a,b = st.columns(2)
                    f_arrive = a.date_input("Fecha recepción",now().date(),min_value=parse_date(line["fecha_despacho"]),max_value=now().date())
                    doc = b.text_input("Acta / guía de recepción *")
                    operator = st.text_input("Responsable receptor *",value=st.session_state.get("operador",""))
                    location = st.text_input("Ubicación física en destino",value=p0.get("ubicacion", ""))
                    note = st.text_area("Diferencias, embalaje y temperatura observada",height=75)
                    sure = st.checkbox("Confirmo la cantidad realmente recibida y las diferencias documentadas")
                    sent = st.form_submit_button("Confirmar recepción",type="primary")
                if sent:
                    try:
                        qty = int(ok)+int(reject)+int(missing)
                        if qty<=0 or qty>line["pendiente"]:
                            raise ValueError("Las cantidades deben sumar entre 1 y el pendiente de la línea.")
                        if not (doc.strip() and operator.strip() and sure):
                            raise ValueError("Documento, responsable y confirmación obligatorios.")
                        fresh = read_fresh()
                        latest = next((x for x in pending_transfer_lines(fresh,scope="REG") if x["id_linea"]==choice),None)
                        if latest is None or qty>latest["pendiente"]:
                            raise ValueError("El pendiente cambió desde que abriste el formulario. Actualiza la pantalla.")
                        confirmation_id = pending_id("arrival","CONF")
                        require_unique(fresh,"confirmaciones","id_confirmacion",confirmation_id)
                        parent = next(p for p in fresh["partidas"] if p["id_partida"]==latest["id_partida_origen"])
                        child_id = "PART-"+uuid.uuid5(NS,confirmation_id).hex[:20].upper() if ok>0 else ""
                        record = fields("confirmaciones",{"id_confirmacion":confirmation_id,"id_transferencia":transfer_id,
                            "id_linea":choice,"fecha_recepcion":f_arrive.isoformat(),"cantidad_conforme":int(ok),
                            "cantidad_rechazada":int(reject),"cantidad_faltante":int(missing),"id_partida_destino":child_id,
                            "documento":doc,"responsable":operator,"observacion":note,"creado_en":stamp()})
                        groups = {"confirmaciones":[record]}
                        if ok>0:
                            part = fields("partidas",{"id_partida":child_id,"planta":latest["planta_destino"],
                              "almacen":latest["almacen_destino"],"ubicacion":location,"lote":parent["lote"],
                              "granja":parent["granja"],"lote_pr":parent.get("lote_pr", ""),"fecha_llegada_original":f_arrive.isoformat(),"procedencia":parent["procedencia"],"tipo_hi":parent["tipo_hi"],
                              "fecha_postura":parent["fecha_postura"],"edad_repro":parent["edad_repro"],
                              "fecha_ingreso":f_arrive.isoformat(),"cantidad_inicial":int(ok),"documento":doc,
                              "responsable":operator,"observacion":note,"origen":"TRANSFERENCIA",
                              "id_partida_padre":parent["id_partida"],"id_transferencia":transfer_id,
                              "id_linea_transferencia":choice,"creado_en":stamp()})
                            movement = make_mov(confirmation_id,part,"INGRESO",int(ok),f_arrive,doc,operator,
                                               transfer=transfer_id,obs=note)
                            groups.update({"partidas":[part],"movimientos":[movement]})
                        batch_write(groups)
                        reset_id("arrival")
                        result(f"Recepción confirmada: {fmt(ok)} HI conformes; {fmt(reject)} rechazados; {fmt(missing)} faltantes.")
                    except Exception as exc:
                        friendly_error(exc)
    with tab3:
        pending = pending_transfer_lines(data,scope=scope)
        st.subheader("Pendientes por recibir")
        frame([{"Transferencia":r["id_transferencia"],"Origen":PLANTAS[r["planta_origen"]],
           "Destino":PLANTAS[r["planta_destino"]],"Guía":r["documento"],"Enviados":number(r["cantidad_enviada"]),
           "Procesados":r["recibido_total"],"En tránsito":r["pendiente"],"Línea":r["id_linea"]} for r in pending],340)
        st.subheader("Recepciones confirmadas")
        frame([{"Fecha":r["fecha_recepcion"],"Transferencia":r["id_transferencia"],"Conformes":number(r["cantidad_conforme"]),
          "Rechazados":number(r["cantidad_rechazada"]),"Faltantes":number(r["cantidad_faltante"]),
          "Documento":r["documento"],"Responsable":r["responsable"]} for r in data["confirmaciones"][-70:][::-1]],310)


def show_adjustment(data, scope):
    header("Bajas y ajustes", "Correcciones sustentadas documentalmente; los registros anteriores nunca se editan ni eliminan.")
    plant, wh = operation_scope(data,scope,"adjust")
    opts = asof_options(data,plant,wh,now().date())
    if not opts:
        st.info("Sin existencias en el almacén seleccionado.")
        return
    id_ = st.selectbox("Partida",[r["id_partida"] for r in opts],format_func=lambda k:label_partida(next(r for r in opts if r["id_partida"]==k)))
    part = next(r for r in opts if r["id_partida"]==id_)
    c1,c2,c3 = st.columns(3)
    kind = c1.selectbox("Movimiento",["BAJA","AJUSTE +","AJUSTE -"])
    qty = c2.number_input("Cantidad HI",min_value=1,step=1)
    date_op = c3.date_input("Fecha",now().date(),max_value=now().date())
    a,b = st.columns(2)
    doc = a.text_input("Documento / acta *")
    operator = b.text_input("Responsable *",value=st.session_state.get("operador",""))
    cause = st.selectbox("Causa *",["Diferencia de inventario","Rotura","Contaminación","Clasificación","Error de registro","Otro"])
    note = st.text_area("Justificación detallada *")
    sure = st.checkbox("Confirmo que el ajuste o baja cuenta con sustento documental",key=confirm_key("adjust_ok",id_,kind,qty,date_op,doc,operator,cause,note))
    if st.button("Registrar ajuste/baja", type="primary",use_container_width=True,disabled=not sure or not doc.strip() or not operator.strip() or not note.strip()):
        try:
            if not (doc.strip() and operator.strip() and note.strip() and sure):
                raise ValueError("Acta, responsable, justificación y confirmación son obligatorios.")
            fresh = read_fresh()
            p = next((x for x in fresh["partidas"] if x["id_partida"]==id_),None)
            if not p:
                raise ValueError("La partida ya no existe.")
            op = pending_id("adjust")
            require_unique(fresh,"movimientos","id_operacion",op)
            m = make_mov(op,p,kind,int(qty),date_op,doc,operator,cause=cause,obs=note)
            validate_deltas(fresh,[m])
            batch_write({"movimientos":[m]})
            reset_id("adjust")
            result(f"{kind} registrado por {fmt(qty)} HI.")
        except Exception as exc:
            friendly_error(exc)


def show_count(data, scope):
    header("Conciliación física", "El conteo registra diferencias; nunca modifica el inventario automáticamente.")
    plant, wh = operation_scope(data,scope,"count")
    opts = asof_options(data,plant,wh,now().date())
    if not opts:
        st.info("No hay partidas para conciliar.")
        return
    id_ = st.selectbox("Partida a contar",[r["id_partida"] for r in opts],
         format_func=lambda k:label_partida(next(r for r in opts if r["id_partida"]==k)))
    part = next(r for r in opts if r["id_partida"]==id_)
    st.metric("Saldo del sistema",fmt(part["saldo"]))
    with st.form(confirm_key("count_form",id_,part["saldo"])):
        count = st.number_input("Conteo físico HI",min_value=0,value=int(part["saldo"]),step=1)
        doc = st.text_input("Acta de conteo *")
        operator = st.text_input("Responsable *",value=st.session_state.get("operador",""))
        note = st.text_area("Hallazgo del conteo")
        sure = st.checkbox("Confirmo que este conteo se realizó físicamente")
        submit = st.form_submit_button("Guardar conteo",type="primary")
    if submit:
        try:
            if not (doc.strip() and operator.strip() and sure):
                raise ValueError("Completa acta, responsable y confirmación.")
            fresh = read_fresh()
            fresh_part = next(r for r in inventory(fresh) if r["id_partida"]==id_)
            if fresh_part["saldo"] != part["saldo"]:
                raise ValueError("El saldo cambió. Actualiza antes de confirmar el conteo.")
            op = pending_id("count","CNT")
            require_unique(fresh,"conteos","id_conteo",op)
            batch_write({"conteos":[fields("conteos",{"id_conteo":op,"fecha_conteo":now().date().isoformat(),
                "id_partida":id_,"saldo_sistema":part["saldo"],"conteo_fisico":int(count),
                "diferencia":int(count)-part["saldo"],"documento":doc,"responsable":operator,
                "observacion":note,"creado_en":stamp()})]})
            reset_id("count")
            result(f"Conteo registrado. Diferencia física: {int(count)-part['saldo']:+,} HI (sin ajustar stock).")
        except Exception as exc:
            friendly_error(exc)
    st.subheader("Últimos conteos")
    frame(data["conteos"][-50:][::-1],330)


def family_chain(data,pid):
    index = {p["id_partida"]:p for p in data["partidas"]}
    out, seen = [], set()
    current = pid
    while current and current in index and current not in seen:
        seen.add(current)
        out.append(index[current])
        current = txt(index[current].get("id_partida_padre"))
    return list(reversed(out))


def trace_timeline_markup(moves):
    ordered=sorted(moves,key=lambda m:(txt(m.get('fecha_movimiento')),txt(m.get('creado_en'))))
    balance=0; entries=[]
    for m in ordered:
        v=number(m.get('variacion')); balance+=v
        sign='+' if v>0 else '−' if v<0 else ''
        title=txt(m.get('tipo')).replace('_',' ').capitalize()
        meta=' · '.join(filter(None,[display_date_short(m.get('fecha_movimiento')),txt(m.get('id_maquina')),txt(m.get('documento'))]))
        entries.append(f'<div class="ex-event {"ex-out" if v<0 else ""}"><i></i><div><b>{html.escape(title)}</b><small>{html.escape(meta)}</small></div><div class="ex-event-value"><strong>{sign}{fmt(abs(v))} HI</strong><small>Saldo {fmt(balance)}</small></div></div>')
    return '<div class="ex-timeline">'+(''.join(entries[-30:]) or '<small>Sin movimientos registrados.</small>')+('</div><small>Últimos 30 movimientos. Consulta el kardex para el historial completo.</small>' if len(entries)>30 else '</div>')


def show_trace(data, scope):
    header("Trazabilidad integral", "Sigue cada partida desde su procedencia hasta cargas en máquinas y transferencias entre plantas.")
    inv = filtered_inventory(data,now().date(),scope)
    if not inv:
        st.info("Aún no hay partidas registradas.")
        return
    lookup = {r["id_partida"]:r for r in inv}
    needle = st.text_input("Buscar lote, documento o partida",placeholder="Ej. 237, RECP-01...")
    options = [r for r in inv if not needle or needle.casefold() in
         (r["lote"]+" "+r["documento"]+" "+r["id_partida"]).casefold()]
    if not options:
        st.info("No hay coincidencias.")
        return
    rid = st.selectbox("Partida",[r["id_partida"] for r in options],
          format_func=lambda i:label_partida(lookup[i]),key="trace_select")
    p = lookup[rid]
    a,b,c,d = st.columns(4)
    a.metric("Saldo disponible",fmt(p["saldo"]))
    b.metric("HI recibidos",fmt(p["cantidad_inicial"]))
    c.metric("Lote",p["lote"])
    d.metric("Planta",PLANTAS[p["planta"]])
    st.caption(f"Partida: {rid}  ·  Postura: {p['fecha_postura']}  ·  Documento: {p['documento']}")
    st.subheader("Cadena de procedencia")
    chain = family_chain(data,rid)
    frame([{"Paso":i+1,"Planta":PLANTAS.get(x["planta"],x["planta"]),"Lote":x["lote"],
        "Recepción":x["fecha_ingreso"],"Cantidad HI":number(x["cantidad_inicial"]),
        "Guía":x["documento"],"Partida ID":x["id_partida"]} for i,x in enumerate(chain)],240)
    st.subheader("Movimientos de la partida")
    ms = [m for m in data["movimientos"] if m["id_partida"] == rid]
    st.markdown(trace_timeline_markup(ms),unsafe_allow_html=True)
    with st.expander('Ver kardex de la partida'):
        frame([{"Fecha":m["fecha_movimiento"],"Operación":m["tipo"],"Cantidad HI":number(m["cantidad"]),
          "Variación":number(m["variacion"]),"Máquina":m["id_maquina"],"Transferencia":m["id_transferencia"],
          "Documento":m["documento"],"Responsable":m["responsable"]} for m in ms],320)
    # También mostrar destinos hijos, con uno o varios traspasos posteriores.
    children = [x for x in data["partidas"] if x.get("id_partida_padre")==rid]
    if children:
        st.subheader("Partidas derivadas en otras plantas")
        frame([{"Planta":PLANTAS.get(x["planta"],x["planta"]),"Partida derivada":x["id_partida"],
          "Lote":x["lote"],"Recibidos conformes":number(x["cantidad_inicial"]),"Guía":x["documento"]} for x in children],200)
    csv_download("Exportar trazabilidad (CSV)",ms,f"trazabilidad_{rid[-8:]}.csv")


def audit_issues(data):
    issues = []
    part_ids = [p["id_partida"] for p in data["partidas"]]
    for key,n in Counter(part_ids).items():
        if n>1:
            issues.append({"Severidad":"CRÍTICA","Referencia":key,"Hallazgo":"ID de partida duplicado"})
    ids = set(part_ids)
    for key,n in Counter(m['id_movimiento'] for m in data['movimientos']).items():
        if n>1: issues.append({'Severidad':'CRÍTICA','Referencia':key,'Hallazgo':'ID de movimiento duplicado'})
    byid={m['id_movimiento']:m for m in data['movimientos']}
    refs=Counter()
    for m in data['movimientos']:
        if m['tipo']!=REVERSAL_KIND: continue
        ref=txt(m.get('causa')).removeprefix(REVERSAL_PREFIX); refs[ref]+=1; old=byid.get(ref)
        if not old or old['tipo']!='CARGA' or number(m['variacion'])!=number(old['cantidad']) or any(txt(m.get(k))!=txt(old.get(k)) for k in ('id_partida','planta','almacen','fecha_movimiento','id_plan','id_maquina')):
            issues.append({'Severidad':'CRÍTICA','Referencia':m['id_movimiento'],'Hallazgo':'Reversión de carga inconsistente'})
    for ref,n in refs.items():
        if n>1: issues.append({'Severidad':'CRÍTICA','Referencia':ref,'Hallazgo':'Carga revertida más de una vez'})
    for r in inventory(data):
        if r["saldo"]<0:
            issues.append({"Severidad":"CRÍTICA","Referencia":r["id_partida"],"Hallazgo":"Saldo negativo"})
        if r["origen"]=="EXCEL HISTÓRICO" and r["codigo_excel"]:
            # duplicados del Excel se conservan, no se fusionan
            pass
    for m in data["movimientos"]:
        if m["id_partida"] not in ids:
            issues.append({"Severidad":"CRÍTICA","Referencia":m["id_movimiento"],"Hallazgo":"Movimiento sin partida"})
        if m["tipo"]=="CARGA" and not m["id_maquina"]:
            issues.append({"Severidad":"REVISAR","Referencia":m["id_movimiento"],"Hallazgo":"Carga sin incubadora (posible histórico)"})
        if not m["documento"]:
            issues.append({"Severidad":"REVISAR","Referencia":m["id_movimiento"],"Hallazgo":"Movimiento sin documento"})
    totals = defaultdict(int)
    for c in data["confirmaciones"]:
        totals[c["id_linea"]] += number(c["cantidad_conforme"])+number(c["cantidad_rechazada"])+number(c["cantidad_faltante"])
    for l in data["lineas"]:
        if totals[l["id_linea"]]>number(l["cantidad_enviada"]):
            issues.append({"Severidad":"CRÍTICA","Referencia":l["id_linea"],"Hallazgo":"Recepciones exceden el despacho"})
    return issues


def operational_audit35(data,scope):
    """Controles de solo lectura; los casos históricos ambiguos no se infieren."""
    issues=[]
    def add(level,ref,msg,plant=''):
        if scope=='REG' or scope==plant or not plant:
            issues.append({'Severidad':level,'Referencia':ref,'Hallazgo':msg})
    lookup=defaultdict(set)
    for kind,rows in data.items():
        if kind not in TABLAS: continue
        key=TABLAS[kind][1][0]
        for r in rows:
            plant=r.get('planta') or r.get('id_planta') or r.get('planta_origen')
            if plant: lookup[txt(r.get(key))].add(plant)
    for issue in audit_issues(data):
        plants=lookup.get(txt(issue['Referencia']),set())
        if scope=='REG' or not plants or scope in plants: issues.append(issue)
    plans={p['id_plan']:p for p in data['planes']}; done=executed(data)
    for pid,qty in done.items():
        p=plans.get(pid)
        if not p: continue
        if qty>number(p['cantidad']): add('CRÍTICA',pid,'Carga vinculada supera la programación',p['planta'])
    for m in effective_loads(data):
        pid=txt(m.get('id_plan'))
        if pid and (pid not in plans or plans[pid]['planta']!=m['planta']): add('CRÍTICA',m['id_movimiento'],'Carga vinculada a programación inexistente o de otra planta',m['planta'])
    states=machine_states(data); machines={m['id_maquina']:m for m in data['maquinas']}
    for mid,state in states.items():
        if state['status']!='Ocupada': continue
        plant=machines[mid]['id_planta']; cap=machine_capacity(data,plant,mid)
        if plant=='PUC' and scope in ('REG','PUC'):
            forecast=puc_forecast(data,mid,state); limit=puc_cycle_limit(state,forecast)
            if limit and now().replace(tzinfo=None)>limit[1]: add('REVISAR',mid,'Ciclo activo supera 18 días y 12 horas',plant)
            elif limit and now().replace(tzinfo=None)>limit[0]: add('REVISAR',mid,'Ciclo cerca del límite; confirmar hora de inicio',plant)
            if puc_forecast_warning(state,forecast): add('REVISAR',mid,puc_forecast_warning(state,forecast),plant)
            if not puc_ready_estimate(data,mid,state) or puc_ready_estimate(data,mid,state)<now().date(): add('REVISAR',mid,'Ocupación sin previsión de transferencia vigente',plant)
        if cap is not None and state['cycle'] and not any(r.get('id_parametro')==state['cycle'] and r.get('clave')==MACHINE_EVENT for r in data['parametros']):
            qty=incubation_cycle_volume(data,mid,state)
            if qty is not None and qty>cap: add('CRÍTICA',mid,f'Ciclo histórico activo supera capacidad: {fmt(qty)} HI',plant)
    for r in data['parametros']:
        if r.get('clave')!=MACHINE_EVENT: continue
        e=json.loads(r['valor']); mid=e.get('machine'); plant=r.get('planta'); cap=machine_capacity(data,plant,mid)
        if e.get('action')!='CARGA' or cap is None: continue
        qty=incubation_cycle_volume(data,mid,dict(cycle=r['id_parametro'],day=parse_date(e.get('day')),doc=e.get('doc','')))
        if qty is not None and qty>cap: add('CRÍTICA',r['id_parametro'],f'{mid}: ciclo supera capacidad ({fmt(qty)} de {fmt(cap)} HI)',plant)
    try:
        pending=qa_pending(data)
        if pending: add('CRÍTICA',pending['ref'],'Escritura pendiente de verificar (barrera compartida)')
    except RuntimeError as exc: add('CRÍTICA','IT5_Registro',str(exc))
    return issues


def show_age_completion(data,current,scope):
    pending=[r for r in current if not 0<number(r.get('edad_repro'))<=100]
    with st.expander('Completar edad de reproductora'):
        if not pending: st.caption('Sin partidas disponibles con edad pendiente.')
        else:
            by_id={r['id_partida']:r for r in pending}
            rid=st.selectbox('Partida pendiente',list(by_id),index=None,placeholder='Selecciona un lote',format_func=lambda k:f"{PLANTAS[by_id[k]['planta']]} · Lote {by_id[k]['lote']} · {display_date_short(by_id[k]['fecha_postura'])} · {fmt(by_id[k]['saldo'])} HI · {k[-8:]}",key=context_key('refined_age_part',scope,tuple(by_id)))
            if rid:
                part=by_id[rid]; suggested=receipt_age_reference(data,part.get('lote_pr'),part.get('granja'),parse_date(part.get('fecha_postura')))
                age=st.number_input('Edad (semanas)',min_value=0,max_value=100,value=suggested or 0,step=1,key=context_key('refined_age_value',rid))
                st.caption('Referencia de la misma identidad y fecha de postura.' if suggested else 'Sin referencia verificable. Ingresa solo una edad respaldada por el documento de reproductoras.')
                reason=st.text_input('Fuente o sustento *',key=context_key('refined_age_reason',rid),placeholder='Documento o registro de referencia')
                operator=operation_operator(context_key('refined_age_operator',rid))
                if st.button('Guardar edad',type='primary',disabled=not age or not txt(reason) or not txt(operator),key=context_key('refined_age_save',rid)):
                    try:
                        batch_write({'parametros':[age_event(part,age,operator,reason)]}); result('Edad completada. El saldo de HI no ha cambiado.')
                    except Exception as exc: friendly_error(exc)
        history=[]
        lookup={p['id_partida']:p for p in data['partidas']}
        for row in data['parametros']:
            if row.get('clave')!=AGE_EVENT or scope not in ('REG',row['planta']): continue
            e=json.loads(row['valor']); part=lookup.get(e['partida'],{})
            history.append({'Lote':part.get('lote',e['partida']),'Postura':display_date_short(part.get('fecha_postura')),'Edad':e['edad'],'Sustento':e['sustento'],'Responsable':row['responsable'],'Registro':row['creado_en']})
        if history:
            st.caption('Últimas edades completadas'); frame(history[-30:][::-1],220)


def show_audit(data,scope):
    header("Kardex y auditoría", "Movimientos inmutables, saldos conciliados y alertas de integridad de registros.")
    tab1,tab2,tab3 = st.tabs(["Libro de movimientos","Incidencias","Conteos"])
    with tab1:
        moves = [m for m in data["movimientos"] if scope=="REG" or m["planta"]==scope]
        selection = st.selectbox("Tipo de movimiento", ["Todos"]+sorted({m["tipo"] for m in moves}))
        filtered = [m for m in moves if selection=="Todos" or m["tipo"]==selection]
        frame(filtered[-400:][::-1],525)
        csv_download("Descargar Kardex CSV",filtered,"IncubaTrack_Kardex.csv")
    with tab2:
        with st.expander('Calidad de información del stock'):
            current=[r for r in inventory(data) if r['saldo']>0 and scope in ('REG',r['planta'])]
            total=sum(r['saldo'] for r in current)
            checks=[('Granja',lambda r:bool(txt(r.get('granja')))),('Fecha de postura',lambda r:storage_days(r.get('fecha_postura'),now().date()) is not None),('Edad reproductora',lambda r:0<number(r.get('edad_repro'))<=100),('Documento',lambda r:bool(txt(r.get('documento'))))]
            if total:
                st.caption('Cobertura ponderada por HI con saldo positivo; no se cuentan partidas vacías.')
                for label,test in checks:
                    covered=sum(r['saldo'] for r in current if test(r))
                    st.progress(covered/total,text=f'{label}: {covered/total:.1%} · {fmt(covered)} de {fmt(total)} HI')
                missing=[{'Planta':PLANTAS.get(r['planta'],r['planta']),'Lote':r['lote'],'F. postura':display_date_short(r['fecha_postura']),'Saldo HI':r['saldo'],'Faltantes':', '.join(label for label,test in checks if not test(r))} for r in current if any(not test(r) for _,test in checks)]
                if missing:
                    frame(missing,300)
                    csv_download('Exportar datos pendientes (CSV)',missing,'incubatrack_calidad_pendiente.csv')
                else: st.caption('Todos los campos evaluados están completos.')
            else: st.caption('Sin stock positivo para evaluar.')
        transit=[r for r in current if re.search(r'\bTRANSITO\b',norm(r.get('observacion')))]
        if transit:
            with st.expander(f'Observación TRANSITO · {fmt(sum(r["saldo"] for r in transit))} HI por revisar'):
                st.caption('La observación no excluye automáticamente estas partidas del saldo. Confirma su significado operativo y la recepción física antes de cambiar la regla.')
                frame([{'Planta':PLANTAS.get(r['planta'],r['planta']),'Lote':r['lote'],'Postura':display_date_short(r['fecha_postura']),'Saldo HI':r['saldo'],'Observación':r.get('observacion','')} for r in transit],min(300,80+35*len(transit)))
        if auth36_allowed('administrador'): show_age_completion(data,current,scope)
        issues = operational_audit35(data,scope)
        critical=sum(r['Severidad']=='CRÍTICA' for r in issues)
        st.markdown('<div class="oi-panel"><div class="oi-title">Control de integridad</div><div class="oi-grid"><div><small>Hallazgos críticos</small><b>'+fmt(critical)+'</b></div><div><small>Por revisar</small><b>'+fmt(len(issues)-critical)+'</b></div></div></div>',unsafe_allow_html=True)
        if not issues:
            st.success("No se encontraron incidencias en los controles automatizados.")
        else:
            level=st.selectbox('Severidad',['Todas','CRÍTICA','REVISAR'],key='audit35_level')
            filtered=[r for r in issues if level=='Todas' or r['Severidad']==level]
            frame(filtered, min(470,80+35*len(filtered)))
            csv_download('Exportar incidencias',filtered,'incubatrack_incidencias.csv')
        st.caption("Auditoría documental. La identidad se vincula a la sesión si el acceso autenticado está habilitado.")
    with tab3:
        if auth36_allowed('administrador','control'):
            with st.expander('Rendimiento de esta sesión'):
                samples=st.session_state.get('perf36_log',[])
                st.caption('Tiempos medidos en este servidor; la consulta puede utilizar caché. No son pruebas de carga ni métricas de otros usuarios.')
                if samples:
                    frame([{'Operación':label,'Tiempo (ms)':ms} for label,ms in reversed(samples)],250)
                else: st.caption('Aún no hay mediciones.')
        frame(data["conteos"][-100:][::-1],460)
        if scope=='REG' and auth36_allowed('administrador'):
            with st.expander('Respaldo de registros'):
                st.caption('Copia de las cuatro hojas lógicas de las tres plantas, al momento de la última lectura. Contiene información interna; guarda el archivo en un lugar autorizado. No incluye credenciales ni restaura datos automáticamente.')
                payload={'version':'IT5','lectura':data.get('_read_at',''),'registros':{k:data[k] for k in TABLAS}}
                st.download_button('Descargar respaldo JSON',json.dumps(payload,ensure_ascii=False,indent=2).encode('utf-8'),file_name=('DEMO_' if practice_active() else '')+f'incubatrack_respaldo_{now():%Y%m%d_%H%M}.json',mime='application/json',use_container_width=True)


def show_catalogs(data,scope):
    if not auth36_allowed('administrador'): st.info('Configuración reservada a Administración.'); return
    header("Catálogos y reglas", "Configura almacenes y máquinas por planta y consulta la regla de almacenamiento.")
    t1,t2,t3 = st.tabs(["Almacenes","Incubadoras","Parámetros"])
    with t1:
        frame([{"Planta":PLANTAS.get(w["id_planta"],w["id_planta"]),"Código":w["id_almacen"],
         "Almacén":w["nombre"],"Activo":w["activo"]} for w in data["almacenes"]],260)
        with st.form(confirm_key("add_wh")):
            plant = st.selectbox("Planta",list(PLANTAS),format_func=lambda p:PLANTAS[p],key="wh_pl")
            code = st.text_input("Código de almacén (único) *",placeholder="Ej. ALM-PUC-02")
            name = st.text_input("Nombre del almacén *")
            confirmed = st.checkbox("Confirmo que este almacén existe físicamente")
            submit = st.form_submit_button("Agregar almacén", type="primary")
        if submit:
            try:
                fresh=read_fresh()
                code=code.strip().upper()
                if not (code and name.strip() and confirmed):
                    raise ValueError("Código, nombre y confirmación son obligatorios.")
                require_unique(fresh,"almacenes","id_almacen",code)
                batch_write({"almacenes":[fields("almacenes",{"id_almacen":code,"id_planta":plant,
                   "nombre":name,"activo":"SI","creado_en":stamp()})]})
                result("Almacén agregado.")
            except Exception as exc: friendly_error(exc)
    with t2:
        states=machine_states(data)
        _, review_puc = puc_catalog_seed(data["maquinas"])
        if review_puc:
            st.warning("Pucacaca: hay códigos de incubadoras existentes que requieren revisión antes de completar la numeración 01–24. No se han duplicado ni modificado máquinas.")
        frame([{"Planta":PLANTAS.get(m["id_planta"],m["id_planta"]),"Código":m["id_maquina"],
           "Incubadora":m["nombre"],"Activo":m["activo"],"Estado":states.get(m["id_maquina"],{}).get('status','—')} for m in data["maquinas"]],260)
        with st.form(confirm_key("add_machine")):
            plant = st.selectbox("Planta",list(PLANTAS),format_func=lambda p:PLANTAS[p],key="mach_pl")
            code = st.text_input("Código real de máquina *",placeholder="Ej. PUC-INC-01")
            name = st.text_input("Descripción *",placeholder="Ej. Incubadora 1")
            confirmed = st.checkbox("Confirmo que la máquina pertenece a esta planta")
            submit=st.form_submit_button("Agregar incubadora",type="primary")
        if submit:
            try:
                fresh=read_fresh()
                code=code.strip().upper()
                if not (code and name.strip() and confirmed):
                    raise ValueError("Código, nombre y confirmación son obligatorios.")
                require_unique(fresh,"maquinas","id_maquina",code)
                batch_write({"maquinas":[fields("maquinas",{"id_maquina":code,"id_planta":plant,
                   "nombre":name,"activo":"SI","creado_en":stamp()})]})
                result("Incubadora agregada correctamente.")
            except Exception as exc: friendly_error(exc)
    with t3:
        st.subheader("Objetivo de almacenamiento")
        st.caption("Pucacaca · Tarapoto · Loreto. Días calendario desde la fecha de postura, sin distinción por edad de reproductora.")
        a,b,c=st.columns(3)
        a.metric("Objetivo", f"{STORAGE_GOAL} días")
        b.metric("Máximo aceptable", f"{STORAGE_ACCEPTABLE} días")
        c.metric("Límite intermedio", f"{STORAGE_INTERMEDIATE} días")
        frame([{"Estado":"Óptimo", "Días":"0–7", "Acción":"Operación normal"},
               {"Estado":"Aceptable", "Días":"8–9", "Acción":"Programar oportunamente"},
               {"Estado":"Intermedio", "Días":"10–12", "Acción":"Priorizar carga"},
               {"Estado":"Crítico", "Días":"13 o más", "Acción":"Evaluar con Incubación"}], 190)
        st.info("Regla fija para todas las plantas. Los parámetros históricos por edad de reproductora se conservan en la base, pero ya no se aplican a las alertas. No se modifica el saldo ni se bloquean cargas por antigüedad.")
        with st.expander('Capacidad de incubadoras'):
            st.markdown(f'**Pucacaca:** {fmt(PUC_CAPACITY)} HI por incubadora · {fmt(PUC_CAPACITY*24)} HI para las 24 máquinas.')
            capplant=st.selectbox('Planta para configurar capacidad',['TAR','LOR'],format_func=PLANTAS.__getitem__,key='ex_cap_plant')
            machines=active_machines(data,capplant)
            if machines:
                mid=st.selectbox('Incubadora',[m['id_maquina'] for m in machines],key=context_key('ex_cap_mid',capplant))
                old=machine_capacity(data,capplant,mid) or 0
                value=st.number_input('Capacidad máxima (HI)',min_value=0,max_value=10000000,value=old,step=1,key=context_key('ex_cap_value',mid,old))
                st.caption('0 = sin capacidad configurada; no se estimará ni sugerirá una carga automática.')
                resp=operation_operator('ex_cap_operator')
                if st.button('Guardar capacidad',type='primary',disabled=value==old or not txt(resp),key='ex_cap_save'):
                    try:
                        row=fields('parametros',dict(id_parametro=uid('CAP'),planta=capplant,clave=MACHINE_CAPACITY,valor=json.dumps(dict(machine=mid,hi=int(value))),responsable=resp,creado_en=stamp()))
                        batch_write({'parametros':[row]}); result('Capacidad actualizada.')
                    except Exception as exc: friendly_error(exc)
            else: st.caption('Primero registra las incubadoras de esta planta.')
        with st.expander('Duración estimada del ciclo de incubación'):
            plant=scope if scope!='REG' else st.selectbox('Planta',list(PLANTAS),format_func=PLANTAS.__getitem__,key='refined_cycle_plant')
            days=st.number_input('Días del ciclo físico de la incubadora',min_value=0,max_value=60,value=cycle_duration(data,plant) or 0,step=1,key=context_key('refined_cycle_days',plant,cycle_duration(data,plant)))
            st.caption('0 = sin estimación. La referencia se aplica a los ciclos visibles de esta planta, incluso los actuales. Nunca libera una máquina automáticamente.')
            operator=operation_operator('refined_cycle_operator')
            if st.button('Guardar duración',type='primary',disabled=not txt(operator) or days==(cycle_duration(data,plant) or 0),key='refined_cycle_save'):
                try:
                    row=fields('parametros',dict(id_parametro=uid('DUR'),planta=plant,clave=CYCLE_DURATION,valor=str(days),responsable=operator,creado_en=stamp()))
                    batch_write({'parametros':[row]}); result('Duración de referencia actualizada.')
                except Exception as exc: friendly_error(exc)


# ---------------- Excel operativo v5: stock, maestro y programación ----------------
def norm(v):
    return re.sub(r'\s+', ' ', ''.join(c for c in unicodedata.normalize('NFD', txt(v).upper()) if unicodedata.category(c) != 'Mn')).strip()


SAN_FERNANDO = 'San Fernando'


def external_lot(v):
    """Códigos de compra: RP/C al inicio o SF en el identificador (sin inferir edad)."""
    raw=norm(source_id(v))
    y=re.match(r'^(\d{4})\s*-\s*',raw)
    year=y[1] if y else ''
    code=raw[y.end():] if y else raw
    # S.F RP01 / SF RP01 / SF-C016 son etiquetas del proveedor, no otro lote.
    prefix=re.match(r'^S\s*\.?\s*F\.?[\s/_-]+(.+)$',code)
    if prefix:
        code=prefix[1].strip()
    else:
        code=re.sub(r'S\s*\.\s*F\.?','SF',code)
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9 /_-]*',code): return None
    if not (prefix or code.startswith(('RP','C')) or 'SF' in code): return None
    # El marcador SF se conserva si el resto no identifica un lote RP/C.
    if prefix and not code.startswith(('RP','C')) and 'SF' not in code:
        code='SF '+code
    return year,code,''


def external_reference(v):
    parts=external_lot(v)
    if not parts: return None
    y,b,_=parts
    return (f'{y}-{b}' if y else b,SAN_FERNANDO)


def lot_parts(v):
    """Año PR no equivale necesariamente al año de postura. Conserva sufijos."""
    external=external_lot(v)
    if external: return external
    s = norm(source_id(v))
    m = re.fullmatch(r'(?:(\d{4})\s*-\s*)?(\d+)(?:\s+([A-Z0-9 -]+))?', s)
    if not m: return ('','','')
    return (m[1] or '', str(int(m[2])), (m[3] or '').strip())


def plant_code(v):
    s=norm(v)
    return next((p for p,n in PLANTAS.items() if p==s or re.search(r'\b'+norm(n)+r'\b',s)), '')


def stable(prefix, *parts):
    return prefix+'-'+uuid.uuid5(NS,json.dumps(parts,ensure_ascii=False,default=str)).hex[:24].upper()


def valid_qty(v):
    return number(v, -1)


def read_stock_excel(blob):
    # No cachear resultados de validación: las reglas de lotes pueden cambiar
    # sin cambiar el cuerpo del lector ni el archivo subido.
    rows=excel_xlsx_rows(blob,'Stock')
    out, issues, declared, current_plant, cutoff = [], [], [], '', None
    active=False
    for r in rows:
        a=norm(r.get('A')); f=r['_fila']
        if 'FECHA ACTUALIZACION' in a:
            cutoff=parse_date(epoch_excel(r.get('B'))) or cutoff; continue
        if a.startswith('PI ') or a.startswith('PLANTA '):
            current_plant=plant_code(a); active=False
            if not current_plant: issues.append(f'Stock fila {f}: planta no reconocida ({a}).')
            continue
        if a=='LOTE':
            if 'POSTURA' not in norm(r.get('B')) or 'CANTIDAD' not in norm(r.get('C')) or 'LLEGADA' not in norm(r.get('F')):
                raise ValueError(f'Stock fila {f}: encabezados A/B/C/F inesperados.')
            active=True; continue
        if a.startswith('TOTAL'):
            if valid_qty(r.get('C'))>=0: declared.append((current_plant,valid_qty(r.get('C'))))
            elif txt(r.get('C')): issues.append(f'Fila {f}: total de Excel no válido.')
            active=False
            continue
        if not active: continue
        # A/B/C identifican una partida real. F (llegada), D (observación) y E
        # (cajas calculadas) pueden conservar residuos de la plantilla Excel.
        # No omitir una partida parcial: lote, postura o cantidad no nula
        # requieren validación para que un corte incompleto no cause bajas.
        if not any(txt(r.get(k)) for k in ('A','B')) and (not txt(r.get('C')) or valid_qty(r.get('C'))==0): continue
        if a.startswith(('NOTA:', 'OBSERVACION:', 'OBSERVACIONES:')) and not any(txt(r.get(k)) for k in ('B','C','F')): continue
        yr,base,suffix=lot_parts(r.get('A'))
        q=valid_qty(r.get('C'))
        try: posture=epoch_excel(r.get('B'))
        except (ValueError,OverflowError,TypeError): posture=''
        try: arrival=epoch_excel(r.get('F'))
        except (ValueError,OverflowError,TypeError): arrival=''
        problems=[]
        if not base: problems.append('lote A no reconocido')
        if q<0: problems.append('cantidad C inválida')
        if not parse_date(posture): problems.append('fecha de postura B inválida')
        if not parse_date(arrival): problems.append('fecha de llegada F inválida')
        if parse_date(posture) and parse_date(arrival) and posture>arrival: problems.append('postura posterior a llegada')
        if problems:
            issues.append(f'Fila {f} · {txt(r.get("A")) or "sin lote"}: '+', '.join(problems)); continue
        out.append(dict(fila=f,planta=current_plant,lote=source_id(r.get('A')),base=base,sufijo=suffix,anio=yr,
                        postura=posture,llegada=arrival,cantidad=q,observacion=txt(r.get('D'))))
    if not out: issues.append('No se encontraron filas válidas en Stock.')
    for p,q in declared:
        if q!=sum(x['cantidad'] for x in out if x['planta']==p):
            issues.append(f'Total Excel {p or "sin planta"} ({q}) no coincide con el detalle.')
    return out,cutoff,issues


def read_plan_excel(blob):
    # Validar siempre con las reglas de lotes de la revisión en ejecución.
    # st.cache_data no invalida necesariamente cambios de funciones auxiliares.
    rows=excel_xlsx_rows(blob,'TD')
    out,issues=[],[]; plant,day,lot,age,gen='', '', '', 0, ''; active=False
    totals=[]; byday=defaultdict(int); grand=None
    for r in rows:
        f=r['_fila']; a=norm(r.get('A'))
        if a=='PLANTA':
            if 'LOTE' not in norm(r.get('C')) or 'POSTURA' not in norm(r.get('F')) or 'CARGA' not in norm(r.get('H')):
                raise ValueError('TD: estructura A/B/C/F/H no reconocida.')
            if txt(r.get('L')) and 'INCUBADORA' not in norm(r.get('L')): raise ValueError('TD: la columna L debe llamarse Incubadora.')
            active=True; continue
        if not active: continue
        if a.startswith('TOTAL'):
            grand=valid_qty(r.get('H')); plant=day=lot=''; continue
        if a:
            plant=plant_code(a); day=lot=''; age=0; gen=''
            if not plant: issues.append(f'TD fila {f}: planta no reconocida ({a}).')
        if txt(r.get('B')):
            day=epoch_excel(r['B']); lot=''; age=0; gen=''
        if txt(r.get('C')):
            lot=source_id(r['C']); age=0; gen=''
        if txt(r.get('D')): gen=txt(r['D'])
        if txt(r.get('E')): age=number(r['E'])
        if not txt(r.get('F')):
            if txt(r.get('H')) and txt(r.get('B')): totals.append((plant,day,valid_qty(r['H'])))
            elif txt(r.get('H')) and not a.startswith('TOTAL') and not a and not txt(r.get('C')):
                issues.append(f'TD fila {f}: cantidad sin fecha de postura (revisar subtotal).')
            continue
        posture=epoch_excel(r['F']); q=valid_qty(r.get('H')); yr,base,suffix=lot_parts(lot)
        problems=[]
        if not plant: problems.append('planta A no reconocida')
        if not base: problems.append('lote C no reconocido')
        if not parse_date(day): problems.append('fecha de carga B inválida')
        if not parse_date(posture): problems.append('fecha de postura F inválida')
        if parse_date(day) and parse_date(posture) and posture>day: problems.append('postura posterior a carga')
        if q<=0: problems.append('cantidad H no válida')
        if problems:
            issues.append(f'TD fila {f} · lote {lot or "sin lote"}: '+', '.join(problems)); continue
        out.append(dict(fila=f,planta=plant,fecha_carga=day,lote=lot,base=base,sufijo=suffix,anio=yr,fecha_postura=posture,
                        edad_repro=age,cantidad=q,incubadora=source_id(r.get('L')),genetica=gen))
        byday[(plant,day)]+=q
    for p,d,q in totals:
        if q!=byday[(p,d)]: issues.append(f'TD: subtotal {p} {d} ({q}) distinto del detalle ({byday[(p,d)]}).')
    if grand is not None and grand!=sum(x['cantidad'] for x in out): issues.append('TD: Total general no coincide con el detalle.')
    if not out: issues.append('No se encontraron líneas de programación válidas.')
    return out,issues


def plan_period(row):
    d=parse_date(row['fecha_carga'])
    return (row.get('anio_carga',d.year),row.get('sem_carga',d.isocalendar().week))


def plan_detail_key(row):
    return (row['planta'],row['fecha_carga'],*lot_parts(row['lote']),row['fecha_postura'],
            number(row.get('edad_repro')),norm(row.get('genetica')))


def plan_detail_totals(rows):
    totals=defaultdict(int)
    for r in rows: totals[plan_detail_key(r)]+=r['cantidad']
    return dict(totals)


def read_plan_cache(blob):
    """Lee la caché guardada de la tabla dinámica TD, sin Excel ni conexiones externas.
    Los datos históricos nunca se guardan automáticamente. Los errores se asocian
    a la jornada completa para impedir reemplazos parciales de un plan.
    """
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    relns='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    tag=lambda n:f'{{{ns}}}{n}'
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        def xml(path): return ET.fromstring(z.read(path))
        def related(path, rid):
            folder,name=posixpath.split(path)
            rel=xml(posixpath.join(folder,'_rels',name+'.rels'))
            node=next((e for e in rel if e.get('Id')==rid),None)
            if node is None or node.get('TargetMode')=='External': raise ValueError('Relación interna de TD no disponible.')
            target=node.get('Target','')
            return posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join(folder,target))
        wb=xml('xl/workbook.xml')
        sheet=next(e for e in wb.iter(tag('sheet')) if e.get('name')=='TD')
        sheetpath=related('xl/workbook.xml',sheet.get(f'{{{relns}}}id'))
        # Excel puede no guardar pivotTableParts en el XML de la hoja: usar sus relaciones.
        folder,name=posixpath.split(sheetpath)
        relpath=posixpath.join(folder,'_rels',name+'.rels')
        if relpath not in z.namelist(): return [],{},''
        links=[e for e in xml(relpath) if e.get('Type','').endswith('/pivotTable')]
        if len(links)!=1: return [],{},'No se pudo identificar una única tabla dinámica en TD.'
        pivot=xml(related(sheetpath,links[0].get('Id')))
        cache=next((e for e in wb.iter(tag('pivotCache')) if e.get('cacheId')==pivot.get('cacheId')),None)
        if cache is None: return [],{},'La tabla dinámica no contiene una caché identificable.'
        definition_path=related('xl/workbook.xml',cache.get(f'{{{relns}}}id'))
        definition=xml(definition_path)
        records_id=definition.get(f'{{{relns}}}id')
        if not records_id: return [],{},'El Excel no conserva los registros de la tabla dinámica.'
        records=xml(related(definition_path,records_id))
        declared_count=number(definition.get('recordCount'),-1)
        if declared_count>=0 and declared_count!=len(records): raise ValueError('Caché de TD incompleta.')
        fields_cache=list(definition.find(tag('cacheFields')))
        # No confundir Día de Carga (fecha) con Dia de Carga (nombre de día).
        names=[txt(f.get('name')) for f in fields_cache]
        def field(name):
            if name not in names: raise ValueError('Campo de caché no encontrado: '+name)
            return names.index(name)
        idx={k:field(v) for k,v in {'plant':'Planta Incubación','day':'Día de Carga','week':'SEM Carga','year':'Año Carga','lot':'Lote Reproductora','posture':'Fecha Postura','qty':'Carga de H.I','age':'Edad Reproductora','gen':'Genetica'}.items()}
        shared=[list(f.find(tag('sharedItems'))) if f.find(tag('sharedItems')) is not None else [] for f in fields_cache]
        def value(record,k):
            i=idx[k]; el=record[i]
            if el.tag==tag('x'): el=shared[i][int(el.get('v'))]
            if el.tag in (tag('m'),tag('e')): return ''
            return el.get('v','')
        out=[]; errors=defaultdict(list); periods=defaultdict(set); grouped={}
        for i,record in enumerate(records,1):
            q=valid_qty(value(record,'qty')); plant=plant_code(value(record,'plant')); day=epoch_excel(value(record,'day'))
            if not plant or not parse_date(day):
                # Registros sin jornada/planta asignada no son seleccionables.
                continue
            group=(plant,day)
            if q==0: continue
            yr=number(value(record,'year')); week=number(value(record,'week'))
            lot=source_id(value(record,'lot')); y,base,suffix=lot_parts(lot)
            posture=epoch_excel(value(record,'posture')); age=number(value(record,'age')); gen=txt(value(record,'gen'))
            if q<0 or not base or not parse_date(posture) or posture>day or not (1<=week<=53 and 1900<yr<=2100):
                errors[group].append(f'Registro de caché {i}: lote, cantidad, fecha o periodo inválido.'); continue
            periods[group].add((yr,week))
            r=dict(fila=i,planta=plant,fecha_carga=day,lote=lot,base=base,sufijo=suffix,anio=y,fecha_postura=posture,
                   edad_repro=age,cantidad=q,incubadora='',genetica=gen,anio_carga=yr,sem_carga=week,fuente='caché TD')
            key=plan_detail_key(r)
            if key in grouped: grouped[key]['cantidad']+=q
            else: grouped[key]=r
        for group,period in periods.items():
            if len(period)!=1: errors[group].append('La jornada pertenece a más de un periodo en la caché.')
        out=list(grouped.values())
        return out,dict(errors),''


def read_plan_catalog(blob):
    # No almacenar validaciones antiguas ni reutilizar errores de otra revisión.
    visible,issues=read_plan_excel(blob)
    if issues: return visible,visible,issues,{},''
    for r in visible:
        d=parse_date(r['fecha_carga']); r.update(anio_carga=d.year,sem_carga=d.isocalendar().week,fuente='hoja TD')
    try:
        cache,errors,note=read_plan_cache(blob)
    except (ValueError,KeyError,IndexError,TypeError,StopIteration,ET.ParseError,zipfile.BadZipFile):
        return visible,visible,[],{},'No se pudo leer la caché interna; solo están disponibles las jornadas visibles guardadas en TD.'
    if not cache: return visible,visible,[],{},note or 'Solo están disponibles las jornadas visibles guardadas en TD.'
    vg=defaultdict(list); cg=defaultdict(list)
    for r in visible: vg[(r['planta'],r['fecha_carga'])].append(r)
    for r in cache: cg[(r['planta'],r['fecha_carga'])].append(r)
    # La caché debe concordar con todas las jornadas visibles antes de habilitar
    # filtros históricos. Si no, se evita mezclar fuentes de versiones distintas.
    if any(k in errors or plan_detail_totals(v)!=plan_detail_totals(cg.get(k,[])) for k,v in vg.items()):
        return visible,visible,[],{},'La caché no coincide con el detalle visible de TD; solo se habilitaron las jornadas visibles. Para otros periodos, actualiza y guarda el Excel.'
    for k,v in vg.items():
        period=plan_period(cg[k][0])
        for r in v: r.update(anio_carga=period[0],sem_carga=period[1])
    # En TD prevalece la columna L manual. Los días fuera de TD no tienen
    # asignación de incubadora, porque L no forma parte de la caché de Excel.
    catalog=visible+[r for r in cache if (r['planta'],r['fecha_carga']) not in vg]
    return catalog,visible,[],errors,''


PLAN_WEEKDAYS=('Lunes','Martes','Miércoles','Jueves','Viernes','Sábado','Domingo')


def plan_day_label(day):
    d=parse_date(day)
    return f'{PLAN_WEEKDAYS[d.weekday()]} {d:%d/%m/%Y}'


def plan_import_filters(catalog,visible,scope,digest):
    eligible=[r for r in catalog if scope=='REG' or r['planta']==scope]
    if not eligible: return [],[]
    initial=[r for r in visible if scope=='REG' or r['planta']==scope] or eligible
    default=max(initial,key=lambda r:r['fecha_carga'])
    years=sorted({plan_period(r)[0] for r in eligible},reverse=True)
    a,b,c,d=st.columns([1,1,1.45,2.4],gap='small')
    year=a.selectbox('Año carga',years,index=years.index(plan_period(default)[0]),key=context_key('plan5_year',scope,digest))
    yrrows=[r for r in eligible if plan_period(r)[0]==year]
    weeks=sorted({plan_period(r)[1] for r in yrrows},reverse=True)
    preferred=plan_period(default)[1] if year==plan_period(default)[0] and plan_period(default)[1] in weeks else weeks[0]
    week=b.selectbox('SEM carga',weeks,index=weeks.index(preferred),format_func=lambda w:f'Semana {w:02d}',key=context_key('plan5_week',scope,digest,year))
    wkrows=[r for r in yrrows if plan_period(r)[1]==week]
    plants=sorted({r['planta'] for r in wkrows},key=lambda p:PLANTAS[p])
    preferred=default['planta'] if default['planta'] in plants else plants[0]
    plant=c.selectbox('Planta incubación',plants,index=plants.index(preferred),format_func=lambda p:PLANTAS[p],key=context_key('plan5_plant',scope,digest,year,week),disabled=len(plants)==1)
    prows=[r for r in wkrows if r['planta']==plant]
    dates=sorted({r['fecha_carga'] for r in prows})
    defaults=sorted({r['fecha_carga'] for r in visible if r['planta']==plant and plan_period(r)==(year,week) and r['fecha_carga'] in dates}) or dates
    chosen=d.multiselect('Días de carga',dates,default=defaults,format_func=plan_day_label,key=context_key('plan5_days',scope,digest,year,week,plant))
    return [r for r in prows if r['fecha_carga'] in chosen],chosen


def quality_index(blob):
    """Solo A y AC; el XML guarda valores cacheados, no ejecuta BUSCARV."""
    xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'; relns='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    tag=lambda x:f'{{{xmlns}}}{x}'
    candidates=defaultdict(set); found_header=False
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        wb=ET.fromstring(z.read('xl/workbook.xml')); rel=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        targets={x.attrib['Id']:x.attrib['Target'] for x in rel}
        sh=next((x for x in wb.iter(tag('sheet')) if x.get('name')=='BD'),None)
        if sh is None: raise ValueError('Reproductoras Calidad: falta hoja BD.')
        t=targets[sh.attrib[f'{{{relns}}}id']]; path=t.lstrip('/') if t.startswith('/') else 'xl/'+t
        strings=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            root=ET.fromstring(z.read('xl/sharedStrings.xml'))
            strings=[''.join(n.text or '' for n in x.iter(tag('t'))) for x in root.findall(tag('si'))]
        with z.open(path) as stream:
            for _,el in ET.iterparse(stream,events=('end',)):
                if el.tag!=tag('row'): continue
                r={}
                for c in el.findall(tag('c')):
                    m=re.match(r'[A-Z]+',c.get('r','')); col=m[0] if m else ''
                    if col not in ('A','AC'): continue
                    v=c.find(tag('v')); raw=v.text if v is not None else ''
                    if c.get('t')=='s' and raw: raw=strings[int(raw)]
                    if c.get('t')=='inlineStr': raw=''.join(n.text or '' for n in c.iter(tag('t')))
                    if c.get('t')=='e': raw=''
                    r[col]=raw
                if norm(r.get('A'))=='LOTE PR' and norm(r.get('AC'))=='GRANJA': found_header=True
                if found_header:
                    year,base,suffix=lot_parts(r.get('A')); farm=txt(r.get('AC'))
                    if year and base and farm and not farm.startswith(('#','=')):
                        candidates[base].add((f'{year}-{base}',farm))
                el.clear()
    if not found_header: raise ValueError('BD: no se localizaron los encabezados Lote PR (A) y Granja (AC).')
    if not candidates: raise ValueError('BD: no hay parejas válidas lote/granja; guarda el archivo con fórmulas calculadas.')
    return {k:sorted(v) for k,v in candidates.items()}


@st.cache_data(show_spinner=False,max_entries=4)
def cached_quality(blob): return quality_index(blob)


@st.cache_data(show_spinner=False,max_entries=4)
def local_quality(path, modified, size): return quality_index(Path(path).read_bytes())


def quality_widget(key,quiet=False):
    if practice_active():
        st.caption('Maestro de granjas de ejemplo · solo para práctica.')
        return practice_quality()
    index = st.session_state.get('quality_index_session', {})
    with st.expander('Granja de origen · maestro de reproductoras',expanded=False):
        st.caption('Cruce por Lote PR (A) y Granja (AC). Los años ambiguos requieren confirmación.')
        upload=st.file_uploader('Subir maestro de calidad (opcional)',type=['xlsx','xlsm'],key=key+'_master')
        path=st.text_input('Ruta del maestro en el servidor',value=os.environ.get('INCUBA_QUALITY_PATH',str(QUALITY_DIR)),key=key+'_path')
        if index and st.button('Olvidar maestro cargado en esta sesión',key=key+'_forget'):
            st.session_state.pop('quality_index_session',None)
            index={}
        try:
            if upload:
                with st.spinner('Leyendo maestro de granjas…'):
                    index=cached_quality(upload.getvalue())
                st.session_state['quality_index_session']=index
            elif not index:
                p=Path(path)
                if p.is_dir():
                    options=[x for x in p.iterdir() if x.is_file() and x.stem.casefold()=='reproductoras calidad' and x.suffix.lower() in ('.xlsx','.xlsm')]
                    if len(options)!=1: raise ValueError('Maestro no localizado')
                    p=options[0]
                stat=p.stat(); index=local_quality(str(p),stat.st_mtime_ns,stat.st_size)
            if index: st.success(f'Maestro disponible · {len(index)} números de lote')
        except Exception:
            index={}
            st.warning('No se pudo leer el maestro. Sube Reproductoras Calidad desde este panel.')
    if not index and not quiet:
        st.caption('Granja pendiente de identificar. Puedes cargar el maestro en el panel anterior.')
    return index


def choose_quality(rows,index,key):
    resolved={}
    unique=sorted({(r['base'],r['anio']) for r in rows})
    for base,year in unique:
        external=external_reference(f'{year}-{base}' if year else base)
        if external:
            resolved[(base,year)]=external
            continue
        opts=[(pr,farm) for pr,farm in index.get(base,[]) if not year or pr.startswith(year+'-')]
        # mismo PR y granja repetidos en BD se deduplican; conflictos requieren selección.
        if len(opts)==1: resolved[(base,year)]=opts[0]
        elif opts:
            choice=st.selectbox(f'Lote {year+"-" if year else ""}{base}: confirmar identidad PR/granja',[None,*opts],format_func=lambda v:'Sin resolver' if v is None else f'{v[0]} · {v[1]}',key=f'{key}_{base}_{year}')
            resolved[(base,year)]=choice or ('','')
        else: resolved[(base,year)]=(f'{year}-{base}' if year else '', '')
    return resolved


def stock_key(lot,posture):
    _,base,suffix=lot_parts(lot)
    return (base,suffix,txt(posture)[:10])


def stock_compare(data,rows,plant,wh,cutoff):
    source=defaultdict(int); system=defaultdict(int)
    for r in rows:
        if parse_date(r['llegada'])<=cutoff: source[stock_key(r['lote'],r['postura'])]+=r['cantidad']
    for p in inventory(data,cutoff):
        if p['planta']==plant and p['almacen']==wh: system[stock_key(p['lote'],p['fecha_postura'])]+=p['saldo']
    return [{'Lote':' '.join(filter(None,k[:2])),'Postura':k[2],'Stock Excel':source[k],'Stock sistema':system[k],'Diferencia':source[k]-system[k]} for k in sorted(set(source)|set(system))]


def stock_snapshot_signature(data,plant,wh):
    """Incluye movimientos posteriores al corte y metadatos, para detectar cambios entre vista y guardado."""
    relevant={k:sorted((r for r in data[k] if r.get('planta')==plant and r.get('almacen')==wh),key=lambda r:txt(r.get(TABLAS[k][1][0]))) for k in ('partidas','movimientos')}
    return hashlib.sha256(json.dumps(relevant,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


def check_stock_snapshot(data,plant,wh,signature):
    if stock_snapshot_signature(data,plant,wh)!=signature:
        raise ValueError('El inventario cambió desde la vista previa. Actualiza datos y revisa el corte antes de guardar.')
    if not any(w['id_almacen']==wh for w in plant_warehouses(data,plant)):
        raise ValueError('El almacén seleccionado ya no está activo.')


def opening_stock(data,rows,resolved,plant,wh,cutoff,document,operator,allow_unresolved):
    if any(p['planta']==plant and p['almacen']==wh for p in data['partidas']): raise ValueError('Este almacén ya tiene historial: usar conciliación, no una nueva apertura.')
    if cutoff>now().date(): raise ValueError('Fecha de corte futura.')
    if not document.strip() or not operator.strip(): raise ValueError('Documento y responsable obligatorios.')
    eligible=[r for r in rows if parse_date(r['llegada'])<=cutoff and r['cantidad']>0]
    if not eligible: raise ValueError('No hay stock positivo con llegada al corte.')
    parts,moves=[],[]
    for r in eligible:
        pr,farm=resolved.get((r['base'],r['anio']),('',''))
        if not farm and not allow_unresolved: raise ValueError(f'Lote {r["lote"]}: granja sin resolver.')
        pid=stable('PART','OPEN',plant,wh,cutoff.isoformat(),r['fila'],r['lote'],r['postura'],r['llegada'])
        p=fields('partidas',dict(id_partida=pid,planta=plant,almacen=wh,lote=r['lote'],lote_pr=pr,granja=farm,procedencia=farm,
            tipo_hi='OK',fecha_postura=r['postura'],fecha_ingreso=cutoff.isoformat(),fecha_llegada_original=r['llegada'],cantidad_inicial=r['cantidad'],
            documento=document,responsable=operator,observacion=r['observacion'],origen='APERTURA STOCK',fila_excel=r['fila'],creado_en=stamp()))
        m=make_mov(pid,p,'AJUSTE +',r['cantidad'],cutoff,document,operator,cause='Apertura de inventario',mid=stable('MOV',pid))
        parts.append(p); moves.append(m)
    return {'partidas':parts,'movimientos':moves}


def reconciliation_groups(data,rows,resolved,plant,wh,cutoff,doc,operator,allow_unresolved):
    """Ajuste explícito de foto física completa, nunca un ingreso acumulativo."""
    if not doc.strip() or not operator.strip() or cutoff>now().date():
        raise ValueError('Documento, responsable y fecha de corte válida son obligatorios.')
    if not any(p['planta']==plant and p['almacen']==wh for p in data['partidas']):
        raise ValueError('El almacén no tiene historial; usa apertura.')
    relevant=[m for m in data['movimientos'] if m['planta']==plant and m['almacen']==wh]
    if any((parse_date(m['fecha_movimiento']) or date.max)>cutoff for m in relevant):
        raise ValueError('Hay movimientos posteriores al corte. Solo se permite comparar; no se puede ajustar un corte histórico.')
    existing=[p for p in inventory(data,cutoff) if p['planta']==plant and p['almacen']==wh and p['saldo']!=0]
    if any(p['saldo']<0 or p['tipo_hi']!='OK' for p in existing):
        raise ValueError('Hay saldos negativos o clases distintas de OK. Conciliar manualmente por partida.')
    snapshot=[r for r in rows if parse_date(r['llegada'])<=cutoff and r['cantidad']>0]
    if not snapshot: raise ValueError('No hay filas positivas al corte; no se ajustará todo el inventario a cero automáticamente.')
    target=defaultdict(list); current=defaultdict(list)
    for r in snapshot: target[stock_key(r['lote'],r['postura'])].append(r)
    for p in existing:
        k=stock_key(p['lote'],p['fecha_postura'])
        if not k[0]: raise ValueError('Hay partidas con formato de lote no reconocido. Ajuste manual requerido.')
        current[k].append(p)
    new_parts,moves=[],[]
    op=stable('CONC',plant,wh,cutoff.isoformat(),doc.strip().upper())
    require_unique(data,'movimientos','id_operacion',op)
    for k in sorted(set(target)|set(current)):
        rr,pp=target[k],current[k]
        identities={resolved.get((r['base'],r['anio']),('',''))[0] for r in rr}
        identities|={txt(p.get('lote_pr')) or (f'{lot_parts(p["lote"])[0]}-{k[0]}' if lot_parts(p['lote'])[0] else '') for p in pp}
        if external_lot(k[0]):
            explicit={lot_parts(i)[0] for i in identities if i and lot_parts(i)[0]}
            if len(explicit)>1 or any(i and lot_parts(i)[1]!=k[0] for i in identities):
                raise ValueError(f'Lote {k[0]} {k[2]}: identidades incompatibles. Ajuste manual requerido.')
        elif len(identities-{''})>1: raise ValueError(f'Lote {k[0]} {k[2]}: identidades PR incompatibles. Ajuste manual requerido.')
        delta=sum(r['cantidad'] for r in rr)-sum(p['saldo'] for p in pp)
        if delta>0:
            r=rr[0]; pr,farm=resolved.get((r['base'],r['anio']),('',''))
            if not farm and not allow_unresolved: raise ValueError(f'Lote {r["lote"]}: granja sin resolver.')
            pid=stable('PART',op,*k); arrivals={x['llegada'] for x in rr}
            p=fields('partidas',dict(id_partida=pid,planta=plant,almacen=wh,lote=r['lote'],lote_pr=pr,granja=farm,procedencia=farm,tipo_hi='OK',fecha_postura=r['postura'],fecha_ingreso=cutoff.isoformat(),fecha_llegada_original=next(iter(arrivals)) if len(arrivals)==1 else '',cantidad_inicial=delta,documento=doc,responsable=operator,origen='CONCILIACION STOCK',observacion='Diferencia positiva de foto física, no equivale a recepción documentada',creado_en=stamp()))
            new_parts.append(p); moves.append(make_mov(op,p,'AJUSTE +',delta,cutoff,doc,operator,cause='Conciliación Excel',mid=stable('MOV',op,pid)))
        elif delta<0:
            left=-delta
            for p in sorted(pp,key=lambda x:(x.get('fecha_llegada_original') or x['fecha_ingreso'],x['id_partida'])):
                q=min(left,p['saldo'])
                if q: moves.append(make_mov(op,p,'AJUSTE -',q,cutoff,doc,operator,cause='Conciliación Excel',obs='Diferencia negativa de foto física; no equivale a carga documentada',mid=stable('MOV',op,p['id_partida']))); left-=q
                if not left: break
    validation={**data,'partidas':data['partidas']+new_parts}
    validate_deltas(validation,moves)
    return {'partidas':new_parts,'movimientos':moves}


def import_steps60(slot, stage):
    elements=[]
    for i,label in enumerate(('Importar','Validar','Confirmar'),1):
        state='done' if i<stage else 'current' if i==stage else 'waiting'
        marker='✓' if i<stage else str(i)
        aria=' aria-current="step"' if i==stage else ''
        elements.append(f'<div class="import-step {state}"{aria}><i aria-hidden="true">{marker}</i><span>{label}</span></div>')
    slot.markdown('<div class="import-steps" aria-label="Etapas de importación">'+'<span class="import-connector" aria-hidden="true"></span>'.join(elements)+'</div>',unsafe_allow_html=True)


def file_intro60(title, detail):
    st.markdown(f'<div class="file-intro"><span class="qa-icon">{home_icon56("stock")}</span><div><strong>{html.escape(title)}</strong><small>{html.escape(detail)}</small></div></div>',unsafe_allow_html=True)


def show_stock_import(data,scope):
    steps=st.empty(); import_steps60(steps,1)
    file_intro60('Inventario de huevos incubables','Excel de Incubación · hoja Stock · XLSX o XLSM')
    upload=st.file_uploader('Selecciona el Excel de stock HI (hoja Stock)',type=['xlsx','xlsm'],key='stock5_file_'+str(st.session_state.get('confirm_epoch',0)))
    upload = practice_upload(upload, 'stock')
    if not upload:
        st.caption('Archivo esperado: STOCK DE HI · hoja Stock. La planta se detecta automáticamente si está identificada en el archivo.')
        return
    import_steps60(steps,2)
    try:
        with st.spinner('Validando stock, lotes y fechas…'):
            allrows,declared,issues=read_stock_excel(upload.getvalue())
    except Exception as e: friendly_error(e,reading=True); return
    if issues:
        st.caption(f'Se reconocieron {len(allrows)} filas válidas. Hay {len(issues)} incidencias por revisar.')
        with st.expander('Ver incidencias del archivo',expanded=False):
            for issue in issues: st.write(issue)
    if not allrows:
        st.info('No se encontraron partidas válidas para actualizar. No se modificará el inventario.'); return
    detected={r['planta'] for r in allrows if r['planta']}
    selected_scope=next(iter(detected)) if scope=='REG' and len(detected)==1 and all(r['planta'] for r in allrows) else scope
    plant,wh=operation_scope(data,selected_scope,'stock5')
    st.caption(f'Planta de destino: {PLANTAS[plant]}')
    rows=[r for r in allrows if r['planta'] in ('',plant)]
    if not rows: st.info('El archivo no contiene stock de la planta seleccionada.'); return
    unidentified=any(not r['planta'] for r in rows)
    if unidentified: st.caption('Hay filas sin planta identificable; revisa que pertenezcan al almacén seleccionado.')
    index=quality_widget('stock5',quiet=True) if any(not external_lot(r['lote']) for r in rows) else {}
    # Reutilizar identidad del historial si es inequívoca; nunca asignar año por fecha de postura.
    index=dict(index)
    for r in rows:
        if not external_lot(r['lote']) and not index.get(r['base']):
            opts=receipt_reference_options(data,{},r['base'])
            if opts: index[r['base']]=opts
    resolved=choose_quality(rows,index,'stock5_q')
    last=max(parse_date(r['llegada']) for r in rows)
    digest=hashlib.sha256(upload.getvalue()).hexdigest()
    cutoff=st.date_input('Fecha efectiva del corte',value=min(declared or last,now().date()),max_value=now().date(),format='DD/MM/YYYY',key=context_key('stock5_cut',digest,plant))
    excluded=[r for r in rows if parse_date(r['llegada'])>cutoff]
    eligible=[r for r in rows if parse_date(r['llegada'])<=cutoff]
    target_total=sum(r['cantidad'] for r in eligible)
    history=any(p['planta']==plant and p['almacen']==wh for p in data['partidas'])
    compare=stock_compare(data,rows,plant,wh,cutoff) if history else []
    current_total=sum(r['Stock sistema'] for r in compare)
    a,b,c=st.columns(3)
    a.metric('Stock al corte actual',fmt(current_total))
    b.metric('Stock según Excel',fmt(target_total))
    c.metric('Variación neta',f'{target_total-current_total:+,}')
    if excluded: st.caption(f'{fmt(sum(r["cantidad"] for r in excluded))} HI con llegada posterior al corte; revisa la fecha efectiva (última llegada: {last:%d/%m/%Y}).')
    if any(external_lot(r['lote']) for r in eligible):
        st.caption(f'San Fernando · {fmt(sum(r["cantidad"] for r in eligible if external_lot(r["lote"])))} HI identificados automáticamente.')
    preview=[{'Fila':r['fila'],'Lote':r['lote'],'Lote PR':resolved[(r['base'],r['anio'])][0],'Granja':resolved[(r['base'],r['anio'])][1] or 'Sin identificar','Postura':r['postura'],'Llegada':r['llegada'],'HI':r['cantidad'],'Incluido':parse_date(r['llegada'])<=cutoff} for r in rows]
    workflow_step('02','Validar','Revisa el inventario que quedará al corte.')
    practice_hint('La vista previa no modifica el saldo de práctica.')
    frame([{k:r[k] for k in ('Lote','Granja','Postura','Llegada','HI','Incluido')} for r in preview],320)
    differences=[r for r in compare if r['Diferencia']]
    if history:
        additions=sum(max(0,r['Diferencia']) for r in compare)
        reductions=sum(max(0,-r['Diferencia']) for r in compare)
        absent=[r for r in compare if r['Stock Excel']==0 and r['Stock sistema']>0]
        st.caption(f'Ajustes: +{fmt(additions)} HI · −{fmt(reductions)} HI · {len(absent)} combinaciones lote/postura quedan sin saldo.')
    with st.expander('Ver detalle de validación y diferencias'):
        frame(preview,260)
        csv_download('Descargar detalle validado',preview,'stock_validado.csv')
        if history:
            frame(compare,300); csv_download('Descargar diferencias',compare,'conciliacion_stock.csv')
    # Una fila real omitida puede representar stock que NO debe darse de baja.
    if issues:
        st.info('Vista previa de filas válidas. Para sustituir el stock completo, corrige las incidencias del archivo; no se aplicarán bajas a partir de un corte incompleto.')
        return
    if history and any((parse_date(m['fecha_movimiento']) or date.max)>cutoff for m in data['movimientos'] if m['planta']==plant and m['almacen']==wh):
        st.info('Hay movimientos posteriores a este corte. Puedes consultar la comparación, pero no reemplazar el saldo histórico. Utiliza el inventario físico más reciente.'); return
    if history and not differences:
        st.success('El inventario ya coincide con este corte. No hay cambios que guardar.'); return
    if unidentified and detected:
        st.info('No es posible asignar con seguridad las filas sin planta dentro de este archivo. Revisa la identificación de planta antes de actualizar.'); return
    if history and excluded:
        st.info('Para actualizar el stock completo, elige un corte que incluya todas las llegadas del Excel.'); return
    import_steps60(steps,3)
    workflow_step('03','Confirmar','Actualiza el saldo físico sin eliminar el historial del kardex.' if history else 'Registra el saldo físico inicial.')
    operator=operation_operator('stock5_resp_'+plant)
    doc=f'{upload.name} · {digest[:12]}' if history else upload.name
    signature=stock_snapshot_signature(data,plant,wh)
    context=(plant,wh,cutoff,digest,tuple(sorted(resolved.items())),signature)
    missing=sum(1 for r in eligible if r['cantidad']>0 and not resolved[(r['base'],r['anio'])][1])
    if missing: st.caption(f'{missing} filas sin granja identificada se guardarán como pendientes de completar; no se asignarán datos ficticios.')
    if history:
        st.caption('Los lotes ausentes quedan con saldo cero al corte. Se conservan sus recepciones, cargas y movimientos anteriores. No se crearán cargas ficticias.')
    elif excluded: st.caption('La apertura incluye solo las partidas con llegada hasta la fecha elegida.')
    if history:
        practice_hint('Confirma el inventario completo y pulsa Actualizar stock HI.')
    else:
        practice_hint('Marca la confirmación y pulsa Registrar apertura de stock. El modo práctica guarda únicamente en memoria.')
    sure=st.checkbox('Confirmo que el Excel representa el inventario físico completo de este almacén al corte indicado y corresponde a HI clase OK.',key=confirm_key('stock5_ok',context,operator))
    if st.button('Actualizar stock HI' if history else 'Registrar apertura de stock',type='primary',disabled=not sure or not txt(operator) or target_total<=0,key='stock5_save',use_container_width=True):
        try:
            # Construir desde una lectura fresca y comprobar de nuevo dentro del bloqueo de escritura.
            fresh=read_fresh(); check_stock_snapshot(fresh,plant,wh,signature)
            if history:
                groups=reconciliation_groups(fresh,rows,resolved,plant,wh,cutoff,doc,operator,True)
            else:
                groups=opening_stock(fresh,rows,resolved,plant,wh,cutoff,doc,operator,True)
            batch_write(groups,precondition=lambda current: check_stock_snapshot(current,plant,wh,signature))
            result(f'Stock {"actualizado" if history else "registrado"}: {fmt(target_total)} HI al {cutoff:%d/%m/%Y}. Historial conservado.', ('Consultar','Stock HI'))
        except Exception as e: friendly_error(e)


def latest_plans(data,scope='REG'):
    versions={}
    for r in data['planes']:
        versions[(r['planta'],r['fecha_carga'])]=r['version']
    return [r for r in data['planes'] if (scope=='REG' or r['planta']==scope) and r['version']==versions[(r['planta'],r['fecha_carga'])]]


def executed(data):
    d=defaultdict(int)
    for m in effective_loads(data):
        if m.get('id_plan'): d[m['id_plan']]+=number(m['cantidad'])
    return d


def plan_matches(p,plan,include_sublots=False):
    _,base,suffix=lot_parts(p['lote']); _,pb,ps=lot_parts(plan['lote'])
    if not base or base!=pb or (suffix!=ps and not (include_sublots and not ps)): return False
    if p['fecha_postura'][:10]!=plan['fecha_postura'][:10] or p['planta']!=plan['planta'] or p['tipo_hi']!='OK': return False
    ppr=txt(p.get('lote_pr')); planpr=txt(plan.get('lote_pr'))
    if not ppr:
        y,b,_=lot_parts(p['lote']); ppr=f'{y}-{b}' if y else ''
    if not planpr:
        y,b,_=lot_parts(plan['lote']); planpr=f'{y}-{b}' if y else ''
    if external_lot(p['lote']):
        py,_,_=lot_parts(ppr or p['lote']); qy,_,_=lot_parts(planpr or plan['lote'])
        return not (py and qy and py!=qy)
    return not planpr or ppr==planpr


def allocate_preview(data,plans,wh=None,include_sublots=False, *, available_at=None):
    """Simulación secuencial, no reserva. No reutiliza HI para varias líneas."""
    used=defaultdict(int); out=[]; done=executed(data)
    bydate={}
    for r in sorted(plans,key=lambda x:(x['fecha_carga'],number(x.get('fila_excel')),x.get('id_plan',''))):
        day=parse_date(r['fecha_carga']); pending=max(0,number(r['cantidad'])-done[r.get('id_plan','')]); need=pending
        cut=available_at if available_at is not None else min(day,now().date())
        if cut not in bydate: bydate[cut]=inventory(data,cut)
        options=[p for p in bydate[cut] if (not wh or p['almacen']==wh) and plan_matches(p,r,include_sublots)]
        # Si más de una identidad (o conocida y desconocida) no sugerir mezcla automática.
        identities={txt(p.get('lote_pr')) or lot_parts(p['lote'])[0] or '?' for p in options if p['saldo']>0}
        if len(identities)>1 and not r.get('lote_pr'): options=[]
        for p in sorted(options,key=lambda x:(x.get('fecha_llegada_original') or x['fecha_ingreso'],x['id_partida'])):
            free=max(0,p['saldo']-used[p['id_partida']]); q=min(need,free); used[p['id_partida']]+=q; need-=q
            if not need: break
        out.append({'Fecha carga':r['fecha_carga'],'Planta':PLANTAS[r['planta']],'Lote':r['lote'],'Postura':r['fecha_postura'],'Incubadora':r.get('incubadora') or 'Pendiente','Programado':number(r['cantidad']),'Real vinculado':done[r.get('id_plan','')],'Pendiente':pending,'Cubierto simulado':pending-need,'Faltante simulado':need})
    return out


def plan_granja_key(r):
    # Por partida, no solo por lote: el mismo número puede repetirse entre plantas/años.
    return (r['planta'], r['fecha_carga'], r['fecha_postura'], r['base'], r['anio'], r.get('sufijo',''))


def plan_granja_reference(data, r, index=None):
    """Reutiliza granjas registradas; no inventa identidad PR a partir de la postura."""
    external=external_reference(r['lote'])
    if external: return (*external, 'San Fernando')
    year,base,suffix=lot_parts(r['lote'])
    explicit=f'{year}-{base}' if year else ''
    posture=parse_date(r['fecha_postura'])
    def candidates(records):
        out=[]
        for p in records:
            if p.get('planta')!=r['planta']: continue
            py,pb,ps=lot_parts(p.get('lote'))
            iy,ib,_=lot_parts(p.get('lote_pr'))
            if pb!=base or (ib and ib!=base) or (py and iy and py!=iy): continue
            identity_year=iy or py
            if year and identity_year and year!=identity_year: continue
            pd= parse_date(p.get('fecha_postura'))
            if not pd or pd>posture: continue
            farm=txt(p.get('granja'))
            if norm(farm) in ('','—','-','SIN IDENTIFICAR','SIN DATO','PENDIENTE','NO IDENTIFICADA','DESCONOCIDA','N/A','NONE','NAN'): farm=''
            out.append((pd,ps,f'{identity_year}-{base}' if identity_year else '',farm))
        return out
    stock=candidates(data.get('partidas',[]))
    history=candidates(data.get('planes',[]))
    exact=[p for p in stock if p[0]==posture and p[1]==suffix]
    # Un PR inferido de otro día no debe excluir partidas sin PR del stock real.
    exact_ids={p[2] for p in exact}
    known_ids=exact_ids-{''}
    def resolve(group,source):
        farms={norm(p[3]):p[3] for p in group if p[3]}
        ids={p[2] for p in group if p[2]}
        if len(farms)>1 or (not year and len(ids)>1):
            return explicit,'','Referencias contradictorias · revisar'
        if not farms: return None
        pr=explicit or (next(iter(known_ids)) if len(known_ids)==1 and '' not in exact_ids else '')
        return pr,next(iter(farms.values())),source
    tiers=[(exact,'Stock · lote y postura'),
           ([p for p in stock if p[0]==posture],'Stock · lote base y postura'),
           ([p for p in stock if p[1]==suffix],'Historial de stock · lote'),
           (stock,'Historial de stock · lote base'),
           ([p for p in history if p[0]==posture and p[1]==suffix],'Programación anterior · lote y postura'),
           (history,'Historial de programación · lote')]
    for group,source in tiers:
        result=resolve(group,source)
        if result is not None: return result
    opts=[(pr,farm) for pr,farm in (index or {}).get(base,[]) if (not year or pr.startswith(year+'-')) and txt(farm)]
    # Maestro opcional: solo una referencia inequívoca; no se fuerza un año ambiguo.
    opts=set(opts)
    if len(opts)==1:
        pr,farm=next(iter(opts))
        if known_ids and pr not in known_ids: return explicit,'','Referencias contradictorias · revisar'
        return (explicit or (pr if not exact or '' not in exact_ids else '')),farm,'Maestro de reproductoras'
    if len(opts)>1: return explicit,'','Referencias contradictorias · revisar'
    return explicit,'','Sin referencia registrada'


def plan_groups(data,rows,resolved,filename,operator):
    if not operator.strip(): raise ValueError('Indica responsable de programación.')
    done=executed(data); grouped=defaultdict(list)
    for r in rows: grouped[(r['planta'],r['fecha_carga'])].append(r)
    output=[]
    for (plant,day),items in grouped.items():
        prepared=[]
        for r in items:
            pr,farm=resolved.get(plan_granja_key(r),resolved.get((r['base'],r['anio']),('','')))
            prepared.append(dict(planta=plant,fecha_carga=day,lote=r['lote'],lote_pr=pr,granja=farm,fecha_postura=r['fecha_postura'],edad_repro=r['edad_repro'],cantidad=r['cantidad'],incubadora=r['incubadora'],fila_excel=r['fila']))
        signature=stable('VER',plant,day,sorted([json.dumps({k:v for k,v in x.items() if k!='fila_excel'},sort_keys=True,ensure_ascii=False) for x in prepared]))
        old=[p for p in latest_plans(data,plant) if p['fecha_carga']==day]
        if old and (old[0]['version']==signature or old[0]['version'].startswith(signature+'-')): continue
        if any(done[p['id_plan']] for p in data['planes'] if p['planta']==plant and p['fecha_carga']==day):
            raise ValueError(f'{PLANTAS[plant]} {day}: ya hay ejecución vinculada. No se reemplaza la programación.')
        # Si vuelve una versión antigua, nuevo ID de versión, conservando huella para idempotencia del último estado.
        version=signature
        if any(p['version']==version for p in data['planes']): version=signature+'-'+uuid.uuid4().hex[:8]
        for i,r in enumerate(prepared):
            output.append(fields('planes',{**r,'id_plan':stable('PLAN',version,i),'version':version,'archivo':filename,'responsable':operator,'creado_en':stamp()}))
    return output


def execution_rows(data,plan_id,plant,wh,machine,actual,qty,doc,operator,include_sublots=False):
    if not doc.strip() or not operator.strip() or actual>now().date() or qty<=0: raise ValueError('Cantidad, fecha real, documento y responsable válidos obligatorios.')
    plan=next((p for p in latest_plans(data,plant) if p['id_plan']==plan_id),None)
    if not plan: raise ValueError('La programación cambió: actualiza antes de ejecutar.')
    if qty>number(plan['cantidad'])-executed(data)[plan_id]: raise ValueError('La cantidad real excede lo pendiente programado.')
    if wh not in {w['id_almacen'] for w in plant_warehouses(data,plant)}: raise ValueError('El almacén ya no está activo para esta planta.')
    mach=next((m for m in active_machines(data,plant) if m['id_maquina']==machine),None)
    if not mach: raise ValueError('Incubadora no configurada para la planta.')
    if plan['incubadora'] and not machine_matches(plan['incubadora'], mach):
        raise ValueError('La incubadora no coincide con la asignación de Planeamiento.')
    if any(m.get('id_plan')==plan_id and norm(m['documento'])==norm(doc) and m['fecha_movimiento']==actual.isoformat() for m in data['movimientos']):
        raise ValueError('Ya se registró este documento y fecha para la línea de programación.')
    options=[p for p in asof_options(data,plant,wh,actual,'OK') if plan_matches(p,plan,include_sublots)]
    ids={txt(p.get('lote_pr')) or lot_parts(p['lote'])[0] or '?' for p in options}
    if len(ids)>1 and not plan.get('lote_pr'): raise ValueError('Hay varios años/identidades PR; usa la carga manual documentada sin mezclar lotes.')
    op=stable('CARGA',plan_id,doc.strip().upper(),actual.isoformat()); moves=[]; remaining=qty
    for p in sorted(options,key=lambda x:(x.get('fecha_llegada_original') or x['fecha_ingreso'],x['id_partida'])):
        take=min(remaining,p['saldo'])
        if take:
            m=make_mov(op,p,'CARGA',take,actual,doc,operator,machine=machine,obs=f'Programación {plan_id}',mid=stable('MOV',op,p['id_partida']))
            m['id_plan']=plan_id; moves.append(m); remaining-=take
        if not remaining: break
    if remaining: raise ValueError(f'Stock compatible insuficiente: faltan {fmt(remaining)} HI. No se guardó ninguna salida.')
    validate_deltas(data,moves); return moves


def bulk_execution_rows(data, requests, plant, wh, actual, doc, operator, include_sublots=False):
    """Simula todas las líneas en una copia; no escribe ni modifica el original."""
    if not requests: raise ValueError('Selecciona al menos una línea.')
    ids=[r['id_plan'] for r in requests]
    if len(ids)!=len(set(ids)): raise ValueError('Una línea no puede seleccionarse dos veces.')
    work={**data,'movimientos':list(data['movimientos'])}
    moves=[]
    for r in requests:
        try:
            new=execution_rows(work,r['id_plan'],plant,wh,r['machine'],actual,number(r['qty']),doc,operator,include_sublots)
        except ValueError as exc:
            raise ValueError(f"Lote {r.get('lote','')} · {exc}") from exc
        work['movimientos'].extend(new); moves.extend(new)
    smart_validate_write(data,{'movimientos':moves})
    return moves


def load_review(data, moves, plant, day):
    if not moves: return
    total=sum(number(m['cantidad']) for m in moves if m['tipo']=='CARGA')
    current=sum(p['saldo'] for p in inventory(data,day) if p['planta']==plant)
    machines=', '.join(sorted({txt(m['id_maquina']) for m in moves if m.get('id_maquina')}))
    st.markdown(f'<div class="report-total"><span>RESUMEN · {html.escape(PLANTAS[plant])} · {day:%d/%m/%Y}</span><strong>{fmt(total)} HI · {total/HI_CAJA:,.2f} cajas</strong><strong>Saldo al corte después: {fmt(current-total)} HI</strong></div>',unsafe_allow_html=True)
    st.caption(f'Incubadora(s): {machines} · {len(moves)} partidas de salida. El saldo es una simulación, no una reserva.')


def show_bulk_load(data,scope,pending,day,done,sub):
    st.markdown('**Confirmar varias líneas**')
    st.caption('Una planta, un almacén, una fecha real y una orden por operación. Puedes asignar distintas incubadoras.')
    plants=sorted({p['planta'] for p in pending})
    plant=plants[0] if len(plants)==1 else st.selectbox('Planta de la carga',plants,format_func=lambda p:PLANTAS[p],key=context_key('smart_bulk_plant',day,scope,tuple(plants)))
    warehouses=plant_warehouses(data,plant); machines=available_machines(data,plant)
    if not warehouses or not machines:
        st.warning('Verifica el almacén y la disponibilidad de incubadoras antes de continuar.')
        st.button('Consultar incubadoras',on_click=go_page,args=('Confirmar','Incubadoras'),key='bulk_inc_status')
        return
    wh=warehouses[0]['id_almacen'] if len(warehouses)==1 else st.selectbox('Almacén de salida',[w['id_almacen'] for w in warehouses],key=context_key('smart_bulk_wh',plant))
    actual=st.date_input('Fecha real de carga',value=min(now().date(),parse_date(day)),max_value=now().date(),format='DD/MM/YYYY',key=context_key('smart_bulk_date',plant,day))
    if actual.isoformat()!=day: st.warning('La fecha real es distinta de la programada. Confirma solo cargas ya efectuadas.')
    mapping={p['id_plan']:p for p in pending if p['planta']==plant}
    ctx=(plant,wh,day,actual,tuple((pid,number(p['cantidad'])-done[pid]) for pid,p in mapping.items()))
    selected=st.multiselect('Líneas que realmente se cargaron',list(mapping),format_func=lambda pid:f"Lote {mapping[pid]['lote']} · {mapping[pid]['fecha_postura']} · {fmt(number(mapping[pid]['cantidad'])-done[pid])} HI · fila {mapping[pid]['fila_excel']}",key=confirm_key('smart_bulk_selection',*ctx))
    if not selected: return
    requests=[]; missing=False; aged=[]
    for pid in selected:
        p=mapping[pid]; cap=number(p['cantidad'])-done[pid]
        available=[m for m in machines if not p['incubadora'] or machine_matches(p['incubadora'],m)]
        if not available:
            st.error(f"Lote {p['lote']}: no hay incubadora compatible con la asignación de Planeamiento."); missing=True; continue
        with st.container(border=True):
            st.markdown(f"**Lote {p['lote']} · {p['fecha_postura']}**")
            st.caption(f'Pendiente: {fmt(cap)} HI · Fila {p["fila_excel"]}')
            a,b=st.columns(2)
            machine=a.selectbox('Incubadora real',[m['id_maquina'] for m in available],format_func=lambda k:next(m['nombre'] for m in available if m['id_maquina']==k),key=confirm_key('smart_bulk_machine',pid,plant,tuple(m['id_maquina'] for m in available)))
            qty=b.number_input('HI realmente cargados',min_value=1,max_value=int(cap),value=int(cap),step=1,key=confirm_key('smart_bulk_qty',pid,actual,cap))
            age=storage_days(p['fecha_postura'],actual)
            if storage_level(age) in ('Intermedio','Crítico'): aged.append(f"{p['lote']} ({age} días)")
            requests.append(dict(id_plan=pid,machine=machine,qty=int(qty),lote=p['lote']))
    if missing or not requests: return
    total=sum(r['qty'] for r in requests)
    a,b,c=st.columns(3); a.metric('Líneas',len(requests)); b.metric('Total HI',fmt(total)); c.metric('Cajas equivalentes',f'{total/HI_CAJA:,.2f}')
    if aged: st.warning('Prioridad de almacenamiento: '+', '.join(aged)+'. Verifica con Incubación; no bloquea la carga.')
    doc=st.text_input('Orden o acta de carga',placeholder='Número de documento',key=confirm_key('smart_bulk_doc',plant,day)); operator=operation_operator('smart_bulk_resp')
    try:
        preview=bulk_execution_rows(data,requests,plant,wh,actual,doc.strip() or 'PREVISUALIZACION',operator.strip() or 'PREVISUALIZACION',sub)
    except ValueError as exc:
        st.error(str(exc)); st.caption('No se guardará ninguna línea. Corrige cantidades o selección.'); return
    load_review(data,preview,plant,actual)
    st.success(f'Stock compatible validado en conjunto: {fmt(total)} HI en {len(requests)} líneas. No es una reserva.')
    sure=st.checkbox('Confirmo que todas las cantidades e incubadoras seleccionadas corresponden a cargas ya ejecutadas.',key=confirm_key('smart_bulk_sure',plant,wh,actual,doc,operator,requests,sub))
    if st.button('Confirmar todas las cargas',type='primary',disabled=not sure or not doc.strip() or not operator.strip(),key='smart_bulk_save',use_container_width=True):
        try:
            fresh=read_fresh(); moves=bulk_execution_rows(fresh,requests,plant,wh,actual,doc,operator,sub)
            batch_write({'movimientos':moves})
            result(f'Cargas confirmadas: {fmt(total)} HI · {len(requests)} líneas. Stock actualizado.',report=(plant,actual.isoformat()))
        except Exception as exc: friendly_error(exc)


def show_planning(data,scope,mode=None):
    if mode is None:
        mode=ui_choice('Proceso',['Importar programación','Seguimiento'],key='plan5_mode')
    if mode=='Importar programación':
        if not auth36_allowed('administrador','planeamiento'):
            show_plan_followup26(data,scope); return
        steps=st.empty(); import_steps60(steps,1)
        file_intro60('Programación de carga','Excel de Planeamiento · hoja TD · XLSX o XLSM · Rev. 38')
        upload=st.file_uploader('PROGRAMACIÓN CARGA H.I. · hoja TD',type=['xlsx','xlsm'],key='plan24_file_'+str(st.session_state.get('confirm_epoch',0)))
        upload = practice_upload(upload, 'plan')
        if not upload:
            st.caption('Archivo esperado: PROGRAMACIÓN CARGA H.I. · hoja TD. No se descontará inventario al importar.')
            return
        import_steps60(steps,2)
        try:
            with st.spinner('Validando programación y subtotales…'):
                allrows,visible,issues,day_errors,source_note=read_plan_catalog(upload.getvalue())
        except Exception as e: friendly_error(e,reading=True); return
        if issues:
            st.error('El archivo contiene incidencias que impiden registrar una programación completa.')
            with st.expander('Ver incidencias del archivo'):
                for issue in issues: st.write(issue)
            return
        if source_note: st.caption(source_note)
        st.caption(f'TD validada · {len(visible)} líneas · {fmt(sum(r["cantidad"] for r in visible))} HI en la vista guardada de Excel.')
        digest=hashlib.sha256(upload.getvalue()).hexdigest()
        rows,chosen=plan_import_filters(allrows,visible,scope,digest)
        if not rows:
            st.info('Selecciona una planta y al menos un día de carga disponible.'); return
        selected_errors=[issue for k in {(r['planta'],r['fecha_carga']) for r in rows} for issue in day_errors.get(k,[])]
        if selected_errors:
            st.error('La jornada seleccionada contiene registros incompletos. No se guardará un plan parcial.')
            with st.expander('Ver incidencias del archivo'):
                for issue in selected_errors: st.write(issue)
            return
        if any(r.get('fuente')=='caché TD' for r in rows):
            st.caption('Incluye datos de la caché guardada de TD. Las incubadoras fuera de la vista original quedan pendientes. Verifica que sea la versión vigente de Planeamiento.')
        refs={plan_granja_key(r):plan_granja_reference(data,r) for r in rows}
        # No volver a solicitar el Excel de calidad si el sistema ya conoce las granjas.
        missing=[r for r in rows if not refs[plan_granja_key(r)][1]]
        if missing:
            index=quality_widget('plan5',quiet=True)
            for r in missing: refs[plan_granja_key(r)]=plan_granja_reference(data,r,index)
        resolved={k:v[:2] for k,v in refs.items()}
        preview=[{**r,'lote_pr':refs[plan_granja_key(r)][0],'granja':refs[plan_granja_key(r)][1],
                  'Referencia granja':refs[plan_granja_key(r)][2]} for r in rows]
        identified=sum(bool(r['granja']) for r in preview)
        st.caption(f'Granjas identificadas: {identified} de {len(preview)} líneas · Cruce automático con datos del sistema.')
        if identified<len(preview): st.caption('Las granjas sin referencia inequívoca quedan pendientes. No se asignarán por aproximación.')
        workflow_step('02','Validar','Revisa las fechas completas y el total de Planeamiento.')
        practice_hint('Comprueba las cantidades por lote. Guardar programación no descuenta HI, ni siquiera en la práctica.')
        a,b,c=st.columns(3); a.metric('HI programados',fmt(sum(r['cantidad'] for r in rows))); b.metric('Líneas',len(rows)); c.metric('Sin incubadora',sum(not r['incubadora'] for r in rows))
        daily=defaultdict(int)
        for r in rows: daily[r['fecha_carga']]+=r['cantidad']
        st.caption(' · '.join(f'{plan_day_label(day)}: {fmt(q)} HI' for day,q in sorted(daily.items())))
        frame([{'Planta':PLANTAS[r['planta']],'Fecha carga':parse_date(r['fecha_carga']).strftime('%d/%m/%Y'),'Lote':r['lote'],'Granja':r['granja'] or '—','Edad':r['edad_repro'],'F. postura':parse_date(r['fecha_postura']).strftime('%d/%m/%Y'),'Días alm.':storage_days(r['fecha_postura'],parse_date(r['fecha_carga'])),'Carga HI':r['cantidad'],'Incubadora':r['incubadora'] or 'Pendiente'} for r in preview],390)
        with st.expander('Detalle de granjas y trazabilidad'):
            frame(preview,300)
        if any(not r['incubadora'] for r in rows): st.caption('Las incubadoras sin asignación se elegirán al confirmar la carga real.')
        import_steps60(steps,3)
        workflow_step('03','Confirmar','Registra la programación sin modificar el inventario.')
        operator=operation_operator('plan5_resp')
        sure=st.checkbox('Confirmo que el archivo contiene la programación completa para las plantas y fechas elegidas; reemplaza la versión anterior de esos días si aún no hay ejecución.',key=confirm_key('plan5_sure',scope,digest,tuple(sorted({(r['planta'],r['fecha_carga'],r['fila']) for r in rows})),tuple(sorted(resolved.items())),operator))
        if st.button('Guardar programación (sin descontar stock)',type='primary',disabled=not sure or not operator.strip(),key='plan5_save',use_container_width=True):
            try:
                fresh=read_fresh()
                for r in rows:
                    k=plan_granja_key(r)
                    current=plan_granja_reference(fresh,r)
                    if (refs[k][2].startswith(('Stock','Historial','Programación anterior')) and current[:2]!=resolved[k]) or (current[1] and norm(current[1])!=norm(resolved[k][1])):
                        raise ValueError('La referencia de granja cambió. Actualiza los datos y vuelve a revisar la programación.')
                records=plan_groups(fresh,rows,resolved,upload.name,operator)
                if records:
                    batch_write({'planes':records})
                # Volver a la programación, nunca al importador ni a Incubadoras.
                st.session_state['smart_load_view']='Programación'
                st.session_state['smart_plan_mode13']='Seguimiento'
                message=(f'Programación guardada: {len(records)} líneas. No se descontó stock.' if records
                         else 'La programación vigente ya coincide con estos datos. No se duplicó.')
                result(message, ('Confirmar','Programación'))
            except Exception as e: friendly_error(e)
        return
    show_plan_followup26(data,scope)


def plan_compatible_qty26(options, plan, include_sublots=False):
    """Saldo compatible individual, sin mezclar identidades ambiguas."""
    matches=[p for p in options if plan_matches(p,plan,include_sublots)]
    identities={txt(p.get('lote_pr')) or lot_parts(p['lote'])[0] or '?' for p in matches}
    if len(identities)>1 and not plan.get('lote_pr'):
        return 0
    return sum(max(0,number(p['saldo'])) for p in matches)


def plan_followup_rows26(plans, done, day, availability=None):
    ordered=sorted(plans,key=lambda x:(x['fecha_carga'],number(x.get('fila_excel')),x.get('id_plan','')))
    if availability is not None and len(availability)!=len(ordered):
        raise ValueError('No se pudo conciliar el detalle de programación.')
    out=[]
    has_assignment=any(txt(p.get('incubadora')) for p in ordered)
    for i,p in enumerate(ordered):
        total=number(p['cantidad']); confirmed=min(total,max(0,done[p['id_plan']]))
        row={'Lote':p['lote'],'Granja':p.get('granja') or '—','Edad':p.get('edad_repro') or '—',
             'F. postura':display_date_short(p['fecha_postura']),
             'Días alm.':storage_days(p['fecha_postura'],parse_date(day)),
             'Programado HI':total,'Cargado HI':confirmed,'Pendiente HI':total-confirmed}
        if availability is not None:
            a=availability[i]
            row['Faltante estimado HI']=a['Faltante simulado']
        if has_assignment:
            row['Incubadora asignada']=p.get('incubadora') or 'Por asignar'
        out.append(row)
    return out


def age_projection(data, pending, target):
    done=executed(data); today=now().date()
    levels=('Óptimo','Aceptable','Intermedio','Crítico','Sin datos')
    current={k:0 for k in levels}; future=dict(current); current_sum=future_sum=valid_now=valid_future=0; worsened=0
    for p in pending:
        q=max(0,number(p['cantidad'])-done[p['id_plan']]); a=storage_days(p.get('fecha_postura'),today); b=storage_days(p.get('fecha_postura'),target)
        current[storage_level(a)]+=q; future[storage_level(b)]+=q
        if a is not None: current_sum+=a*q; valid_now+=q
        if b is not None: future_sum+=b*q; valid_future+=q
        if a is not None and b is not None and a<=STORAGE_INTERMEDIATE<b: worsened+=q
    return dict(current=current,future=future,now_avg=current_sum/valid_now if valid_now else None,weighted=future_sum/valid_future if valid_future else None,valid=valid_future,new_critical=worsened,qty=sum(future.values()),over=sum(future[k] for k in ('Aceptable','Intermedio','Crítico')),critical=future['Crítico'])


def capacity_simulation(qty,capacity=PUC_CAPACITY):
    qty=max(0,int(qty)); n=math.ceil(qty/capacity)
    return dict(qty=qty,minimum=n,utilization=100*qty/(n*capacity) if n else 0,unused=n*capacity-qty,full=qty//capacity,remainder=qty%capacity)


def operational_plan_metrics(data,plant,day,pending):
    due=parse_date(day); today=now().date(); target=max(today,due)
    result=age_projection(data,pending,target)
    if plant=='PUC':
        states=machine_states(data); machines=active_machines(data,plant)
        free=sum(states[m['id_maquina']]['status']=='Disponible' for m in machines)
        estimates=[puc_ready_estimate(data,m['id_maquina'],states[m['id_maquina']]) for m in machines if states[m['id_maquina']]['status']!='Disponible']
        forecast=sum(d is not None and today<=d<=due for d in estimates) if due>today else 0
        result.update(minimum=capacity_simulation(result['qty'])['minimum'],free=free,forecast=forecast,unknown=sum(d is None or d<today for d in estimates))
    return result


def capacity_sim_markup(sim):
    n=sim['minimum']; q=sim['qty']; full=sim['full']; rem=sim['remainder']
    items=[('HI simulados',fmt(q)),('Máquinas mínimas',fmt(n)),('Utilización teórica',f"{sim['utilization']:.1f}%"),('Capacidad sin usar',fmt(sim['unused'])+' HI')]
    body=''.join(f'<div><small>{html.escape(k)}</small><b>{html.escape(v)}</b></div>' for k,v in items)
    bars=[]
    if full: bars.append(f'<div class="oi-bar-row"><span>{fmt(full)} máquina(s) completas</span><div class="oi-track"><i style="width:100%"></i></div><b>{fmt(PUC_CAPACITY)} HI c/u</b></div>')
    if rem: bars.append(f'<div class="oi-bar-row"><span>1 máquina parcial</span><div class="oi-track"><i class="oi-orange" style="width:{rem/PUC_CAPACITY*100:.3f}%"></i></div><b>{fmt(rem)} HI</b></div>')
    return '<div class="oi-panel oi-sim"><div class="oi-title">Simulador de capacidad de carga</div><div class="oi-grid">'+body+'</div><div class="oi-bars">'+''.join(bars)+'</div></div>'


def age_projection_markup(m,target):
    colors={'Óptimo':'#16805a','Aceptable':'#094780','Intermedio':'#ed701b','Crítico':'#b42332','Sin datos':'#8492a3'}
    ranges={'Óptimo':f'0–{STORAGE_GOAL} días','Aceptable':f'{STORAGE_GOAL+1}–{STORAGE_ACCEPTABLE} días','Intermedio':f'{STORAGE_ACCEPTABLE+1}–{STORAGE_INTERMEDIATE} días','Crítico':f'{STORAGE_INTERMEDIATE+1}+ días','Sin datos':'Sin fecha válida'}
    q=m['qty']; rows=[]
    for label,color in colors.items():
        a=m['current'][label]; b=m['future'][label]
        rows.append(f'<div class="oi-age-row"><span><i style="background:{color}"></i><span class="oi-age-label"><strong>{label}</strong><small>{ranges[label]}</small></span></span><b>{fmt(a)}</b><div class="oi-track"><i style="background:{color};width:{100*b/q if q else 0:.3f}%"></i></div><b>{fmt(b)}</b></div>')
    def avg(a): return '—' if a is None else f'{a:.1f} días'
    return '<div class="oi-panel"><div class="oi-title">Control de antigüedad · proyección</div><div class="oi-grid">'+''.join(f'<div><small>{html.escape(k)}</small><b>{html.escape(v)}</b></div>' for k,v in [('Hoy · promedio ponderado',avg(m['now_avg'])),('Al cargar · promedio ponderado',avg(m['weighted'])),('HI sobre 7 días',fmt(m['over'])),('Nuevos HI críticos',fmt(m['new_critical']))])+'</div><div class="oi-age-head"><span>Clasificación</span><span>Hoy HI</span><span>Proporción al cargar</span><span>HI al cargar</span></div>'+''.join(rows)+f'<small>Proyección al {target:%d/%m/%Y} · cantidades pendientes, no stock reservado.</small></div>'


def show_operational_analysis(data,plant,day,pending):
    metrics=operational_plan_metrics(data,plant,day,pending); target=max(now().date(),parse_date(day)); key=context_key('oi32',plant,day)
    if plant=='PUC':
        qty=st.number_input('HI a simular · capacidad Pucacaca (84,480 HI por máquina)',min_value=0,max_value=max(10000000,metrics['qty']),value=metrics['qty'],step=1,key=key+'_'+str(metrics['qty']))
        sim=capacity_simulation(qty); st.markdown(capacity_sim_markup(sim),unsafe_allow_html=True)
        st.caption(f"Libres hoy: {metrics['free']} · Transferencias previstas hasta la jornada: {metrics['forecast']} · Sin previsión fiable: {metrics['unknown']}.")
        if sim['minimum']>metrics['free']+metrics['forecast']: st.warning(f"Faltan al menos {sim['minimum']-metrics['free']-metrics['forecast']} incubadoras según esta simulación.")
        st.caption('Simulación independiente: no modifica el plan ni asigna máquinas. Las previsiones dependen de Nacedoras y no garantizan disponibilidad; no descuenta otras jornadas.')
    if not pending:
        st.info('No hay huevos pendientes de una jornada para proyectar la antigüedad.')
        return
    projected=st.date_input('Fecha para proyectar antigüedad',value=target,min_value=now().date(),key=key+'_age_'+target.isoformat(),format='DD/MM/YYYY')
    if projected:
        m=age_projection(data,pending,projected); st.markdown(age_projection_markup(m,projected),unsafe_allow_html=True)
        if m['new_critical']: st.warning(f"{fmt(m['new_critical'])} HI pasarían a estado crítico (13+ días).")


def coverage_by_journey(data, plant):
    """Saldo actual distribuido una sola vez, por identidad, postura y HI OK."""
    done=executed(data)
    plans=[p for p in latest_plans(data,plant) if parse_date(p.get('fecha_carga')) and number(p['cantidad'])>done[p['id_plan']]]
    rows=allocate_preview(data,plans,available_at=now().date())
    grouped={}
    for row in rows:
        day=row['Fecha carga']; g=grouped.setdefault(day,dict(day=day,pending=0,covered=0,short=0))
        for k,col in [('pending','Pendiente'),('covered','Cubierto simulado'),('short','Faltante simulado')]: g[k]+=row[col]
    return list(grouped.values())


def puc_capacity_horizon(data, days=14, *, coverage=None):
    """Escenario conservador: cada máquina se utiliza como máximo una vez.
    Las previsiones son condicionales, nunca disponibilidad física ni reservas.
    """
    today=now().date(); end=today+timedelta(days=days-1)
    states=machine_states(data); machines=active_machines(data,'PUC'); pool=[]; unknown=0
    for m in machines:
        mid=m['id_maquina']; state=states[mid]; free=state['status']=='Disponible'
        ready=puc_ready_estimate(data,mid,state)
        if ready is None or ready<today:
            unknown+=1; continue
        pool.append((ready,not free,mid))
    pool.sort(); used=set(); rows=[]
    for g in (coverage if coverage is not None else coverage_by_journey(data,'PUC')):
        day=parse_date(g['day']); target=max(today,day)
        if target>end: continue
        needed=capacity_simulation(g['pending'])['minimum']
        eligible=[(d,f,mid) for d,f,mid in pool if d<=target and mid not in used]
        # Priorizar máquinas libres físicamente, luego las previstas.
        eligible.sort(key=lambda x:(x[1],x[0],x[2]))
        picked=eligible[:needed]; used.update(x[2] for x in picked)
        rows.append({**g,'target':target,'required':needed,'physical':sum(not f for _,f,_ in picked),'conditional':sum(f for _,f,_ in picked),'gap':max(0,needed-len(picked))})
    return rows,unknown


def coverage_markup(rows):
    total=sum(r['pending'] for r in rows); covered=sum(r['covered'] for r in rows); shortage=total-covered
    if not total: return ''
    ratio=100*covered/total
    return f'<div class="oi-panel qa35-coverage"><div class="oi-title">Cobertura de jornadas pendientes</div><div class="oi-grid"><div><small>HI pendientes</small><b>{fmt(total)}</b></div><div><small>HI compatibles</small><b>{fmt(covered)}</b></div><div><small>Faltante estimado</small><b>{fmt(shortage)}</b></div><div><small>Cobertura</small><b>{ratio:.1f}%</b></div></div><div class="oi-track"><i style="width:{ratio:.3f}%"></i></div><small>Stock actual compartido por lote, postura y tipo OK. No reserva ni incluye futuras recepciones. Tratamiento de TRANSITO sin cambios.</small></div>'


def show_coverage35(data,plant):
    rows=coverage_by_journey(data,plant)
    if not rows: return rows
    st.markdown(coverage_markup(rows),unsafe_allow_html=True)
    with st.expander('Cobertura por jornada'):
        frame([{'Jornada':display_date_short(r['day']),'Pendiente HI':r['pending'],'Compatible HI':r['covered'],'Faltante HI':r['short']} for r in rows],min(410,80+35*len(rows)))
    return rows


def puc_calendar_markup(data,days=7):
    today=now().date(); dates=[today+timedelta(days=i) for i in range(days)]; states=machine_states(data)
    machines=sorted(active_machines(data,'PUC'),key=lambda m:m['id_maquina'])
    head='<div class="qa35-calendar-row qa35-calendar-head"><span>Incubadora</span>'+''.join(f'<span>{d:%d/%m}</span>' for d in dates)+'</div>'
    body=[]
    for m in machines:
        mid=m['id_maquina']; state=states[mid]; free=state['status']=='Disponible'; ready=puc_ready_estimate(data,mid,state)
        cells=[]
        for d in dates:
            if free: kind,label='free','Libre hoy' if d==today else 'Libre en escenario'
            elif ready is None or ready<today: kind,label='unknown','Sin previsión vigente'
            elif d<ready: kind,label='busy','Ocupada'
            elif d==ready: kind,label='forecast','Ocupada · transferencia prevista hoy' if d==today else 'Transferencia prevista'
            else: kind,label='conditional','Disponible si se confirma'
            code={"free":"L","unknown":"?","busy":"O","forecast":"T","conditional":"P"}[kind]
            cells.append(f'<span class="qa35-cell qa35-{kind}" title="{label}" aria-label="{label}">{code}</span>')
        body.append('<div class="qa35-calendar-row"><b>'+html.escape(mid)+'</b>'+''.join(cells)+'</div>')
    return '<div class="oi-panel qa35-calendar"><div class="oi-title">Disponibilidad proyectada · 7 días</div><div class="qa35-calendar-scroll">'+head+''.join(body)+'</div><div class="qa35-legend">L · Libre hoy / escenario &nbsp; O · Ocupada &nbsp; T · Transferencia prevista &nbsp; P · Disponibilidad condicional &nbsp; ? · Sin previsión vigente</div><small>No incluye nuevas cargas. Solo la liberación física habilita la máquina.</small></div>'


def show_puc_horizon35(data,coverage=None):
    rows,unknown=puc_capacity_horizon(data,coverage=coverage)
    if not rows: st.caption('No hay jornadas pendientes dentro del horizonte de 14 días.'); return
    st.markdown('**Capacidad para jornadas consecutivas · 14 días**')
    st.caption('Escenario conservador: una máquina por ciclo en todo el horizonte. Incluye jornadas vencidas desde hoy. No asigna máquinas ni verifica restricciones de mezcla o asignaciones explícitas.')
    frame([{'Jornada':display_date_short(r['day']),'HI pendientes':r['pending'],'Mín. teórico':r['required'],'Libres hoy':r['physical'],'Previstas':r['conditional'],'Faltan':r['gap']} for r in rows],min(420,80+35*len(rows)))
    gap=sum(r['gap'] for r in rows)
    if gap: st.warning(f'{gap} incubadora(s) faltantes en el escenario. Revisa las transferencias y la secuencia de cargas.')
    st.caption(f'{unknown} máquina(s) ocupadas sin previsión vigente, excluidas del escenario. Las transferencias del mismo día requieren confirmar la hora y la liberación.')


def show_simulators34(data,scope):
    """Herramientas de consulta independientes del flujo de registro."""
    header('Simuladores','Evalúa la capacidad de carga y anticipa la antigüedad de los HI sin modificar el inventario.')
    plants=[p for p in PLANTAS if scope in ('REG',p)]
    if not plants:
        st.info('Selecciona una planta válida.'); return
    plans=latest_plans(data,scope); done=executed(data)
    pending=[p for p in plans if p['planta'] in plants and parse_date(p.get('fecha_carga')) and number(p['cantidad'])>done[p['id_plan']]]
    preferred=st.session_state.get('unified_agenda')
    default_plant=preferred[0] if preferred and preferred[0] in plants and any(p['planta']==preferred[0] for p in pending) else next((p for p in plants if any(r['planta']==p for r in pending)), 'PUC' if 'PUC' in plants else plants[0])
    filters=st.columns(2,gap='small')
    if len(plants)==1:
        plant=plants[0]; filters[0].markdown('**Planta operativa**'); filters[0].caption(PLANTAS[plant])
    else:
        plant=filters[0].selectbox('Planta operativa',plants,index=plants.index(default_plant),format_func=PLANTAS.__getitem__,key=context_key('sim34_plant',scope,tuple(plants)))
    dates=sorted({p['fecha_carga'] for p in pending if p['planta']==plant})
    today=now().date().isoformat()
    if dates:
        default=preferred[1] if preferred and preferred[0]==plant and preferred[1] in dates else next((d for d in dates if d>=today),dates[-1])
        day=filters[1].selectbox('Jornada pendiente',dates,index=dates.index(default),format_func=plan_day_label,key=context_key('sim34_day',plant,tuple(dates)))
        selected=[p for p in pending if p['planta']==plant and p['fecha_carga']==day]
    else:
        day=today; selected=[]
        filters[1].markdown('**Jornada pendiente**'); filters[1].caption('Sin programación pendiente')
    if plant!='PUC':
        st.caption('El simulador de capacidad fija de 84,480 HI corresponde exclusivamente a Pucacaca. La proyección de antigüedad aplica a la planta seleccionada.')
    show_operational_analysis(data,plant,day,selected)
    coverage=show_coverage35(data,plant)
    if plant=='PUC':
        with st.expander('Capacidad para varias jornadas'):
            show_puc_horizon35(data,coverage)


def show_plan_followup26(data, scope):
    plans=latest_plans(data,scope)
    if not plans:
        empty_state('No hay programación disponible','Consulta a Planeamiento si aún no se ha registrado un plan.')
        if auth36_allowed('administrador','planeamiento'):
            st.button('Importar Excel',on_click=set_plan_mode13,args=('Importar',),key='plan26_empty')
        return
    plants=sorted({p['planta'] for p in plans if p['planta'] in PLANTAS})
    if not plants:
        st.warning('No hay plantas válidas en la programación.'); return
    done=executed(data); today=now().date().isoformat()
    requested=st.session_state.pop('plan26_machine_return',None)
    if not requested:
        requested=st.session_state.get('unified_agenda')
    plant_key=context_key('plan26_plant',scope,tuple(plants))
    if requested and requested[0] in plants and plant_key not in st.session_state:
        st.session_state[plant_key]=requested[0]
    filters=st.columns(2,gap='small')
    plant=plants[0] if len(plants)==1 else filters[0].selectbox('Planta operativa',plants,format_func=PLANTAS.__getitem__,key=plant_key)
    if len(plants)==1: filters[0].markdown('**Planta operativa**'); filters[0].caption(PLANTAS[plant])
    plans=[p for p in plans if p['planta']==plant]
    dates=sorted({p['fecha_carga'] for p in plans if parse_date(p['fecha_carga'])})
    if not dates:
        st.warning('No hay fechas válidas en esta programación.'); return
    pending_dates=[d for d in dates if any(p['fecha_carga']==d and number(p['cantidad'])>done[p['id_plan']] for p in plans)]
    due=[d for d in pending_dates if d<=today]
    default=today if today in pending_dates else due[-1] if due else pending_dates[0] if pending_dates else dates[-1]
    day_key=context_key('plan26_day',plant,tuple(dates))
    if requested and requested[0]==plant and requested[1] in dates and day_key not in st.session_state:
        st.session_state[day_key]=requested[1]
    day=filters[1].selectbox('Jornada programada',dates,index=dates.index(default),format_func=plan_day_label,key=day_key)
    st.session_state['unified_agenda']=(plant,day)
    selected=[p for p in plans if p['fecha_carga']==day]
    pending=[p for p in selected if number(p['cantidad'])>done[p['id_plan']]]
    total=sum(number(p['cantidad']) for p in selected)
    remaining=sum(number(p['cantidad'])-done[p['id_plan']] for p in pending)
    confirmed=total-remaining
    st.markdown('<div class="inc-kpis">'+home_metric56('plan','Programado',total,plan_day_label(day),'kpi-main')+home_metric56('confirm','Cargado',confirmed,'Ejecución registrada')+home_metric56('stock','Pendiente',remaining,f'{len(pending)} líneas por completar','kpi-accent')+'</div>',unsafe_allow_html=True)
    if total: st.progress(max(0.,min(1.,confirmed/total)),text=f'{confirmed/total:.1%} ejecutado · {len(selected)-len(pending)} de {len(selected)} líneas completas')
    if day>today:
        st.caption('Jornada futura · El plan no reserva ni descuenta huevos.')
    if not pending:
        st.caption('Jornada completada.')
    else:
        free=len(available_machines(data,plant))
        st.caption(f'{free} incubadoras libres · Registra la carga desde su máquina.')
        st.button('Ir a incubadoras',type='primary',key=context_key('plan26_start',plant,day),on_click=plan26_open_machines,args=(plant,day),use_container_width=True)
    with st.expander('Detalle de la jornada'):
        ordered=sorted(plans,key=lambda x:(x['fecha_carga'],number(x.get('fila_excel')),x.get('id_plan','')))
        all_availability=allocate_preview(data,ordered,available_at=now().date())
        availability=[a for p,a in zip(ordered,all_availability) if p['fecha_carga']==day]
        detail=plan_followup_rows26(selected,done,day,availability)
        # El faltante se muestra una sola vez en el mismo detalle; no es una reserva.
        shortage=sum(r['Faltante estimado HI'] for r in detail)
        if shortage:
            st.warning(f'{fmt(shortage)} HI de faltante estimado en esta jornada. Revisa el stock antes de cargar.')
        else:
            st.caption('Sin faltantes estimados en esta jornada.')
        st.caption('Estimación del stock actual compartido entre jornadas, en orden de fecha; no reserva ni considera futuras recepciones.')
        frame(detail,min(420,80+len(detail)*35))
        csv_download('Descargar seguimiento',detail,'programacion_seguimiento.csv')



def plan26_open_machines(plant,day=None):
    go_page('Confirmar','Incubadoras')
    st.session_state['inc_return_plant12']=plant
    if day: st.session_state['plan26_machine_context']=(plant,day)


def plan26_pick_machine(plant,day,mid):
    incubation_open_load(plant,mid)
    st.session_state['unified_requested_day']=day


def show_plan_preparation26(data,plant,pending,day,done,route):
    warehouses=plant_warehouses(data,plant); machines=available_machines(data,plant)
    if not warehouses or not machines:
        st.warning('No hay almacén activo o incubadora libre para esta planta. Revisa el panel de incubadoras.')
        st.button('Ver incubadoras',key=route+'_no_machines',on_click=plan26_open_machines,args=(plant,)); return
    # La asignación de Planeamiento es obligatoria cuando existe.
    machines=[m for m in machines if any(not p.get('incubadora') or machine_matches(p['incubadora'],m) for p in pending)]
    if not machines:
        st.warning('Las incubadoras asignadas por Planeamiento no están disponibles.')
        st.button('Ver incubadoras',key=route+'_no_compatible',on_click=plan26_open_machines,args=(plant,)); return
    workflow_step('01','Elegir incubadora','Una máquina por carga. Las máquinas ocupadas no aparecen.')
    ids=[m['id_maquina'] for m in machines]
    machine=st.selectbox('Incubadora disponible',ids,index=None,placeholder='Selecciona una incubadora',key=route+'_machine')
    if not machine:
        st.caption(f'{len(ids)} incubadoras libres y compatibles con la jornada.')
        with st.expander('Registro de varias incubadoras (opcional)'):
            if st.checkbox('Registrar varias máquinas en una sola operación',key=route+'_advanced'):
                sub=st.checkbox('Permitir sublotes del mismo lote base (solo con autorización)',key=route+'_advanced_sub')
                show_bulk_load(data,plant,pending,day,done,sub)
        return
    mach=next(m for m in machines if m['id_maquina']==machine)
    st.markdown(f'<div class="sl-heading"><span class="sl-icon">{home_icon56("confirm")}</span><div><b>{html.escape(machine)}</b><small>Disponible · {html.escape(PLANTAS[plant])}</small></div></div>',unsafe_allow_html=True)
    inputs=st.columns(2,gap='small')
    actual=inputs[0].date_input('Fecha real de carga',value=min(now().date(),parse_date(day)),max_value=now().date(),format='DD/MM/YYYY',key=route+'_actual')
    if len(warehouses)==1:
        wh=warehouses[0]['id_almacen']; inputs[1].markdown('**Almacén**'); inputs[1].caption(warehouses[0]['nombre'])
    else:
        wh=inputs[1].selectbox('Almacén de salida',[w['id_almacen'] for w in warehouses],format_func=lambda w:next(x['nombre'] for x in warehouses if x['id_almacen']==w),key=route+'_warehouse')
    if not actual: return
    if actual.isoformat()!=day:
        st.caption(f'Fecha programada: {display_date_short(day)}. Registra únicamente una carga que ya ocurrió en la fecha real indicada.')
        if not st.checkbox('Confirmo que la carga se realizó en esta fecha distinta a la programada.',key=confirm_key('plan26_date_ok',plant,day,machine,actual)):
            return
    sub=False
    with st.expander('Opciones de compatibilidad'):
        sub=st.checkbox('Permitir sublotes del mismo lote base (solo con autorización)',key=route+'_sub')
    options=asof_options(data,plant,wh,actual,'OK')
    compatible=[p for p in pending if not p.get('incubadora') or machine_matches(p['incubadora'],mach)]
    workflow_step('02','Elegir huevos','Marca las partidas cargadas y ajusta las cantidades si es necesario.')
    practice_hint('Marca una partida, revisa la cantidad y escribe DEMO-001 como orden de carga.')
    ctx=confirm_key('plan26_lines',plant,day,machine,wh,actual,sub,tuple((p['id_plan'],number(p['cantidad'])-done[p['id_plan']]) for p in compatible))
    entries=[]; aged=[]; caps={}
    for p in compatible:
        pid=p['id_plan']; cap=max(0,min(number(p['cantidad'])-done[pid],plan_compatible_qty26(options,p,sub)))
        caps[pid]=cap
    eligible=[p for p in compatible if caps[p['id_plan']]>0]
    if not eligible:
        st.warning('No hay huevos compatibles disponibles para esta máquina y fecha. Revisa el stock y las recepciones.'); return
    picks=[context_key('plan26_pick',ctx,p['id_plan'],caps[p['id_plan']]) for p in eligible]
    def select_all26(value):
        for k in picks: st.session_state[k]=value
    a,b=st.columns(2,gap='small')
    a.button('Seleccionar disponibles',key=ctx+'_all',on_click=select_all26,args=(True,),use_container_width=True)
    b.button('Limpiar selección',key=ctx+'_none',on_click=select_all26,args=(False,),use_container_width=True)
    for p in compatible:
        pid=p['id_plan']; cap=caps[pid]; pending_qty=number(p['cantidad'])-done[pid]
        age=storage_days(p['fecha_postura'],actual); level=storage_level(age)
        with st.container(border=True):
            st.markdown(f"**Lote {html.escape(p['lote'])} · {html.escape(p.get('granja') or 'Granja sin dato')}**")
            st.caption(f"Postura: {display_date_short(p['fecha_postura'])} · Edad repro.: {p.get('edad_repro') or '—'} sem. · {age if age is not None else '—'} días alm.")
            st.caption(f'Pendiente: {fmt(pending_qty)} HI · Disponible para esta línea: {fmt(cap)} HI')
            if not cap:
                st.caption('Sin stock compatible; no se puede seleccionar.'); continue
            pk=context_key('plan26_pick',ctx,pid,cap)
            selected=st.checkbox('Incluir en esta carga',key=pk)
            if selected:
                qty=st.number_input('HI realmente cargados',min_value=1,max_value=int(cap),value=int(cap),step=1,key=context_key('plan26_qty',ctx,pid,cap))
                entries.append(dict(id_plan=pid,machine=machine,qty=int(qty),lote=p['lote']))
                if level in ('Intermedio','Crítico'): aged.append(f"{p['lote']} ({age} días)")
    if len(compatible)<len(pending): st.caption('Las líneas asignadas a otras incubadoras se mantienen pendientes.')
    if not entries:
        st.caption('Selecciona al menos una partida para revisar el total.'); return
    total=sum(r['qty'] for r in entries)
    workflow_step('03','Revisar y confirmar','La confirmación descuenta el stock y deja ocupada la incubadora.')
    st.markdown(f'<div class="sl-summary"><small>Total de la carga · {html.escape(machine)}</small><strong>{fmt(total)} <em>HI</em></strong><div class="sl-summary-grid"><div><small>Cajas equivalentes</small><b>{total/HI_CAJA:,.2f}</b></div><div><small>Líneas seleccionadas</small><b>{len(entries)}</b></div></div></div>',unsafe_allow_html=True)
    if aged: st.caption('Verifica la antigüedad con Incubación: '+', '.join(aged)+'.')
    doc=st.text_input('Orden o acta de carga',placeholder='Número de documento',key=route+'_doc')
    operator=operation_operator(route+'_operator')
    try:
        preview=bulk_execution_rows(data,entries,plant,wh,actual,doc.strip() or 'PREVISUALIZACION',operator.strip() or 'PREVISUALIZACION',sub)
    except ValueError as exc:
        st.error(str(exc)); st.caption('Ajusta la selección o las cantidades; no se guardará ninguna línea.'); return
    current=sum(r['saldo'] for r in inventory(data,actual) if r['planta']==plant)
    st.caption(f'Stock compatible validado · Saldo de planta después de cargar: {fmt(current-total)} HI (simulación).')
    sure=st.checkbox('Confirmo que estos huevos ingresaron físicamente a la incubadora indicada.',key=confirm_key('plan26_sure',plant,day,wh,actual,doc,operator,entries,sub))
    if st.button('Confirmar carga',type='primary',use_container_width=True,disabled=not sure or not doc.strip() or not operator.strip(),key=route+'_save'):
        try:
            fresh=read_fresh()
            moves=bulk_execution_rows(fresh,entries,plant,wh,actual,doc,operator,sub)
            batch_write({'movimientos':moves})
            st.session_state.pop(route,None)
            result(f'Carga confirmada: {fmt(total)} HI en {machine}. Inventario actualizado e incubadora ocupada.',('Confirmar','Programación'),report=(plant,actual.isoformat()))
        except Exception as exc: friendly_error(exc)


def show_migration(data):
    header('Migración de IT4 a IT5','Copia histórica opcional; no modifica ni elimina hojas anteriores.')
    if any(data[k] for k in ('partidas','movimientos','planes','transferencias','lineas','confirmaciones','conteos')):
        st.warning('Ya existe actividad en IT5. Se bloquea la migración para evitar duplicados.'); return
    try:
        book=workbook(); names={w.title for w in book.worksheets()}; missing=[name for name,_ in LEGACY.values() if name not in names]
        if missing: st.info('No están todas las hojas IT4: '+', '.join(missing)+'. No se migrará un historial parcial.'); return
        old={}
        for (kind,(name,cols)),values in zip(LEGACY.items(),batch_values([name for name,_ in LEGACY.values()],book=book)):
            if not values or values[0]!=cols: raise ValueError(f'Encabezados históricos incompatibles: {name}')
            old[kind]=[fields(kind,dict(zip(cols,(r+['']*len(cols))[:len(cols)]))) for r in values[1:] if any(txt(v) for v in r)]
        frame([{'Tabla':k,'Registros':len(v)} for k,v in old.items()],350)
        check={**blank(),**old}; issues=audit_issues(check)
        if issues: frame(issues,300)
        if any(x['Severidad']=='CRÍTICA' for x in issues): st.error('Corrige las incidencias críticas antes de migrar.'); return
        sure=st.checkbox('Confirmo que IT4 es mi única fuente histórica y dejaré de escribir en esa versión.',key='migrate5_ok')
        if st.button('Copiar historial a IT5',type='primary',disabled=not sure,key='migrate5_go'):
            fresh=read_fresh()
            if any(fresh[k] for k in ('partidas','movimientos','planes','transferencias','lineas','confirmaciones','conteos')): raise ValueError('IT5 cambió; se canceló la migración.')
            groups={}
            for k,rows in old.items():
                key=TABLAS[k][1][0]; existing={txt(x[key]):x for x in fresh[k]}
                if len({txt(x[key]) for x in rows})!=len(rows): raise ValueError(f'IDs repetidos en {k}; se canceló la migración.')
                groups[k]=[r for r in rows if txt(r[key]) not in existing]
            batch_write(groups); result('Historial IT4 copiado a IT5. Verifica saldos, máquinas y catálogos antes de retirar las hojas viejas.')
    except Exception as e: friendly_error(e)


# ------------------ Experiencia de usuario 5.2 ------------------
REPORT_COLUMNS=['Lote','Edad','F. postura','Días alm.','Carga HI','Cantidad de cajas']


def final_load_rows(data, plant, day, mode):
    """Una sola planta y fecha; nunca mezclar programado y real.
    Conserva líneas de Planeamiento y agrupa salidas de una misma identidad
    solo dentro de una misma operación real. Edad cero = sin dato.
    """
    day_str=day.isoformat() if isinstance(day,date) else txt(day)
    day_obj=parse_date(day_str)
    if not day_obj or plant not in PLANTAS or mode not in ('Programado','Real'):
        raise ValueError('Selecciona una planta, fecha y tipo de carga válidos.')
    records=[]
    if mode=='Programado':
        for p in latest_plans(data,plant):
            if p['fecha_carga']!=day_str: continue
            records.append((p['lote'],number(p.get('edad_repro')),p['fecha_postura'][:10],number(p['cantidad'])))
    else:
        parts={p['id_partida']:p for p in data['partidas']}
        plans={p['id_plan']:p for p in data['planes']}
        grouped=defaultdict(int)
        for m in effective_loads(data):
            if m['planta']!=plant or txt(m['fecha_movimiento'])[:10]!=day_str: continue
            p=parts.get(m['id_partida'])
            if p is None: raise ValueError('Hay una carga sin partida de origen. Revisar Auditoría antes de emitir el reporte.')
            plan=plans.get(m.get('id_plan')) or {}
            age=number(plan.get('edad_repro')) or number(p.get('edad_repro'))
            key=(m.get('id_operacion') or m['id_movimiento'],p['lote'],p.get('lote_pr',''),age,p['fecha_postura'][:10])
            grouped[key]+=number(m['cantidad'])
        records=[(lot,age,posture,qty) for (_,lot,_,age,posture),qty in grouped.items()]
    out=[]
    for lot,age,posture,qty in records:
        fp=parse_date(posture)
        if not fp or fp>day_obj: raise ValueError(f'Fecha de postura inválida para lote {lot}.')
        out.append({'Lote':lot,'Edad':age if age>0 else None,'F. postura':fp,'Días alm.':(day_obj-fp).days,'Carga HI':qty,'Cantidad de cajas':qty/HI_CAJA})
    table=pd.DataFrame(out,columns=REPORT_COLUMNS)
    table['Edad']=table['Edad'].astype('Int64')
    return table


def mobile_final_table(table):
    """Tabla de lectura táctil, sin cambiar los datos, columnas ni exportación."""
    heads = ''.join(f'<th scope="col">{html.escape(c)}</th>' for c in table.columns)
    rows = []
    for lot, age, posture, days, qty, boxes in table.itertuples(index=False, name=None):
        values = (txt(lot), '' if pd.isna(age) else str(int(age)),
                  posture.strftime('%d/%m/%Y'), str(int(days)), fmt(qty), f'{boxes:,.2f}')
        rows.append('<tr>' + ''.join(f'<td>{html.escape(v)}</td>' for v in values) + '</tr>')
    st.caption('Desliza la tabla hacia los lados para consultar las seis columnas.')
    st.markdown('<div class="touch-report" role="region" aria-label="Reporte de carga HI" tabindex="0"><table><thead><tr>'
                + heads + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div>', unsafe_allow_html=True)


def smart_xlsx(table):
    """XLSX nativo: texto seguro, números numéricos y fechas reales. Sin dependencias."""
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    letters='ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    # El reporte de cargas tiene exactamente seis columnas.
    root=ET.Element('worksheet',{'xmlns':ns})
    views=ET.SubElement(root,'sheetViews'); view=ET.SubElement(views,'sheetView',{'workbookViewId':'0'})
    ET.SubElement(view,'pane',{'ySplit':'1','topLeftCell':'A2','activePane':'bottomLeft','state':'frozen'})
    widths=ET.SubElement(root,'cols')
    for i,w in enumerate((18,12,17,15,17,23),1): ET.SubElement(widths,'col',{'min':str(i),'max':str(i),'width':str(w),'customWidth':'1'})
    sd=ET.SubElement(root,'sheetData')
    for i,vals in enumerate([list(table.columns)]+list(table.itertuples(index=False,name=None)),1):
        row=ET.SubElement(sd,'row',{'r':str(i)})
        for j,v in enumerate(vals):
            attr={'r':f'{letters[j]}{i}'}
            if i==1: attr['s']='1'
            if pd.isna(v): continue
            if isinstance(v,date):
                if isinstance(v,datetime): v=v.date()
                cell=ET.SubElement(row,'c',{**attr,'s':'2','t':'n'}); ET.SubElement(cell,'v').text=str((v-date(1899,12,30)).days)
            elif i>1 and j in (1,3,4,5):
                n=float(v)
                if not math.isfinite(n): continue
                if j==5: attr['s']='3'
                if j==4: attr['s']='4'
                cell=ET.SubElement(row,'c',{**attr,'t':'n'}); ET.SubElement(cell,'v').text=str(n)
            else:
                cell=ET.SubElement(row,'c',{**attr,'t':'inlineStr'}); ET.SubElement(ET.SubElement(cell,'is'),'t').text=str(v)
    ET.SubElement(root,'autoFilter',{'ref':f'A1:F{len(table)+1}'})
    skeleton=practice_xlsx('Reporte',[]); out=io.BytesIO()
    styles=f'''<styleSheet xmlns="{ns}"><numFmts count="1"><numFmt numFmtId="164" formatCode="dd/mm/yyyy"/></numFmts><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF094780"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="5"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
    with zipfile.ZipFile(io.BytesIO(skeleton)) as src, zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            raw=src.read(name)
            if name=='xl/worksheets/sheet1.xml': raw=ET.tostring(root,encoding='utf-8',xml_declaration=True)
            elif name=='[Content_Types].xml': raw=raw.replace(b'</Types>',b'<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')
            elif name=='xl/_rels/workbook.xml.rels': raw=raw.replace(b'</Relationships>',b'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
            dst.writestr(name,raw)
        dst.writestr('xl/styles.xml',styles)
    return out.getvalue()


def show_final_load(data,scope):
    a,b,c=st.columns([1,1,1.1])
    plant=scope if scope!='REG' else a.selectbox('Planta del reporte',['PUC','TAR','LOR'],format_func=lambda p:PLANTAS[p],key='final_plant')
    if scope!='REG': a.markdown('**Planta**'); a.write(PLANTAS[plant])
    mode=ui_choice('Tipo de carga',['Programado','Real'],key='final_mode',parent=b)
    dates=sorted({p['fecha_carga'] for p in latest_plans(data,plant)} if mode=='Programado' else {txt(m['fecha_movimiento'])[:10] for m in effective_loads(data) if m['planta']==plant})
    dates=[d for d in dates if parse_date(d)]
    if not dates:
        empty_state('Todavía no hay cargas '+('programadas' if mode=='Programado' else 'reales')+'.','Importa la programación o confirma una carga real para generar el reporte.')
        st.button('Importar programación' if mode=='Programado' else 'Confirmar carga',on_click=go_page,args=('Cargas','Importar Excel' if mode=='Programado' else 'Confirmar carga'),key='final52_empty')
        return
    date_key=context_key('final_date',plant,mode,tuple(dates))
    preferred=st.session_state.pop('report_date53',None)
    if isinstance(preferred,date): preferred=preferred.isoformat()
    if preferred in dates: st.session_state[date_key]=preferred
    day=c.selectbox('Fecha de carga',dates,index=len(dates)-1,format_func=lambda d:parse_date(d).strftime('%d/%m/%Y'),key=date_key)
    try: table=final_load_rows(data,plant,day,mode)
    except ValueError as exc: friendly_error(exc); return
    if table.empty: st.info('Sin registros para la fecha elegida.'); return
    if mobile_device():
        mobile_final_table(table)
    else:
        st.dataframe(table,hide_index=True,use_container_width=True,height=min(620, max(170,38+len(table)*35)),column_config={
            'Lote':st.column_config.TextColumn('Lote'),
            'Edad':st.column_config.NumberColumn('Edad',format='%d'),
            'F. postura':st.column_config.DateColumn('F. postura',format='DD/MM/YYYY'),
            'Días alm.':st.column_config.NumberColumn('Días alm.',format='%d'),
            'Carga HI':st.column_config.NumberColumn('Carga HI',format='%d'),
            'Cantidad de cajas':st.column_config.NumberColumn('Cantidad de cajas',format='%.2f')})
    st.markdown(f'<div class="report-total"><span>TOTAL</span><strong>{fmt(table["Carga HI"].sum())} HI</strong><strong>{table["Cantidad de cajas"].sum():,.2f} cajas</strong></div>',unsafe_allow_html=True)
    st.caption('Edad en semanas · Días de almacenamiento = fecha de carga − fecha de postura · 1 caja = 360 HI. Una edad vacía indica que no está registrada.')
    export=table.copy(); export['F. postura']=export['F. postura'].map(lambda d:d.strftime('%d/%m/%Y'))
    export['Edad']=export['Edad'].astype('Int64'); export['Cantidad de cajas']=export['Cantidad de cajas'].round(2)
    name=f'carga_{plant}_{day}_{mode.lower()}'
    prefix='DEMO_' if practice_active() else ''
    a,b=st.columns(2)
    with a:
        st.download_button('Descargar Excel (.xlsx)',smart_xlsx(table),file_name=prefix+name+'.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',use_container_width=True)
    with b: csv_download('Descargar reporte CSV',export,name+'.csv')


def workflow_step(number_, title, description):
    st.markdown(f'<div class="flow-step"><span>{html.escape(number_)}</span><div><strong>{html.escape(title)}</strong><small>{html.escape(description)}</small></div></div>',unsafe_allow_html=True)


def operation_operator(key):
    responsible=txt(st.session_state.get('operador'))
    if responsible:
        st.caption('Responsable: '+responsible)
        return responsible
    return st.text_input('Responsable',placeholder='Nombre y apellido',key=key)


def clear_admin(): st.session_state['admin_view']=''


def set_admin(view):
    st.session_state.pop('plan26_machine_context',None)
    st.session_state.pop('one_manual_route15',None)
    st.session_state.pop('unified_requested_day',None)
    st.session_state['admin_view']=view


def go_page(page, sub=None):
    # Adaptador para todos los accesos de la versión 5.2.
    clear_admin()
    st.session_state.pop('plan26_machine_context',None)
    st.session_state.pop('plan26_machine_return',None)
    st.session_state.pop('unified_requested_day',None)
    st.session_state.pop('last_receipt60',None)
    st.session_state.pop('flow_receipt_success',None)
    if page=='Importar' and sub=='Programación':
        page,sub='Confirmar','Importar Excel'
    if page=='Stock HI':
        page,sub=('Importar','Recepción' if sub in ('Recepción','Ingreso') else 'Stock HI') if sub in ('Importar Excel','Recepción','Ingreso','Gestionar') else ('Consultar','Stock HI')
    elif page=='Cargas':
        page,sub=('Confirmar','Importar Excel') if sub=='Importar Excel' else ('Confirmar','Confirmar programación') if sub=='Confirmar carga' else ('Consultar','Reporte final')
    elif page=='Movimientos':
        set_admin('Movimientos de inventario'); return
    if (page,sub)!=('Confirmar','Carga manual'):
        st.session_state.pop('one_manual_route15',None)
        st.session_state.pop('inc_open_load',None)
    else:
        st.session_state.setdefault('one_manual_route15',True)
    st.session_state['main_nav53']=page
    if page=='Importar': st.session_state['import_kind53']='Recepción' if sub in ('Recepción','Ingreso') else 'Stock HI'
    if page=='Confirmar':
        if sub in ('Importar Excel','Importar programación','Confirmar programación','Confirmar carga','Programación'):
            st.session_state['smart_load_view']='Programación'
            st.session_state['smart_plan_mode13']='Importar' if sub in ('Importar Excel','Importar programación') else 'Seguimiento'
        else:
            st.session_state['smart_load_view']=sub or 'Incubadoras'
    if page=='Consultar' and sub: st.session_state['consult_kind53']=sub


def open_real_report53(plant,day):
    go_page('Consultar','Reporte final')
    st.session_state['final_mode']='Real'
    st.session_state['final_plant']=plant
    if st.session_state.get('global_plant','REG') not in ('REG',plant):
        st.session_state['global_plant']=plant
    st.session_state['report_date53']=day


def set_ui_choice(key, value):
    st.session_state[key] = value


def ui_choice(label, options, *, key, index=0, format_func=str, show_label=True, parent=None, on_select=None):
    """Navegación corporativa. La selección vive fuera del estado efímero del botón.
    Los botones solo cambian de vista al pulsarlos; no escriben en Google Sheets.
    Conserva las claves lógicas usadas por los accesos directos y el manual.
    """
    options=list(options)
    if not options:
        raise ValueError('Se requiere al menos una opción de navegación.')
    if st.session_state.get(key) not in options:
        st.session_state[key]=options[index]
    selected=st.session_state[key]
    parent=st if parent is None else parent
    group_key=f'ui_nav_{len(options)}_{key}'
    kwargs={'key':group_key} if 'key' in inspect.signature(st.container).parameters else {}
    with parent.container(**kwargs):
        if show_label:
            st.markdown(f'<div class="ui-nav-label">{html.escape(label)}</div>',unsafe_allow_html=True)
        columns=st.columns(len(options),gap='small')
        for i,(col,value) in enumerate(zip(columns,options)):
            active=value==selected
            action={'on_click':on_select,'args':(value,)} if on_select else {'on_click':set_ui_choice,'args':(key,value)}
            # Pulsar la opción activa no reinicia su formulario ni su navegación.
            col.button(format_func(value),key=f'{group_key}_option_{i}',type='primary' if active else 'secondary',
                use_container_width=True,**({} if active else action))
    return selected


def show_import53(data,scope):
    if not auth36_allowed('administrador','incubacion'):
        header('Stock HI','Consulta de existencias · perfil de solo lectura para inventario.')
        show_stock_simple(data,scope,view='Existencias'); return
    header('Stock HI','Importa el inventario físico o registra una nueva recepción de huevos.')
    options={'Stock HI':'Importar Excel','Recepción':'Registrar recepción'}
    if st.session_state.get('import_kind53') not in options:
        st.session_state['import_kind53']='Stock HI'
    mode=ui_choice('Operación de stock HI',list(options),format_func=options.__getitem__,key='import_kind53',show_label=False)
    if mode=='Recepción':
        show_receipts(data,scope)
    else:
        show_stock_import(data,scope)


def incubation_icon(busy=False):
    """Ilustración decorativa: el color y las bandejas expresan el estado registrado."""
    tone='#ed701b' if busy else '#094780'
    eggs=''.join(f'<ellipse cx="{x}" cy="{y-5}" rx="3.3" ry="5" fill="{tone}" opacity=".75"/>' for y in (48,62,76,90) for x in (31,40,49,58,67)) if busy else ''
    shelves=''.join(f'<path d="M26 {y}H74" stroke="{tone}" stroke-width="1.5" opacity=".65"/>' for y in (48,62,76,90))
    return (f'<svg viewBox="0 0 100 120" fill="none" aria-hidden="true" focusable="false">'
            f'<rect x="12" y="4" width="76" height="106" rx="8" fill="{tone}" fill-opacity=".055" stroke="{tone}" stroke-width="2"/>'
            f'<rect x="20" y="12" width="60" height="16" rx="3" fill="{tone}" fill-opacity=".14"/>'
            f'<rect x="28" y="17" width="29" height="6" rx="2" fill="{tone}" opacity=".65"/><circle cx="69" cy="20" r="3" fill="{tone}"/>'
            f'<rect x="20" y="35" width="60" height="64" rx="4" stroke="{tone}" stroke-width="1.5" fill="white"/>{shelves}{eggs}'
            f'<path d="M22 110V116M78 110V116" stroke="#094780" stroke-width="4" stroke-linecap="round"/></svg>')


def incubation_cycle_volume(data, mid, state):
    """Total vigente del ciclo. Las correcciones se vinculan a la operación original.
    No deducir un volumen cuando dos ciclos antiguos comparten fecha y orden.
    """
    original={m['id_movimiento']:m for m in data['movimientos'] if m['tipo']=='CARGA' and m.get('id_maquina')==mid}
    if not original or not state.get('day'): return None
    event=None; matching=0
    for r in data.get('parametros',[]):
        if r.get('clave')!=MACHINE_EVENT: continue
        e=json.loads(r['valor'])
        if e.get('machine')!=mid or e.get('action')!='CARGA': continue
        if r['id_parametro']==state['cycle']: event=e
        if parse_date(e.get('day'))==state['day'] and norm(e.get('doc'))==norm(state.get('doc')): matching+=1
    if event and event.get('operations'):
        ops=set(event['operations'])
    elif state['cycle'] in original:
        # Legado: última operación registrada, no inferir otros ciclos.
        ops={original[state['cycle']]['id_operacion']}
    elif event and matching==1:
        ops={m['id_operacion'] for m in original.values() if norm(m.get('causa'))!='CORRECCION DE CARGA' and parse_date(m.get('fecha_movimiento'))==state['day'] and norm(m.get('documento'))==norm(state.get('doc'))}
    else: return None
    if not ops: return None
    # Reemplazos de correcciones tienen su propia orden, pero pertenecen al ciclo original.
    parents={m['id_operacion']:txt(m.get('causa'))[len(REVERSAL_PREFIX):] for m in data['movimientos'] if m['tipo']==REVERSAL_KIND and txt(m.get('causa')).startswith(REVERSAL_PREFIX)}
    def root_op(m):
        visited=set()
        while m['id_operacion'] in parents:
            parent=parents[m['id_operacion']]
            if parent in visited or parent not in original: return None
            visited.add(parent); m=original[parent]
        return m['id_operacion']
    return sum(number(m['cantidad']) for m in effective_loads(data) if m.get('id_maquina')==mid and root_op(m) in ops)


def incubation_history(data, mid):
    """Historial de eventos explícitos; no fabricar liberaciones del historial legado."""
    rows=[]; tracked=set()
    for r in data.get('parametros',[]):
        if r.get('clave')!=MACHINE_EVENT: continue
        e=json.loads(r['valor'])
        if e.get('machine')!=mid: continue
        if e.get('action')=='CARGA': tracked.add((e.get('day'),norm(e.get('doc'))))
        rows.append((e.get('day',''),r.get('creado_en',''), {'CARGA':'Carga confirmada',PUC_EXISTING:'Ocupación física registrada',PUC_SANITARY:'Evento histórico · verificar disponibilidad','LIBERACION':'Liberación confirmada',CYCLE_CANCEL:'Carga completa anulada'}.get(e.get('action'),'Evento de ciclo'), e.get('doc',''),r.get('responsable','')))
    legacy={}
    for m in data['movimientos']:
        if m['tipo']!='CARGA' or m.get('id_maquina')!=mid or norm(m.get('causa'))=='CORRECCION DE CARGA': continue
        key=(txt(m['fecha_movimiento'])[:10],norm(m['documento']))
        if key not in tracked:
            legacy.setdefault(m['id_operacion'],(key[0],m.get('creado_en',''),'Carga histórica',m['documento'],m['responsable']))
    return sorted(rows+list(legacy.values()),key=lambda r:(r[0],r[1]),reverse=True)


def incubation_open_load(plant, mid):
    if st.session_state.get('global_plant','REG') not in ('REG',plant):
        st.session_state['global_plant']=plant
    st.session_state['pl_load']=plant
    st.session_state['inc_cycle_plant']=plant
    st.session_state['inc_return_plant12']=plant
    go_page('Confirmar','Carga manual')
    # Este contexto no pertenece a un widget y sobrevive a cada rerun.
    st.session_state['one_manual_route15']=(plant,mid)
    st.session_state['inc_open_load']=(plant,mid)


def incubation_tile_markup(data,plant,mid,cycle,qty,selected_now=False):
    is_busy=cycle['status']=='Ocupada'
    sanitary=bool(cycle.get('legacy_sanitary'))
    selection='<span class="inc-selection-label">✓ Seleccionada</span>' if selected_now else ''
    start=cycle.get('day') or (parse_date(puc_forecast(data,mid,cycle).get('start_date')) if plant=='PUC' else None)
    days=(now().date()-start).days if is_busy and start else None
    extra=(f'<strong>{fmt(qty)+" HI" if qty is not None else "HI sin dato"}</strong><span>{str(days)+" días transcurridos" if days is not None and days>=0 else "Fecha sin dato"}</span>' if is_busy else '<strong>Lista para cargar</strong>')
    if sanitary: extra='<strong>Verificar disponibilidad</strong><span>Sin carga habilitada</span>'
    cap=machine_capacity(data,plant,mid)
    if cap and not sanitary:
        extra+=capacity_markup(qty,cap,True) if is_busy and qty is not None else f'<span>Capacidad: {fmt(cap)} HI</span>'
    estimate=cycle_estimate(data,plant,cycle) if is_busy and plant!='PUC' else None
    cycle_ui=''
    if estimate:
        label=f"{estimate['remaining']} días restantes est." if estimate['remaining'] else 'Revisar liberación física'
        cycle_ui=f'<div class="refined-cycle-track" role="progressbar" aria-label="Avance estimado" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{estimate["progress"]*100:.1f}"><i style="width:{estimate["progress"]*100:.2f}%"></i></div><span>{label}</span>'
    if plant=='PUC' and (is_busy or sanitary):
        forecast=puc_ready_estimate(data,mid,cycle)
        label=('Transferencia est. '+forecast.strftime('%d/%m/%Y') if forecast and forecast>=now().date() else 'Verificar condición física' if forecast or sanitary else 'Nacedoras por confirmar')
        if not sanitary and (limit:=puc_cycle_limit(cycle,puc_forecast(data,mid,cycle))) and now().replace(tzinfo=None)>limit[1]: label='Límite 18,5 días superado · '+label
        cycle_ui=f'<span>{html.escape(label)}</span>'
    return f'<div class="inc-machine-tile {"inc-sanitary" if sanitary else "inc-busy" if is_busy else "inc-free"} {"inc-selected" if selected_now else ""}"><div class="inc-selection-line">{selection}</div>{incubation_icon(is_busy)}<b>{html.escape(mid)}</b><small class="ex-machine-status"><i></i>{"Pendiente de verificar" if sanitary else "En incubación" if is_busy else "Disponible"}</small><div class="inc-flow-meta">{extra}<div class="ex-cycle-line">{cycle_ui}</div></div></div>'


def show_machine_availability(data, scope):
    header('Incubadoras','Gestiona los ciclos y confirma la disponibilidad física de las máquinas.')
    return_plant=st.session_state.pop('inc_return_plant12',None)
    if scope=='REG' and return_plant in PLANTAS:
        st.session_state['inc_cycle_plant']=return_plant
    plant=scope if scope!='REG' else st.selectbox('Planta operativa',list(PLANTAS),format_func=lambda p:PLANTAS[p],key='inc_cycle_plant')
    machines=sorted(active_machines(data,plant),key=lambda m:m['id_maquina'])
    states=machine_states(data)
    plan_context=st.session_state.get('plan26_machine_context')
    if plan_context and (plan_context[0]!=plant or not unified_pending(data,plant,plan_context[1])):
        st.session_state.pop('plan26_machine_context',None); plan_context=None
    if plan_context:
        st.caption(f'Jornada seleccionada: {display_date_short(plan_context[1])} · Se propondrá al pulsar Cargar.')
    if not machines:
        empty_state('Sin incubadoras configuradas','Agrega las máquinas reales de esta planta en Catálogos y reglas.'); return
    n=len(machines); busy=sum(states[m['id_maquina']]['status']=='Ocupada' for m in machines); free=n-busy; pct=100*busy/n
    st.markdown('<div class="inc-kpis">'+home_metric56('plant','Incubadoras',n,PLANTAS[plant],'kpi-main')+home_metric56('confirm','Disponibles',free,'Listas para cargar')+home_metric56('age','En incubación',busy,'Pendientes de liberación física' if plant=='PUC' else 'Ciclos activos','kpi-accent')+'</div>',unsafe_allow_html=True)
    st.markdown(f'<div class="inc-occupancy"><div><b>Ocupación de planta</b><strong>{pct:.1f}%</strong></div><div class="inc-track" role="progressbar" aria-label="Ocupación de planta" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.1f}"><i style="width:{pct:.6f}%"></i></div></div>',unsafe_allow_html=True)
    labels={'Todas':f'Todas ({n})','Libres':f'Libres ({free})','Ocupadas':f'Ocupadas ({busy})'}
    if plant=='PUC':
        with st.expander('Disponibilidad proyectada · próximos 7 días'):
            st.markdown(puc_calendar_markup(data),unsafe_allow_html=True)
        if auth36_allowed('administrador','incubacion'): show_puc_existing(data,machines,states)
    view=ui_choice('Estado de incubadora',list(labels),format_func=labels.__getitem__,key=context_key('inc_filter',plant),show_label=False)
    visible=[m for m in machines if view=='Todas' or states[m['id_maquina']]['status']=={'Libres':'Disponible','Ocupadas':'Ocupada'}.get(view)]
    if not visible:
        empty_state('Sin incubadoras '+('ocupadas' if view=='Ocupadas' else 'disponibles'),'Selecciona Todas para consultar el catálogo completo.'); return
    pick_key=context_key('inc_selected',plant)
    selected=st.session_state.get(pick_key)
    # No se preselecciona una máquina. El clic tiene una acción clara según el estado.
    requested=st.session_state.pop('one_inc_cycle_request',None)
    if requested and requested[0]==plant and requested[1] in states:
        mid=requested[1]
        if callable(getattr(st,'dialog',None)):
            @st.dialog('Ciclo de incubadora')
            def cycle_dialog(machine_id):
                show_incubation_detail(data,plant,machine_id,states[machine_id])
                if st.button('Cerrar',key=context_key('one_cycle_close',plant,machine_id),use_container_width=True): st.rerun()
            cycle_dialog(mid)
        else:
            # Streamlit anterior: detalle arriba de las máquinas, sin desplazamiento al final.
            st.session_state['one_inc_inline']=(plant,mid)
    inline=st.session_state.get('one_inc_inline')
    if inline and inline[0]==plant and inline[1] in states:
        mid=inline[1]
        show_incubation_detail(data,plant,mid,states[mid])
        st.button('Cerrar detalle',key='one_inc_inline_close',on_click=incubation_close_inline,use_container_width=True)
    # Calcular solo el volumen de las máquinas ocupadas visibles.
    volumes={}
    by_machine=defaultdict(list)
    for m in data['movimientos']:
        if m.get('id_maquina'): by_machine[m['id_maquina']].append(m)
    for m in machines:
        mid=m['id_maquina']; state=states[mid]
        if state['status']=='Ocupada':
            volumes[mid]=incubation_cycle_volume({**data,'movimientos':by_machine[mid]},mid,state)
    known=[machine_capacity(data,plant,m['id_maquina']) for m in machines]
    if all(known) and all(q is not None for q in volumes.values()):
        total_capacity=sum(known); used=sum(volumes.values())
        st.caption(f'Capacidad instalada: {fmt(total_capacity)} HI · HI en incubación: {fmt(used)} · Utilización: {100*used/total_capacity:.1f}%')
    else: st.caption('Utilización total no disponible: hay capacidades o volúmenes de ciclo sin confirmar.')
    for offset in range(0,len(visible),6):
        row=st.columns(6,gap='small')
        for col,m in zip(row,visible[offset:offset+6]):
            mid=m['id_maquina']; is_busy=states[mid]['status']!='Disponible'
            with col:
                selected_now=mid==selected
                card_kind='selected' if selected_now else 'busy' if is_busy else 'free'
                card_key=context_key('inc_card_'+card_kind,plant,mid)
                card_kwargs={'key':card_key} if 'key' in inspect.signature(st.container).parameters else {}
                with st.container(border=True,**card_kwargs):
                    st.markdown(incubation_tile_markup(data,plant,mid,states[mid],volumes.get(mid),selected_now),unsafe_allow_html=True)
                    st.button('Ver ciclo' if is_busy else 'Cargar',key=context_key('inc_tile',plant,mid),use_container_width=True,disabled=not is_busy and not auth36_allowed('administrador','incubacion'),on_click=incubation_action,args=(plant,mid,is_busy),help=('Consultar ciclo de ' if is_busy else 'Preparar carga en ')+mid)
    with st.expander('Historial de ciclos'):
        ids=[m['id_maquina'] for m in machines]
        mid=st.selectbox('Incubadora',ids,index=ids.index(selected) if selected in ids else None,placeholder='Selecciona una máquina',key=context_key('one_history',plant))
        if mid: show_incubation_history(data,mid)


def incubation_close_inline():
    st.session_state.pop('one_inc_inline',None)


def incubation_action(plant,mid,busy):
    st.session_state[context_key('inc_selected',plant)]=mid
    incubation_close_inline()
    if busy:
        st.session_state['one_inc_cycle_request']=(plant,mid)
    else:
        context=st.session_state.get('plan26_machine_context')
        if context and context[0]==plant:
            plan26_pick_machine(plant,context[1],mid)
        else:
            incubation_open_load(plant,mid)


def show_incubation_history(data,mid):
    history=incubation_history(data,mid)
    if not history: st.caption('Sin ciclos registrados para esta máquina.')
    for day,_,action,doc,operator in history[:30]:
        st.markdown(f'<div class="inc-history-row"><b>{html.escape(action)}</b><span>{html.escape(display_date_short(day))}</span><small>{html.escape(doc or "Sin orden")} · {html.escape(operator or "Sin responsable")}</small></div>',unsafe_allow_html=True)
    if len(history)>30: st.caption('Se muestran los últimos 30 eventos. Consulta el Kardex para los movimientos de carga.')


def show_puc_existing(data,machines,states):
    free=[m['id_maquina'] for m in machines if states[m['id_maquina']]['status']=='Disponible']
    if not free: return
    with st.expander('Regularizar ocupación física existente (solo Pucacaca)'):
        st.caption('Solo para máquinas que ya tienen huevos físicamente y cuya carga no fue registrada en IncubaTrack. No crea ni descuenta HI; concilia el stock por separado.')
        mid=st.selectbox('Incubadora ocupada físicamente',free,index=None,placeholder='Selecciona',key='puc_existing_mid')
        if mid is None: return
        state=states[mid]; k=context_key('puc_existing',mid,state['cycle'])
        day=st.date_input('Fecha de inicio del ciclo (si se conoce)',value=None,max_value=now().date(),format='DD/MM/YYYY',key=k+'_day')
        st.caption('Puedes dejarla vacía si no se conoce. La máquina quedará bloqueada sin inventar una fecha de carga.')
        reason=st.text_input('Sustento / orden de referencia',key=k+'_reason')
        operator=operation_operator(k+'_op')
        ack=st.checkbox('Confirmo que la máquina está físicamente ocupada y no debo registrar otra salida de HI.',key=confirm_key(k,day,reason,operator))
        if st.button('Registrar ocupación existente',key=k+'_save',disabled=not (reason.strip() and txt(operator) and ack),use_container_width=True):
            try:
                batch_write({'parametros':[puc_existing_event(mid,day,operator,reason.strip(),state['cycle'])]}); result(f'{mid}: ocupación física registrada sin movimiento de stock.')
            except Exception as exc: friendly_error(exc)


def show_puc_cycle_controls(data,mid,state):
    k=context_key('puc_cycle32',mid,state['cycle']); today=now().date()
    operator=operation_operator(k+'_op')
    old=puc_forecast(data,mid,state); estimate=puc_ready_estimate(data,mid,state)
    if state.get('legacy_sanitary'):
        st.info('Estado anterior pendiente de confirmar. Verifica físicamente que la máquina esté libre; el historial se conserva.')
    else:
        limit=puc_cycle_limit(state,old)
        if limit:
            low,high=limit
            label=low.strftime('%d/%m/%Y %H:%M') if low==high else low.strftime('%d/%m %H:%M')+' – '+high.strftime('%d/%m %H:%M')
            st.markdown(f'<div class="oi-panel"><div class="oi-title">Límite de referencia · 18 días y 12 horas</div><div class="oi-limit">{html.escape(label)}</div><small>{"Hora de inicio registrada" if low==high else "Rango estimado: falta hora de inicio"}</small></div>',unsafe_allow_html=True)
            if now().replace(tzinfo=None)>high: st.warning('El ciclo superó los 18,5 días. Coordina la transferencia con Nacedoras.')
        else: st.caption('Límite de incubación por calcular: falta la fecha de inicio.')
        st.caption('Transferencia prevista a Nacedoras: '+(estimate.strftime('%d/%m/%Y')+(' '+old['finish_time'] if old.get('finish_time') else '') if estimate else 'Por confirmar'))
        warning=puc_forecast_warning(state,old)
        if warning: st.warning(warning)
        with st.expander('Programar / actualizar transferencia',expanded=not bool(estimate)):
            fk=k+'_'+old.get('id','new')
            finish=st.date_input('Fecha prevista de transferencia a Nacedoras',value=parse_date(old.get('finish')),format='DD/MM/YYYY',key=fk+'_finish')
            start=state.get('day')
            if start is None:
                start=st.date_input('Fecha real de inicio (si ya se conoce)',value=parse_date(old.get('start_date')),max_value=today,format='DD/MM/YYYY',key=fk+'_start_date')
            a,b=st.columns(2,gap='small')
            sh=a.text_input('Hora de inicio (opcional)',value=old.get('start_time',''),placeholder='HH:MM',disabled=not start,key=fk+'_sh')
            fh=b.text_input('Hora prevista (opcional)',value=old.get('finish_time',''),placeholder='HH:MM',key=fk+'_fh')
            preview={'finish':finish.isoformat() if finish else '', 'start_date':start.isoformat() if start else '', 'start_time':sh,'finish_time':fh}
            warning=puc_forecast_warning(state,preview)
            if warning: st.warning(warning)
            st.caption('La fecha depende de Nacedoras. Una previsión no libera la máquina. Puede actualizarse si cambia la disponibilidad.')
            if st.button('Guardar previsión',key=fk+'_save',disabled=not txt(operator),use_container_width=True):
                try:
                    batch_write({'parametros':[puc_forecast_row(mid,state,finish,operator,old.get('id',''),sh,fh,start)]}); result('Previsión actualizada. La incubadora continúa ocupada.')
                except Exception as exc: friendly_error(exc)
    st.divider()
    ack=st.checkbox('Confirmo que los huevos fueron transferidos y la incubadora está físicamente disponible para una nueva carga.',key=confirm_key(k,operator,state['cycle']))
    if st.button('Liberar incubadora',type='primary',disabled=not (ack and txt(operator)),key=k+'_release',use_container_width=True):
        try:
            batch_write({'parametros':[machine_event_row('PUC',mid,'LIBERACION',today,operator,expected=state['cycle'])]}); result(f'{mid} disponible para nueva carga.')
        except Exception as exc: friendly_error(exc)


def show_cycle_cancel(data,plant,mid,state):
    if not auth36_allowed('administrador'): return
    with st.expander('Anular carga completa · Administración'):
        st.caption('Solo para errores de registro o pruebas. No utilizar si los huevos fueron cargados físicamente. El historial original se conserva.')
        try: lines=cycle_cancel_lines(data,plant,mid,state['cycle'])
        except ValueError as exc: st.info(str(exc)); return
        ids=[m['id_movimiento'] for m in lines]; qty=sum(number(m['cantidad']) for m in lines)
        planned=sum(number(m['cantidad']) for m in lines if m.get('id_plan'))
        parts={p['id_partida']:p for p in data['partidas']}
        st.markdown('<div class="inc-detail-grid">'+''.join(f'<div><small>{label}</small><strong>{value}</strong></div>' for label,value in [('HI a restituir',fmt(qty)),('HI vinculados al plan',fmt(planned)),('Partidas vigentes',fmt(len(lines))),('Estado final','Disponible')])+'</div>',unsafe_allow_html=True)
        if lines:
            frame([{'Lote':parts.get(m['id_partida'],{}).get('lote','—'),'Postura':display_date_short(parts.get(m['id_partida'],{}).get('fecha_postura','')),'HI':number(m['cantidad']),'Origen':'Programado' if m.get('id_plan') else 'Adicional'} for m in lines],min(230,80+35*len(lines)))
        else: st.info('Todas las líneas ya fueron revertidas. Solo se cerrará el ciclo, sin cambiar el inventario.')
        k=context_key('cancel38',plant,mid,state['cycle'],tuple(ids))
        operator=operation_operator(k+'_op')
        reason=st.text_area('Motivo de anulación *',key=k+'_reason',placeholder='Ej. Carga de prueba; no hubo salida física de huevos.')
        st.caption('Documento automático: '+cycle_cancel_document(state['cycle']))
        ack=st.checkbox('Confirmo que fue un error de registro, que los huevos permanecen en stock y que la incubadora está físicamente libre.',key=confirm_key(k,reason,operator,tuple(ids)))
        if st.button('Anular carga completa',key=k+'_save',use_container_width=True,disabled=not (ack and txt(reason) and txt(operator))):
            try:
                fresh=read_fresh(); groups=cycle_cancel_groups(fresh,plant,mid,state['cycle'],operator,reason,ids)
                batch_write(groups)
                result(f'Carga anulada de {mid}. {fmt(qty)} HI restituidos; incubadora disponible. Historial conservado.')
            except Exception as exc: friendly_error(exc)


def show_incubation_detail(data,plant,mid,state):
    is_busy=state['status']=='Ocupada'
    with st.container(border=True):
        st.markdown(f'<div class="inc-detail"><div class="inc-detail-icon">{incubation_icon(is_busy)}</div><div><small>INCUBADORA SELECCIONADA</small><h3>{html.escape(mid)}</h3><b class="{"inc-busy" if is_busy else "inc-free"}">{"En incubación" if is_busy else "Disponible"}</b></div></div>',unsafe_allow_html=True)
        if is_busy:
            qty=incubation_cycle_volume(data,mid,state)
            start=state.get('day') or (parse_date(puc_forecast(data,mid,state).get('start_date')) if plant=='PUC' else None)
            days=(now().date()-start).days if start else None
            day_label=start.strftime('%d/%m/%Y') if start else '—'
            details=[('Huevos cargados',fmt(qty)+' HI' if qty is not None else 'Sin dato verificable'),('Cajas equivalentes',f'{qty/HI_CAJA:,.2f}' if qty is not None else '—'),('Fecha de carga',day_label),('Tiempo en incubación',f'{days} días' if days is not None and days>=0 else '—')]
            st.markdown('<div class="inc-detail-grid">'+''.join(f'<div><small>{html.escape(label)}</small><strong>{html.escape(value)}</strong></div>' for label,value in details)+'</div>',unsafe_allow_html=True)
            cap=machine_capacity(data,plant,mid)
            if cap and qty is not None: st.markdown(capacity_markup(qty,cap),unsafe_allow_html=True)
            estimate=cycle_estimate(data,plant,state) if plant!='PUC' else None
            if estimate:
                st.progress(estimate['progress'],text=f"Día {estimate['elapsed']} de {estimate['duration']} · Liberación estimada: {estimate['estimated']:%d/%m/%Y}")
                st.caption('Estimación según la duración configurada. Confirma la disponibilidad física antes de liberar.')
            st.caption('Orden de carga: '+(state.get('doc') or 'Sin registro')+' · Responsable: '+(state.get('operator') or 'Sin registro'))
            if qty is None: st.caption('El historial no permite identificar con certeza el volumen de este ciclo. Consulta Kardex.')
            if not auth36_allowed('administrador','incubacion'):
                if plant=='PUC':
                    forecast=puc_forecast(data,mid,state)
                    ready=puc_ready_estimate(data,mid,state)
                    st.caption('Transferencia prevista: '+(ready.strftime('%d/%m/%Y') if ready else 'Por confirmar'))
                    if puc_forecast_warning(state,forecast): st.warning('Revisar duración de incubación y previsión de Nacedoras.')
                with st.expander('Historial de ciclos'): show_incubation_history(data,mid)
                return
            if plant=='PUC':
                show_puc_cycle_controls(data,mid,state)
                show_cycle_cancel(data,plant,mid,state)
                with st.expander('Historial de ciclos'): show_incubation_history(data,mid)
                return
            operator=operation_operator(context_key('inc_release_operator',plant,mid))
            confirmed=st.checkbox('Confirmo que terminó el ciclo y la incubadora está físicamente lista para una nueva carga.',key=confirm_key('inc_release_ok',plant,mid,state['cycle'],operator))
            if st.button('Liberar incubadora',type='primary',disabled=not confirmed or not txt(operator),use_container_width=True,key=context_key('inc_release_save',plant,mid,state['cycle'])):
                try:
                    row=machine_event_row(plant,mid,'LIBERACION',now().date(),operator,expected=state['cycle'])
                    batch_write({'parametros':[row]})
                    result(f'{mid} liberada. Disponible para una nueva carga.')
                except Exception as exc: friendly_error(exc)
            show_cycle_cancel(data,plant,mid,state)
        else:
            st.caption('Máquina disponible según los registros. Verifica su condición física antes de cargar.')
            if state.get('day'): st.caption('Última liberación: '+state['day'].strftime('%d/%m/%Y')+' · '+(state.get('operator') or 'Sin responsable registrado'))
            st.button('Registrar nueva carga',type='primary',use_container_width=True,key=context_key('inc_new_load',plant,mid),on_click=incubation_open_load,args=(plant,mid))
        with st.expander('Historial de ciclos'):
            show_incubation_history(data,mid)



def normalize_load_navigation(data,scope):
    """Compatibilidad con sesiones anteriores y elección del flujo inicial."""
    if st.session_state.get('main_nav53')=='Confirmar' and not st.session_state.get('admin_view') and st.session_state.get('one_manual_route15'):
        st.session_state['smart_load_view']='Carga manual'
        return 'Carga manual'
    view=st.session_state.setdefault('smart_load_view','Incubadoras')
    if view=='Carga manual':
        st.session_state['one_manual_route15']=True
    if view in ('Importar Excel','Importar programación','Confirmar programación','Confirmar carga'):
        st.session_state['smart_plan_mode13']='Importar' if view in ('Importar Excel','Importar programación') else 'Seguimiento'
        view='Programación'
        st.session_state['smart_load_view']=view
    if view not in ('Programación','Incubadoras','Carga manual'):
        view='Incubadoras'
        st.session_state['smart_load_view']=view
    if view=='Programación':
        mode=st.session_state.setdefault('smart_plan_mode13','Seguimiento')
        if mode not in ('Importar','Seguimiento') or (mode=='Seguimiento' and not latest_plans(data,scope)):
            st.session_state['smart_plan_mode13']='Importar'
    return view


def sync_load_tab():
    # Compatibilidad: una notificación tardía del radio antiguo no puede cerrar una carga.
    if st.session_state.get('one_manual_route15'):
        return
    view=st.session_state.get('smart_load_tab13')
    if view in ('Programación','Incubadoras'):
        go_page('Confirmar',view)


def set_plan_mode13(mode):
    st.session_state.pop('one_manual_route15',None)
    st.session_state['smart_load_view']='Programación'
    st.session_state['smart_plan_mode13']=mode


def show_confirm53(data,scope):
    view=normalize_load_navigation(data,scope)
    if view=='Carga manual':
        requested=st.session_state.get('unified_requested_day')
        route=st.session_state.get('one_manual_route15')
        if requested and isinstance(route,(tuple,list)):
            st.button('← Volver a incubadoras',key='loading_back_inc12',on_click=plan26_open_machines,args=(route[0],requested))
        else:
            st.button('← Volver a incubadoras',key='loading_back_inc12',on_click=go_page,args=('Confirmar','Incubadoras'))
        show_loads(data,scope)
        return
    header('Cargas de incubación','Importa la programación y opera desde Incubadoras.')
    # Botones explícitos: ninguna actualización de un input puede disparar un cambio de pestaña.
    ui_choice('Cargas de incubación',['Programación','Incubadoras'],key='smart_load_view',show_label=False,
        on_select=lambda value: go_page('Confirmar',value))
    if view=='Incubadoras':
        show_machine_availability(data,scope)
        return
    plans=latest_plans(data,scope)
    importing=auth36_allowed('administrador','planeamiento') and (st.session_state.get('smart_plan_mode13')=='Importar' or not plans)
    if importing:
        if plans:
            st.button('← Volver a programación',key='plan13_back',on_click=set_plan_mode13,args=('Seguimiento',))
        else:
            st.caption('Aún no hay programación para esta planta. Importa el Excel de Planeamiento para comenzar.')
        show_planning(data,scope,'Importar programación')
    else:
        a,b=st.columns([3,1],gap='small')
        with a:
            st.markdown('**Programación de carga**')
            st.caption('Importa el plan y consulta su avance. Las cargas reales se registran desde Incubadoras.')
        with b:
            if auth36_allowed('administrador','planeamiento'): st.button('Importar Excel',key='plan13_import',on_click=set_plan_mode13,args=('Importar',),use_container_width=True)
        show_plan_followup26(data,scope)


def show_consult53(data,scope):
    header('Consultar','Existencias, reporte de carga y movimientos en un solo lugar.')
    kind=ui_choice('Consulta',['Stock HI','Reporte final','Kardex'],key='consult_kind53',show_label=False)
    if kind=='Stock HI': show_stock_simple(data,scope,view='Existencias')
    elif kind=='Reporte final': show_final_load(data,scope)
    else: show_moves_simple(data,scope,view='Kardex')


def quick_action(kind, title, detail, note=""):
    paths={
        'stock':'<path d="M3 7l9-4 9 4v10l-9 4-9-4V7Z"/><path d="m3 7 9 4 9-4M12 11v10M7.5 5l9 4"/>',
        'plan':'<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18M8 15h2m4 0h2"/>',
        'confirm':'<rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 4V3h6v1M8 13l3 3 5-6"/>',
        'moves':'<path d="M3 7h17m-4-4 4 4-4 4M21 17H4m4-4-4 4 4 4"/>',
        'manual':'<rect x="4" y="3" width="14" height="18" rx="2"/><path d="M8 8h6M8 12h3m2 6 1-4 6-6 3 3-6 6-4 1Z"/>'}
    note_html = f'<span class="home-inc-note">{html.escape(note)}</span>' if note else ""
    st.markdown(f'<div class="quick-action qa-{kind}"><span class="qa-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths[kind]}</svg></span><div><div class="qa-title">{html.escape(title)}</div><div class="qa-caption">{html.escape(detail)}</div>{note_html}</div></div>',unsafe_allow_html=True)


def home_icon56(kind):
    paths={
        'stock':'<path d="M3 7l9-4 9 4v10l-9 4-9-4V7Z"/><path d="m3 7 9 4 9-4M12 11v10M7.5 5l9 4"/>',
        'plan':'<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18M8 15h2m4 0h2"/>',
        'confirm':'<rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 4V3h6v1M8 13l3 3 5-6"/>',
        'activity':'<path d="M3 12h4l3-7 4 14 3-7h4"/>',
        'plant':'<path d="M4 18h16"/><path d="M6 18V9l6-4 6 4v9"/><path d="M10 18v-4h4v4"/>',
        'age':'<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>'}
    return f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths[kind]}</svg>'


def home_metric56(kind,label,value,note,style=''):
    return f'<div class="kpi-tile {style}"><div class="kpi-top"><span class="kpi-label">{html.escape(label)}</span><span class="kpi-symbol">{home_icon56(kind)}</span></div><div class="kpi-value">{html.escape(fmt(value))}</div><div class="kpi-note">{html.escape(note)}</div></div>'


def home_summary60(data, scope, day):
    inv=filtered_inventory(data,day,scope)
    plans=[p for p in latest_plans(data,scope) if p['fecha_carga']==day.isoformat()]
    moves=[m for m in data['movimientos'] if (scope=='REG' or m['planta']==scope) and txt(m['fecha_movimiento'])[:10]==day.isoformat()]
    # Only linked loads on or before the consultation date are counted in its plan progress.
    done=defaultdict(int)
    for m in effective_loads(data,day):
        if m.get('id_plan'):
            done[m['id_plan']]+=number(m['cantidad'])
    planned=sum(number(p['cantidad']) for p in plans)
    confirmed=sum(min(max(0,done[p['id_plan']]),number(p['cantidad'])) for p in plans)
    regional=[(p,sum(r['saldo'] for r in inv if r['planta']==p)) for p in ('PUC','TAR','LOR') if scope in ('REG',p)]
    return dict(inv=inv,plans=plans,moves=moves,stock=sum(r['saldo'] for r in inv),planned=planned,confirmed=confirmed,loaded=sum(number(m['cantidad']) for m in effective_loads(data,day) if (scope=='REG' or m['planta']==scope) and txt(m['fecha_movimiento'])[:10]==day.isoformat()),regional=regional)


def weighted_storage(inv):
    valid=[r for r in inv if r['saldo']>0 and r.get('dias_postura') is not None and r['dias_postura']>=0]
    volume=sum(r['saldo'] for r in valid)
    return (sum(r['saldo']*r['dias_postura'] for r in valid)/volume if volume else None, volume)


def stock_projection(data, plans, day, stock):
    # Corte histórico por fecha efectiva, sin anticipar recepciones o descontar dos veces.
    snapshot={**data,'movimientos':[m for m in data['movimientos'] if (parse_date(m.get('fecha_movimiento')) or date.max)<=day]}
    allocation=allocate_preview(snapshot,plans,include_sublots=False)
    pending=sum(r['Pendiente'] for r in allocation)
    covered=sum(r['Cubierto simulado'] for r in allocation)
    return dict(pending=pending,covered=covered,shortage=pending-covered,projected=stock-covered)


def projection_markup(projected):
    p=projected
    return (f'<div class="smart-projection"><div><small>Stock proyectado</small><strong>{fmt(p["projected"])} HI</strong></div>'
            f'<div><small>Pendiente compatible</small><b>{fmt(p["covered"])} / {fmt(p["pending"])} HI</b></div>'
            + (f'<small class="smart-pro-alert">Faltante compatible: {fmt(p["shortage"])} HI</small>' if p['shortage'] else '')
            + '<small>Simulación al corte · sin ingresos futuros ni reserva.</small></div>')


def smart_age_distribution(totals, inv=()):
    specs=(('Óptimo','0–7','#094780'),('Aceptable','8–9','#80a9cd'),('Intermedio','10–12','#ed701b'),('Crítico','13+','#b42332'),('Sin datos','—','#94a3b8'))
    total=sum(totals.get(level,0) for level,_,_ in specs)
    if not total: return '<div class="smart-age"><span>Sin stock positivo para clasificar.</span></div>'
    avg,valid=weighted_storage(inv)
    avg_label=f'{avg:.1f} días' if avg is not None else 'Sin datos'
    delta=avg-STORAGE_GOAL if avg is not None else None
    avg_note=('Objetivo: 7 días' if delta is None else f'{abs(delta):.1f} días '+('sobre' if delta>0 else 'bajo')+' el objetivo de 7 días' if abs(delta)>=0.05 else 'En objetivo de 7 días')
    coverage=f' · {valid/total*100:.1f}% con postura válida' if valid<total else ''
    weighted=f'<div class="smart-weighted"><div><small>Promedio ponderado</small><strong>{avg_label}</strong></div><small>{avg_note}{coverage}</small></div>'
    bars=[]; rows=[]
    for level,age,color in specs:
        q=totals.get(level,0)
        if level=='Sin datos' and not q: continue
        pct=q/total*100
        if q: bars.append(f'<span style="width:{pct:.8f}%;background:{color}" title="{level}: {fmt(q)} HI"></span>')
        rows.append(f'<div class="smart-age-row"><span><i style="background:{color}"></i>{level} <small>{age}</small></span><strong>{fmt(q)}</strong><small>{pct:.1f}%</small></div>')
    return f'<div class="smart-age"><div class="smart-age-head"><div class="smart-age-title"><span class="panel-section-icon" aria-hidden="true">{home_icon56("age")}</span><b>Antigüedad del stock</b></div><small>{totals.get("Óptimo",0)/total*100:.1f}% en objetivo</small></div>{weighted}<div class="smart-age-track" role="img" aria-label="Distribución del stock positivo por antigüedad">{"".join(bars)}</div>{"".join(rows)}</div>'


def regional_panel60(regional, scope, totals=None, inv=()):
    largest=max((abs(q) for _,q in regional),default=0)
    rows=[]
    for p,q in regional:
        width=100*abs(q)/largest if largest else 0
        rows.append(f'<div class="region-row"><span>{html.escape(PLANTAS[p])}</span><div class="region-track" aria-hidden="true"><span class="{"negative" if q<0 else ""}" style="width:{width:.2f}%"></span></div><strong>{html.escape(fmt(q))}</strong></div>')
    heading='Disponibilidad por planta' if scope=='REG' else 'Disponibilidad de planta'
    return (
        f'<section class="region-panel smart-region">'
        f'<div class="panel-section-head">'
        f'<span class="panel-section-icon" aria-hidden="true">{home_icon56("plant")}</span>'
        f'<div class="panel-section-copy"><h3>{heading}</h3><div class="region-caption">Saldo HI a la fecha de consulta</div></div>'
        f'</div>'
        f'<div class="region-rows">{"".join(rows)}</div>'
        f'{smart_age_distribution(totals or {},inv)}'
        f'</section>'
    )


def home_report60(scope, day, mode, plants):
    go_page('Consultar','Reporte final')
    st.session_state['report_date53']=day.isoformat()
    st.session_state['final_mode']=mode
    if scope!='REG': st.session_state['final_plant']=scope
    elif plants and st.session_state.get('final_plant') not in plants:
        st.session_state['final_plant']=plants[0]


def home_pending_journeys(data, scope):
    """Saldo pendiente por planta y jornada, solo de la última versión del plan."""
    done=executed(data)
    totals=defaultdict(int)
    for p in latest_plans(data,scope):
        qty=max(0,number(p['cantidad'])-done[p['id_plan']])
        if qty:
            totals[(p['planta'],p['fecha_carga'])]+=qty
    return [(plant,d,qty) for (plant,d),qty in sorted(totals.items(),key=lambda x:(x[0][1],x[0][0]))]


def home_pending_markup(data, scope, day, journeys, planned=0, confirmed=0, projection=''):
    """Una sola tarjeta para agenda y avance; no se usa para consultas históricas."""
    active=[m for m in data['maquinas'] if m.get('activo')=='SI' and scope in ('REG',m['id_planta'])]
    states=machine_states(data)
    free=sum(states[m['id_maquina']]['status']=='Disponible' for m in active)
    rows=[]
    for plant,d,qty in journeys[:4]:
        overdue=d<day.isoformat()
        status='Vencida' if overdue else 'Hoy' if d==day.isoformat() else 'Próxima carga'
        rows.append(f'<div class="home-pending-row{" is-overdue" if overdue else ""}"><div><strong>{html.escape(display_date_short(d))}</strong><small>{html.escape(PLANTAS.get(plant,plant))} · {status}</small></div><b>{fmt(qty)} HI</b></div>')
    more=len(journeys)-4
    extra=f'<small class="home-pending-note">{more} jornada(s) adicional(es) · consulta Programación para verlas.</small>' if more>0 else ''
    progress=''
    if planned>0:
        pct=100*confirmed/planned
        progress=f'<div class="home-pending-progress"><div class="home-pending-meta"><span>Cumplimiento de hoy</span><b>{pct:.1f}%</b></div><small>{fmt(confirmed)} de {fmt(planned)} HI confirmados</small><div class="activity-track" role="progressbar" aria-label="Cumplimiento de hoy" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.1f}"><div style="width:{pct:.2f}%"></div></div></div>'
    return (f'<section class="activity-panel home-pending"><div class="activity-head"><span class="activity-icon">{home_icon56("plan")}</span><strong class="activity-title">Jornadas pendientes</strong></div>'
            f'<div class="home-pending-list">{"".join(rows)}{extra}</div>'
            f'<div class="home-pending-meta"><span>Incubadoras disponibles hoy</span><b>{free} de {len(active)}</b></div>{progress}{projection}'
            '<div class="activity-copy"><small>Consulta o registra la ejecución desde Cargas de incubación.</small></div></section>')


def show_home_simple(data,scope):
    left,right=st.columns([2.6,1],gap='large')
    with left:
        st.markdown('<div class="home-heading"><div class="eyebrow">CENTRO DE OPERACIONES</div><h1>Resumen de incubación</h1><p>Inventario y control de cargas en un solo lugar.</p></div>',unsafe_allow_html=True)
    day=right.date_input('Fecha de consulta',now().date(),max_value=now().date(),format='DD/MM/YYYY',key='home51_date')
    summary=home_summary60(data,scope,day)
    inv,plans,moves=summary['inv'],summary['plans'],summary['moves']
    stock,planned,loaded,confirmed=(summary[k] for k in ('stock','planned','loaded','confirmed'))
    cards=[
        home_metric56('stock','Stock HI al corte',stock,f'{stock/HI_CAJA:,.2f} cajas equivalentes','kpi-main'),
        home_metric56('plan','Programado del día',planned,f'{len(plans)} líneas programadas'),
        home_metric56('confirm','Cargado del día',loaded,'Huevos con carga real registrada','kpi-accent'),
    ]
    if planned>0:
        pct=100*confirmed/planned
        detail=f'{fmt(confirmed)} de {fmt(planned)} HI confirmados al corte · {fmt(planned-confirmed)} pendientes.'
        activity=f'<section class="activity-panel"><div class="activity-head"><span class="activity-icon">{home_icon56("activity")}</span><strong class="activity-title">Cumplimiento de programación</strong><div class="activity-value">{pct:.1f}%</div></div><div class="activity-copy"><small>{html.escape(detail)}</small><div class="activity-track" role="progressbar" aria-label="Cumplimiento de programación" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct:.1f}"><div style="width:{pct:.2f}%"></div></div></div></section>'
    else:
        title='Todo listo para comenzar' if not inv and not moves else 'Sin programación para esta fecha'
        detail='Importa el stock y la programación, o selecciona una fecha con registros.' if not inv and not moves else 'Puedes importar un plan cuando lo recibas.'
        activity=f'<section class="activity-panel"><div class="activity-head"><span class="activity-icon">{home_icon56("activity")}</span><strong class="activity-title">{title}</strong></div><div class="activity-copy"><small>{detail}</small></div></section>'
    projection=projection_markup(stock_projection(data,plans,day,stock)) if planned>0 and not any(r['saldo']<0 for r in inv) else ''
    journeys=home_pending_journeys(data,scope) if day==now().date() else []
    if journeys:
        activity=home_pending_markup(data,scope,day,journeys,planned,confirmed,projection)
    elif projection:
        activity=activity.removesuffix('</section>')+projection+'</section>'
    alert_totals=storage_alert_totals(inv)
    cards.extend([activity,regional_panel60(summary['regional'],scope,alert_totals,inv)])
    st.markdown('<div class="home-dashboard"><div class="home-grid">'+''.join(cards)+'</div></div>',unsafe_allow_html=True)
    if any(r['saldo']<0 for r in inv): st.error('Hay saldos negativos. Revisa Auditoría antes de registrar nuevas operaciones.')
    storage_alerts(inv, totals=alert_totals, include_age=False)
    pending=pending_transfer_lines(data,day,scope)
    if pending: st.warning(f'{fmt(sum(r["pendiente"] for r in pending))} HI en tránsito, pendientes de recepción.')
    st.markdown('<div class="section-line home-actions-title"><h2>Operación diaria</h2><span>Accesos directos</span></div>',unsafe_allow_html=True)
    a,b,c=st.columns(3,gap='small')
    supports_key='key' in inspect.signature(st.container).parameters
    with a:
        with st.container(border=True,**({'key':'home_card61_stock'} if supports_key else {})):
            quick_action('stock','Stock HI','Importa el inventario o registra recepciones.')
            st.button('Gestionar stock',type='primary',key='home_action_stock',use_container_width=True,on_click=go_page,args=('Stock HI','Gestionar'))
    with b:
        with st.container(border=True,**({'key':'home_card61_plan'} if supports_key else {})):
            active=[m for m in data['maquinas'] if m.get('activo')=='SI' and scope in ('REG',m['id_planta'])]
            states=machine_states(data)
            busy=sum(states[m['id_maquina']]['status']=='Ocupada' for m in active)
            note=f'Hoy: {sum(states[m["id_maquina"]]["status"]=="Disponible" for m in active)} libres · {busy} en incubación' if active else 'Sin incubadoras configuradas'
            quick_action('plan','Cargas de incubación','Importa el plan y carga desde incubadoras.',note=note)
            st.button('Registrar carga',key='home_action_confirm',use_container_width=True,on_click=go_page,args=('Confirmar','Incubadoras'))
    with c:
        with st.container(border=True,**({'key':'home_card61_moves'} if supports_key else {})):
            quick_action('moves','Movimientos de inventario','Transferencias, bajas y ajustes.')
            st.button('Registrar movimientos',key='home_action_moves',use_container_width=True,on_click=go_page,args=('Movimientos',))
    if plans or loaded:
        mode='Real' if loaded else 'Programado'
        available_plants=tuple(p for p in ('PUC','TAR','LOR') if any(r['planta']==p for r in (moves if mode=='Real' else plans) if mode!='Real' or r['tipo']=='CARGA'))
        st.button('Consultar reporte final',use_container_width=True,on_click=home_report60,args=(scope,day,mode,available_plants))


def smart_open_stock(day,level):
    go_page('Consultar','Stock HI')
    st.session_state['stock51_day']=day
    st.session_state['stock51_search']=''
    st.session_state['smart_stock_age']=level


def show_stock_simple(data,scope,view=None):
    if view is None: view=ui_choice('Vista de stock',['Existencias','Importar Excel'],key='stock_view51',show_label=False)
    if view=='Importar Excel':
        show_stock_import(data,scope); return
    a,b=st.columns([1,2]); day=a.date_input('Fecha de corte',now().date(),max_value=now().date(),format='DD/MM/YYYY',key='stock51_day')
    search=b.text_input('Buscar lote o granja',placeholder='Ej. 237 o Chilco',key='stock51_search')
    level=st.selectbox('Estado de almacenamiento',['Todos','Óptimo','Aceptable','Intermedio','Crítico','Sin datos','Saldo negativo'],key='smart_stock_age')
    inv=[r for r in filtered_inventory(data,day,scope) if r['saldo']!=0]
    if level!='Todos': inv=[r for r in inv if status(r,data)==level]
    if search: inv=[r for r in inv if any(norm(search) in norm(r.get(k)) for k in ('lote','lote_pr','granja'))]
    a,b,c=st.columns(3); qty=sum(r['saldo'] for r in inv)
    a.metric('Stock disponible',fmt(qty)); b.metric('Cajas equivalentes',f'{qty/HI_CAJA:,.2f}'); c.metric('Lotes con saldo',len({(r['planta'],r['lote'],r.get('lote_pr')) for r in inv}))
    rows=[]
    for r in sorted(inv,key=lambda x:(x['fecha_postura'],x['lote'])):
        fp=parse_date(r['fecha_postura']); row={'Planta':PLANTAS[r['planta']],'Lote':r['lote'],'Granja':r.get('granja') or 'Sin identificar','F. postura':fp,'Días alm.':r['dias_postura'],'Stock HI':r['saldo'],'Cajas':r['saldo']/HI_CAJA,'Estado':status(r,data)}
        rows.append(row)
    if not rows:
        empty_state('No hay existencias para este filtro','Cambia la fecha o el lote; si aún no tienes inventario, importa el Excel.')
        st.button('Importar stock HI',type='primary',on_click=go_page,args=('Stock HI','Importar Excel'),key='stock52_empty')
        return
    storage_alerts(inv)
    st.caption(STORAGE_LEGEND)
    table=pd.DataFrame(rows)
    st.dataframe(table,hide_index=True,use_container_width=True,height=min(560,40+len(rows)*35),column_config={'F. postura':st.column_config.DateColumn(format='DD/MM/YYYY'),'Cajas':st.column_config.NumberColumn(format='%.2f')})
    csv_download('Descargar stock',table,'stock_hi.csv')
    with st.expander('Detalle por partida, almacén y clase'):
        detail=stock_view_rows({**data,"partidas":[p for p in data["partidas"] if p["id_partida"] in {r["id_partida"] for r in inv}]},day,scope)
        frame(detail,380)


def show_load_simple(data,scope):
    header('Cargas de incubación','Importa Planeamiento, confirma las cargas reales y consulta el reporte final.')
    view=ui_choice('Vista de cargas',['Vista final','Importar Excel','Confirmar carga'],key='load_view51',show_label=False)
    if view=='Vista final': show_final_load(data,scope)
    elif view=='Importar Excel': show_planning(data,scope,'Importar programación')
    else:
        method=ui_choice('Origen',['Desde programación','Carga manual'],key='load_method51')
        if method=='Desde programación': show_planning(data,scope,'Seguimiento y carga real')
        else: show_loads(data,scope)


def show_load_correction(data, scope):
    if not auth36_allowed('administrador'): return
    with st.expander('Corregir o revertir una carga'):
        st.caption('Corrige una línea de carga registrada. Se conserva la original y se registra una reversión y, si corresponde, una nueva salida en la fecha efectiva original. Solo para errores de registro, no para devoluciones físicas.')
        active=[m for m in effective_loads(data) if scope=='REG' or m['planta']==scope]
        if not active:
            st.info('No hay cargas vigentes para corregir.'); return
        parts={p['id_partida']:p for p in data['partidas']}
        active=sorted(active,key=lambda m:(m['fecha_movimiento'],m.get('creado_en','')),reverse=True)
        mapping={m['id_movimiento']:m for m in active}
        def label(mid):
            m=mapping[mid]; p=parts.get(m['id_partida'],{}); d=parse_date(m['fecha_movimiento'])
            return f'{d:%d/%m/%Y} · {PLANTAS[m["planta"]]} · Lote {p.get("lote","?")} · {m["id_maquina"]} · {fmt(m["cantidad"])} HI · {m["documento"]} · {mid[-6:]}' if d else mid
        mid=st.selectbox('Carga original',list(mapping),format_func=label,key=context_key('pro_corr_pick',scope,tuple(mapping)))
        old=mapping[mid]
        qty=st.number_input('Cantidad HI correcta (0 = reversión total)',min_value=0,value=number(old['cantidad']),step=1,key=context_key('pro_corr_qty',mid))
        doc=st.text_input('Documento de corrección',key=context_key('pro_corr_doc',mid))
        operator=operation_operator('pro_corr_resp_'+mid)
        reason=st.text_area('Motivo de la corrección',key=context_key('pro_corr_reason',mid))
        st.caption(f'Original: {fmt(old["cantidad"])} HI · corregida: {fmt(qty)} HI · variación neta del stock: {number(old["cantidad"])-int(qty):+,} HI. Las consultas históricas reflejarán la corrección; el Kardex conserva ambos registros.')
        ready=False
        if int(qty)!=number(old['cantidad']) and doc.strip() and operator.strip() and reason.strip():
            try:
                correction_rows(data,mid,int(qty),doc,operator,reason); ready=True
                st.success('Corrección validada. Aún no se ha guardado.')
            except ValueError as exc: st.warning(str(exc))
        sure=st.checkbox('Confirmo que es un error de registro y que la cantidad corregida es real.',key=confirm_key('pro_corr_sure',mid,qty,doc,operator,reason))
        if st.button('Guardar corrección',type='primary',disabled=not ready or not sure,key='pro_corr_save',use_container_width=True):
            try:
                fresh=read_fresh(); moves=correction_rows(fresh,mid,int(qty),doc,operator,reason)
                batch_write({'movimientos':moves}); result('Corrección registrada. Kardex, stock y reporte actualizados.')
            except Exception as exc: friendly_error(exc)


def show_moves_simple(data,scope,view=None):
    if view is None:
        options=['Kardex','Transferencia','Baja / ajuste','Conteo físico'] if auth36_allowed('administrador','incubacion') else ['Kardex']
        if st.session_state.get('moves_view51') not in options: st.session_state['moves_view51']='Kardex'
        view=ui_choice('Operación',options,key='moves_view51',show_label=False)
    if view=='Transferencia': show_transfers(data,scope)
    elif view=='Baja / ajuste': show_adjustment(data,scope)
    elif view=='Conteo físico': show_count(data,scope)
    else:
        a,b=st.columns(2)
        all_moves=[m for m in data['movimientos'] if scope=='REG' or m['planta']==scope]
        kind=a.selectbox('Tipo de movimiento',['Todos']+sorted({m['tipo'] for m in all_moves}),key='moves51_kind')
        search=b.text_input('Buscar lote o documento',key='moves51_search')
        parts={p['id_partida']:p for p in data['partidas']}
        rows=[]
        for m in sorted(all_moves,key=lambda x:(x['fecha_movimiento'],x.get('creado_en','')),reverse=True):
            p=parts.get(m['id_partida'],{}); lot=p.get('lote','')
            if kind!='Todos' and kind!=m['tipo']: continue
            if search and norm(search) not in norm(lot) and norm(search) not in norm(m['documento']): continue
            delta=number(m['variacion']); rows.append({'Fecha':m['fecha_movimiento'],'Planta':PLANTAS.get(m['planta'],m['planta']),'Lote':lot,'Movimiento':m['tipo'],'Entrada HI':max(0,delta),'Salida HI':max(0,-delta),'Documento':m['documento'],'Responsable':m['responsable']})
        frame(rows[:400],510); csv_download('Descargar kardex',rows,'kardex_hi.csv')
        if len(rows)>400: st.caption('Se muestran los 400 movimientos más recientes. La descarga contiene todos los registros filtrados.')
        show_load_correction(data,scope)


# Manual en vivo: navega a las pantallas reales mediante los mismos callbacks.
# El recorrido utiliza formularios reales con almacenamiento temporal aislado.
GUIDE_STEPS = (
    ("Inicio y contexto", "Inicio", None,
     "Abre el menú lateral (en el celular, pulsa »). En Planta elige tu sede y escribe tu nombre en Responsable. En Inicio, Fecha de consulta cambia el corte; Stock HI es el saldo disponible, Programado es el plan del día y Cargado son las salidas reales.",
     "Localiza Operación diaria. Sus tarjetas son accesos directos a las tareas habituales."),
    ("Stock HI: inventario y recepción", "Importar", "Stock HI",
     "En Stock HI elige Importar Excel para abrir o conciliar el inventario físico (hoja Stock). Para nuevos ingresos que aún no estén registrados, elige Registrar recepción, completa la guía, agrega uno o varios lotes con postura y cantidad, revisa el total y confirma una sola vez. Si falta la granja al importar, usa el maestro Reproductoras Calidad.",
     "Comprueba la fecha efectiva del corte, las llegadas posteriores y los HI incluidos. En una primera apertura, confirma solo si corresponde al saldo físico. Si ya hay historial, revisa las diferencias: no se suman al stock automáticamente."),
    ("Importar programación", "Importar", "Programación",
     "En Cargas, abre Programación. Si ya existe un plan, pulsa Importar Excel. Elige el archivo de Planeamiento (hoja TD) y revisa fechas, lotes, cantidades e incubadora (columna L).",
     "Guardar programación (sin descontar stock) registra el plan y vuelve al seguimiento. No representa una carga real hasta que la confirmes."),
    ("Confirmar carga real", "Confirmar", None,
     "Elige la jornada en Programación, pulsa Ir a incubadoras y luego Cargar en una máquina libre. En Programados agrega las cantidades que realmente cargaste.",
     "Solo si la carga ocurrió, escribe el documento y confirma. Confirmar carga registra la salida real y deja ocupada la máquina; puedes hacerlo parcialmente."),
    ("Carga manual", "Carga manual", None,
     "En Incubadoras, pulsa Cargar en una máquina disponible. Revisa la planta, almacén, fecha y orden. Ingresa los HI o pulsa Todo y después Agregar. En Carga en preparación ajusta o retira partidas. Revisa y confirma. La máquina queda ocupada; desde Incubadoras puedes liberarla cuando termine el ciclo físico.",
     "Usa Programación vinculada para asociar la carga al plan, o Sin programación si es adicional. No repitas una carga ya confirmada."),
    ("Movimientos de inventario", "Movimientos de inventario", None,
     "En Operación, elige Transferencia, Baja / ajuste o Conteo físico. Para un ingreso externo, ve a Stock HI → Registrar recepción. Kardex permite consultar los registros. Cada movimiento conserva su documento y responsable.",
     "Una transferencia sale del origen y queda en tránsito hasta confirmar la llegada en destino. Una baja o ajuste requiere sustento; no se borra el historial."),
    ("Consultar stock y antigüedad", "Consultar", "Stock HI",
     "Elige Fecha de corte y busca por lote o granja. Días alm. se calcula desde la fecha de postura; aumenta conforme avanza la fecha de consulta.",
     STORAGE_LEGEND + " Las alertas orientan la prioridad de carga; no descuentan huevos."),
    ("Reporte final de carga", "Consultar", "Reporte final",
     "Selecciona planta, tipo de carga (Programado o Real) y fecha. Consulta las seis columnas: Lote, Edad, F. postura, Días alm., Carga HI y Cantidad de cajas.",
     "Descargar Excel o CSV exporta los registros filtrados. En móvil desplaza la tabla lateralmente. Cada caja equivale a 360 HI."),
    ("Consultar kardex", "Consultar", "Kardex",
     "Filtra por tipo de movimiento o busca un lote o documento. Revisa entradas y salidas; usa Descargar kardex para obtener el detalle.",
     "El kardex es una consulta. Si encuentras diferencias, revisa los documentos antes de registrar un ajuste."),
    ("Catálogos y reglas", "Catálogos y reglas", None,
     "Abre las pestañas Almacenes e Incubadoras para consultar los códigos de cada planta. Pucacaca cuenta con el catálogo PUC-INC-01 a PUC-INC-24, salvo códigos previos que requieran revisión.",
     "En Parámetros consulta los límites de almacenamiento de 7, 9 y 12 días. Agrega máquinas o almacenes solo si existen físicamente."),
    ("Auditoría", "Auditoría", None,
     "Abre Incidencias para revisar inconsistencias y saldos negativos. Libro de movimientos y Conteos permiten contrastar el historial con los registros físicos.",
     "Si encuentras una incidencia, coordina su revisión antes de repetir operaciones. En práctica, los registros de ejemplo se descartan al salir."),
    ("Trazabilidad", "Trazabilidad", None,
     "Busca el lote, documento o partida y selecciona Partida. Revisa la cadena de procedencia, los movimientos y las partidas derivadas en otras plantas.",
     "Finaliza el manual. Puedes volver a activarlo desde el menú lateral siempre que lo necesites."),
)


# ------------------- Escuela de IncubaTrack: práctica aislada -------------------
# Todas las pantallas usan los mismos formularios y reglas. Solo cambia el destino
# de datos: una copia ficticia por sesión, nunca la caché compartida de Sheets.
def practice_active():
    return bool(st.session_state.get("practice_active", False))


def practice_quality():
    year = st.session_state["practice_day"].year
    return {"237": [(f"{year}-237", "Granja DEMO")],
            "238": [(f"{year}-238", "Granja DEMO")]}


def practice_data():
    import copy
    if not practice_active() or "practice_db" not in st.session_state:
        raise RuntimeError("No hay una sesión de práctica válida.")
    return apply_age_events(copy.deepcopy(st.session_state["practice_db"]))


def practice_write(groups):
    if not practice_active():
        raise RuntimeError("La práctica no está activa.")
    import copy
    data = copy.deepcopy(st.session_state["practice_db"])
    for kind, rows in groups.items():
        if kind not in TABLAS:
            raise ValueError("Tipo de registro de práctica no reconocido.")
        data[kind].extend(fields(kind, row) for row in rows)
    data["_read_at"] = stamp()
    st.session_state["practice_db"] = data
    st.session_state["practice_write_count"] = st.session_state.get("practice_write_count", 0) + 1


def practice_blank():
    data = blank()
    data["plantas"] = [fields("plantas", {"id_planta":p,"nombre":n,"activo":"SI"}) for p,n in PLANTAS.items()]
    data["almacenes"] = [fields("almacenes", {"id_almacen":f"ALM-{p}","id_planta":p,"nombre":"Almacén principal","activo":"SI","creado_en":stamp()}) for p in PLANTAS]
    data["maquinas"], _ = puc_catalog_seed([])
    # Las máquinas de otras plantas no se inventan ni se crean en el catálogo real.
    data["_read_at"] = stamp()
    return data


def guide_intro():
    st.session_state["practice_intro"] = True


def guide_cancel_intro():
    st.session_state.pop("practice_intro", None)


def guide_start():
    # Se preserva el contexto real, pero se descartan los borradores (aviso previo).
    keep = {k:st.session_state[k] for k in (AUTH_KEY,"global_plant","operador","main_nav53","admin_view","import_kind53","consult_kind53","quality_index_session","smart_load_view","smart_plan_mode13","one_manual_route15","unified_requested_day","qa_uncertain30") if k in st.session_state}
    for k in list(st.session_state.keys()):
        del st.session_state[k]
    st.session_state.update({"practice_active":True,"practice_restore":keep,
        "practice_day":now().date(),"practice_db":practice_blank(),"practice_write_count":0,
        "global_plant":"PUC","operador":"Operador de práctica","live_guide_step":0,
        "practice_visited":[],"practice_reviewed":[],"practice_samples":{}})
    if AUTH_KEY in keep: st.session_state[AUTH_KEY]=keep[AUTH_KEY]
    go_page("Inicio")


def guide_close():
    if not practice_active():
        st.session_state.pop("live_guide_step", None)
        guide_cancel_intro()
        return
    restore = dict(st.session_state.get("practice_restore", {}))
    if AUTH_KEY in st.session_state: restore[AUTH_KEY]=st.session_state[AUTH_KEY]
    for k in list(st.session_state.keys()):
        del st.session_state[k]
    st.session_state.update(restore)
    st.session_state.setdefault("main_nav53", "Inicio")
    st.session_state["notice"] = "Práctica finalizada. No se enviaron operaciones de práctica a Google Sheets."


def show_practice_intro():
    header("Manual en vivo", "Aprende haciendo, en las mismas pantallas de IncubaTrack.")
    st.info("Entrarás a un ambiente de práctica con datos ficticios. Los botones de guardar funcionan, pero las operaciones solo se conservan en esta sesión. Al salir, se descartan. Los borradores reales sin guardar también se descartan al iniciar.")
    st.markdown("**Tu primera misión:** abre el stock de ejemplo, importa la programación, confirma una carga y consulta el reporte. También puedes explorar las demás herramientas.")
    a,b=st.columns(2)
    a.button("Comenzar práctica",key="practice_begin",type="primary",on_click=guide_start,use_container_width=True)
    b.button("Volver a la operación",key="practice_cancel",on_click=guide_cancel_intro,use_container_width=True)


def practice_xlsx(sheet, rows):
    # XLSX mínimo válido (sin macros ni dependencias adicionales).
    ns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    root=ET.Element("worksheet",{"xmlns":ns}); sd=ET.SubElement(root,"sheetData")
    for i, values in enumerate(rows,1):
        row=ET.SubElement(sd,"row",{"r":str(i)})
        for col,value in values.items():
            cell=ET.SubElement(row,"c",{"r":f"{col}{i}","t":"inlineStr"})
            ET.SubElement(ET.SubElement(cell,"is"),"t").text=str(value)
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr("_rels/.rels",f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml",f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets><sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml",ET.tostring(root,encoding="utf-8",xml_declaration=True))
    return buf.getvalue()


def practice_sample(kind):
    day=st.session_state["practice_day"]
    fp=(day-timedelta(days=7)).isoformat()
    fp2=(day-timedelta(days=13)).isoformat()
    if kind=="stock":
        return practice_xlsx("Stock",[{"A":"FECHA ACTUALIZACIÓN:","B":day.isoformat()},
            {"A":"PI PUCACACA"},{"A":"LOTE","B":"FECHA DE POSTURA","C":"CANTIDAD","F":"FECHA LLEGADA"},
            {"A":237,"B":fp,"C":7200,"F":(day-timedelta(days=2)).isoformat()},
            {"A":238,"B":fp2,"C":3600,"F":(day-timedelta(days=3)).isoformat()},
            {"A":"TOTAL","C":10800}])
    return practice_xlsx("TD",[{"A":"Planta","B":"Día de carga","C":"Lote Reproductora","D":"Genética","E":"Edad Reproductora","F":"Fecha Postura","H":"Carga HI","L":"Incubadora"},
        {"A":"Pucacaca","B":day.isoformat(),"C":237,"D":"Ross","E":37,"F":fp,"H":3600,"L":"PUC-INC-01"},
        {"C":238,"E":40,"F":fp2,"H":1800,"L":"PUC-INC-02"},
        {"A":"Total general","H":5400}])


def practice_sample_select(kind):
    st.session_state["practice_samples"]={**st.session_state.get("practice_samples",{}),kind:True}


def practice_upload(upload, kind):
    if not practice_active(): return upload
    # En el manual se permite utilizar archivos propios, pero siempre son datos
    # de práctica; el ejemplo incorporado evita descargar/reimportar en móvil.
    if upload is not None: return upload
    st.button("Usar Excel de ejemplo",key="practice_sample_"+kind,on_click=practice_sample_select,args=(kind,),use_container_width=True)
    if not st.session_state.get("practice_samples",{}).get(kind): return None
    file=io.BytesIO(practice_sample(kind)); file.name="DEMO_"+kind.upper()+".xlsx"
    st.caption("Ejemplo cargado: "+file.name+" · solo práctica")
    return file


def practice_prepare():
    """Preparar datos ficticios faltantes para quien salta etapas. No toca Sheets."""
    data=practice_data(); day=st.session_state["practice_day"]
    idx=practice_quality()
    if not data["partidas"]:
        rows,_,issues=read_stock_excel(practice_sample("stock"))
        if issues: raise ValueError("Ejemplo de stock no válido.")
        resolved={(r["base"],r["anio"]):idx[r["base"]][0] for r in rows}
        practice_write(opening_stock(data,rows,resolved,"PUC","ALM-PUC",day,"DEMO_STOCK.xlsx","Operador de práctica",False))
    data=practice_data()
    if not data["planes"]:
        rows,issues=read_plan_excel(practice_sample("plan"))
        if issues: raise ValueError("Ejemplo de programación no válido.")
        resolved={(r["base"],r["anio"]):idx[r["base"]][0] for r in rows}
        practice_write({"planes":plan_groups(data,rows,resolved,"DEMO_PLAN.xlsx","Operador de práctica")})


def practice_hint(message):
    if practice_active():
        st.markdown('<div class="practice-hint"><strong>Tu siguiente acción</strong><br>'+html.escape(message)+'</div>',unsafe_allow_html=True)


def guide_go(index):
    index=max(0,min(len(GUIDE_STEPS)-1,int(index)))
    st.session_state["live_guide_step"]=index
    _,page,sub,_,_=GUIDE_STEPS[index]
    if page=="Carga manual":
        go_page("Confirmar","Incubadoras")
    elif page=="Confirmar":
        go_page("Confirmar","Confirmar programación")
    elif page in ("Movimientos de inventario","Catálogos y reglas","Auditoría","Trazabilidad"):
        set_admin(page)
    else:
        go_page(page,sub)
    if index==7:
        st.session_state["final_mode"]="Real"


def guide_on_target(page,sub):
    admin=st.session_state.get("admin_view","")
    if page=="Carga manual": return admin==page or (not admin and st.session_state.get('main_nav53')=='Confirmar' and st.session_state.get('smart_load_view') in ('Incubadoras','Carga manual') and not (st.session_state.get('plan26_machine_context') or st.session_state.get('unified_requested_day')))
    if page=="Importar" and sub=="Programación": return not admin and st.session_state.get('main_nav53')=='Confirmar' and st.session_state.get('smart_load_view')=='Programación' and st.session_state.get('smart_plan_mode13')=='Importar'
    if page=="Confirmar": return not admin and st.session_state.get('main_nav53')=='Confirmar' and ((st.session_state.get('smart_load_view')=='Programación' and st.session_state.get('smart_plan_mode13','Seguimiento')=='Seguimiento') or bool(st.session_state.get('plan26_machine_context') or st.session_state.get('unified_requested_day')))
    if page in ("Movimientos de inventario","Catálogos y reglas","Auditoría","Trazabilidad"):
        return admin==page
    if admin or st.session_state.get("main_nav53","Inicio")!=page: return False
    if page=="Importar": return sub=="Stock HI" and st.session_state.get("import_kind53","Stock HI") in ("Stock HI","Recepción")
    if page=="Consultar": return st.session_state.get("consult_kind53","Stock HI")==sub
    return True


def guide_follow_route():
    # Los clics en los accesos REALES también desplazan el recorrido.
    current=next((i for i,(_,p,s,_,_) in enumerate(GUIDE_STEPS) if guide_on_target(p,s)),None)
    if current is not None:
        st.session_state["live_guide_step"]=current
        st.session_state["practice_visited"]=sorted(set(st.session_state.get("practice_visited",[]))|{current})


# Controles concretos, con claves de widgets existentes (sin inyección de JS).
GUIDE_TARGETS=(
    ("global_plant","operador","home_action_stock"),
    ("import_kind53","stock5_file_","practice_sample_stock","stock5_cut_","stock5_ok_","stock5_save","form_receipt_"),
    ("plan13_import","plan5_file_","practice_sample_plan","plan5_year_","plan5_week_","plan5_plant_","plan5_days_","plan5_sure_","plan5_save"),
    ("plan26_day_","plan26_start_","inc_tile_","unified_form_","loading_add_","loading_save"),
    ("inc_tile_","unified_form_","loading_add_","loading_qty30_","loading_all_","load_ok_","loading_save"),
    ("moves_view51",),
    ("stock51_day","stock51_search"),
    ("final_mode","final_date_","final_plant"),
    ("moves51_kind","moves51_search"),
    ("mach_pl","wh_pl"),
    (),
    ("trace_select",),
)
GUIDE_ACTIONS=(
    "Pulsa Gestionar stock en Operación diaria para comenzar.",
    "En Importar Excel, pulsa Usar Excel de ejemplo, comprueba el corte y registra el saldo de 10,800 HI. Para una recepción adicional, usa Registrar recepción.",
    "Pulsa Usar Excel de ejemplo, revisa año, semana, planta y días de carga y guarda la programación de 5,400 HI.",
    "Pulsa Ir a incubadoras, luego Cargar en una máquina libre, agrega las cantidades programadas, escribe DEMO-001 y confirma la carga.",
    "En Incubadoras, pulsa Cargar en una máquina disponible. Selecciona Sin programación si corresponde y agrega las partidas.",
    "Selecciona Transferencia, Baja / ajuste o Conteo físico para conocer el formulario.",
    "Prueba buscar el lote 238. Observa sus días de almacenamiento y el estado Crítico.",
    "Selecciona Real, elige la fecha y revisa las seis columnas del reporte.",
    "Prueba filtrar por CARGA y busca un lote de ejemplo.",
    "Pulsa Incubadoras y Parámetros para conocer los códigos y límites de almacenamiento.",
    "Abre Incidencias para comprobar los controles de integridad.",
    "Selecciona una partida para revisar su cadena de procedencia y movimientos.",
)


def guide_highlight(i):
    selectors=[f'[class*="st-key-{k}"]' for k in GUIDE_TARGETS[i]]
    # Los selectores de navegación ahora son grupos de botones, no radios.
    selectors.extend(f'[class*="st-key-ui_nav_{n}_{k}"]' for k in GUIDE_TARGETS[i] for n in (2,3,4))
    # Resalta el área de pestañas de Catálogos y Auditoría cuando no hay clave.
    if i in (9,10): selectors.append('[data-testid="stMain"] [data-baseweb="tab-list"]')
    styles=','.join(selectors)
    st.markdown('<style>\n.practice-banner{background:#094780;color:#fff;border-radius:10px;padding:12px 16px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;box-shadow:inset 4px 0 #ed701b;font-size:.82rem;line-height:1.5;}\n.practice-banner strong{letter-spacing:.06em;}.practice-banner span{color:#fff;}\n.practice-hint{border-left:3px solid #ed701b;background:#fff8f2;border-radius:8px;padding:12px 14px;color:#094780;font-size:.86rem;line-height:1.55;margin:8px 0;}\n.practice-task{background:rgba(9,71,128,.045);border:1px solid rgba(9,71,128,.15);border-radius:10px;padding:12px 14px;line-height:1.5;color:#094780;font-size:.9rem;}\n.practice-task b{display:block;color:#094780;font-size:.75rem;letter-spacing:.055em;margin-bottom:5px;}\n@media(max-width:767px){.practice-banner{padding:10px 12px;}.practice-banner span{font-size:.77rem;}.practice-task{padding:12px;}.practice-hint{overflow-wrap:anywhere;}}\n</style>',unsafe_allow_html=True)
    if styles:
        st.markdown('<style>'+styles+'{outline:2px solid #ed701b!important;outline-offset:3px;border-radius:10px;scroll-margin-top:6rem;}</style>',unsafe_allow_html=True)


def excellence_self_test():
    """Autoprueba aislada: no usa Sheets ni el inventario de la sesión."""
    checks=[]; day=now().date(); data=practice_blank(); mid='PUC-INC-01'; start=day-timedelta(days=10)
    def check(label,fn):
        try: fn(); checks.append((label,True,''))
        except Exception as exc: checks.append((label,False,str(exc)))
    def require(ok):
        if not ok: raise AssertionError('Resultado inesperado')
    def apply(row):
        smart_validate_write(data,{'parametros':[row]}); data['parametros'].append(row)
    def occupied():
        apply(puc_existing_event(mid,start,'QA','Prueba aislada'))
        require(machine_states(data)[mid]['status']=='Ocupada' and len(data['movimientos'])==0)
    def forecast():
        state=machine_states(data)[mid]; apply(puc_forecast_row(mid,state,day+timedelta(days=3),'QA',start_time='06:00'))
        old=puc_forecast(data,mid,state)
        require(puc_ready_estimate(data,mid,state)==day+timedelta(days=3) and mid not in {m['id_maquina'] for m in available_machines(data,'PUC')})
        low,high=puc_cycle_limit(state,old); require(low==high==datetime.combine(start,dt_time(6))+timedelta(hours=444))
        require(puc_cycle_limit(state,{})[1]>puc_cycle_limit(state,{})[0])
        apply(puc_forecast_row(mid,state,day+timedelta(days=4),'QA',old['id']))
        require(puc_ready_estimate(data,mid,state)==day+timedelta(days=4))
    def release():
        state=machine_states(data)[mid]; apply(machine_event_row('PUC',mid,'LIBERACION',day,'QA',expected=state['cycle']))
        require(mid in {m['id_maquina'] for m in available_machines(data,'PUC')} and not data['movimientos'])
    def capacity():
        require(machine_capacity(data,'PUC',mid)==84480 and machine_capacity(data,'TAR','TAR-INC-01') is None)
        require(capacity_simulation(84480)['minimum']==1 and capacity_simulation(84481)['minimum']==2 and capacity_simulation(0)['minimum']==0)
    check('Capacidad Pucacaca y simulación',capacity)
    check('Ocupación física sin salida de stock',occupied)
    check('18,5 días y transferencia reprogramable sin habilitar máquina',forecast)
    check('Liberación física directa sin salida de stock',release)
    def horizon():
        test=practice_blank(); test['maquinas']=test['maquinas'][:1]
        for i in range(2):
            test['planes'].append(fields('planes',dict(id_plan=f'QA-P{i}',version='1',planta='PUC',fecha_carga=(day+timedelta(days=i)).isoformat(),lote='237',fecha_postura=day.isoformat(),cantidad=PUC_CAPACITY)))
        rows,unknown=puc_capacity_horizon(test)
        require(len(rows)==2 and rows[0]['physical']==1 and rows[1]['gap']==1 and unknown==0)
        require(sum(r['short'] for r in rows)==2*PUC_CAPACITY)
    check('Capacidad consecutiva sin reutilizar máquina ni inventar stock',horizon)
    def rejected(fn):
        try: fn()
        except ValueError: return
        raise AssertionError('Una operación inválida fue aceptada')
    def fixture():
        test=practice_blank()
        p=fields('partidas',dict(id_partida='QA-37-PART',planta='PUC',almacen='ALM-PUC',lote='237',granja='Granja DEMO',tipo_hi='OK',fecha_postura=(day-timedelta(days=3)).isoformat(),fecha_ingreso=day.isoformat(),cantidad_inicial=100000,edad_repro=35,documento='QA-37-REC',responsable='QA',origen='EXTERNO'))
        test['partidas'].append(p)
        test['movimientos'].append(make_mov('QA-37-REC',p,'INGRESO',100000,day,'QA-37-REC','QA',mid='QA-37-IN'))
        return test,p
    def load_and_release():
        test,p=fixture(); rid=p['id_partida']
        lines=[dict(id_partida=rid,cantidad=PUC_CAPACITY,disponible=100000)]
        moves=unified_moves(test,lines,'PUC','ALM-PUC',day,mid,None,'QA-37-CARGA','QA')
        rejected(lambda:unified_moves(test,[{**lines[0],'cantidad':PUC_CAPACITY+1}],'PUC','ALM-PUC',day,mid,None,'QA-37-CARGA','QA'))
        payload=add_machine_events(test,{'movimientos':moves})
        for k,rs in payload.items(): test[k].extend(rs)
        require(sum(r['saldo'] for r in inventory(test,day))==100000-PUC_CAPACITY)
        require(machine_states(test)[mid]['status']=='Ocupada')
        rejected(lambda:unified_moves(test,lines,'PUC','ALM-PUC',day,mid,None,'QA-37-REPETIDA','QA'))
        state=machine_states(test)[mid]; row=machine_event_row('PUC',mid,'LIBERACION',day,'QA',expected=state['cycle'])
        smart_validate_write(test,{'parametros':[row]}); test['parametros'].append(row)
        require(machine_states(test)[mid]['status']=='Disponible' and sum(r['saldo'] for r in inventory(test,day))==100000-PUC_CAPACITY)
        rejected(lambda:smart_validate_write(test,{'movimientos':moves}))
    check('Carga al límite, descuento, duplicidad y liberación',load_and_release)
    def coverage():
        test,p=fixture()
        for i in range(3):
            test['planes'].append(fields('planes',dict(id_plan=f'QA-37-PLAN-{i}',version='1',planta='PUC',fecha_carga=(day+timedelta(days=i)).isoformat(),lote='237',fecha_postura=p['fecha_postura'],cantidad=40000)))
        rows=coverage_by_journey(test,'PUC')
        require([r['covered'] for r in rows]==[40000,40000,20000] and sum(r['short'] for r in rows)==20000)
    check('Cobertura consecutiva sin doble consumo',coverage)
    def restore():
        test,p=fixture(); context=draft37_context('PUC','ALM-PUC',day,mid,None,'QA-37-DRAFT','QA',True)
        selection={p['id_partida']:10000}; blob=draft37_encode(context,selection)
        before=json.dumps(test,sort_keys=True)
        require(draft37_restore(blob,context,test,day)==selection and json.dumps(test,sort_keys=True)==before)
        rejected(lambda:draft37_restore(blob,{**context,'practice':False},test,day))
        rejected(lambda:draft37_restore(blob,{**context,'machine':'PUC-INC-02'},test,day))
        rejected(lambda:draft37_restore(draft37_encode(context,{p['id_partida']:84481}),context,test,day))
        rejected(lambda:draft37_restore(b'{',context,test,day))
        test['movimientos'].append(make_mov('QA-37-BAJA',p,'BAJA',95000,day,'QA-37-BAJA','QA'))
        rejected(lambda:draft37_restore(blob,context,test,day))
    check('Recuperar borrador sin escrituras, con controles de contexto y saldo',restore)
    def journal():
        test=practice_blank(); j=qa_new_journal({})
        test['parametros'].append(qa_row(j,'OPEN')); require(qa_pending(test)['ref']==j['ref'])
        test['parametros'].append(qa_row(j,'COMMIT')); require(qa_pending(test) is None and qa_state(test,j['ref'])=='COMMIT')
    check('Diario persistente: apertura y cierre',journal)
    def cancel_cycle():
        test,p=fixture(); lines=[dict(id_partida=p['id_partida'],cantidad=1800,disponible=100000)]
        moves=unified_moves(test,lines,'PUC','ALM-PUC',day,mid,None,'QA-38-CARGA','QA')
        for k,rs in add_machine_events(test,{'movimientos':moves}).items(): test[k].extend(rs)
        cycle=machine_states(test)[mid]['cycle']; ids=[m['id_movimiento'] for m in cycle_cancel_lines(test,'PUC',mid,cycle)]
        groups=cycle_cancel_groups(test,'PUC',mid,cycle,'QA','Prueba aislada',ids)
        rejected(lambda:smart_validate_write(test,{'parametros':groups['parametros']}))
        for k,rs in groups.items(): test[k].extend(rs)
        require(machine_states(test)[mid]['status']=='Disponible' and sum(r['saldo'] for r in inventory(test,day))==100000 and not effective_loads(test))
        rejected(lambda:cycle_cancel_groups(test,'PUC',mid,cycle,'QA','Repetición',ids))
    check('Anulación integral: restitución, cierre y prevención de repetición',cancel_cycle)
    return checks


def guide_completed(i,data):
    if i==0: return bool(st.session_state.get("operador")) and st.session_state.get("global_plant")=="PUC"
    if i==1: return bool(data["partidas"])
    if i==2: return bool(data["planes"])
    if i==3: return any(m["tipo"]=="CARGA" and m.get("id_plan") for m in data["movimientos"])
    return i in st.session_state.get("practice_reviewed",[])


def guide_review(i):
    st.session_state["practice_reviewed"]=sorted(set(st.session_state.get("practice_reviewed",[]))|{i})


def live_guide(data):
    if not practice_active() or "live_guide_step" not in st.session_state: return
    i=max(0,min(len(GUIDE_STEPS)-1,st.session_state["live_guide_step"]))
    title,page,sub,instruction,verification=GUIDE_STEPS[i]
    guide_highlight(i)
    supports_key="key" in inspect.signature(st.container).parameters
    with st.container(border=True,**({"key":"live_guide_panel"} if supports_key else {})):
        st.markdown(f'<div class="live-guide-kicker">MANUAL EN VIVO · PASO {i+1} DE {len(GUIDE_STEPS)}</div>',unsafe_allow_html=True)
        st.progress((i+1)/len(GUIDE_STEPS))
        st.markdown("**"+title+"**")
        st.markdown('<div class="practice-task"><b>HAZLO TÚ MISMO</b>'+html.escape(GUIDE_ACTIONS[i])+'</div>',unsafe_allow_html=True)
        st.caption("Los controles sugeridos se resaltan en naranja cuando están disponibles. Desplázate hasta ellos.")
        with st.expander("Ir directamente a una sección"):
            selected=st.selectbox("Tema del manual",list(range(len(GUIDE_STEPS))),index=i,
                format_func=lambda j:GUIDE_STEPS[j][0],key=f"guide_jump_{i}")
            st.button("Abrir sección",key="guide_jump_go",on_click=guide_go,args=(selected,),use_container_width=True)
        with st.expander("¿Qué significa esta pantalla?"):
            st.write(instruction); st.caption(verification)
        done=guide_completed(i,data)
        if done: st.success("Paso completado en la práctica.")
        elif i>=4:
            st.button("Marcar como revisado",key="guide_review",on_click=guide_review,args=(i,),use_container_width=True)
        with st.expander('Autoprueba de controles Excellence'):
            st.caption('Rev. 38 · Pruebas de lógica con datos ficticios. No certifican Google Sheets, concurrencia distribuida ni la interfaz móvil.')
            if st.button('Ejecutar pruebas aisladas',key='oi_selftest'):
                st.session_state['qa37_results']=excellence_self_test()
            checks=st.session_state.get('qa37_results',[])
            if checks:
                passed=sum(ok for _,ok,_ in checks)
                st.progress(passed/len(checks),text=f'{passed} de {len(checks)} controles superados')
                for label,ok,detail in checks:
                    (st.success if ok else st.error)(label+('' if ok else ': '+detail))
            st.caption('Aceptación real pendiente: escritorio y móvil, dos sesiones simultáneas en una copia de Sheets, reinicio durante guardado, usuarios y permisos configurados.')
        if i>=3 and (not data["partidas"] or not data["planes"]):
            st.button("Preparar datos de ejemplo",key="guide_prepare",on_click=practice_prepare,use_container_width=True)
        if not guide_on_target(page,sub):
            st.button("Ir a la pantalla de este paso",key="guide_target",on_click=guide_go,args=(i,),use_container_width=True)
        if st.session_state.get("practice_last_action"):
            st.caption(st.session_state["practice_last_action"])
        a,b,c=st.columns(3)
        a.button("Anterior",key="guide_prev",disabled=i==0,on_click=guide_go,args=(i-1,),use_container_width=True)
        if i+1<len(GUIDE_STEPS):
            b.button("Siguiente" if done or i==0 else "Saltar paso",key="guide_next",type="primary",on_click=guide_go,args=(i+1,),use_container_width=True)
        else:
            b.button("Finalizar",key="guide_finish",type="primary",on_click=guide_close,use_container_width=True)
        c.button("Salir de práctica",key="guide_close",on_click=guide_close,use_container_width=True)


def flow_receipt_stock(plant):
    smart_open_stock(now().date(),'Todos')
    st.session_state['global_plant']=plant


def flow_next_load(plant):
    context=st.session_state.get('plan26_machine_context')
    day=context[1] if context and context[0]==plant else None
    plan26_open_machines(plant,day)
    if st.session_state.get('global_plant','REG') not in ('REG',plant):
        st.session_state['global_plant']=plant


def dismiss_receipt60():
    st.session_state.pop('last_receipt60',None)


def qa_cancel_recovery(book,sheet_map,journal,reason):
    if not auth36_allowed('administrador'): raise ValueError('La recuperación requiere Administración.')
    fresh=qa_read(book); ref=journal['ref']
    if qa_state(fresh,ref)!='OPEN': return qa_state(fresh,ref)
    start=parse_dt(journal.get('created'))
    if not start or now().replace(tzinfo=None)-start<timedelta(minutes=QA_RECOVERY_MINUTES):
        raise ValueError('La operación todavía puede estar en curso. No se liberará la barrera.')
    qa_finish(book,sheet_map,journal,'CANCEL',reason=reason)
    return 'CANCEL'


def show_write_recovery(data):
    if practice_active(): return False
    local=st.session_state.get('qa_uncertain30')
    # Nunca permitir una acción de recuperación basada en una lectura cacheada.
    pending=qa_pending(data)
    if local or pending:
        try: data=qa_read(workbook()); pending=qa_pending(data)
        except Exception as exc:
            header('Verificar operación','No se pudo consultar el diario de guardado. No repitas la operación.')
            friendly_error(exc,reading=True)
            if st.button('Verificar operación',key='qa_retry_read'): read_sheets.clear(); st.rerun()
            return True
    if local:
        ref=local['journal']['ref']; state=qa_state(data,ref)
        if state in ('COMMIT','CANCEL') or (state=='UNKNOWN' and local['stage']=='BEGIN' and not pending):
            st.session_state.pop('qa_uncertain30',None)
            if state=='COMMIT':
                st.session_state['confirm_epoch']=st.session_state.get('confirm_epoch',0)+1
                st.session_state['notice']='Operación verificada: ya estaba registrada. No se reenviaron los datos.'
                go_page('Consultar','Kardex'); st.rerun()
            if state=='CANCEL':
                setup.clear()
                st.info('La operación se cerró sin registrar movimientos. Revisa el borrador antes de continuar.')
            else: st.info('No se enviaron movimientos. Si el inicio llega tarde, el diario lo detectará antes del siguiente guardado.')
        elif not pending:
            header('Verificar operación','No se encontró el resultado de una escritura enviada. Solicita revisión a Control de Gestión.')
            st.caption('Referencia: '+ref)
            if st.button('Verificar operación',key='qa_unknown'): read_sheets.clear(); st.rerun()
            return True
    if not pending: return False
    ref=pending['ref']; started=parse_dt(pending.get('created'))
    user=auth36_user(); can_detail=not user or user['role']=='administrador' or user['plant']=='REG'
    header('Verificar operación','Hay un guardado en curso o pendiente. No se permiten nuevas escrituras hasta resolverlo.')
    st.caption('Referencia: '+ref+' · '+txt(pending.get('created'))+((' · '+txt(pending.get('operator'))) if can_detail else ''))
    if can_detail and pending.get('documents'): st.caption('Documento: '+', '.join(pending['documents']))
    if st.button('Verificar operación',type='primary',key='qa_verify',use_container_width=True):
        read_sheets.clear(); setup.clear(); st.rerun()
    if auth36_allowed('administrador') and started and now().replace(tzinfo=None)-started>=timedelta(minutes=QA_RECOVERY_MINUTES):
        with st.expander('Recuperación supervisada · Control de Gestión'):
            st.caption('Si el servidor se reinició o el operador perdió conexión, comprueba primero que no hay una operación en curso. No se reenvían movimientos automáticamente.')
            operator=txt(st.session_state.get('operador'))
            reason=st.text_input('Sustento de recuperación',key=context_key('qa_reason',ref))
            ack=st.checkbox('Verifiqué que la operación no sigue en curso y autorizo cerrar la escritura pendiente.',key=context_key('qa_ack',ref))
            if st.button('Cerrar operación pendiente',key='qa_cancel',disabled=not (ack and operator and reason.strip()),use_container_width=True):
                try:
                    with smart_write_lock():
                        outcome=qa_cancel_recovery(workbook(),setup(),pending,f'{operator}: {reason.strip()}')
                    st.session_state.pop('qa_uncertain30',None)
                    st.session_state['notice']='Operación cerrada sin reenvío.' if outcome=='CANCEL' else 'Operación verificada. Consulta el Kardex antes de continuar.'
                    read_sheets.clear(); setup.clear(); st.rerun()
                except Exception as exc: friendly_error(exc,reading=True)
    else: st.caption('Si sigue pendiente, vuelve a verificar. Administración puede recuperar la escritura después de 10 minutos.')
    with st.expander('Consultar último estado confirmado (solo lectura)'):
        st.caption('La operación pendiente no se suma al saldo hasta confirmarse. No hay acciones de escritura aquí.')
        current=inventory(data,now().date()); states=machine_states(data)
        scope=st.session_state.get('global_plant','REG')
        selected=[p for p in PLANTAS if scope in ('REG',p) and (not user or user['plant'] in ('REG',p))]
        for p in selected:
            stock=sum(number(x['saldo']) for x in current if x['planta']==p)
            free=len(available_machines(data,p))
            st.write(f'{PLANTAS[p]} · {fmt(stock)} HI al corte · {free} incubadoras disponibles según los registros')
    return True


def main():
    if not auth36_gate(): return
    user=auth36_user()
    if user and not practice_active():
        st.session_state['operador']=auth36_label(user)
        if user['plant']!='REG': st.session_state['global_plant']=user['plant']
    next_view=st.session_state.pop('next_view53',None)
    if next_view: go_page(*next_view)
    with st.sidebar:
        st.markdown('<div class="brand"><div class="brand-mark"><svg viewBox="0 0 32 32" fill="none" aria-hidden="true"><path d="M16 4c-5 0-10 9-10 16a10 10 0 0 0 20 0c0-7-5-16-10-16Z" stroke="#ffffff" stroke-width="1.8"/><path d="m11 20 3 3 7-7" stroke="#ed701b" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></svg></div><div><div class="brand-name">IncubaTrack</div><div class="brand-sub">SMART PRO · EXCELLENCE</div><div class="brand-sub">GRUPO DON POLLO</div></div></div>',unsafe_allow_html=True)
        st.markdown('<div class="side-label">OPERACIONES</div>',unsafe_allow_html=True)
        st.session_state.setdefault('main_nav53','Inicio')
        nav_icons={'Inicio':':material/home:', 'Importar':':material/upload_file:', 'Confirmar':':material/task_alt:', 'Consultar':':material/table_view:'}
        supports_icon='icon' in inspect.signature(st.button).parameters
        for label, icon in nav_icons.items():
            selected=(st.session_state['main_nav53']==label and not st.session_state.get('admin_view'))
            st.button({'Importar':'Stock HI','Confirmar':'Cargas'}.get(label,label),key='nav54_'+label,type='primary' if selected else 'secondary',use_container_width=True,on_click=go_page,args=(label,),**({'icon':icon} if supports_icon else {}))
        st.divider()
        st.markdown('<div class="side-label">CONTEXTO DE TRABAJO</div>',unsafe_allow_html=True)
        choices=['REG','PUC','TAR','LOR'] if not user or practice_active() or user['plant']=='REG' else [user['plant']]
        if st.session_state.get('global_plant') not in choices: st.session_state['global_plant']=choices[0]
        scope=st.selectbox('Planta',choices,format_func=lambda p:'Todas las plantas' if p=='REG' else PLANTAS[p],key='global_plant',disabled=len(choices)==1)
        if user and not practice_active():
            st.caption(user['name']+' · '+AUTH_ROLES[user['role']])
            if user['plant']!='REG': st.caption('Transferencias interplanta: gestión regional.')
            st.button('Cerrar sesión',on_click=auth36_logout,use_container_width=True)
        else:
            st.text_input('Responsable',key='operador',placeholder='Nombre y apellido')
            if not practice_active(): st.caption('Modo transición · acceso sin autenticación. Configura Secrets para proteger el kardex.')
        if st.button('Actualizar datos',use_container_width=True):
            if not practice_active(): read_sheets.clear()
            st.session_state['refresh_requested']=True
        with st.expander('Más herramientas',expanded=False):
            st.caption('Los guardados se validan de forma conjunta antes de registrar.')
            for label in ['Simuladores','Catálogos y reglas','Auditoría','Trazabilidad']:
                if label=='Catálogos y reglas' and not auth36_allowed('administrador'): continue
                st.button(label,key='admin_'+label,use_container_width=True,on_click=set_admin,args=(label,))
        if practice_active():
            st.button('Cerrar manual en vivo',key='guide_sidebar_close',on_click=guide_close,use_container_width=True)
        else:
            st.button('Manual en vivo',key='guide_sidebar_open',on_click=guide_intro,use_container_width=True,**({'icon':':material/help_outline:'} if supports_icon else {}))
        if practice_active():
            st.warning('PRÁCTICA · datos ficticios. Ningún registro va a Google Sheets.')
    if st.session_state.get('practice_intro') and not st.session_state.get('qa_uncertain30'):
        show_practice_intro()
        return
    try:
        if practice_active():
            data=practice_data()
        else:
            with st.spinner('Consultando datos de Incubación…'):
                started=time.perf_counter()
                setup()
                data=apply_age_events(read_sheets())
                perf36_record('Consulta (incluye caché)',started)
    except Exception as exc:
        if practice_active():
            st.error('No se pudo recuperar la sesión de práctica. Sal y comienza un recorrido nuevo.')
            st.button('Salir de práctica',key='practice_error_exit',on_click=guide_close)
            st.stop()
        header('No se pudo cargar el kardex','No se mostrarán saldos parciales ni se habilitarán operaciones hasta recuperar la conexión.')
        friendly_error(exc,reading=True)
        if st.button('Reintentar conexión',type='primary'):
            read_sheets.clear(); setup.clear(); workbook.clear(); st.rerun()
        st.markdown('<footer class="institutional-footer"><strong>Desarrollado por Gerencia de Planeamiento Estratégico</strong><small>Grupo Don Pollo</small></footer>',unsafe_allow_html=True)
        st.stop()
    try:
        if show_write_recovery(data): return
        data=auth36_view(data)
    except Exception as exc:
        header("Verificar operación","No se pudo validar el diario. No se habilitarán escrituras.")
        friendly_error(exc,reading=True)
        return
    if st.session_state.get("main_nav53")=="Confirmar" and not st.session_state.get("admin_view"):
        normalize_load_navigation(data,scope)
    if practice_active():
        guide_follow_route()
        st.markdown('<div class="practice-banner" role="status"><strong>MODO PRÁCTICA</strong><span>Datos ficticios · sin conexión de escritura a Google Sheets</span></div>',unsafe_allow_html=True)
    else:
        context_bar(data,scope)
    live_guide(data)
    if st.session_state.pop('refresh_requested',False):
        st.toast('Datos de práctica actualizados.' if practice_active() else 'Datos actualizados correctamente.',icon='✅')
    if 'notice' in st.session_state:
        notice=st.session_state.pop('notice')
        st.toast(notice,icon='✅')
        report=st.session_state.pop('notice_report53',None)
        if report: st.session_state['last_receipt60']=(notice,report)
    receipt=st.session_state.get('last_receipt60')
    if receipt:
        notice,report=receipt
        st.markdown(f'<div class="receipt-note" role="status"><strong>{"Operación de práctica" if practice_active() else "Operación registrada"}</strong><br>{html.escape(notice)}</div>',unsafe_allow_html=True)
        a,b,c=st.columns([2,2,1],gap='small')
        a.button('Ver reporte',on_click=open_real_report53,args=report,key='notice53_report',use_container_width=True)
        b.button('Siguiente carga',type='primary',on_click=flow_next_load,args=(report[0],),key='flow_next_load',use_container_width=True)
        c.button('Cerrar',on_click=dismiss_receipt60,key='notice60_close',use_container_width=True)
    reception=st.session_state.get('flow_receipt_success')
    if reception and st.session_state.get('main_nav53')=='Importar' and st.session_state.get('import_kind53')=='Recepción':
        plant,day,total,n,doc=reception
        st.markdown(f'<div class="receipt-note" role="status"><strong>Recepción registrada</strong><br>{html.escape(total)} HI · {n} partidas · {html.escape(PLANTAS[plant])} · {html.escape(doc)}</div>',unsafe_allow_html=True)
        a,b=st.columns(2,gap='small')
        a.button('Ver stock',key='flow_rec_view_stock',on_click=flow_receipt_stock,args=(plant,),use_container_width=True)
        b.button('Nueva recepción',key='flow_rec_next',type='primary',on_click=go_page,args=('Importar','Recepción'),use_container_width=True)
    admin=st.session_state.get('admin_view','')
    # Una sesión abierta en la antigua migración vuelve al inicio al actualizar.
    if admin=='Migrar versión 4':
        go_page('Inicio')
        admin=''
    try:
        if admin:
            st.button('← Volver al inicio',on_click=go_page,args=('Inicio',))
            if admin=='Catálogos y reglas': show_catalogs(data,scope)
            elif admin=='Simuladores': show_simulators34(data,scope)
            elif admin=='Auditoría': show_audit(data,scope)
            elif admin=='Trazabilidad': show_trace(data,scope)
            elif admin=='Movimientos de inventario':
                header('Movimientos de inventario','Transferencias entre plantas, bajas y conciliación.')
                show_moves_simple(data,scope)
            elif admin=='Carga manual': show_loads(data,scope)
        else:
            page=st.session_state['main_nav53']
            if page=='Inicio': show_home_simple(data,scope)
            elif page=='Importar': show_import53(data,scope)
            elif page=='Confirmar': show_confirm53(data,scope)
            elif page=='Consultar': show_consult53(data,scope)
    except Exception as exc:
        friendly_error(exc)
    st.markdown('<footer class="institutional-footer"><strong>Desarrollado por Gerencia de Planeamiento Estratégico</strong><small>Grupo Don Pollo</small></footer>',unsafe_allow_html=True)


if __name__=='__main__':
    main()
