# Monitor de Inversiones · Argentina

Monitor diario para comparar alternativas de inversión de corto y mediano plazo (persona humana, operando en Balanz):
money market, cuentas remuneradas, caución, plazo fijo, LECAP/BONCAP, CER, dollar linked, soberanos en dólares y dólar MEP/CCL.
No es recomendación: muestra rendimientos comparables, dólar de equilibrio, inflación de equilibrio y relaciones de arbitraje.

**Página:** https://erazzetti.github.io/monitor-inversiones/

## Cómo funciona
1. `scripts/fetch.py` baja datos de data912 (precios BYMA), BCRA (API v4), dolarapi, ArgentinaDatos (FCI, plazo fijo, cuentas remuneradas, feriados) y el worker de IOL.
2. `scripts/calc.py` calcula todo y escribe `data/snapshot.json` (+ `data/historial/`, `data/fci_vcp/`).
3. GitHub Actions (`.github/workflows/datos-diarios`) corre ambos a las 11:33 de cada día hábil.
4. Una tarea programada de Claude lee el snapshot, escribe `analisis.md` (que la página muestra) y manda el resumen por mail.

## Qué mantener a mano
- `config/instrumentos.json`: pago final de LECAP/BONCAP, CER base de los Boncer, lista de dollar linked y techo/piso de la banda por mes.
  Cuando aparece una especie nueva con volumen, el snapshot la lista en `sin_config`.
- `config/flujos_usd.json`: flujos de los soberanos en dólares (AL30/GD30, AL29/GD29 verificados; el resto pendiente de verificar).
- `config/parametros.json`: comisiones de Balanz (cargá tu tarifa real) y notas impositivas.
