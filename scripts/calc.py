"""Motor de cálculo: lee data/raw/<fecha>.json + config/ y produce data/snapshot.json.

Todas las tasas se expresan en decimales (0.25 = 25%). TEA = efectiva anual, TEM = efectiva mensual (30 días),
TNA = nominal anual simple (base 365).
"""
import datetime as dt
import glob
import json
import math
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config/instrumentos.json").read_text())
PAR = json.loads((ROOT / "config/parametros.json").read_text())
FLUJOS = json.loads((ROOT / "config/flujos_usd.json").read_text())
IVA = PAR["iva"]
COM = PAR["comisiones_balanz"]
MESES = "EFMAYJLGSOND"  # código de mes en tickers del Tesoro


# ───────────────────────── utilidades ─────────────────────────
def d(s):
    return dt.date.fromisoformat(s[:10])


def tea_from_ratio(ratio, dias):
    return ratio ** (365 / dias) - 1 if dias > 0 and ratio > 0 else None


def tem_from_tea(tea):
    return (1 + tea) ** (30 / 365) - 1 if tea is not None else None


def tea_from_tna(tna, plazo):
    return (1 + tna * plazo / 365) ** (365 / plazo) - 1


def r4(x, n=4):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(x, n)


def ok(raw, k):
    v = raw.get(k) or {}
    return v.get("data") if v.get("ok") else None


def serie_bcra(raw, nombre):
    x = (raw.get("bcra") or {}).get(nombre) or {}
    if not x.get("ok"):
        return []
    try:
        det = x["data"]["results"][0]["detalle"]
    except (KeyError, IndexError, TypeError):
        return []
    return sorted(((d(p["fecha"]), float(p["valor"])) for p in det), key=lambda t: t[0])


def valor_en(serie, fecha):
    """Último valor con fecha <= fecha."""
    best = None
    for f, v in serie:
        if f <= fecha:
            best = (f, v)
    return best or (serie[0] if serie else (None, None))


class Calendario:
    def __init__(self, feriados):
        self.fer = {d(f["fecha"]) for f in (feriados or [])}

    def habil(self, f):
        return f.weekday() < 5 and f not in self.fer

    def sumar(self, f, n):
        paso = 1 if n >= 0 else -1
        k = abs(n)
        while k:
            f += dt.timedelta(days=paso)
            if self.habil(f):
                k -= 1
        return f


def interp(curva, dias):
    """Interpolación lineal de (dias, tea). Extrapola plano en los extremos."""
    pts = sorted((p["dias"], p["tea"]) for p in curva if p.get("tea") is not None)
    if not pts:
        return None
    if dias <= pts[0][0]:
        return pts[0][1]
    if dias >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= dias <= x1:
            return y0 + (y1 - y0) * (dias - x0) / (x1 - x0)
    return None


def xirr(flujos, fechas, precio, f0):
    ts = [(fe - f0).days / 365 for fe in fechas]

    def npv(r):
        return sum(c / (1 + r) ** t for c, t in zip(flujos, ts)) - precio

    lo, hi = -0.5, 3.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    r = (lo + hi) / 2
    pv = [c / (1 + r) ** t for c, t in zip(flujos, ts)]
    dur = sum(p * t for p, t in zip(pv, ts)) / sum(pv)
    return r, dur / (1 + r)


# ───────────────────────── banda cambiaria ─────────────────────────
def banda_en(fecha, ipc_ult):
    fm = sorted((d(k), v) for k, v in CFG["banda"]["fin_de_mes"].items())
    while fm[-1][0] < fecha:  # proyectar con último IPC
        f_last, v = fm[-1]
        nxt = (f_last.replace(day=1) + dt.timedelta(days=62)).replace(day=1) - dt.timedelta(days=1)
        fm.append((nxt, {"piso": v["piso"] / (1 + ipc_ult), "techo": v["techo"] * (1 + ipc_ult), "proy": True}))
    if fecha <= fm[0][0]:
        return {"piso": fm[0][1]["piso"], "techo": fm[0][1]["techo"], "proyectada": False}
    for (a, va), (b, vb) in zip(fm, fm[1:]):
        if a <= fecha <= b:
            w = (fecha - a).days / (b - a).days
            g = lambda x, y: x * (y / x) ** w  # noqa: E731
            return {"piso": g(va["piso"], vb["piso"]), "techo": g(va["techo"], vb["techo"]),
                    "proyectada": bool(vb.get("proy"))}
    return None


# ───────────────────────── futuros de dólar ─────────────────────────
MESES_ES = {m: i + 1 for i, m in enumerate("ENE FEB MAR ABR MAY JUN JUL AGO SEP OCT NOV DIC".split())}
RE_DLR = re.compile(r"^DLR/([A-Z]{3})(\d{2})$")
RE_DLR_NUM = re.compile(r"^DLR(\d{2})(\d{4})$")  # formato A3: DLR122026


def _campo(x, *keys):
    for k in keys:
        if x.get(k) not in (None, "", 0):
            return x[k]
    return None


def futuros(raw, hoy, liq, cal, dol, A, fija, curva_dl, ipc_ult, c_letra, a3500_serie=()):
    """Tasa implícita de cada futuro de dólar contra el mayorista y su relación con la tasa fija en pesos.

    - TNA/TEA implícita: (F / spot) anualizada al vencimiento (último día hábil del mes).
    - Dólar sintético: comprar LECAP al mismo plazo y comprar el futuro. Rinde en dólares
      (1 + TEA fija)^(d/365) × spot / F − 1. Positivo = la tasa en pesos más que compensa la devaluación
      que paga el futuro (carry cubierto).
    """
    res = raw.get("futuros_dlr") or {}
    out = {"fuente": "A3 Mercados (ex Matba Rofex), precio de ajuste", "contratos": []}
    if not res.get("ok"):
        out["error"] = (res.get("error") or "sin respuesta")[:160]
        return out
    data = res.get("data")
    recs = data if isinstance(data, list) else (data or {}).get("data") or (data or {}).get("closingPrices") or []
    ult = {}
    for x in recs if isinstance(recs, list) else []:
        sym = str(_campo(x, "symbol", "ticker", "instrument", "contract") or "").upper().strip()
        m, mn = RE_DLR.match(sym), RE_DLR_NUM.match(sym)
        if m and m.group(1) in MESES_ES:
            anio, mes = 2000 + int(m.group(2)), MESES_ES[m.group(1)]
        elif mn and 1 <= int(mn.group(1)) <= 12:
            anio, mes = int(mn.group(2)), int(mn.group(1))
        else:
            continue
        sym = f"DLR/{list(MESES_ES)[mes - 1]}{anio % 100:02d}"
        f = str(_campo(x, "dateTime", "date", "fecha", "tradeDate") or "")[:10]
        p = _campo(x, "settlement", "settlementPrice", "ajuste", "close", "closingPrice", "price")
        if not p:
            continue
        if sym not in ult or f > ult[sym]["fecha_dato"]:
            ult[sym] = {"ticker": sym, "fecha_dato": f, "precio": float(p),
                        "volumen": _campo(x, "volume", "tradeVolume", "volumen"),
                        "interes_abierto": _campo(x, "openInterest", "oi", "interesAbierto"),
                        "tasa_implicita_a3": _campo(x, "impliedRate"),
                        "_mes": (anio, mes)}
    if not ult:
        out["error"] = "formato no reconocido"
        out["_muestra_cruda"] = recs[:2] if isinstance(recs, list) and recs else str(data)[:400]
        return out
    # spot del mismo día que el precio del futuro: A3500 de esa fecha; si el futuro es de hoy, mayorista en vivo
    f_fut = max(x["fecha_dato"] for x in ult.values())
    may = (dol.get("mayorista") or {}).get("venta")
    fa, va = valor_en(list(a3500_serie), d(f_fut)) if a3500_serie and f_fut else (None, None)
    if fa and fa.isoformat() == f_fut:
        spot, fuente = va, f"A3500 del {f_fut} (BCRA)"
    elif may and f_fut == hoy.isoformat():
        spot, fuente = may, "mayorista de hoy (dolarapi)"
    else:
        spot, fuente = (va or A or may), f"A3500 del {fa or '–'} (el más cercano a la fecha del futuro)"
    out["spot"] = {"valor": spot, "fuente": fuente}
    liq = d(f_fut) if f_fut else liq  # días desde la fecha del precio
    c_fut = PAR.get("comisiones_balanz", {}).get("futuros", 0.001) * (1 + IVA)
    out["costo_futuro_supuesto"] = r4(c_fut, 5)
    for t, x in sorted(ult.items(), key=lambda kv: kv[1]["_mes"]):
        y, mth = x.pop("_mes")
        fin = (dt.date(y + (mth == 12), mth % 12 + 1, 1) - dt.timedelta(days=1))
        while not cal.habil(fin):
            fin -= dt.timedelta(days=1)
        if fin <= hoy or x["fecha_dato"] != f_fut:  # vencido / vence hoy, o sin precio de la última rueda
            continue
        dias = (fin - liq).days
        if dias <= 0 or not spot:
            continue
        ratio = x["precio"] / spot
        tf = fija(dias)
        sint = (1 + tf) ** (dias / 365) / ratio - 1 if tf is not None else None
        bnd = banda_en(fin, ipc_ult)
        dl = min(curva_dl, key=lambda z: abs(d(z["vto"]) - fin).days) if curva_dl else None
        row = x | {"vto": fin.isoformat(), "dias": dias,
                   "devaluacion_implicita": r4(ratio - 1),
                   "tna_implicita": r4((ratio - 1) * 365 / dias),
                   "tea_implicita": r4(tea_from_ratio(ratio, dias)),
                   "tea_fija_mismo_plazo": r4(tf),
                   "usd_sintetico_periodo": r4(sint),
                   "usd_sintetico_anual": r4(tea_from_ratio(1 + sint, dias)) if sint is not None and sint > -1 else None,
                   "techo_banda_vto": r4(bnd["techo"], 2), "techo_proyectado": bnd["proyectada"],
                   "vs_techo": r4(x["precio"] / bnd["techo"] - 1)}
        if dl and abs((d(dl["vto"]) - fin).days) <= 12 and dl.get("a3500_breakeven_vto"):
            row["dl_comparable"] = {"ticker": dl["ticker"], "a3500_breakeven": dl["a3500_breakeven_vto"],
                                    "futuro_vs_dl": r4(x["precio"] / dl["a3500_breakeven_vto"] - 1)}
        out["contratos"].append(row)
    out["costo_carry_estimado"] = r4(c_letra + c_fut, 5)
    return out


# ───────────────────────── main ─────────────────────────
def main(fecha=None):
    files = sorted(glob.glob(str(ROOT / "data/raw/*.json")))
    rawf = ROOT / f"data/raw/{fecha}.json" if fecha else pathlib.Path(files[-1])
    raw = json.loads(rawf.read_text())
    hoy = d(raw["fecha"])
    cal = Calendario(ok(raw, "ad_feriados"))
    base = hoy if cal.habil(hoy) else cal.sumar(hoy, 1)
    liq = cal.sumar(base, 1) if cal.habil(hoy) else base  # liquidación T+1
    S = {"fecha": hoy.isoformat(), "generado_utc": raw.get("hora_utc"), "liquidacion": liq.isoformat(),
         "dia_habil": cal.habil(hoy), "fuentes": {}, "alertas": [], "supuestos": []}
    for k, v in raw.items():
        if isinstance(v, dict) and "ok" in v:
            S["fuentes"][k] = "ok" if v["ok"] else "error"
    S["fuentes"]["bcra"] = {k: ("ok" if v.get("ok") else "error") for k, v in raw.get("bcra", {}).items()}

    # ── precios de mercado (data912) ──
    px = {}
    for key in ("d912_bonds", "d912_notes"):
        for it in ok(raw, key) or []:
            px[it["symbol"]] = it

    def precio(t, lado="c"):
        it = px.get(t)
        if not it:
            return None
        v = it.get({"c": "c", "bid": "px_bid", "ask": "px_ask"}[lado]) or 0
        return v if v > 0 else (it.get("c") or None)

    # ── macro / BCRA ──
    a3500 = serie_bcra(raw, "a3500")
    cer = serie_bcra(raw, "cer")
    ipc = serie_bcra(raw, "ipc_mensual")
    ipc_ult = ipc[-1][1] / 100 if ipc else 0.02
    rem12 = serie_bcra(raw, "rem_12m")
    ultimo = lambda s: (s[-1][0].isoformat(), s[-1][1]) if s else (None, None)  # noqa: E731
    macro = {}
    for n in ["reservas", "a3500", "badlar", "tamar", "pf30_promedio", "ipc_mensual", "ipc_interanual",
              "rem_12m", "cer", "uva", "pase_1d_terceros"]:
        f, v = ultimo(serie_bcra(raw, n))
        macro[n] = {"fecha": f, "valor": v}
    rp = ok(raw, "ad_riesgo")
    macro["riesgo_pais"] = {"fecha": rp.get("fecha"), "valor": rp.get("valor")} if rp else None
    rem_mensual = (1 + rem12[-1][1] / 100) ** (1 / 12) - 1 if rem12 else None
    macro["rem_12m_mensualizado"] = r4(rem_mensual)
    macro["banda_hoy"] = {k: (r4(v, 2) if isinstance(v, float) else v) for k, v in banda_en(hoy, ipc_ult).items()}
    S["macro"] = macro
    A = a3500[-1][1] if a3500 else None

    # ── dólares ──
    dol = {}
    for it in ok(raw, "dolarapi") or []:
        dol[it["casa"]] = {"compra": it["compra"], "venta": it["venta"], "fecha": it["fechaActualizacion"]}
    bonos_fx = {}
    for t in ["AL30", "GD30", "AL29", "GD29", "AL35", "GD35"]:
        a, dd, c = px.get(t), px.get(t + "D"), px.get(t + "C")
        if not (a and dd):
            continue
        row = {"mep": r4(a["c"] / dd["c"], 2) if dd["c"] else None,
               "ccl": r4(a["c"] / c["c"], 2) if c and c["c"] else None}
        # compra de dólares: compro bono en $ (ask) y vendo en D (bid); venta: inverso
        if a.get("px_ask") and dd.get("px_bid"):
            row["mep_compra"] = r4(a["px_ask"] / dd["px_bid"], 2)
        if a.get("px_bid") and dd.get("px_ask"):
            row["mep_venta"] = r4(a["px_bid"] / dd["px_ask"], 2)
        bonos_fx[t] = row
    mep = (bonos_fx.get("AL30") or {}).get("mep") or (dol.get("bolsa") or {}).get("venta")
    ccl = (bonos_fx.get("AL30") or {}).get("ccl") or (dol.get("contadoconliqui") or {}).get("venta")
    of = (dol.get("oficial") or {}).get("venta")
    S["dolares"] = {"dolarapi": dol, "implicitos_bonos": bonos_fx, "mep_ref": mep, "ccl_ref": ccl,
                    "a3500": A, "oficial_minorista": of,
                    "brechas": {"mep_vs_oficial": r4(mep / of - 1) if mep and of else None,
                                "mep_vs_a3500": r4(mep / A - 1) if mep and A else None,
                                "ccl_vs_mep": r4(ccl / mep - 1) if ccl and mep else None,
                                "blue_vs_mep": r4(dol["blue"]["venta"] / mep - 1) if mep and "blue" in dol else None,
                                "cripto_vs_mep": r4(dol["cripto"]["venta"] / mep - 1) if mep and "cripto" in dol else None},
                    "distancia_techo_banda": r4(macro["banda_hoy"]["techo"] / A - 1) if A else None}

    # ── curva tasa fija ──
    c_letra = (COM["letras_pesos"]) * (1 + IVA) + COM["derechos_mercado"]
    lecap = []
    for t, info in CFG["lecap_boncap"].items():
        if t.startswith("_"):
            continue
        vto, p = d(info["vto"]), precio(t)
        dias = (vto - liq).days
        if not p or dias <= 0:
            continue
        ratio = info["pago"] / p
        tea = tea_from_ratio(ratio, dias)
        tea_n = tea_from_ratio(info["pago"] / (p * (1 + c_letra)), dias)
        lecap.append({"ticker": t, "vto": info["vto"], "dias": dias, "precio": p, "pago": info["pago"],
                      "tna": r4((ratio - 1) * 365 / dias), "tea": r4(tea), "tem": r4(tem_from_tea(tea)),
                      "tea_neta": r4(tea_n), "tem_neta": r4(tem_from_tea(tea_n)),
                      "volumen": (px.get(t) or {}).get("v")})
    lecap.sort(key=lambda x: x["dias"])
    # quiebres de curva: TEM que se aparta de la interpolación de sus vecinos
    for i in range(1, len(lecap) - 1):
        a, b, c = lecap[i - 1], lecap[i], lecap[i + 1]
        if b["dias"] < 15:
            continue
        esp = a["tem"] + (c["tem"] - a["tem"]) * (b["dias"] - a["dias"]) / (c["dias"] - a["dias"])
        b["desvio_tem_vs_vecinos"] = r4(b["tem"] - esp, 5)
    curva_fija = [x for x in lecap if x["dias"] >= 7]  # las de pocos días distorsionan
    fija = lambda dias: interp([{"dias": x["dias"], "tea": x["tea"]} for x in curva_fija], dias)  # noqa: E731

    # ── CER ──
    cer_liq_f, cer_liq = valor_en(cer, cal.sumar(liq, -10))
    curva_cer = []
    for t, info in CFG["cer"].items():
        if t.startswith("_"):
            continue
        vto, p = d(info["vto"]), precio(t)
        dias = (vto - liq).days
        if not p or dias <= 0 or not cer_liq:
            continue
        vt = 100 * cer_liq / info["cer_base"]
        p_real = p / (vt / 100)
        tir_r = tea_from_ratio(100 / p_real, dias)
        tf = fija(dias)
        be = (1 + tf) / (1 + tir_r) - 1 if tf is not None and tir_r is not None else None
        curva_cer.append({"ticker": t, "vto": info["vto"], "dias": dias, "precio": p, "valor_tecnico": r4(vt, 3),
                          "tir_real": r4(tir_r), "tea_fija_mismo_plazo": r4(tf),
                          "inflacion_breakeven_anual": r4(be), "inflacion_breakeven_mensual": r4(tem_from_tea(be)),
                          "volumen": (px.get(t) or {}).get("v")})
    curva_cer.sort(key=lambda x: x["dias"])
    S["supuestos"].append(f"CER de liquidación (T-10 hábiles) = {r4(cer_liq, 4)} al {cer_liq_f}.")

    # ── dollar linked ──
    curva_dl = []
    for t, info in CFG["dollar_linked"].items():
        if t.startswith("_"):
            continue
        vto, p = d(info["vto"]), precio(t)
        dias = (vto - liq).days
        if not p or dias <= 0 or not A:
            continue
        tir_usd = tea_from_ratio(100 * A / p, dias)
        tf = fija(dias)
        dev = (1 + tf) / (1 + tir_usd) - 1 if tf is not None and tir_usd is not None else None
        tc_be = A * (1 + dev) ** (dias / 365) if dev is not None else None
        bnd = banda_en(vto, ipc_ult)
        curva_dl.append({"ticker": t, "vto": info["vto"], "dias": dias, "precio": p, "tir_usd_oficial": r4(tir_usd),
                         "tea_fija_mismo_plazo": r4(tf), "devaluacion_implicita_anual": r4(dev),
                         "a3500_breakeven_vto": r4(tc_be, 2), "techo_banda_vto": r4(bnd["techo"], 2),
                         "techo_proyectado": bnd["proyectada"],
                         "be_vs_techo": r4(tc_be / bnd["techo"] - 1) if tc_be else None,
                         "volumen": (px.get(t) or {}).get("v")})
    curva_dl.sort(key=lambda x: x["dias"])

    # ── hard dollar ──
    curva_usd = []
    for t, fl in FLUJOS.items():
        if t.startswith("_"):
            continue
        p = precio(t + "D")
        fechas = [d(x) for x in fl["fechas"]]
        pares = [(f, c) for f, c in zip(fechas, fl["flujos"]) if f > liq]
        if not p or not pares:
            continue
        res = xirr([c for _, c in pares], [f for f, _ in pares], p, liq)
        ley = CFG["usd_hard"]["ley"].get(t[:2], "?")
        curva_usd.append({"ticker": t, "ley": ley, "precio_usd": p, "tir": r4(res[0]) if res else None,
                          "dur_mod": r4(res[1], 2) if res else None, "vto": fl["fechas"][-1],
                          "volumen_ars": (px.get(t) or {}).get("v"),
                          "flujos_verificados": not any(k in fl.get("_fuente", "") for k in ("PENDIENTE", "sin confirmar")),
                          "fuente_flujos": fl.get("_fuente")})
    curva_usd.sort(key=lambda x: (x["ley"], x["dur_mod"] or 99))
    ny_arg = []
    for n in ["29", "30", "35", "38", "41"]:
        g = next((x for x in curva_usd if x["ticker"] == "GD" + n), None)
        a = next((x for x in curva_usd if x["ticker"] == ("AE" if n == "38" else "AL") + n), None)
        if g and a and g["tir"] is not None and a["tir"] is not None:
            ny_arg.append({"par": f"GD{n}/{a['ticker']}", "tir_gd": g["tir"], "tir_al": a["tir"],
                           "spread_al_menos_gd_pb": round((a["tir"] - g["tir"]) * 1e4),
                           "precio_gd_sobre_al": r4(g["precio_usd"] / a["precio_usd"] - 1)})

    # ── FCI ──
    # Rendimiento: último vs penúltimo valor de cuotaparte (ArgentinaDatos/CAFCI) y, cuando hay historial
    # propio (data/fci_vcp/), contra hace ~7 y ~30 días.
    vcp_dir = ROOT / "data/fci_vcp"
    vcp_dir.mkdir(parents=True, exist_ok=True)
    vcp_hist = {p.stem: json.loads(p.read_text()) for p in sorted(vcp_dir.glob("*.json")) if p.stem < hoy.isoformat()}

    def ref_hist(fondo, fecha_obj):
        """Valor del historial propio más cercano a fecha_obj (sin pasarse) para el fondo."""
        best = None
        for f, mapa in vcp_hist.items():
            x = mapa.get(fondo)
            if x and d(x[0]) <= fecha_obj and (best is None or d(x[0]) > d(best[0])):
                best = x
        return best

    def fci_rend(tipo):
        hoyl = [x for x in (ok(raw, f"fci_{tipo}_hoy") or []) if x.get("vcp") and (hoy - d(x["fecha"])).days <= 7]
        prev = {x["fondo"]: x for x in (ok(raw, f"fci_{tipo}_prev") or []) if x.get("vcp")}
        # cuotapartes de hace ~7/~30 días bajadas por fecha (fetch.py); complementan el historial propio
        bajadas = {}
        for n in (7, 30):
            fp = (raw.get(f"fci_{tipo}_d{n}") or {}).get("fecha_pedida")
            bajadas[n] = {x["fondo"]: [x.get("fecha") or fp, x["vcp"]] for x in (ok(raw, f"fci_{tipo}_d{n}") or [])
                          if isinstance(x, dict) and x.get("vcp") and x.get("fondo") and (x.get("fecha") or fp)}

        def ref(fondo, fx, n):
            h = ref_hist(fondo, fx - dt.timedelta(days=n))
            b = bajadas[n].get(fondo)
            if b and d(b[0]) <= fx - dt.timedelta(days=n - 4) and (not h or d(b[0]) > d(h[0])):
                return b
            return h
        out = []
        for x in hoyl:
            fx = d(x["fecha"])
            row = {"fondo": x["fondo"], "fecha": x["fecha"], "patrimonio": x.get("patrimonio"),
                   "horizonte": x.get("horizonte")}
            refs = {"1d": (prev[x["fondo"]]["fecha"], prev[x["fondo"]]["vcp"]) if x["fondo"] in prev else None,
                    "7d": ref(x["fondo"], fx, 7),
                    "30d": ref(x["fondo"], fx, 30)}
            for k, y in refs.items():
                if not y:
                    continue
                dias = (fx - d(y[0])).days
                if dias > 0:
                    r = x["vcp"] / y[1] - 1
                    row[f"tna_{k}"] = r4(r * 365 / dias)
                    row[f"tea_{k}"] = r4(tea_from_ratio(1 + r, dias))
                    row[f"dias_{k}"] = dias
                    row[f"rend_{k}"] = r4(r, 6)
            out.append(row)
        return out

    usd_re = re.compile(r"d[oó]lar|usd|u\$s", re.I)

    def seleccionar(lista, usd):
        l2 = [x for x in lista if bool(usd_re.search(x["fondo"])) == usd and x.get("tea_1d") is not None
              and (x.get("patrimonio") or 0) > 0]
        top = sorted(l2, key=lambda x: -(x["patrimonio"] or 0))[: PAR["fci_top_n"]]
        dest = [x for x in l2 if any(s.lower() in x["fondo"].lower() for s in PAR["fci_destacados"])]
        dest = sorted(dest, key=lambda x: -(x["patrimonio"] or 0))[:4]
        vistos, res = set(), []
        for x in top + dest:
            if x["fondo"] not in vistos:
                vistos.add(x["fondo"])
                res.append(x)
        return res

    # diagnóstico de las cuotapartes bajadas por fecha (para verificar el backfill 7/30 días)
    S["diagnostico_fci"] = {}
    for t in ("mercadoDinero", "rentaFija"):
        for n in (7, 30):
            rr = raw.get(f"fci_{t}_d{n}") or {}
            dd = ok(raw, f"fci_{t}_d{n}") or []
            S["diagnostico_fci"][f"{t}_d{n}"] = {
                "fecha_pedida": rr.get("fecha_pedida"), "registros": len(dd) if isinstance(dd, list) else str(type(dd)),
                "fechas": sorted({str(x.get("fecha")) for x in dd if isinstance(x, dict)})[:5] if isinstance(dd, list) else None,
                "muestra": dd[:1] if isinstance(dd, list) else str(dd)[:200]}
    mm = fci_rend("mercadoDinero")
    rf = fci_rend("rentaFija")
    fci = {"mm_pesos": seleccionar(mm, False), "mm_usd": seleccionar(mm, True),
           "rf_pesos": seleccionar(rf, False)}
    # guardar historial compacto de cuotapartes (fondos con patrimonio relevante)
    (vcp_dir / f"{hoy}.json").write_text(json.dumps(
        {x["fondo"]: [x["fecha"], x["vcp"]] for t in ("mercadoDinero", "rentaFija")
         for x in (ok(raw, f"fci_{t}_hoy") or [])
         if x.get("vcp") and (x.get("patrimonio") or 0) > 5e8 and (hoy - d(x["fecha"])).days <= 7},
        ensure_ascii=False, separators=(",", ":")))

    # ── cuentas remuneradas, PF, caución ──
    cuentas = sorted([x for x in (ok(raw, "ad_cuentas_remuneradas") or []) if (x.get("tna") or 0) > 0],
                     key=lambda x: -x["tna"])[:8]
    cuentas = [{"entidad": x["fondo"], "tna": x["tna"], "tea": x.get("tea"), "tope": x.get("tope"),
                "condiciones": x.get("condicionesCorto") or x.get("condiciones")} for x in cuentas]
    pf = []
    for b in ok(raw, "ad_plazofijo") or []:
        if b.get("tnaClientes"):
            pf.append({"banco": b["entidad"], "tna_30d": b["tnaClientes"],
                       "tea_30d": r4(tea_from_tna(b["tnaClientes"], 30)),
                       "tna_no_clientes": b.get("tnaNoClientes") or None,
                       "destacado": b["entidad"] in PAR["pf_bancos"]})
    pf.sort(key=lambda x: -x["tna_30d"])
    # BYMA devuelve todos los plazos y monedas (pesos, dólar MEP, cable), con la tasa en settlementPrice (TNA en %).
    # Se muestran solo cauciones en pesos que operaron; las de dólares van aparte.
    caucion = {"fuente": None, "tasas": [], "usd": []}
    bc = ok(raw, "byma_cauciones")
    if bc:
        caucion["fuente"] = "BYMA (datos abiertos), cauciones con volumen; TNA = precio de ajuste"
        for x in bc if isinstance(bc, list) else bc.get("data", []):
            tasa = x.get("settlementPrice") or x.get("closingPrice") or 0
            if not tasa or not x.get("tradeVolume") or not x.get("daysToMaturity"):
                continue
            row = {"plazo": int(x["daysToMaturity"]), "tna": r4(tasa / 100), "fecha": x.get("maturityDate"),
                   "volumen": x.get("tradeVolume"), "moneda": x.get("denominationCcy")}
            (caucion["tasas"] if x.get("denominationCcy") == "ARS" else caucion["usd"]).append(row)
        # se muestran: 1 día + los 5 plazos con más volumen (el resto suele ser ruido de pocas operaciones)
        todas = caucion["tasas"]
        uno = [r for r in todas if r["plazo"] == min(x["plazo"] for x in todas)][:1] if todas else []
        resto = sorted([r for r in todas if r not in uno], key=lambda r: -(r["volumen"] or 0))[:5]
        caucion["tasas"] = sorted(uno + resto, key=lambda r: r["plazo"])
        caucion["plazos_operados"] = len(todas)
        caucion["usd"] = sorted([r for r in caucion["usd"] if r["plazo"] == 1], key=lambda r: r["moneda"])
    if not caucion["tasas"]:
        f, v = macro["pase_1d_terceros"]["fecha"], macro["pase_1d_terceros"]["valor"]
        caucion = {"fuente": "BCRA: tasa de pases entre terceros a 1 día (proxy de caución 1 día)",
                   "tasas": [{"plazo": 1, "tna": v / 100 if v else None, "fecha": f}]}
        S["alertas"].append("Caución: sin datos de BYMA; se usa la tasa de pases entre terceros a 1 día del BCRA como referencia.")
    cost_cauc = COM["caucion_colocadora_anual"] * (1 + IVA)
    for x in caucion["tasas"]:
        if x.get("tna") is not None:
            x["tna_neta"] = r4(x["tna"] - cost_cauc)
            x["tea_neta"] = r4(tea_from_tna(x["tna_neta"], max(1, x.get("plazo", 1))))

    # ── tramos ──
    best_pf = pf[0] if pf else None
    bcra_pf = macro["pf30_promedio"]["valor"]

    def cerca(curva, dias_obj, campo="dias"):
        return min(curva, key=lambda x: abs(x[campo] - dias_obj)) if curva else None

    l30 = [x for x in lecap if 20 <= x["dias"] <= 75]
    l180 = [x for x in lecap if 120 <= x["dias"] <= 240]
    tramos = {
        "disponible": {
            "fci_mm_pesos": fci["mm_pesos"], "cuentas_remuneradas": cuentas, "caucion": caucion,
            "fci_mm_usd": fci["mm_usd"],
        },
        "dias_30": {
            "plazo_fijo": {"promedio_bcra_tna": bcra_pf / 100 if bcra_pf else None,
                           "mejor": best_pf, "bancos": [x for x in pf if x["destacado"]]},
            "lecap": l30, "tea_fija_interp_30d": r4(fija(30)),
            "fci_renta_fija": fci["rf_pesos"],
        },
        "meses_6": {
            "lecap_boncap": l180, "tea_fija_interp_180d": r4(fija(180)),
            "cer": [x for x in curva_cer if 90 <= x["dias"] <= 300],
            "dollar_linked": [x for x in curva_dl if 60 <= x["dias"] <= 300],
            "usd_cortos": [x for x in curva_usd if (x["dur_mod"] or 9) <= 2.5],
        },
    }
    S["tramos"] = tramos
    S["curvas"] = {"fija": lecap, "cer": curva_cer, "dollar_linked": curva_dl, "usd": curva_usd}

    # ── dólar de equilibrio por plazo ──
    be = []
    for dias in (30, 90, 180):
        tf = fija(dias)
        f_obj = liq + dt.timedelta(days=dias)
        bnd = banda_en(f_obj, ipc_ult)
        row = {"dias": dias, "fecha": f_obj.isoformat(), "tea_fija": r4(tf),
               "techo_banda": r4(bnd["techo"], 2), "techo_proyectado": bnd["proyectada"]}
        if tf is not None:
            g = (1 + tf) ** (dias / 365)
            row["mep_equilibrio"] = r4(mep * g, 2) if mep else None
            row["a3500_equilibrio"] = r4(A * g, 2) if A else None
            row["suba_dolar_que_empata"] = r4(g - 1)
            dl = cerca(curva_dl, dias)
            if dl and abs(dl["dias"] - dias) <= 45:
                row["a3500_implicito_dl"] = {"ticker": dl["ticker"], "valor": dl["a3500_breakeven_vto"]}
        be.append(row)
    S["dolar_equilibrio"] = be

    # ── futuros de dólar (A3 Mercados, DLR) ──
    S["futuros_dolar"] = futuros(raw, hoy, liq, cal, dol, A, fija, curva_dl, ipc_ult, c_letra, a3500)
    if not S["futuros_dolar"]["contratos"]:
        S["alertas"].append("Futuros de dólar: sin datos de A3 Mercados (" +
                            (S["futuros_dolar"].get("error") or "formato no reconocido") + ").")

    # ── arbitrajes / relaciones ──
    c_bono = COM["bonos"] * (1 + IVA) + COM["derechos_mercado"]
    arb = []
    br = S["dolares"]["brechas"]
    arb.append({"id": "canje", "nombre": "CCL vs MEP (canje)", "valor": br["ccl_vs_mep"],
                "costo_estimado": r4(2 * c_bono),
                "nota": "Comprar MEP y pasar a cable (o viceversa) con bonos: el canje es la diferencia; se pierde el costo de dos operaciones."})
    arb.append({"id": "mep_oficial", "nombre": "MEP vs oficial minorista", "valor": br["mep_vs_oficial"],
                "costo_estimado": r4(c_bono), "restriccion": PAR["cambiario"],
                "nota": "El 'rulo' (comprar oficial y vender MEP) está bloqueado por la restricción cruzada de 90 días."})
    arb.append({"id": "blue_mep", "nombre": "Blue vs MEP", "valor": br["blue_vs_mep"], "nota": "Informal; no operable por canales regulados."})
    arb.append({"id": "cripto_mep", "nombre": "Cripto (USDT) vs MEP", "valor": br["cripto_vs_mep"],
                "nota": "Incluye spreads de exchange y comisiones de on/off ramp, no modelados."})
    compras = {k: v["mep_compra"] for k, v in bonos_fx.items() if v.get("mep_compra")}
    ventas = {k: v["mep_venta"] for k, v in bonos_fx.items() if v.get("mep_venta")}
    if compras and ventas:
        lo, hi = min(compras, key=compras.get), max(ventas, key=ventas.get)
        bruto = ventas[hi] / compras[lo] - 1
        arb.append({"id": "mep_entre_bonos", "nombre": f"MEP: comprar vía {lo}, vender vía {hi} (puntas)",
                    "valor": r4(bruto), "costo_estimado": r4(4 * c_bono),
                    "detalle": {"compra": compras, "venta": ventas},
                    "nota": "Con precios de punta (compra en ask, venta en bid). Cuatro operaciones de bonos; "
                            "positivo neto de costo solo si supera el costo estimado."})
    if l30 and best_pf:
        x = cerca(l30, 30)
        arb.append({"id": "lecap_vs_pf", "nombre": f"LECAP {x['ticker']} vs mejor plazo fijo 30d",
                    "valor": r4(x["tea_neta"] - best_pf["tea_30d"]),
                    "nota": f"TEA neta de comisión LECAP {x['tea_neta']} vs PF {best_pf['banco']} {best_pf['tea_30d']}. LECAP es negociable antes del vencimiento (con riesgo de precio); el PF no."})
    if caucion["tasas"] and fci["mm_pesos"]:
        c1 = caucion["tasas"][0]
        mm_max = max((f.get("tea_7d") or f.get("tea_1d") or 0) for f in fci["mm_pesos"])
        if c1.get("tea_neta") is not None:
            arb.append({"id": "caucion_vs_mm", "nombre": "Caución corta neta vs mejor money market",
                        "valor": r4(c1["tea_neta"] - mm_max),
                        "nota": "La caución se cobra al vencimiento; el money market se rescata en el día."})
    for x in lecap:
        if abs(x.get("desvio_tem_vs_vecinos") or 0) >= 0.0008:
            arb.append({"id": f"curva_{x['ticker']}", "nombre": f"{x['ticker']} fuera de la curva tasa fija",
                        "valor": x["desvio_tem_vs_vecinos"],
                        "nota": "TEM vs interpolación de sus vecinos (positivo = rinde más que la curva)."})
    for x in ny_arg:
        arb.append({"id": f"ley_{x['par']}", "nombre": f"Ley NY vs ley Arg {x['par']}",
                    "valor": x["spread_al_menos_gd_pb"] / 1e4, "detalle": x,
                    "nota": "Spread de TIR AL - GD. Positivo = el ley local paga más por menor protección legal."})
    FU = S["futuros_dolar"]
    vistos = set()
    for obj in (30, 90, 180):
        cs = [c for c in FU["contratos"] if c.get("usd_sintetico_periodo") is not None]
        if not cs:
            break
        c = min(cs, key=lambda z: abs(z["dias"] - obj))
        if c["ticker"] in vistos or abs(c["dias"] - obj) > 45:
            continue
        vistos.add(c["ticker"])
        arb.append({"id": f"carry_{c['ticker']}", "nombre": f"Pesos a tasa fija + compra de futuro {c['ticker']} ({c['dias']} días)",
                    "valor": c["usd_sintetico_periodo"], "costo_estimado": FU.get("costo_carry_estimado"),
                    "nota": f"Dólar sintético: rinde {c['usd_sintetico_anual']} anual en dólares si se mantiene a vencimiento. "
                            f"Tasa fija {c['tea_fija_mismo_plazo']} TEA vs devaluación implícita del futuro {c['tea_implicita']} TEA. "
                            "El futuro exige garantías y ajusta diferencias diarias; si el dólar sube, hay que reponer margen."})
    for c in FU["contratos"]:
        if c.get("dl_comparable"):
            x = c["dl_comparable"]
            arb.append({"id": f"fut_dl_{c['ticker']}", "nombre": f"Futuro {c['ticker']} vs dollar linked {x['ticker']}",
                        "valor": x["futuro_vs_dl"],
                        "nota": f"Futuro {c['precio']} vs A3500 de equilibrio del {x['ticker']} {x['a3500_breakeven']}. "
                                "Positivo = el futuro paga más dólar que el que descuenta el bono (cubrirse con el DL es más barato)."})
    S["arbitrajes"] = arb
    S["ley_ny_vs_arg"] = ny_arg

    # ── especies nuevas sin configurar ──
    conocidos = set(CFG["lecap_boncap"]) | set(CFG["cer"]) | set(CFG["dollar_linked"])
    pat = re.compile(rf"^(S\d{{2}}[{MESES}]\d|T\d{{2}}[{MESES}]\d|X\d{{2}}[{MESES}]\d|TZX[{MESES}]?\d{{1,2}}|TZX\d{{2}}|D\d{{2}}[{MESES}]\d|TZV\d{{2}})$")
    nuevos = sorted(t for t, it in px.items() if pat.match(t) and t not in conocidos and (it.get("v") or 0) > 0)
    S["sin_config"] = nuevos
    if nuevos:
        S["alertas"].append("Especies con volumen sin datos de emisión en config: " + ", ".join(nuevos))

    # ── variaciones vs snapshot anterior ──
    hist = ROOT / "data/historial"
    hist.mkdir(parents=True, exist_ok=True)
    prev_files = sorted(p for p in hist.glob("*.json") if p.stem < hoy.isoformat())
    cambios = {}
    if prev_files:
        P = json.loads(prev_files[-1].read_text())
        cambios["vs_fecha"] = P["fecha"]

        def delta(a, b):
            return r4(a - b) if a is not None and b is not None else None
        cambios["mep"] = delta(S["dolares"]["mep_ref"], P["dolares"].get("mep_ref"))
        cambios["ccl"] = delta(S["dolares"]["ccl_ref"], P["dolares"].get("ccl_ref"))
        cambios["a3500"] = delta(A, P["dolares"].get("a3500"))
        cambios["tea_fija_30d"] = delta(fija(30), P["tramos"]["dias_30"].get("tea_fija_interp_30d"))
        cambios["tea_fija_180d"] = delta(fija(180), P["tramos"]["meses_6"].get("tea_fija_interp_180d"))
        rp_prev = (P["macro"].get("riesgo_pais") or {}).get("valor")
        cambios["riesgo_pais"] = delta((macro.get("riesgo_pais") or {}).get("valor"), rp_prev)
    S["cambios"] = cambios

    S["supuestos"] += [
        f"Comisiones Balanz (con IVA): letras {r4(c_letra*100,3)}%, bonos {r4(c_bono*100,3)}% por operación, caución ~{r4(cost_cauc*100,2)}% anual.",
        "Precios: último operado en BYMA vía data912 (plazo de liquidación 24 hs).",
        "LECAP/BONCAP y CER se suponen mantenidos a vencimiento. Dollar linked: pago = 100 VN × A3500 al vencimiento.",
        "Hard dollar: precio en dólares MEP (especie D) con cupón corrido incluido; flujos del monitor de bonos.",
        f"Techo de banda proyectado más allá de diciembre con el último IPC ({ipc_ult:.1%} mensual).",
        "Impuestos persona humana: " + PAR["impuestos_persona_humana"]["ganancias"],
    ]

    out = json.dumps(S, ensure_ascii=False, indent=1, default=str)
    (ROOT / "data/snapshot.json").write_text(out)
    (hist / f"{hoy}.json").write_text(out)
    print(f"snapshot {hoy}: {len(lecap)} lecap, {len(curva_cer)} cer, {len(curva_dl)} dl, {len(curva_usd)} usd, "
          f"{len(arb)} relaciones, alertas={S['alertas']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
