# ROADMAP — futures-system

## OBJETIVO (leer siempre primero)
Validar UNA estrategia con parámetros congelados hasta n=200 trades o 5 meses,
lo que llegue primero. Gate: PF ≥ 1.30 con IC inferior (90%) > 1.00.
Si pasa → escalar Apex 2 cuentas/mes hasta 12, luego Topstep 5 XFA.
Objetivo de ingreso: $13-15k/mes en régimen (mes 18-24). $30k es upside, no meta.

Mientras tanto: no perder ninguna cuenta Lucid por inactividad o descuido.

## ESTADO
Fecha de inicio: [completar]
Estrategia bajo test: [nombre]  |  version_hash: [pendiente]
Trades acumulados: 0 / 200  |  Fecha límite: [inicio + 5 meses]
Cuentas activas: Lucid 5 / Apex 0 / Topstep 0

## SECUENCIA

### Semana 1 — App signals/ operativa
- [x] 1.1 Esqueleto: Flask, Postgres B, Telegram nuevo, /health, deploy vivo
        (cerrado 2026-09-25 — signals-production-196c.up.railway.app, db ok, telegram ok)
- [x] 1.2 Pine: copia de v3.4 forex → pine/futures_v1.pine. Reapuntar a ES/NQ.
        (cerrado 2026-09-25 — pine/futures_buy_v1.pine + futures_sell_v1.pine, fut-1.0.
         Fix día sintético por clave de fecha (CME sin vela 17:00). Ver DECISIONES #15)
        Agregar `version` y `bar_time` al payload. NO tocar lógica.
- [x] 1.3 Webhook + tabla signals (esquema heredado + estrategia_id + version_hash)
        (cerrado 2026-09-25 — /webhook signal/ciclo/fin_dia, 6/6 casos OK en prod.
         estrategia_id y version_hash DIFERIDOS a 2.2: Railway no ve pine/ y
         la estrategia aún no está congelada)
- [ ] ► MEDIR: frecuencia real de señales en ES/NQ durante 5 días. Si <30/mes,
        evaluar tercer instrumento antes de seguir.

### Semana 2 — Modelo de datos
- [ ] 2.1 Esqueleto portfolio/: mismo stack, misma Postgres B
- [ ] 2.2 Esquema: firmas, cuentas, eventos_cuenta, estrategias, trades, caja.
        ESQUEMA A PANTALLA Y APROBADO ANTES DE ESCRIBIR init_db().
- [ ] 1.4 Sizing en contratos: R → contratos por instrumento y fase de cuenta

### Semana 3 — Proteger cuentas
- [ ] 2.3 Máquina de estados: fases, transiciones, floor, distancia en R
- [ ] 2.4 Reglas por firma: días calificables, payout, consistencia, inactividad
- [ ] 2.5 Alertas Telegram: inactividad (prioridad 1), payout elegible, <3R
- [ ] ► Alerta de inactividad viva sobre las 5 Lucid

### Semana 4 — Empezar a medir
- [ ] 2.6 Ingest manual de trades (formulario/endpoint mínimo)
- [ ] 2.7 Motor estadístico: PF + IC 90%, n, semáforo contra umbral
- [ ] 1.5 Telegram enriquecido: contratos por grupo, hora de cierre por grupo
- [ ] 1.6 Cooldown por kill zone
- [ ] ► MVP cerrado. Contador de n corriendo.

### Después del MVP
- [ ] 2.8 Motor de caja: decisión de compra, reserva, asignación
- [ ] 2.9 Cierre diario consolidado
- [ ] 2.10 Capa LLM de auditoría de proceso (cero estadística)
- [ ] Ingest Tradovate API

### Módulo aparte — Escáner (scanner/) — no suma a n
- [x] S.1 Diseño aprobado (2026-12-02): toma CRT 1h/4h, reporte por cierre de 1h,
        consolidado de 3 índices, filtro compras/ventas, comandos en Telegram
- [ ] S.2 Código revisado y desplegado (servicio Railway desde rama `scanner`)
- [ ] S.3 Script + 3 alertas en TradingView (MES1!, MNQ1!, YM1!) y prueba real

### Fuera de alcance (no construir)
Dashboard web · gráficos · captura de imágenes TradingView · integración con
copier · análisis por dimensión de setup (hasta n>100 por celda) · cualquier
cambio a forex.

## GATES
- n=100: muerte temprana si PF < 0.90
- n=200 o 5 meses: DECISIÓN. PF ≥ 1.30 e IC inf > 1.00 → escalar
- Mes 12: acumulado ≥ $80k (p25) → en trayectoria

## PROTOCOLO DE RACHAS (no actuar sobre ruido)
4-8 pérdidas: nada · 10: revisar ejecución · 12+: evidencia · 15+: parar
