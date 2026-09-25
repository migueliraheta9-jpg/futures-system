# prueba_webhook.ps1
# Prueba manual del endpoint /webhook de signals/main.py (futures-system).
# Vive fuera de signals/ a proposito: no se deploya con el backend.
# El secret NUNCA se imprime ni se loguea en este script.

$base = "https://signals-production-196c.up.railway.app/webhook"

$key = Read-Host "Pega WEBHOOK_SECRET"

$par      = "TEST"
$contrato = "TEST"
$version  = "test-local"
$barTime  = "1790380800000"

function Invoke-Caso {
    param(
        [string]$Nombre,
        [hashtable]$Body,
        [string]$Key,
        [string]$Esperado
    )

    $json = $Body | ConvertTo-Json -Depth 5

    try {
        $resp = Invoke-WebRequest -Uri $base -Method Post `
            -Headers @{ "X-Webhook-Secret" = $Key } `
            -ContentType "application/json" `
            -Body $json `
            -UseBasicParsing

        $status  = [int]$resp.StatusCode
        $bodyTxt = $resp.Content
    }
    catch {
        if ($_.Exception.Response) {
            $status = [int]$_.Exception.Response.StatusCode.value__
            $stream = $_.Exception.Response.GetResponseStream()
            $reader = New-Object System.IO.StreamReader($stream)
            $bodyTxt = $reader.ReadToEnd()
            $reader.Close()
        } else {
            $status  = "ERR"
            $bodyTxt = $_.Exception.Message
        }
    }

    Write-Output "$Nombre : $status $bodyTxt   (esperado: $Esperado)"
}

# ─────────────────────────────────────────
# Caso 1 — ciclo (esperado: 200 ok)
# ─────────────────────────────────────────
$cicloBody = @{
    tipo_msg   = "ciclo"
    par        = $par
    contrato   = $contrato
    version    = $version
    direccion  = "compra"
    bar_time   = $barTime
    criterio   = "Liq+FVG"
    liq_high   = "100.50"
    liq_low    = "99.25"
    proyeccion = "105.00"
}
Invoke-Caso -Nombre "Caso 1 (ciclo)" -Body $cicloBody -Key $key -Esperado "200 ok"

# ─────────────────────────────────────────
# Caso 2 — signal (esperado: 200 ok)
# ─────────────────────────────────────────
$signalBody = @{
    tipo_msg      = "signal"
    par           = $par
    contrato      = $contrato
    version       = $version
    direccion     = "compra"
    kz            = "new york"
    tipo          = "Liq+FVG"
    bar_time      = $barTime
    fvg_src       = "Actual"
    calidad       = "ALTA"
    cierre_fuerte = "si"
    vela_comp     = "si"
    vic_robusta   = "si"
    daily         = "Liq+FVG"
    ops_asia      = "0"
    ops_lon       = "0"
    ops_ny        = "1"
    pendientes    = "0"
    sl            = "99.00"
    precio        = "100.25"
    dist_obj      = "No definido"
}
Invoke-Caso -Nombre "Caso 2 (signal)" -Body $signalBody -Key $key -Esperado "200 ok"

# ─────────────────────────────────────────
# Caso 3 — signal repetido, mismo par/direccion/bar_time (esperado: 200 duplicate)
# ─────────────────────────────────────────
Invoke-Caso -Nombre "Caso 3 (signal repetido)" -Body $signalBody -Key $key -Esperado "200 duplicate"

# ─────────────────────────────────────────
# Caso 4 — fin_dia (esperado: 200 ok)
# ─────────────────────────────────────────
$finBody = @{
    tipo_msg = "fin_dia"
    par      = $par
    contrato = $contrato
    version  = $version
    bar_time = $barTime
    daily    = "Liq+FVG"
    ops_asia = "0"
    ops_lon  = "0"
    ops_ny   = "1"
    asia     = "Expirada"
    london   = "Expirada"
    ny       = "Operada"
}
Invoke-Caso -Nombre "Caso 4 (fin_dia)" -Body $finBody -Key $key -Esperado "200 ok"

# ─────────────────────────────────────────
# Caso 5 — signal con key incorrecta (esperado: 401)
# ─────────────────────────────────────────
Invoke-Caso -Nombre "Caso 5 (key incorrecta)" -Body $signalBody -Key "clave-incorrecta" -Esperado "401"

# ─────────────────────────────────────────
# Caso 6 — tipo_msg desconocido (esperado: 400)
# ─────────────────────────────────────────
$otroBody = @{
    tipo_msg = "otro"
    par      = $par
    contrato = $contrato
    version  = $version
    bar_time = $barTime
}
Invoke-Caso -Nombre "Caso 6 (tipo_msg otro)" -Body $otroBody -Key $key -Esperado "400"
