# Telegram: cómo está implementado y cómo reimplementarlo

Guía de la integración con Telegram de este repo, pensada como punto de partida
de un futuro bot (p. ej. el bot DIAN integrado a TaxOps-11). Todo lo descrito
sale del código actual: `lambda_handler.py`, `dian_bot/notifier.py`,
`dian_bot/config.py`, `scripts/set-webhook.sh` e `infra/webhook.tf`.

## 1. Dos direcciones de comunicación

| Dirección | Mecanismo | Dónde está |
|---|---|---|
| Bot → usuario (avisos) | `sendMessage` de la Bot API, vía `python-telegram-bot` | `dian_bot/notifier.py::notify` |
| Usuario → bot (comandos) | **Webhook**: Telegram hace `POST` a API Gateway | `lambda_handler.py::_handle_webhook` |

No hay long-polling en AWS: una Lambda no puede quedarse escuchando. El webhook
es lo que permite que `/consultar` funcione 24/7 a costo ~$0.

## 2. Crear el bot

1. Hablar con `@BotFather` → `/newbot` → elegir nombre y usuario (termina en
   `bot`). Guardar el **token**. Es un secreto: nunca en el repo, ni en logs, ni
   en variables de entorno de Lambda en texto plano.
2. Opcional: `/setcommands` en BotFather con la lista de comandos (`consultar`,
   `categorias`, `estado`, `ayuda`) para que Telegram los sugiera.
3. Escribirle cualquier mensaje al bot desde tu cuenta y pedir
   `https://api.telegram.org/bot<TOKEN>/getUpdates`; el campo
   `message.chat.id` es tu `chat_id`. Para grupos el id es negativo.
4. Si el token se filtra: `/revoke` en BotFather y actualizar el secreto.

## 3. Secretos y configuración

| Valor | Dónde vive en AWS | Variable en la app |
|---|---|---|
| Token del bot | SSM SecureString `/dianbot/telegram_bot_token` | `TELEGRAM_BOT_TOKEN` |
| Chat principal | SSM SecureString `/dianbot/telegram_chat_id` | `TELEGRAM_CHAT_ID` |
| Secreto del webhook | SSM SecureString `/dianbot/telegram_webhook_secret` | `TELEGRAM_WEBHOOK_SECRET` |
| Chats adicionales | variable de entorno (no es secreta) | `TELEGRAM_EXTRA_CHAT_IDS` (separados por coma) |

La Lambda recibe solo los **nombres** de los parámetros (`SSM_TOKEN_PARAM`,
`SSM_CHAT_ID_PARAM`, `SSM_WEBHOOK_SECRET_PARAM`) y los lee en runtime con
`ssm:GetParameter` (`_load_secrets_from_ssm`). En local se usa `.env` con las
variables directas (ver `.env.example`).

## 4. Enviar avisos (bot → usuario)

`notify(token, chat_ids, text)`:
- Un `Bot` por llamada, un `send_message` por chat, `ParseMode.MARKDOWN`,
  `disable_web_page_preview=True`.
- Un chat que falla no tumba a los demás: se registra el **tipo** de excepción
  (no el mensaje, que podría contener datos) y se continúa.
- Devuelve cuántos envíos tuvieron éxito.

Los textos están en funciones `build_*_message` puras (fáciles de testear). Dos
cuidados:
- Se usa Markdown clásico. Caracteres como `_` o `*` dentro de datos dinámicos
  pueden romper el parseo y Telegram devuelve error 400. Si se manejan datos
  libres, escapar o pasar a `MarkdownV2`/HTML con escape explícito.
- Límite de Telegram: 4096 caracteres por mensaje; en el código las listas se
  cortan a 20 elementos.

## 5. Recibir comandos (usuario → bot)

Flujo:
```
Telegram ─POST /telegram─► API Gateway HTTP ─► Lambda (_handle_webhook)
```

Pasos que hace `_handle_webhook`, en este orden (conviene conservarlo):

1. **Validar el secreto**: Telegram envía la cabecera
   `X-Telegram-Bot-Api-Secret-Token` con el valor que se registró en
   `setWebhook`. Si no coincide, responde `403`. Las cabeceras se comparan en
   minúscula.
2. **Parsear el JSON** del `body`; si es ruido, responder `200 ok`.
3. **Autorizar el chat**: el secreto solo prueba que el mensaje viene de
   Telegram, **no quién lo escribe**. Se compara `message.chat.id` contra
   `TELEGRAM_CHAT_ID` + `TELEGRAM_EXTRA_CHAT_IDS`; los demás se ignoran en
   silencio (con `200`, para que Telegram no reintente).
4. **Enrutar por comando** (`/consultar`, `/categorias`, `/estado`, cualquier
   otra cosa → ayuda).
5. Responder siempre `200`. Un código distinto hace que Telegram reintente y
   repita el mensaje.

### Trabajo lento: responder rápido y seguir en segundo plano
Un webhook debe contestar en pocos segundos. `/consultar` lo resuelve así:
1. Envía enseguida «🔎 Consultando…».
2. La Lambda se **auto-invoca** de forma asíncrona
   (`InvocationType="Event"`) con `{"action":"scrape","forced":true}`.
3. Esa segunda ejecución hace el trabajo y envía el resultado por `notify`.
   Con `forced` responde siempre, haya o no resultado.

Requiere el permiso IAM `lambda:InvokeFunction` sobre la propia función
(`aws_iam_role_policy.self_invoke`).

### Router por tipo de evento
`handler` distingue por forma del evento: API Gateway (`requestContext`,
`rawPath` o `httpMethod`) → webhook; `{"action":"heartbeat"}` → aviso de
inicio/fin de jornada; `{"action":"discover"}`; por defecto → scrape. Un solo
artefacto atiende cron y webhook.

## 6. Registrar el webhook

```bash
# URL: salida de Terraform
terraform -chdir=infra output webhook_url      # https://<id>.execute-api.<region>.amazonaws.com/telegram

TELEGRAM_BOT_TOKEN=... ./scripts/set-webhook.sh set "<WEBHOOK_URL>" "<SECRET>"
./scripts/set-webhook.sh info      # comprueba url, pending_update_count y last_error_message
./scripts/set-webhook.sh delete    # lo quita (necesario antes de usar getUpdates/polling local)
```

`set` registra `secret_token` y `allowed_updates=["message"]` (solo mensajes; no
llegan otros tipos de actualización). El secreto debe ser aleatorio, p. ej.
`openssl rand -hex 32`, y el **mismo** que el parámetro SSM
`/dianbot/telegram_webhook_secret`. Si se rota uno, rotar el otro y volver a
ejecutar `set`.

Telegram exige HTTPS válido; API Gateway ya lo provee. Si `getWebhookInfo`
muestra `last_error_message`, es la primera pista de depuración (403 = secreto
distinto; 5xx = error en la Lambda; timeout = respuesta lenta).

## 7. Desarrollo local

Con un webhook activo, `getUpdates` no funciona. Para probar en local:
- Probar `_handle_webhook` directamente con eventos simulados (como hacen los
  tests de `tests/`), o
- `./scripts/set-webhook.sh delete`, ejecutar con polling, y volver a
  registrar el webhook al terminar. No dejar el webhook borrado en producción.

## 8. Seguridad

- Secreto del webhook + lista de chats permitidos: ambas capas son necesarias.
- Nunca registrar el token. Ojo con `httpx`: en nivel INFO escribe la URL
  completa, que contiene el token (`.../bot<TOKEN>/sendMessage`). Subir el nivel
  de `httpx`/`httpcore` a WARNING o filtrar el token. Este repo ya filtró un
  token en `dianbot.local.log` por esto; está en `.gitignore`, pero hay que
  revocar el token afectado.
- **Punto débil conocido**: si el secreto del webhook no se puede leer de SSM,
  `_load_secrets_from_ssm` solo registra un aviso y el webhook queda **sin
  validar** (falla abierto). En un bot nuevo, rechazar el arranque o responder
  `403` cuando el secreto no esté cargado.
- Registrar por logs los rechazos (secreto inválido, chat no autorizado) sin
  incluir el contenido del mensaje.
- Rate limiting: Telegram limita ~30 mensajes/s global y ~1/s por chat; con
  pocos chats no es problema, con muchos usar una cola (SQS).

## 9. Checklist para reimplementar en un bot nuevo

1. `@BotFather` → token; `chat_id`; secreto aleatorio.
2. Parámetros SSM SecureString (token, chat, secreto) y política IAM de lectura
   acotada a esos ARN.
3. API Gateway HTTP `POST /telegram` → Lambda (`AWS_PROXY`, payload v2.0).
4. Permiso `lambda_permission` para API Gateway y `self_invoke` si hay trabajo
   lento.
5. Handler: validar secreto → parsear → autorizar chat → enrutar → siempre `200`.
6. `set-webhook.sh set` y verificar con `info`.
7. Prueba de humo: `/ayuda` responde; un chat ajeno es ignorado; un `POST` con
   secreto incorrecto devuelve `403`.
8. Tests antes del código (TDD): un test por comando, uno por rechazo (secreto,
   chat) y uno por mensaje con caracteres Markdown problemáticos.
