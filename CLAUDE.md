# futures-system

Sistema de trading sobre cuentas de prop firms de futuros (Apex, Lucid, Topstep).
Dos servicios sobre una Postgres compartida en Railway. Este repo es independiente
de smartflow-signals (forex), que NO se modifica bajo ninguna circunstancia.

## Servicios
- signals/    → bot de operación: Pine → webhook → Postgres → Telegram
- portfolio/  → gestión de cuentas: estados, reglas por firma, alertas, estadística
- scanner/    → escáner de tomas de liquidez 1h/4h (pine/scanner_v1.pine → webhook →
                tablas scan_* → Telegram). Independiente de signals/: no lee ni escribe
                sus tablas. Encendido/apagado por comandos en el chat de futuros.
                NO suma al contador de n de la estrategia.

## Stack (idéntico a smartflow-signals)
- Python 3.13 pinned en .python-version por servicio
- Flask + gunicorn (2 workers)
- psycopg[binary]>=3.2 — NUNCA psycopg2 (falla en Railway con 3.13)
- Postgres en Railway, DATABASE_URL como variable de referencia
- Telegram: bot NUEVO, token distinto al de forex
- Railway: un servicio por carpeta, root directory = signals/ o portfolio/

## Reglas no negociables
1. Recon contra producción antes de cualquier write. Nunca inferir estado de DB
   desde memoria. information_schema, /health y logs de Railway primero.
2. Migraciones aditivas únicamente: ALTER ... ADD COLUMN IF NOT EXISTS en init_db().
   Nunca renombrar, nunca DROP, nunca tocar código validado.
3. Ediciones targeted (str_replace). Nunca reescribir archivos completos.
4. Nada se commitea sin aprobación explícita de Miguel. Commit y push son pasos
   separados. Mostrar diff antes.
5. Un trade se registra UNA vez (cuenta líder). Las followers guardan estado, no trades.
6. estrategias.version_hash invalida el contador de n si cambia la definición.
7. Reglas de cada firma viven en la tabla firmas, parametrizadas. Nunca hardcodeadas.
8. El motor estadístico es código determinístico. El LLM no calcula nada.
9. Nunca mostrar un ranking de estrategias. Semáforos independientes contra umbral.
10. El bot NUNCA ejecuta en un broker. Propone; Miguel confirma; el copier replica.

## Relojes
- Día sintético 17:00 NY: vive en signals/. Reloj del Pine. No se toca.
- Reset EOD por firma: vive en portfolio/. Reloj contable. Parametrizado en firmas.
- Cierre forzado por grupo de copier: Tradecopia (Apex+Lucid) 16:40 NY,
  TopstepX 16:05 NY. Parámetro, no constante.

## Flujo de trabajo
Miguel aprueba paso a paso. Explorar y proponer antes de codear. Veredicto
al frente. Leer ROADMAP.md al inicio de cada sesión y actualizar el estado
del módulo al cerrar.
