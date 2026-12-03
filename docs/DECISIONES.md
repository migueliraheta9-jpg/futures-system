# Log de decisiones

| # | Decisión | Razón |
|---|---|---|
| 1 | Monorepo, Postgres propia, separado de forex | Forex intocable |
| 2 | Una estrategia, parámetros congelados, n=200 | 3 en paralelo = 15 meses |
| 3 | RR 1:1.75, WR objetivo 47%, PF 1.55 vivo / 1.85 backtest | Robusto a expiración |
| 4 | R = trailing / 10 | Óptimo por $/slot. Reponer cuesta $450 |
| 5 | EOD, nunca intradía | Bracket puro consume colchón con trailing intradía |
| 6 | Bracket puro en Apex/Lucid. Parcial+trail solo en Topstep Live | Costo de reposición |
| 7 | 12 Apex + 5 Lucid + 5 Topstep XFA (no Live) | Live = 1 sola y cierra las XFA |
| 8 | Fee mensual Apex, no activación única | Cuentas que mueren pagan menos |
| 9 | 2 instrumentos, 2 trades/día, 1R por evento | Frecuencia sin correlación extra |
| 10 | Trade en líder, estado en followers | n=1 evento, no 30 |
| 11 | Cierre forzado por grupo: 16:40 / 16:05 NY | Resets de Lucid y Topstep |
| 12 | Sin ranking de estrategias, semáforo contra umbral | Comparar exige 1,600+ trades |
| 13 | Ingest manual primero, Tradovate después | No bloquear MVP |
| 14 | 5 Lucid pasan a banco de pruebas cuando Apex ≥ 8 | Validar cambios sin riesgo |
| 15 | Pine marca TODAS las señales por KZ (una_por_kz=false). Miguel filtra al confirmar | Re-entrada tras toma de liquidez es válida para Miguel. ops_asia/lon/ny en el payload = ordinal de la señal dentro de la KZ |
| 16 | Escáner de tomas 1h/4h como servicio aparte (scanner/), sin tocar signals/ | Capturar oportunidades fuera del ciclo sin arriesgar el bot validado. Toma = CRT vs vela anterior. Reporta cada cierre de 1h (latido), consolida MES/MNQ/YM por vela (SMT visible), filtro compras/ventas y encendido por Telegram. Informativo: no suma a n |
| 17 | Alertas de futuros sobre contrato continuo (MES1!, MNQ1!, YM1!) | Los contratos con vencimiento (Z2026) dejan de disparar al vencer; el continuo rota solo |

## Pendientes de verificar (no asumidos como ciertos)
- Trailing exacto de Apex 150K (asumido $5,000)
- Trailing exacto de Lucid Flex 150K y Topstep 150K (asumido $4,500)
- Política escrita de copy trading de cada firma — confirmar con soporte
