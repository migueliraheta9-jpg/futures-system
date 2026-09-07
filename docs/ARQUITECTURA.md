# Arquitectura — futures-system
(en construcción — se completa al cerrar 2.2)

Pine (TradingView) → signals/ (webhook, Postgres B) → Telegram → Miguel confirma
→ ejecuta en cuenta líder → copier replica → portfolio/ lee fills → journal → PF

portfolio/ expone estado de cuentas; signals/ lo lee para dimensionar contratos.
Nunca se hablan directo: buzón Postgres B.
